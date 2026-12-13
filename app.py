import json
import os
import random
import re
import gc
import threading
import time

from flask import Flask, jsonify
from playwright.sync_api import sync_playwright, TimeoutError as PlaywrightTimeoutError

# ============================================================
# Configuration
# ============================================================
PR_BASE_URL = os.getenv("PR_BASE_URL", "https://pr.social").rstrip("/")
PR_TASKS_URL = os.getenv("PR_TASKS_URL", f"{PR_BASE_URL}/tasks?net=instagram")

PR_COOKIES_RAW = os.getenv("PR_COOKIES_JSON", "[]")
IG_COOKIES_RAW = os.getenv("IG_COOKIES_JSON", "[]")

HEADLESS = os.getenv("HEADLESS", "true").strip().lower() not in ("0", "false", "no")
MAX_TASKS_PER_CYCLE = max(1, int(os.getenv("MAX_TASKS_PER_CYCLE", "50")))
LOOP_IDLE_SECONDS = max(15, int(os.getenv("LOOP_IDLE_SECONDS", "45")))
BLOCK_HEAVY_MEDIA = os.getenv("BLOCK_HEAVY_MEDIA", "false").strip().lower() in ("1", "true", "yes")

VERIFY_PERSISTENCE = os.getenv("VERIFY_PERSISTENCE", "true").strip().lower() in ("1", "true", "yes")
PERSISTENCE_WAIT_SEC = max(1, int(os.getenv("PERSISTENCE_WAIT_SEC", "2")))
RELOAD_VERIFY_ATTEMPTS = max(2, int(os.getenv("RELOAD_VERIFY_ATTEMPTS", "4")))
API_RESPONSE_TIMEOUT = max(8, int(os.getenv("API_RESPONSE_TIMEOUT", "15")))
FINAL_CHECK_TIMEOUT = max(5, int(os.getenv("FINAL_CHECK_TIMEOUT", "10")))

RETRY_COOLDOWN_SEC = max(60, int(os.getenv("RETRY_COOLDOWN_SEC", "180")))
SKIP_COOLDOWN_SEC = max(15, int(os.getenv("SKIP_COOLDOWN_SEC", "30")))
MISSING_ROW_COOLDOWN_SEC = max(30, int(os.getenv("MISSING_ROW_COOLDOWN_SEC", "60")))
RATE_LIMIT_WAIT_SEC = max(60, int(os.getenv("RATE_LIMIT_WAIT_SEC", "300")))
MAX_ATTEMPTS_PER_TASK = max(1, int(os.getenv("MAX_ATTEMPTS_PER_TASK", "3")))

VERIFY_BUTTON_TIMEOUT = max(4, int(os.getenv("VERIFY_BUTTON_TIMEOUT", "10")))
FOLLOW_TIMEOUT = max(10, int(os.getenv("FOLLOW_TIMEOUT", "25")))
LIKE_TIMEOUT = max(8, int(os.getenv("LIKE_TIMEOUT", "15")))
VERIFY_RESPONSE_WAIT = max(2, int(os.getenv("VERIFY_RESPONSE_WAIT", "4")))

MAX_OLD_SPACE_MB = max(128, int(os.getenv("MAX_OLD_SPACE_MB", "384")))
BROWSER_RESTART_EVERY_N_TASKS = max(5, int(os.getenv("BROWSER_RESTART_EVERY_N_TASKS", "10")))
BROWSER_RESTART_EVERY_SECONDS = max(120, int(os.getenv("BROWSER_RESTART_EVERY_SECONDS", "300")))
MEMORY_WARN_MB = max(200, int(os.getenv("MEMORY_WARN_MB", "400")))
DICT_CLEANUP_INTERVAL_SEC = max(60, int(os.getenv("DICT_CLEANUP_INTERVAL_SEC", "300")))
COMPLETED_RETENTION_SEC = max(3600, int(os.getenv("COMPLETED_RETENTION_SEC", "21600")))

# ============================================================
# Runtime State
# ============================================================
STATS = {
    "status": "starting", "pr_logged_in": False, "ig_logged_in": False,
    "tasks_completed": 0, "tasks_failed": 0, "tasks_skipped": 0,
    "tasks_no_verify_button": 0, "tasks_stuck_resolved": 0,
    "tasks_url_mismatch": 0, "tasks_no_url": 0, "tasks_reverted": 0,
    "tasks_api_confirmed": 0, "tasks_ui_confirmed": 0,
    "tasks_uncertain_cancelled": 0, "tasks_cancelled_no_ig": 0,
    "browser_restarts": 0, "memory_mb": 0,
    "last_log": "Initializing...", "started_at": None,
    "today_sum": 0, "today_tasks": 0, "uncredited_warning": 0,
    "unsupported_tasks": {},
}

stats_lock = threading.RLock()
worker_lock = threading.Lock()
worker_started = False

recently_attempted = {}
attempted_reasons = {}
missing_rows = {}
task_attempts = {}
completed_task_ids = set()
completed_task_times = {}


def log(msg):
    line = f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {msg}"
    print(line, flush=True)
    with stats_lock:
        STATS["last_log"] = str(msg)


def set_stat(key, val):
    with stats_lock:
        STATS[key] = val


def inc_stat(key, amount=1):
    with stats_lock:
        STATS[key] = int(STATS.get(key, 0)) + amount


def get_stats():
    with stats_lock:
        return dict(STATS)


def get_memory_mb():
    try:
        with open("/proc/self/status") as f:
            for line in f:
                if line.startswith("VmRSS:"):
                    return int(line.split()[1]) / 1024.0
    except Exception:
        pass
    try:
        import resource
        return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024.0
    except Exception:
        return 0.0


def mark_completed(tid):
    completed_task_ids.add(tid)
    completed_task_times[tid] = time.time()


def cleanup_dicts():
    now = time.time()
    removed = 0
    stale = [k for k, ts in list(recently_attempted.items()) if now - ts > 3600]
    for k in stale:
        recently_attempted.pop(k, None)
        attempted_reasons.pop(k, None)
        task_attempts.pop(k, None)
        removed += 1
    stale = [k for k, ts in list(missing_rows.items()) if now - ts > 3600]
    for k in stale:
        missing_rows.pop(k, None)
        removed += 1
    stale = [k for k, ts in list(completed_task_times.items()) if now - ts > COMPLETED_RETENTION_SEC]
    for k in stale:
        completed_task_times.pop(k, None)
        completed_task_ids.discard(k)
        removed += 1
    gc.collect()
    return removed


def parse_cookies(raw_json, default_domain):
    try:
        parsed = json.loads(raw_json or "[]")
    except Exception:
        return []
    cookies = []
    if isinstance(parsed, dict):
        for name, value in parsed.items():
            if name and value is not None:
                cookies.append({"name": str(name).strip(), "value": str(value).strip(), "domain": default_domain, "path": "/", "secure": True})
        return cookies
    if not isinstance(parsed, list):
        return []
    for item in parsed:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "").strip()
        value = str(item.get("value") or "").strip()
        if not name or not value:
            continue
        cookie = {"name": name, "value": value, "domain": str(item.get("domain") or default_domain).strip(), "path": str(item.get("path") or "/").strip(), "secure": bool(item.get("secure", True)), "httpOnly": bool(item.get("httpOnly", False))}
        same_site = str(item.get("sameSite") or "").strip().capitalize()
        if same_site in ("Strict", "Lax", "None"):
            cookie["sameSite"] = same_site
        exp = item.get("expirationDate") or item.get("expires")
        if isinstance(exp, (int, float)) and exp > 0:
            cookie["expires"] = int(exp)
        cookies.append(cookie)
    return cookies


def apply_optional_routing(context):
    if not BLOCK_HEAVY_MEDIA:
        return
    def _route_handler(route):
        try:
            if route.request.resource_type == "media":
                route.abort()
            else:
                route.continue_()
        except Exception:
            pass
    try:
        context.route("**/*", _route_handler)
    except Exception:
        pass


def dismiss_ig_popups(ig_page):
    for sel in [
        "button:has-text('Allow all cookies')", "button:has-text('Accept all')",
        "button:has-text('السماح بجميع ملفات تعريف الارتباط')",
        "button:has-text('Not now')", "button:has-text('ليس الآن')",
        "[role='dialog'] button:has-text('Close')",
    ]:
        try:
            loc = ig_page.locator(sel).first
            if loc.count() > 0 and loc.is_visible(timeout=500):
                loc.click(timeout=1500)
                ig_page.wait_for_timeout(200)
        except Exception:
            pass


# ============================================================
# ✅ Instagram API Response Tracker
# ============================================================
class IGResponseTracker:
    def __init__(self, ig_page, task_id=""):
        self.ig_page = ig_page
        self.task_id = task_id
        self.follow_result = None   # "following" | "requested" | "reverted" | "error"
        self.like_result = None     # "liked" | "reverted" | "error"
        self.already_following = False
        self.already_liked = False
        self.events = []
        self._handler = self._make_handler()
        try:
            ig_page.on("response", self._handler)
        except Exception:
            pass

    def _make_handler(self):
        def handler(response):
            try:
                self._process(response)
            except Exception:
                pass
        return handler

    def _process(self, response):
        try:
            url = response.url or ""
            method = (response.request.method or "").upper()
        except Exception:
            return
        try:
            if method == "POST" and "/friendships/create/" in url:
                try:
                    sc = response.status
                    if sc >= 400:
                        self.follow_result = "error"
                        log(f"❌ [API #{self.task_id}] friendship/create HTTP {sc}")
                        return
                    body = response.json()
                    self.events.append(("follow_create", body))
                    if body.get("status") == "ok":
                        fs = body.get("friendship_status") or {}
                        if fs.get("following") is True:
                            self.follow_result = "following"
                            log(f"✅✅ [API #{self.task_id}] friendship/create → following=True")
                        elif fs.get("outgoing_request") is True:
                            self.follow_result = "requested"
                            log(f"✅✅ [API #{self.task_id}] friendship/create → outgoing_request=True")
                        else:
                            log(f"⚠️ [API #{self.task_id}] friendship/create ok لكن following=False")
                    else:
                        self.follow_result = "error"
                except Exception:
                    pass
            elif method == "POST" and "/friendships/destroy/" in url:
                try:
                    body = response.json()
                    self.events.append(("follow_destroy", body))
                    if body.get("status") == "ok":
                        self.follow_result = "reverted"
                        log(f"⚠️ [API #{self.task_id}] friendship/destroy → REVERTED")
                except Exception:
                    pass
            elif method == "POST" and "/web/likes/" in url and "/like/" in url and "/unlike/" not in url:
                try:
                    sc = response.status
                    if sc >= 400:
                        self.like_result = "error"
                        return
                    body = response.json()
                    self.events.append(("like", body))
                    if body.get("status") == "ok":
                        self.like_result = "liked"
                        log(f"✅✅ [API #{self.task_id}] likes/like → confirmed")
                except Exception:
                    pass
            elif method == "POST" and "/web/likes/" in url and "/unlike/" in url:
                try:
                    body = response.json()
                    self.events.append(("unlike", body))
                    if body.get("status") == "ok":
                        self.like_result = "reverted"
                        log(f"⚠️ [API #{self.task_id}] likes/unlike → REVERTED")
                except Exception:
                    pass
            elif "/web_profile_info" in url or "/users/web_profile_info" in url:
                try:
                    body = response.json()
                    user = (body.get("data") or {}).get("user") or {}
                    if user.get("followed_by_viewer") is True:
                        self.already_following = True
                except Exception:
                    pass
            elif "/media/" in url and "/info" in url:
                try:
                    body = response.json()
                    items = body.get("items") or []
                    if items and items[0].get("has_liked") is True:
                        self.already_liked = True
                except Exception:
                    pass
        except Exception:
            pass

    def wait_follow(self, timeout=API_RESPONSE_TIMEOUT):
        deadline = time.time() + timeout
        while time.time() < deadline:
            if self.follow_result is not None:
                return self.follow_result
            self.ig_page.wait_for_timeout(250)
        return None

    def wait_like(self, timeout=API_RESPONSE_TIMEOUT):
        deadline = time.time() + timeout
        while time.time() < deadline:
            if self.like_result is not None:
                return self.like_result
            self.ig_page.wait_for_timeout(250)
        return None

    def cleanup(self):
        try:
            self.ig_page.remove_listener("response", self._handler)
        except Exception:
            pass


# ============================================================
# Instagram helpers
# ============================================================
def _extract_username_from_target(target):
    if not target:
        return ""
    target = str(target).strip()
    if target.startswith("http://") or target.startswith("https://"):
        m = re.search(r'instagram\.com/([^/?#&]+)', target)
        if m:
            u = m.group(1).lower()
            if u in ("p", "reel", "tv", "reels", "explore", "accounts", "stories", "direct"):
                return ""
            return u
        return ""
    return target.lstrip("@").strip().lower()


def _extract_username_from_url(url):
    if not url:
        return ""
    m = re.search(r'instagram\.com/([^/?#&]+)', url.lower())
    if m:
        u = m.group(1)
        if u in ("p", "reel", "tv", "reels", "explore", "accounts", "stories"):
            return ""
        return u
    return ""


def extract_ig_target_url(target):
    raw = (target or "").strip()
    if not raw:
        return None
    if raw.startswith("http://") or raw.startswith("https://"):
        return raw
    username = raw.lstrip("@").strip()
    return f"https://www.instagram.com/{username}/" if username else None


def verify_ig_session(ig_page):
    try:
        ig_page.goto("https://www.instagram.com/", wait_until="domcontentloaded", timeout=35000)
        ig_page.wait_for_timeout(2500)
        dismiss_ig_popups(ig_page)
        url = ig_page.url.lower()
        if "accounts/login" in url or "challenge" in url:
            set_stat("ig_logged_in", False)
            return False
        log("✅ جلسة إنستغرام صالحة")
        set_stat("ig_logged_in", True)
        return True
    except Exception:
        set_stat("ig_logged_in", False)
        return False


def _ig_diagnose(ig_page, task_id, reason):
    try:
        url = ig_page.url[:80]
    except Exception:
        url = "?"
    log(f"🔬 [تشخيص #{task_id}] {reason} | url={url}")


def _ig_page_health_check(ig_page, task_id):
    try:
        cur_url = (ig_page.url or "").lower()
        if "accounts/login" in cur_url: return "ig_not_logged_in"
        if "challenge" in cur_url: return "ig_challenge"
        if "/accounts/suspended" in cur_url: return "ig_suspended"
        body = (ig_page.locator("body").inner_text(timeout=1200) or "").lower()
        if "sorry, this page isn" in body or "isn't available" in body: return "profile_not_available"
        if "try again later" in body or "suspicious" in body: return "ig_rate_limited"
        if "captcha" in body or "verify you" in body: return "ig_captcha"
    except Exception:
        pass
    return None


def _check_follow_state_js(ig_page):
    try:
        return ig_page.evaluate(r"""
            () => {
                const scopes = [
                    document.querySelector('main header'),
                    document.querySelector('main > div > div > div > header'),
                    document.querySelector('header'),
                ].filter(Boolean);
                for (const scope of scopes) {
                    const btns = scope.querySelectorAll("button, div[role='button']");
                    for (const btn of btns) {
                        const txt = (btn.innerText || '').trim().toLowerCase();
                        const aria = (btn.getAttribute('aria-label') || '').trim().toLowerCase();
                        const c = txt + ' ' + aria;
                        if (c.includes('following') || c.includes('requested')
                            || c.includes('تتابع') || c.includes('تم الطلب')
                            || c.includes('متابَع')) {
                            if (btn.getBoundingClientRect().width > 0) return 'following';
                        }
                    }
                    for (const btn of btns) {
                        const txt = (btn.innerText || '').trim().toLowerCase();
                        const aria = (btn.getAttribute('aria-label') || '').trim().toLowerCase();
                        const c = txt + ' ' + aria;
                        if ((c.includes('follow') && !c.includes('following'))
                            || (c.includes('متابعة') && !c.includes('إلغاء') && !c.includes('تتابع'))) {
                            if (btn.getBoundingClientRect().width > 0) return 'follow';
                        }
                    }
                }
                return 'unknown';
            }
        """)
    except Exception:
        return 'unknown'


def _click_follow_header_js(ig_page):
    try:
        return ig_page.evaluate(r"""
            () => {
                const scopes = [
                    document.querySelector('main header'),
                    document.querySelector('main > div > div > div > header'),
                    document.querySelector('header'),
                ].filter(Boolean);
                for (const scope of scopes) {
                    const btns = scope.querySelectorAll("button, div[role='button']");
                    for (const btn of btns) {
                        const txt = (btn.innerText || '').trim().toLowerCase();
                        const aria = (btn.getAttribute('aria-label') || '').trim().toLowerCase();
                        const c = txt + ' ' + aria;
                        if (c.includes('following') || c.includes('requested')
                            || c.includes('unfollow') || c.includes('message')
                            || c.includes('تتابع') || c.includes('إلغاء')
                            || c.includes('مراسلة') || c.includes('طلب')) continue;
                        if (!(c.includes('follow') || c.includes('متابعة'))) continue;
                        const r = btn.getBoundingClientRect();
                        if (r.width === 0 || r.height === 0) continue;
                        const opts = {bubbles: true, cancelable: true, view: window,
                                     clientX: r.left + r.width/2, clientY: r.top + r.height/2};
                        try {
                            btn.scrollIntoView({block: 'center'});
                            btn.dispatchEvent(new PointerEvent('pointerdown', opts));
                            btn.dispatchEvent(new MouseEvent('mousedown', opts));
                            btn.dispatchEvent(new PointerEvent('pointerup', opts));
                            btn.dispatchEvent(new MouseEvent('mouseup', opts));
                            btn.dispatchEvent(new MouseEvent('click', opts));
                            return true;
                        } catch (e) {
                            try { btn.click(); return true; } catch (e2) {}
                        }
                    }
                }
                return false;
            }
        """)
    except Exception:
        return False


# ═══════════════════════════════════════════════════════════════
# ✅ FOLLOW — Strict 3-state return (True/False/None)
# ═══════════════════════════════════════════════════════════════
def perform_ig_follow(ig_page, target, task_id=""):
    """
    Returns (status, reason):
      (True,  ...) = 100% CONFIRMED success
      (False, ...) = 100% CONFIRMED failure (fatal or reverted)
      (None,  ...) = UNCERTAIN — caller must NOT click verify
    """
    username = _extract_username_from_target(target)
    if not username:
        return False, "invalid_target"

    url = f"https://www.instagram.com/{username}/"
    tracker = IGResponseTracker(ig_page, task_id=task_id)

    try:
        try:
            resp = ig_page.goto(url, wait_until="domcontentloaded", timeout=30000)
        except Exception as e:
            return None, f"goto_{type(e).__name__}"

        if resp and resp.status == 404:
            return False, "profile_404"
        if resp and resp.status == 429:
            return False, "ig_rate_limited_429"

        try:
            ig_page.wait_for_selector("main, header", timeout=10000)
        except Exception:
            pass
        ig_page.wait_for_timeout(2500)
        dismiss_ig_popups(ig_page)
        ig_page.wait_for_timeout(500)

        actual_username = _extract_username_from_url(ig_page.url)
        if actual_username and actual_username != username:
            inc_stat("tasks_url_mismatch")
            log(f"🚨 [#{task_id}] URL mismatch: want @{username}, got @{actual_username}")
            return False, "url_mismatch"

        health = _ig_page_health_check(ig_page, task_id)
        if health:
            _ig_diagnose(ig_page, task_id, health)
            return False, health

        if tracker.already_following:
            return True, "already_following_api"

        initial = 'unknown'
        for attempt in range(3):
            initial = _check_follow_state_js(ig_page)
            if initial != 'unknown':
                break
            if attempt < 2:
                ig_page.wait_for_timeout(1500)
                try:
                    ig_page.reload(wait_until="domcontentloaded", timeout=20000)
                    ig_page.wait_for_timeout(2200)
                    dismiss_ig_popups(ig_page)
                    ig_page.wait_for_timeout(400)
                except Exception:
                    pass

        log(f"📊 [#{task_id}] حالة: {initial} (@{username})")

        if initial == 'following':
            return True, "already_following_ui"
        if initial == 'unknown':
            return None, "follow_button_not_found"

        log(f"👆 [#{task_id}] النقر على Follow")
        clicked = False
        try:
            btn = ig_page.locator(
                "main header button, header button, "
                "main header div[role='button'], header div[role='button']"
            ).filter(has_text=re.compile(r'^(Follow|Follow Back|متابعة|رد المتابعة)$', re.I)).first
            if btn.count() > 0 and btn.is_visible(timeout=1000):
                btn.scroll_into_view_if_needed(timeout=2000)
                btn.click(timeout=5000)
                clicked = True
        except Exception:
            pass

        if not clicked:
            clicked = _click_follow_header_js(ig_page)

        if not clicked:
            return False, "click_failed"

        # ✅ PRIMARY: API
        log(f"⏳ [#{task_id}] انتظار API (حتى {API_RESPONSE_TIMEOUT}s)...")
        api_result = tracker.wait_follow(timeout=API_RESPONSE_TIMEOUT)

        if api_result == "following":
            inc_stat("tasks_api_confirmed")
            return True, "followed_api_confirmed"
        if api_result == "requested":
            inc_stat("tasks_api_confirmed")
            return True, "follow_requested_api_confirmed"
        if api_result == "reverted":
            inc_stat("tasks_reverted")
            return False, "follow_reverted_api_confirmed"
        if api_result == "error":
            return None, "follow_api_error"

        # ⚠️ FALLBACK: UI + reload
        log(f"⚠️ [#{task_id}] لا API - فحص UI + reload")

        deadline = time.time() + FOLLOW_TIMEOUT
        ui_confirmed = False
        while time.time() < deadline:
            if _check_follow_state_js(ig_page) == 'following':
                ui_confirmed = True
                break
            ig_page.wait_for_timeout(500)

        if not ui_confirmed:
            if _click_follow_header_js(ig_page):
                ig_page.wait_for_timeout(2500)
                if _check_follow_state_js(ig_page) == 'following':
                    ui_confirmed = True

        if not ui_confirmed:
            # Try reload to see state
            try:
                ig_page.reload(wait_until="domcontentloaded", timeout=20000)
                ig_page.wait_for_timeout(2500)
                dismiss_ig_popups(ig_page)
                state = _check_follow_state_js(ig_page)
                if state == 'following':
                    inc_stat("tasks_ui_confirmed")
                    return True, "followed_after_reload"
                if state == 'follow':
                    inc_stat("tasks_reverted")
                    return False, "follow_reverted_confirmed"
            except Exception:
                pass
            return None, "follow_not_confirmed_ui"

        if not VERIFY_PERSISTENCE:
            inc_stat("tasks_ui_confirmed")
            return True, "followed_ui_only"

        # Multiple reloads
        for reload_attempt in range(RELOAD_VERIFY_ATTEMPTS):
            log(f"🔍 [#{task_id}] reload ({reload_attempt+1}/{RELOAD_VERIFY_ATTEMPTS})...")
            try:
                ig_page.wait_for_timeout(2000 if reload_attempt == 0 else 3000)
                ig_page.reload(wait_until="domcontentloaded", timeout=20000)
                try:
                    ig_page.wait_for_load_state("networkidle", timeout=8000)
                except Exception:
                    pass
                ig_page.wait_for_timeout(1500)
                dismiss_ig_popups(ig_page)
                ig_page.wait_for_timeout(500)
            except Exception as e:
                log(f"⚠️ [#{task_id}] reload فشل: {type(e).__name__}")
                continue

            final_state = _check_follow_state_js(ig_page)
            log(f"📊 [#{task_id}] reload {reload_attempt+1}: {final_state}")

            if final_state == 'following':
                inc_stat("tasks_ui_confirmed")
                return True, "followed_verified_persistent"
            if final_state == 'follow':
                inc_stat("tasks_reverted")
                return False, "follow_reverted_confirmed"

        # ✅ NOT confirmed after all reloads → UNCERTAIN (not assumed success)
        return None, "follow_cannot_confirm"

    except Exception as exc:
        _ig_diagnose(ig_page, task_id, f"follow_err:{type(exc).__name__}")
        return None, f"ig_follow_error_{type(exc).__name__}"
    finally:
        tracker.cleanup()


def _get_main_post_like_state(ig_page):
    try:
        return ig_page.evaluate(r"""
            () => {
                let container = null;
                const articles = document.querySelectorAll('article');
                for (const a of articles) {
                    const r = a.getBoundingClientRect();
                    if (r.width > 200 && r.height > 200) { container = a; break; }
                }
                if (!container) {
                    const sections = document.querySelectorAll('main section');
                    for (const s of sections) {
                        const r = s.getBoundingClientRect();
                        if (r.width > 300 && r.height > 300) { container = s; break; }
                    }
                }
                if (!container) container = document.querySelector('main');
                if (!container) return 'no_container';
                for (const label of ['Unlike', 'إلغاء الإعجاب', 'إلغاء الاعجاب']) {
                    const els = container.querySelectorAll(`[aria-label="${label}"], svg[aria-label="${label}"]`);
                    for (const el of els) {
                        if (el.getBoundingClientRect().width > 0) return 'liked';
                    }
                }
                for (const label of ['Like', 'إعجاب']) {
                    const els = container.querySelectorAll(`[aria-label="${label}"], svg[aria-label="${label}"]`);
                    for (const el of els) {
                        if (el.getBoundingClientRect().width > 0) return 'unliked';
                    }
                }
                return 'unknown';
            }
        """)
    except Exception:
        return 'unknown'


def _click_main_post_like(ig_page):
    try:
        return ig_page.evaluate(r"""
            () => {
                let container = null;
                const articles = document.querySelectorAll('article');
                for (const a of articles) {
                    const r = a.getBoundingClientRect();
                    if (r.width > 200 && r.height > 200) { container = a; break; }
                }
                if (!container) {
                    const sections = document.querySelectorAll('main section');
                    for (const s of sections) {
                        const r = s.getBoundingClientRect();
                        if (r.width > 300 && r.height > 300) { container = s; break; }
                    }
                }
                if (!container) container = document.querySelector('main');
                if (!container) return false;
                for (const label of ['Like', 'إعجاب']) {
                    const svgs = container.querySelectorAll(`svg[aria-label="${label}"]`);
                    for (const svg of svgs) {
                        if (svg.getBoundingClientRect().width === 0) continue;
                        let btn = svg.closest('button, div[role="button"], [role="button"]') || svg.parentElement;
                        if (!btn) continue;
                        const r = btn.getBoundingClientRect();
                        const opts = {bubbles: true, cancelable: true, view: window,
                                     clientX: r.left + r.width/2, clientY: r.top + r.height/2};
                        try {
                            btn.scrollIntoView({block: 'center'});
                            btn.dispatchEvent(new PointerEvent('pointerdown', opts));
                            btn.dispatchEvent(new MouseEvent('mousedown', opts));
                            btn.dispatchEvent(new PointerEvent('pointerup', opts));
                            btn.dispatchEvent(new MouseEvent('mouseup', opts));
                            btn.dispatchEvent(new MouseEvent('click', opts));
                            return true;
                        } catch (e) {
                            try { btn.click(); return true; } catch (e2) {}
                        }
                    }
                }
                return false;
            }
        """)
    except Exception:
        return False


# ═══════════════════════════════════════════════════════════════
# ✅ LIKE — Strict 3-state return
# ═══════════════════════════════════════════════════════════════
def perform_ig_like(ig_page, target, task_id=""):
    url = extract_ig_target_url(target)
    if not url:
        return False, "invalid_post_url"
    if not url.endswith("/"):
        url = url + "/"

    tracker = IGResponseTracker(ig_page, task_id=task_id)

    try:
        try:
            resp = ig_page.goto(url, wait_until="domcontentloaded", timeout=30000)
        except Exception as e:
            return None, f"goto_{type(e).__name__}"

        if resp and resp.status == 404:
            return False, "post_404"
        if resp and resp.status == 429:
            return False, "ig_rate_limited_429"

        try:
            ig_page.wait_for_selector("article, main section, [role='main']", timeout=12000)
        except Exception:
            pass
        ig_page.wait_for_timeout(2200)
        dismiss_ig_popups(ig_page)
        ig_page.wait_for_timeout(800)

        health = _ig_page_health_check(ig_page, task_id)
        if health:
            _ig_diagnose(ig_page, task_id, health)
            return False, health

        if tracker.already_liked:
            return True, "already_liked_api"

        state = 'unknown'
        for attempt in range(3):
            state = _get_main_post_like_state(ig_page)
            if state not in ('unknown', 'no_container'):
                break
            if attempt < 2:
                ig_page.wait_for_timeout(1800)

        log(f"📊 [#{task_id}] حالة الإعجاب: {state}")

        if state == 'liked':
            return True, "already_liked_ui"
        if state in ('unknown', 'no_container'):
            return None, "like_button_not_found"

        log(f"👆 [#{task_id}] النقر على Like")
        clicked = False
        try:
            loc = ig_page.locator("article svg[aria-label='Like'], main svg[aria-label='Like']").first
            if loc.count() > 0 and loc.is_visible(timeout=1000):
                parent = loc.locator("xpath=ancestor::button[1] | ancestor::*[@role='button'][1]").first
                if parent.count() > 0:
                    parent.click(timeout=5000)
                else:
                    loc.click(timeout=5000)
                clicked = True
        except Exception:
            pass

        if not clicked:
            clicked = _click_main_post_like(ig_page)

        if not clicked:
            return False, "click_failed"

        log(f"⏳ [#{task_id}] انتظار API (حتى {API_RESPONSE_TIMEOUT}s)...")
        api_result = tracker.wait_like(timeout=API_RESPONSE_TIMEOUT)

        if api_result == "liked":
            inc_stat("tasks_api_confirmed")
            return True, "liked_api_confirmed"
        if api_result == "reverted":
            inc_stat("tasks_reverted")
            return False, "like_reverted_api_confirmed"
        if api_result == "error":
            return None, "like_api_error"

        log(f"⚠️ [#{task_id}] لا API - فحص UI + reload")

        deadline = time.time() + LIKE_TIMEOUT
        ui_confirmed = False
        while time.time() < deadline:
            if _get_main_post_like_state(ig_page) == 'liked':
                ui_confirmed = True
                break
            ig_page.wait_for_timeout(400)

        if not ui_confirmed:
            if _click_main_post_like(ig_page):
                ig_page.wait_for_timeout(2500)
                if _get_main_post_like_state(ig_page) == 'liked':
                    ui_confirmed = True

        if not ui_confirmed:
            try:
                ig_page.reload(wait_until="domcontentloaded", timeout=20000)
                ig_page.wait_for_timeout(2500)
                dismiss_ig_popups(ig_page)
                st = _get_main_post_like_state(ig_page)
                if st == 'liked':
                    inc_stat("tasks_ui_confirmed")
                    return True, "liked_after_reload"
                if st == 'unliked':
                    inc_stat("tasks_reverted")
                    return False, "like_reverted_confirmed"
            except Exception:
                pass
            return None, "like_not_confirmed_ui"

        if not VERIFY_PERSISTENCE:
            inc_stat("tasks_ui_confirmed")
            return True, "liked_ui_only"

        for reload_attempt in range(RELOAD_VERIFY_ATTEMPTS):
            log(f"🔍 [#{task_id}] reload ({reload_attempt+1}/{RELOAD_VERIFY_ATTEMPTS})...")
            try:
                ig_page.wait_for_timeout(2000 if reload_attempt == 0 else 3000)
                ig_page.reload(wait_until="domcontentloaded", timeout=20000)
                try:
                    ig_page.wait_for_load_state("networkidle", timeout=8000)
                except Exception:
                    pass
                ig_page.wait_for_timeout(1500)
                dismiss_ig_popups(ig_page)
            except Exception as e:
                log(f"⚠️ [#{task_id}] reload فشل: {type(e).__name__}")
                continue

            final = _get_main_post_like_state(ig_page)
            log(f"📊 [#{task_id}] reload {reload_attempt+1}: {final}")

            if final == 'liked':
                inc_stat("tasks_ui_confirmed")
                return True, "liked_verified_persistent"
            if final == 'unliked':
                inc_stat("tasks_reverted")
                return False, "like_reverted_confirmed"

        return None, "like_cannot_confirm"

    except Exception as exc:
        _ig_diagnose(ig_page, task_id, f"like_err:{type(exc).__name__}")
        return None, f"ig_like_error_{type(exc).__name__}"
    finally:
        tracker.cleanup()


# ============================================================
# ✅ Final Verification — Fresh context, single check
# ============================================================
def _verify_ig_state_final(browser, ig_cookies, action, target, task_id=""):
    """
    Fresh context check when perform_ig_xxx returned None.
    Returns True/False/None.
    """
    log(f"🔍 [#{task_id}] فحص نهائي في context جديد...")
    ctx = None
    page = None
    try:
        ctx = browser.new_context(
            viewport={"width": 1024, "height": 720},
            locale="en-US",
            user_agent=(
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/131.0.0.0 Safari/537.36"
            ),
        )
        apply_optional_routing(ctx)
        ctx.add_cookies(ig_cookies)
        page = ctx.new_page()

        if action == "follow":
            username = _extract_username_from_target(target)
            if not username:
                return None
            page.goto(f"https://www.instagram.com/{username}/", wait_until="domcontentloaded", timeout=30000)
            try:
                page.wait_for_selector("main, header", timeout=10000)
            except Exception:
                pass
            page.wait_for_timeout(3000)
            dismiss_ig_popups(page)
            page.wait_for_timeout(1000)
            state = _check_follow_state_js(page)
            log(f"🔍 [#{task_id}] فحص نهائي: {state}")
            if state == 'following':
                return True
            if state == 'follow':
                return False
            return None

        elif action == "like":
            url = extract_ig_target_url(target)
            if not url:
                return None
            page.goto(url, wait_until="domcontentloaded", timeout=30000)
            try:
                page.wait_for_selector("article, main section", timeout=10000)
            except Exception:
                pass
            page.wait_for_timeout(3000)
            dismiss_ig_popups(page)
            page.wait_for_timeout(1000)
            state = _get_main_post_like_state(page)
            log(f"🔍 [#{task_id}] فحص نهائي: {state}")
            if state == 'liked':
                return True
            if state == 'unliked':
                return False
            return None
    except Exception as e:
        log(f"⚠️ [#{task_id}] فحص نهائي فشل: {type(e).__name__}")
        return None
    finally:
        try:
            if page: page.close()
        except Exception:
            pass
        try:
            if ctx: ctx.close()
        except Exception:
            pass


# ============================================================
# PR.SOCIAL
# ============================================================
def read_cab_data(pr_page):
    try:
        raw = pr_page.evaluate("() => { const el = document.querySelector('script#cab-data'); return el ? el.textContent : null; }")
        return json.loads(raw) if raw else None
    except Exception:
        return None


def extract_rows(cab):
    if not isinstance(cab, dict):
        return []
    for path in [("page", "list", "rows"), ("page", "rows"), ("list", "rows"), ("rows",)]:
        obj = cab
        for key in path:
            if not isinstance(obj, dict):
                break
            obj = obj.get(key)
        if isinstance(obj, list):
            return obj
    return []


def open_pr_tasks(pr_page, wait_for_rows=True, max_seconds=20):
    try:
        pr_page.goto(PR_TASKS_URL, wait_until="domcontentloaded", timeout=45000)
        deadline = time.time() + max_seconds
        last = None
        while time.time() < deadline:
            cab = read_cab_data(pr_page)
            if cab and isinstance(cab, dict):
                last = cab
                if not wait_for_rows or extract_rows(cab):
                    break
            pr_page.wait_for_timeout(1000)
        if not last:
            log("⚠️ cab-data لم يظهر")
            return None
        frame = last.get("frame") if isinstance(last.get("frame"), dict) else {}
        if frame.get("ok") is False:
            set_stat("pr_logged_in", False)
            return None
        user = (frame.get("user") or {}).get("username") or "unknown"
        log(f"✅ PR.SOCIAL: {user}")
        set_stat("pr_logged_in", True)
        return last
    except Exception as exc:
        log(f"⚠️ خطأ فتح المهام: {type(exc).__name__}")
        return None


def page_has_break_message(pr_page):
    try:
        body = (pr_page.locator("body").inner_text(timeout=1200) or "").lower()
        return any(p in body for p in (
            "استراحة", "خذ استراحة", "راحة", "انتظار",
            "لا توجد مهام", "no tasks", "take a break", "break",
            "limit reached", "الحد المسموح", "مهامك اليومية",
        ))
    except Exception:
        return False


def _has_verify_button_js(pr_page):
    try:
        return pr_page.evaluate(r"""
            () => {
                for (const sel of ['[data-go="check"]','[data-go="verify"]','[data-go="do-check"]','[data-go="do-verify"]']) {
                    for (const el of document.querySelectorAll(sel)) {
                        if (el.getBoundingClientRect().width > 0) return true;
                    }
                }
                for (const el of document.querySelectorAll('button, a, div[role="button"]')) {
                    const r = el.getBoundingClientRect();
                    if (r.width === 0 || r.height === 0) continue;
                    const t = (el.textContent || '').replace(/\s+/g, ' ').trim();
                    if (!t || t.length > 50) continue;
                    if (t.includes('التحقق') || t === 'تحقق' || t === 'تأكيد'
                        || t.toLowerCase() === 'verify' || t.toLowerCase() === 'check') {
                        return true;
                    }
                }
                return false;
            }
        """)
    except Exception:
        return False


def _has_start_button_js(pr_page):
    try:
        return pr_page.evaluate(r"""
            () => {
                for (const sel of ['[data-go="start"]','button.btn-p[data-go="start"]']) {
                    for (const el of document.querySelectorAll(sel)) {
                        if (el.getBoundingClientRect().width > 0) return true;
                    }
                }
                for (const el of document.querySelectorAll('button, a')) {
                    const r = el.getBoundingClientRect();
                    if (r.width === 0 || r.height === 0) continue;
                    const t = (el.textContent || '').trim();
                    if (t === 'بدء' || t === 'Start') return true;
                }
                return false;
            }
        """)
    except Exception:
        return False


def _has_open_stuck_button(pr_page):
    try:
        loc = pr_page.locator(
            "button:has-text('فتح تلك المهمة'), "
            "a:has-text('فتح تلك المهمة'), "
            "button:has-text('مواصلة')"
        ).first
        return loc.count() > 0 and loc.is_visible(timeout=300)
    except Exception:
        return False


def _task_is_stuck_initial(pr_page):
    try:
        if _has_verify_button_js(pr_page): return False
        if _has_start_button_js(pr_page): return False
        try:
            loc = pr_page.locator("[data-go='next'], button.btn-p[data-go='next']").first
            if loc.count() > 0 and loc.is_visible(timeout=200): return False
        except Exception:
            pass
        if _has_open_stuck_button(pr_page): return True
        body = pr_page.locator("body").inner_text(timeout=1200) or ""
        return ("لديك مهمة أخرى قيد التنفيذ" in body or "مهمة أخرى قيد التنفيذ" in body)
    except Exception:
        return False


def _extract_any_ig_url(pr_page):
    for scope in ["[role='dialog']", ".modal", "main", "body"]:
        try:
            loc = pr_page.locator(f"{scope} a.qb[data-go='do-open'], {scope} a[data-go='do-open']").first
            if loc.count() > 0:
                href = (loc.get_attribute("href") or "").strip()
                if href and "instagram.com" in href:
                    return href
        except Exception:
            pass
        try:
            loc = pr_page.locator(f"{scope} a[href*='instagram.com/']").first
            if loc.count() > 0:
                href = (loc.get_attribute("href") or "").strip()
                if href and "instagram.com" in href:
                    return href
        except Exception:
            pass
    try:
        result = pr_page.evaluate("""
            () => {
                for (const inp of document.querySelectorAll('input')) {
                    const v = (inp.value || '').trim();
                    if (v.includes('instagram.com')) return v;
                }
                return null;
            }
        """)
        if result:
            return result
    except Exception:
        pass
    for scope in ["[role='dialog']", "main", "body"]:
        try:
            body = pr_page.locator(scope).first.inner_text(timeout=1500) or ""
            m = re.search(r'(https?://(?:www\.)?instagram\.com/[^\s\'"<>]+)', body)
            if m:
                return m.group(1).rstrip('.,;:!?')
        except Exception:
            pass
    return None


def _extract_stuck_info(pr_page):
    action = None
    target = ""
    body = ""
    for scope in ["[role='dialog']", ".modal", "main", "body"]:
        try:
            loc = pr_page.locator(scope).first
            if loc.count() > 0:
                text = loc.inner_text(timeout=1500) or ""
                if text and len(text) > 20:
                    body = text
                    if "متابعة" in text or "إعجاب" in text or "instagram" in text.lower():
                        break
        except Exception:
            pass

    head = body[:600] if body else ""
    if "متابعة" in head and "إلغاء المتابعة" not in head and "إلغاء متابعة" not in head:
        action = "follow"
    elif "إعجاب" in head or "لايك" in head or "أعجب" in head:
        action = "like"
    elif "تعليق" in head or "comment" in head.lower():
        action = "comment"

    ig_url = _extract_any_ig_url(pr_page)

    if action == "follow":
        if ig_url:
            m = re.search(r'instagram\.com/([^/?#&]+)', ig_url)
            if m:
                u = m.group(1).lower()
                if u not in ("p", "reel", "tv", "reels", "explore", "accounts", "stories"):
                    target = f"@{u}"
        if not target:
            m = re.search(r'@([a-zA-Z0-9._]{2,30})', body)
            if m:
                target = f"@{m.group(1)}"
    elif action == "like":
        if ig_url:
            target = ig_url
        else:
            m = re.search(r'(https?://(?:www\.)?instagram\.com/(?:p|reel|tv)/[^\s\'"<>]+)', body)
            if m:
                target = m.group(1)

    if not action and ig_url:
        if any(p in ig_url for p in ("/p/", "/reel/", "/tv/")):
            action = "like"
        else:
            action = "follow"

    if action == "follow" and not target and ig_url:
        m = re.search(r'instagram\.com/([^/?#&]+)', ig_url)
        if m:
            u = m.group(1).lower()
            if u not in ("p", "reel", "tv", "reels", "explore", "accounts", "stories"):
                target = f"@{u}"

    return action, target


# ═══════════════════════════════════════════════════════════════
# ✅ STUCK TASK — Strict: verify ONLY if IG confirmed
# ═══════════════════════════════════════════════════════════════
def _resolve_stuck_task(pr_page, browser, ig_cookies):
    """
    Flow:
      1. Click "فتح تلك المهمة"
      2. Extract action + target
      3. Execute on Instagram (with API verification)
      4. If IG True  → click verify → success (frees lock)
      5. If IG False → cancel (frees lock, no verify)
      6. If IG None  → cancel (frees lock, no verify — to avoid manual rejection)
    """
    if not _task_is_stuck_initial(pr_page):
        return False

    log("⚠️ مهمة معلقة — محاولة حلها")

    opened = _click_if_visible(pr_page, [
        "button:has-text('فتح تلك المهمة')",
        "button:has-text('مواصلة')",
        "a:has-text('فتح تلك المهمة')",
    ], timeout_ms=3000)

    if opened:
        log("📂 فُتحت المهمة المعلقة")
        pr_page.wait_for_timeout(2500)
    else:
        log("ℹ️ لا زر 'فتح تلك المهمة' — المهمة مفتوحة بالفعل")

    deadline = time.time() + 8
    while time.time() < deadline:
        if _has_verify_button_js(pr_page) or _has_start_button_js(pr_page):
            break
        pr_page.wait_for_timeout(400)

    if not _has_verify_button_js(pr_page):
        log("⚠️ لا يوجد زر تحقق — إلغاء المهمة")
        _cancel_task(pr_page, "stuck")
        deadline = time.time() + 5
        while time.time() < deadline:
            if not _task_is_stuck_initial(pr_page):
                inc_stat("tasks_stuck_resolved")
                log("✅ حُلّت بالإلغاء")
                return True
            pr_page.wait_for_timeout(400)
        try:
            pr_page.reload(wait_until="domcontentloaded", timeout=20000)
            pr_page.wait_for_timeout(2000)
        except Exception:
            pass
        inc_stat("tasks_stuck_resolved")
        return True

    action, target = _extract_stuck_info(pr_page)
    log(f"🎯 مهمة معلقة: action={action} target={target or '(غير معروف)'}")

    exec_action = action
    exec_target = target

    if browser and ig_cookies and (not exec_action or not exec_target):
        ig_url = _extract_any_ig_url(pr_page)
        if ig_url:
            if any(p in ig_url for p in ("/p/", "/reel/", "/tv/")):
                exec_action = "like"
                exec_target = ig_url
            else:
                exec_action = "follow"
                m = re.search(r'instagram\.com/([^/?#&]+)', ig_url)
                if m:
                    u = m.group(1).lower()
                    if u not in ("p", "reel", "tv", "reels", "explore", "accounts", "stories"):
                        exec_target = f"@{u}"
                if not exec_target:
                    exec_target = ig_url
            log(f"🔗 Fallback: action={exec_action} target={exec_target}")

    ig_status = None
    ig_reason = "skipped"

    if exec_action and exec_target and browser and ig_cookies:
        log(f"🔄 تنفيذ {exec_action} على IG: {exec_target[:80]}")
        ig_ctx = None
        ig_page = None
        try:
            ig_ctx = browser.new_context(
                viewport={"width": 1280, "height": 800},
                locale="en-US",
                user_agent=(
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/131.0.0.0 Safari/537.36"
                ),
            )
            apply_optional_routing(ig_ctx)
            ig_ctx.add_cookies(ig_cookies)
            ig_page = ig_ctx.new_page()
            if exec_action == "follow":
                ig_status, ig_reason = perform_ig_follow(ig_page, exec_target, task_id="stuck")
            elif exec_action == "like":
                ig_status, ig_reason = perform_ig_like(ig_page, exec_target, task_id="stuck")
        except Exception as e:
            log(f"⚠️ خطأ IG للمعلقة: {type(e).__name__}")
            ig_reason = f"error_{type(e).__name__}"
        finally:
            _close_temp_ig(ig_ctx, ig_page)

        # If uncertain, do final check
        if ig_status is None:
            log(f"⚠️ IG غير مؤكد ({ig_reason}) - فحص نهائي")
            final = _verify_ig_state_final(browser, ig_cookies, exec_action, exec_target, task_id="stuck")
            if final is True:
                ig_status = True
                ig_reason = "confirmed_final_check"
            elif final is False:
                ig_status = False
                ig_reason = "reverted_final_check"

        if ig_status is True:
            log(f"🔒 IG للمعلقة: ✅✅ مؤكد ({ig_reason})")
        elif ig_status is False:
            log(f"🔒 IG للمعلقة: ❌ مؤكد فشل ({ig_reason})")
        else:
            log(f"🔒 IG للمعلقة: ⚠️ غير مؤكد ({ig_reason})")
    else:
        log(f"⚠️ لا يمكن تحديد إجراء للمهمة المعلقة")

    # ═══════════════════════════════════════════════════════
    # ✅ ONLY click verify if IG status is True
    # ═══════════════════════════════════════════════════════
    if ig_status is True:
        verified = False
        deadline = time.time() + 5
        while time.time() < deadline:
            if _click_verify_button(pr_page):
                verified = True
                break
            pr_page.wait_for_timeout(500)

        if verified:
            log("🔘 ضغط تحقق على المهمة المعلقة (IG مؤكد)")
            pr_page.wait_for_timeout(VERIFY_RESPONSE_WAIT * 1000)
            if not _task_is_stuck_initial(pr_page):
                inc_stat("tasks_stuck_resolved")
                log("✅✅ حُلّت: IG مؤكد + تحقق")
                _click_if_visible(pr_page, ["[data-go='next']", "button:has-text('المهمة التالية')"])
                return True

        log("🚫 التحقق رفض رغم تأكيد IG - إلغاء")
        _cancel_task(pr_page, "stuck")
    else:
        # IG failed or uncertain → DO NOT verify (avoid manual rejection later)
        log(f"🚫 IG لم يتأكد ({ig_reason}) - إلغاء بدون تحقق (لتجنب الرفض اليدوي)")
        inc_stat("tasks_cancelled_no_ig")
        _cancel_task(pr_page, "stuck")

    deadline = time.time() + 5
    while time.time() < deadline:
        if not _task_is_stuck_initial(pr_page):
            inc_stat("tasks_stuck_resolved")
            log("✅ حُلّت بالإلغاء")
            return True
        pr_page.wait_for_timeout(400)

    log("🔄 reload قسري")
    try:
        pr_page.reload(wait_until="domcontentloaded", timeout=25000)
        pr_page.wait_for_timeout(2500)
    except Exception:
        pass
    inc_stat("tasks_stuck_resolved")
    return True


def _cancel_task(pr_page, task_id=""):
    log(f"🚫 إلغاء #{task_id}")
    cancelled = _click_if_visible(pr_page, [
        "button:has-text('إلغاء المهمة')",
        "a:has-text('إلغاء المهمة')",
        "button:has-text('الغاء المهمة')",
        "button:has-text('الرابط لا يعمل')",
        "a:has-text('الرابط لا يعمل')",
        "button:has-text('Cancel task')",
    ], timeout_ms=3000)
    if cancelled:
        pr_page.wait_for_timeout(1000)
        _click_if_visible(pr_page, [
            "button:has-text('تأكيد')",
            "button:has-text('نعم')",
            "button:has-text('حسناً')",
            "button:has-text('Confirm')",
        ], timeout_ms=2000)
        pr_page.wait_for_timeout(1200)


def _click_verify_button(pr_page):
    try:
        return pr_page.evaluate(r"""
            () => {
                for (const sel of ['[data-go="check"]','[data-go="verify"]','[data-go="do-check"]','[data-go="do-verify"]']) {
                    for (const el of document.querySelectorAll(sel)) {
                        if (el.getBoundingClientRect().width > 0) { el.click(); return true; }
                    }
                }
                for (const el of document.querySelectorAll('button, a, div[role="button"]')) {
                    const r = el.getBoundingClientRect();
                    if (r.width === 0 || r.height === 0) continue;
                    const t = (el.textContent || '').replace(/\s+/g, ' ').trim();
                    if (!t || t.length > 50) continue;
                    if (t.includes('التحقق') || t === 'تحقق' || t === 'تأكيد'
                        || t.toLowerCase() === 'verify' || t.toLowerCase() === 'check') {
                        el.click(); return true;
                    }
                }
                return false;
            }
        """)
    except Exception:
        return False


def _extract_like_url(pr_page):
    try:
        loc = pr_page.locator("a.qb[data-go='do-open'], a[data-go='do-open']").first
        if loc.count() > 0:
            href = (loc.get_attribute("href") or "").strip()
            if href and "instagram.com" in href and any(p in href for p in ("/p/", "/reel/", "/tv/")):
                return href
    except Exception:
        pass
    try:
        loc = pr_page.locator("a[href*='instagram.com/p/'], a[href*='instagram.com/reel/'], a[href*='instagram.com/tv/']").first
        if loc.count() > 0:
            href = (loc.get_attribute("href") or "").strip()
            if href:
                return href
    except Exception:
        pass
    try:
        result = pr_page.evaluate("""
            () => {
                for (const inp of document.querySelectorAll('input')) {
                    const v = (inp.value || '').trim();
                    if (v.includes('instagram.com') && (v.includes('/p/') || v.includes('/reel/') || v.includes('/tv/'))) return v;
                }
                return null;
            }
        """)
        if result:
            return result
    except Exception:
        pass
    try:
        body = pr_page.locator("main, [role='dialog']").first.inner_text(timeout=1200) or ""
        m = re.search(r'(https?://(?:www\.)?instagram\.com/(?:p|reel|tv)/[^\s\'"<>]+)', body)
        if m:
            return m.group(1).rstrip('.,;:!?')
    except Exception:
        pass
    return None


def _close_temp_ig(ig_ctx, ig_page):
    try:
        if ig_page and not ig_page.is_closed():
            ig_page.close()
    except Exception:
        pass
    try:
        if ig_ctx:
            ig_ctx.close()
    except Exception:
        pass


def _click_if_visible(page, selectors, timeout_ms=4000):
    for sel in selectors:
        try:
            loc = page.locator(sel).first
            if loc.count() > 0 and loc.is_visible(timeout=500):
                loc.click(timeout=timeout_ms)
                return True
        except Exception:
            continue
    return False


def get_site_wait_seconds(cab, default_sec=0):
    try:
        if isinstance(cab, dict):
            for key in ("page", "settings", "config"):
                sub = cab.get(key)
                if isinstance(sub, dict):
                    for k in ("cooldown_sec", "cooldown", "wait", "wait_seconds"):
                        v = sub.get(k)
                        if isinstance(v, (int, float)) and v >= 0:
                            return float(v)
    except Exception:
        pass
    return float(default_sec)


def _row_exists(pr_page, task_id, target):
    try:
        loc = pr_page.locator(f"button.trow[data-row='{task_id}'], [data-row='{task_id}'], [data-id='{task_id}'], [data-task-id='{task_id}']").first
        if loc.count() > 0:
            return True
        if target:
            loc = pr_page.locator("button.trow").filter(has_text=target).first
            if loc.count() > 0:
                return True
    except Exception:
        pass
    return False


def _is_task_in_panel(pr_page, target):
    try:
        if target:
            body = pr_page.locator("main, .content, .tasks, #cab").first.inner_text(timeout=800) or ""
            if target in body:
                return True
        for sel in ["[data-go='start']", "[data-go='next']", "[data-go='verify']", "[data-go='check']"]:
            try:
                loc = pr_page.locator(sel).first
                if loc.count() > 0 and loc.is_visible(timeout=200):
                    return True
            except Exception:
                continue
    except Exception:
        pass
    return False


# ═══════════════════════════════════════════════════════════════
# ✅ CORE — Strict: verify ONLY if IG confirmed (True)
# ═══════════════════════════════════════════════════════════════
def click_task_action_and_verify(pr_page, browser, ig_cookies, row, site_wait_sec=0.0):
    task_id = row.get("id")
    action = str(row.get("action") or "").lower()
    target = str(row.get("target") or "").strip()
    now = time.time()

    if task_id in completed_task_ids:
        return None

    attempts = task_attempts.get(task_id, 0)
    if attempts >= MAX_ATTEMPTS_PER_TASK:
        mark_completed(task_id)
        return None

    if task_id in recently_attempted:
        elapsed = now - recently_attempted[task_id]
        reason = attempted_reasons.get(task_id, "fail")
        cd = SKIP_COOLDOWN_SEC if reason in ("skip", "no_url") else RETRY_COOLDOWN_SEC
        if elapsed < cd:
            return None

    if task_id in missing_rows:
        if now - missing_rows[task_id] < MISSING_ROW_COOLDOWN_SEC:
            return None

    row_exists = _row_exists(pr_page, task_id, target)
    in_panel = _is_task_in_panel(pr_page, target)

    if not row_exists and not in_panel:
        missing_rows[task_id] = now
        recently_attempted[task_id] = now
        attempted_reasons[task_id] = "skip"
        log(f"⏭️ صف #{task_id} غير موجود")
        return None

    recently_attempted[task_id] = now
    task_attempts[task_id] = attempts + 1
    log(f"▶️ بدء #{task_id} | {action} | {target or '(بدون)'} (محاولة {attempts+1}/{MAX_ATTEMPTS_PER_TASK})")

    if site_wait_sec > 0:
        pr_page.wait_for_timeout(int(site_wait_sec * 1000))

    if _task_is_stuck_initial(pr_page):
        log(f"⚠️ stuck قبل #{task_id}")
        _resolve_stuck_task(pr_page, browser, ig_cookies)
        attempted_reasons[task_id] = "skip"
        return None

    if row_exists:
        row_btn = pr_page.locator(f"button.trow[data-row='{task_id}'], [data-row='{task_id}']").first
        if row_btn.count() == 0 and target:
            row_btn = pr_page.locator("button.trow").filter(has_text=target).first
        if row_btn.count() > 0:
            try:
                if row_btn.is_visible(timeout=800):
                    row_btn.click(timeout=4000)
                    pr_page.wait_for_timeout(400)
            except Exception:
                pass

    started = _click_if_visible(pr_page, [
        "button.btn-p[data-go='start']", "[data-go='start']",
        "button:has-text('بدء')", "a:has-text('بدء')",
    ])
    if started:
        log(f"✅ بدء #{task_id}")

    log(f"⏳ انتظار زر التحقق (poll حتى {VERIFY_BUTTON_TIMEOUT}s)...")
    deadline = time.time() + VERIFY_BUTTON_TIMEOUT
    verify_found = False
    while time.time() < deadline:
        if _has_verify_button_js(pr_page):
            verify_found = True
            log(f"✓ زر التحقق ظهر (#{task_id})")
            break
        if not started and _has_start_button_js(pr_page):
            _click_if_visible(pr_page, ["[data-go='start']", "button:has-text('بدء')"])
            started = True
        pr_page.wait_for_timeout(500)

    if not verify_found:
        if _task_is_stuck_initial(pr_page):
            log(f"⚠️ stuck حقيقي بعد timeout #{task_id}")
            _resolve_stuck_task(pr_page, browser, ig_cookies)
            attempted_reasons[task_id] = "skip"
            return None
        log(f"⏭️ لا زر تحقق بعد {VERIFY_BUTTON_TIMEOUT}s")
        inc_stat("tasks_no_verify_button")
        missing_rows[task_id] = time.time()
        attempted_reasons[task_id] = "skip"
        _click_if_visible(pr_page, ["[data-go='next']", "button:has-text('المهمة التالية')"])
        return None

    if action == "follow":
        username = _extract_username_from_target(target)
        if not username:
            log(f"⏭️ هدف غير صالح: '{target}' - تخطي")
            inc_stat("tasks_skipped")
            attempted_reasons[task_id] = "skip"
            missing_rows[task_id] = time.time()
            _click_if_visible(pr_page, ["[data-go='next']"])
            return None
        ig_target = f"@{username}"
        log(f"🎯 @{username}")
    elif action == "like":
        ig_url = _extract_like_url(pr_page)
        if not ig_url:
            log(f"⏭️ لا رابط بوست - تخطي")
            inc_stat("tasks_no_url")
            attempted_reasons[task_id] = "no_url"
            missing_rows[task_id] = time.time()
            _click_if_visible(pr_page, ["[data-go='next']"])
            return None
        ig_target = ig_url
        log(f"🔗 Post: {ig_url[:80]}")
    else:
        log(f"⏭️ action غير مدعوم: {action}")
        return None

    # Execute Instagram
    ig_ctx = None
    ig_page = None
    ig_status = None
    ig_reason = "unknown"

    try:
        ig_ctx = browser.new_context(
            viewport={"width": 1280, "height": 800},
            locale="en-US",
            user_agent=(
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/131.0.0.0 Safari/537.36"
            ),
        )
        apply_optional_routing(ig_ctx)
        ig_ctx.add_cookies(ig_cookies)
        ig_page = ig_ctx.new_page()
        if action == "follow":
            ig_status, ig_reason = perform_ig_follow(ig_page, ig_target, task_id=task_id)
        elif action == "like":
            ig_status, ig_reason = perform_ig_like(ig_page, ig_target, task_id=task_id)
    finally:
        _close_temp_ig(ig_ctx, ig_page)
        ig_ctx = None
        ig_page = None

    if ig_status is True:
        log(f"🔒 IG #{task_id} | ✅✅ مؤكد 100% ({ig_reason})")
    elif ig_status is False:
        log(f"🔒 IG #{task_id} | ❌ مؤكد فشل ({ig_reason})")
    else:
        log(f"🔒 IG #{task_id} | ⚠️ غير مؤكد ({ig_reason})")

    # If uncertain, do final check
    if ig_status is None:
        log(f"🔍 [#{task_id}] فحص نهائي...")
        final = _verify_ig_state_final(browser, ig_cookies, action, ig_target, task_id=task_id)
        if final is True:
            ig_status = True
            ig_reason = "confirmed_via_final_check"
            log(f"✅✅ [#{task_id}] مؤكد بعد فحص نهائي")
        elif final is False:
            ig_status = False
            ig_reason = "reverted_via_final_check"
            log(f"❌ [#{task_id}] فشل بعد فحص نهائي")

    # ═══════════════════════════════════════════════════════
    # ✅ DECISION: Only verify if ig_status is True
    # ═══════════════════════════════════════════════════════
    if ig_status is True:
        log(f"✅ IG أكد ({ig_reason}) - ضغط تحقق...")
        checked = False
        deadline = time.time() + 5
        while time.time() < deadline:
            if _click_verify_button(pr_page):
                checked = True
                break
            pr_page.wait_for_timeout(400)

        if checked:
            log(f"🔘 تحقق #{task_id}")
            pr_page.wait_for_timeout(VERIFY_RESPONSE_WAIT * 1000)
            _click_if_visible(pr_page, [
                "button.btn-p[data-go='next']", "[data-go='next']",
                "button:has-text('المهمة التالية')",
            ])
            mark_completed(task_id)
            return True

        log(f"⚠️ زر التحقق لم يُضغط رغم تأكيد IG")
        _click_if_visible(pr_page, ["[data-go='next']"])
        return False

    # IG failed OR uncertain → CANCEL WITHOUT VERIFY
    if ig_status is False:
        log(f"❌ IG فشل ({ig_reason}) - إلغاء بدون تحقق")
        attempted_reasons[task_id] = "fail"
    else:
        log(f"🚫 IG غير مؤكد ({ig_reason}) - إلغاء بدون تحقق (لتجنب الرفض اليدوي)")
        inc_stat("tasks_uncertain_cancelled")
        attempted_reasons[task_id] = "fail"

    inc_stat("tasks_cancelled_no_ig")
    _cancel_task(pr_page, task_id)
    _click_if_visible(pr_page, ["[data-go='next']"])
    return False


def launch_browser(playwright_obj):
    return playwright_obj.chromium.launch(
        headless=HEADLESS,
        args=[
            "--no-sandbox", "--disable-setuid-sandbox",
            "--disable-dev-shm-usage", "--disable-gpu",
            "--disable-extensions", "--mute-audio", "--no-first-run",
            "--disable-blink-features=AutomationControlled",
            "--disable-background-timer-throttling",
            "--disable-backgrounding-occluded-windows",
            "--disable-renderer-backgrounding",
            "--disable-ipc-flooding-protection",
            f"--js-flags=--max-old-space-size={MAX_OLD_SPACE_MB}",
        ],
    )


def launch_browser_with_retry(p, max_retries=3):
    for attempt in range(max_retries):
        try:
            return launch_browser(p)
        except Exception as e:
            log(f"⚠️ فشل تشغيل المتصفح ({type(e).__name__}) - محاولة {attempt+1}/{max_retries}")
            time.sleep(2)
    return None


def worker_loop():
    set_stat("started_at", time.strftime("%Y-%m-%d %H:%M:%S"))
    pr_cookies = parse_cookies(PR_COOKIES_RAW, ".pr.social")
    ig_cookies = parse_cookies(IG_COOKIES_RAW, ".instagram.com")

    if not pr_cookies or not ig_cookies:
        set_stat("status", "missing_cookies")
        log("🛑 يجب ضبط COOKIES")
        return

    last_cleanup = time.time()

    while True:
        browser = None
        restart_browser = False
        try:
            with sync_playwright() as p:
                browser = launch_browser_with_retry(p, max_retries=3)
                if not browser:
                    log("🛑 فشل تشغيل المتصفح 3 مرات - انتظار 30s")
                    time.sleep(30)
                    continue

                tasks_since_restart = 0
                browser_started_at = time.time()
                mem = get_memory_mb()
                log(f"🚀 بدء الحلقة | mem={mem:.0f}MB | restart: {BROWSER_RESTART_EVERY_N_TASKS}tasks/{BROWSER_RESTART_EVERY_SECONDS}s")

                ctx = browser.new_context(
                    viewport={"width": 1280, "height": 800},
                    locale="ar",
                    user_agent=(
                        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                        "AppleWebKit/537.36 (KHTML, like Gecko) "
                        "Chrome/131.0.0.0 Safari/537.36"
                    ),
                )
                ctx.add_cookies(pr_cookies)
                pr_page = ctx.new_page()

                set_stat("status", "verifying_sessions")
                ig_ctx_check = None
                ig_page_check = None
                try:
                    ig_ctx_check = browser.new_context(
                        viewport={"width": 1024, "height": 720},
                        locale="en-US",
                        user_agent=(
                            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                            "AppleWebKit/537.36 (KHTML, like Gecko) "
                            "Chrome/131.0.0.0 Safari/537.36"
                        ),
                    )
                    ig_ctx_check.add_cookies(ig_cookies)
                    ig_page_check = ig_ctx_check.new_page()
                    if not verify_ig_session(ig_page_check):
                        set_stat("status", "ig_session_invalid")
                        _close_temp_ig(ig_ctx_check, ig_page_check)
                        browser.close()
                        time.sleep(LOOP_IDLE_SECONDS)
                        continue
                finally:
                    _close_temp_ig(ig_ctx_check, ig_page_check)

                cab = open_pr_tasks(pr_page, wait_for_rows=True, max_seconds=25)
                if not cab:
                    set_stat("status", "pr_session_invalid")
                    browser.close()
                    time.sleep(LOOP_IDLE_SECONDS)
                    continue

                set_stat("status", "running")
                log("🚀 بدء الحلقة")
                last_reload_time = time.time()

                consecutive_empty = 0
                last_today_sum = 0.0
                last_today_tasks = 0
                completed_since_check = 0

                while True:
                    if time.time() - last_cleanup > DICT_CLEANUP_INTERVAL_SEC:
                        removed = cleanup_dicts()
                        mem_now = get_memory_mb()
                        with stats_lock:
                            STATS["memory_mb"] = round(mem_now, 1)
                        log(f"🧹 cleanup: removed={removed} | mem={mem_now:.0f}MB | recent={len(recently_attempted)} missing={len(missing_rows)} completed={len(completed_task_ids)}")
                        last_cleanup = time.time()

                    if _task_is_stuck_initial(pr_page):
                        log("🔍 stuck at cycle start")
                        _resolve_stuck_task(pr_page, browser, ig_cookies)
                        continue

                    cab = read_cab_data(pr_page)
                    need_reload = (not cab or not extract_rows(cab) or (time.time() - last_reload_time) > 300)

                    if need_reload:
                        fresh = open_pr_tasks(pr_page, wait_for_rows=True, max_seconds=20)
                        if fresh:
                            cab = fresh
                            last_reload_time = time.time()

                    if not cab:
                        time.sleep(10)
                        continue

                    page_data = cab.get("page", {}) if isinstance(cab.get("page"), dict) else {}
                    state = page_data.get("state", "")

                    today = page_data.get("today", {}) if isinstance(page_data.get("today"), dict) else {}
                    cur_sum = today.get("sum", 0) if isinstance(today.get("sum"), (int, float)) else 0
                    cur_tasks = today.get("tasks", 0) if isinstance(today.get("tasks"), (int, float)) else 0

                    with stats_lock:
                        STATS["today_sum"] = cur_sum
                        STATS["today_tasks"] = cur_tasks

                    if cur_sum > last_today_sum or cur_tasks > last_today_tasks:
                        delta = cur_tasks - last_today_tasks
                        if last_today_tasks > 0 or last_today_sum > 0:
                            log(f"💰 تقدم: ${cur_sum:.4f} / {cur_tasks} (+{delta})")
                        last_today_sum = cur_sum
                        last_today_tasks = cur_tasks
                        completed_since_check = 0
                    elif completed_since_check > 0:
                        with stats_lock:
                            STATS["uncredited_warning"] += 1
                        log(f"⚠️ {completed_since_check} لم تُسجل")
                        completed_since_check = 0

                    if state and state not in ("ok", "idle", ""):
                        log(f"🚫 state={state}")
                        time.sleep(RATE_LIMIT_WAIT_SEC)
                        continue

                    if page_has_break_message(pr_page):
                        log(f"☕ استراحة {LOOP_IDLE_SECONDS}s")
                        time.sleep(LOOP_IDLE_SECONDS)
                        continue

                    rows = extract_rows(cab)
                    ig_rows = [r for r in rows if r.get("platform") == "instagram" and r.get("action") in ("follow", "like")]

                    if not ig_rows:
                        consecutive_empty += 1
                        log(f"☕ لا مهام IG ({consecutive_empty})")
                        try:
                            pr_page.reload(wait_until="domcontentloaded", timeout=25000)
                            pr_page.wait_for_timeout(2500)
                            last_reload_time = time.time()
                        except Exception:
                            pass
                        time.sleep(LOOP_IDLE_SECONDS)
                        continue

                    consecutive_empty = 0
                    breakdown = {}
                    for r in rows:
                        k = f"{r.get('platform')}:{r.get('action')}"
                        breakdown[k] = breakdown.get(k, 0) + 1
                    log(f"📋 مهام IG: {len(ig_rows)} | {breakdown}")

                    unsupported = {k: v for k, v in breakdown.items() if k not in ("instagram:follow", "instagram:like")}
                    if unsupported:
                        log(f"📊 غير مدعومة: {unsupported}")
                        with stats_lock:
                            STATS["unsupported_tasks"] = unsupported

                    processed = 0
                    consecutive_skips = 0

                    while processed < MAX_TASKS_PER_CYCLE:
                        if page_has_break_message(pr_page):
                            break

                        fresh = read_cab_data(pr_page)
                        if not fresh:
                            break

                        fresh_rows = extract_rows(fresh)
                        fresh_ig = [r for r in fresh_rows if r.get("platform") == "instagram" and r.get("action") in ("follow", "like")]

                        if not fresh_ig:
                            log(f"☕ لا مهام جديدة بعد {processed}")
                            break

                        next_row = None
                        for r in fresh_ig:
                            tid = r.get("id")
                            if not tid:
                                continue
                            if tid in completed_task_ids:
                                continue
                            if tid in recently_attempted:
                                elapsed = time.time() - recently_attempted[tid]
                                reason = attempted_reasons.get(tid, "fail")
                                cd = SKIP_COOLDOWN_SEC if reason in ("skip", "no_url") else RETRY_COOLDOWN_SEC
                                if elapsed < cd:
                                    continue
                            if tid in missing_rows:
                                if time.time() - missing_rows[tid] < MISSING_ROW_COOLDOWN_SEC:
                                    continue
                            if task_attempts.get(tid, 0) >= MAX_ATTEMPTS_PER_TASK:
                                mark_completed(tid)
                                continue
                            next_row = r
                            break

                        if not next_row:
                            log(f"⏸️ كل المهام ({len(fresh_ig)}) في cooldown")
                            break

                        site_wait = get_site_wait_seconds(fresh, default_sec=0.0)
                        result = click_task_action_and_verify(pr_page, browser, ig_cookies, next_row, site_wait_sec=site_wait)

                        if _task_is_stuck_initial(pr_page):
                            log("🔍 stuck بعد المهمة")
                            _resolve_stuck_task(pr_page, browser, ig_cookies)
                            break

                        if result is None:
                            inc_stat("tasks_skipped")
                            consecutive_skips += 1
                            if consecutive_skips >= 3:
                                log(f"⏸️ {consecutive_skips} تخطيات - reload")
                                try:
                                    pr_page.reload(wait_until="domcontentloaded", timeout=25000)
                                    pr_page.wait_for_timeout(2500)
                                    last_reload_time = time.time()
                                except Exception:
                                    pass
                                consecutive_skips = 0
                                break
                        elif result:
                            inc_stat("tasks_completed")
                            completed_since_check += 1
                            log(f"🎉 اكتملت #{next_row.get('id')}")
                            consecutive_skips = 0
                        else:
                            inc_stat("tasks_failed")
                            log(f"⚠️ فشلت #{next_row.get('id')}")
                            consecutive_skips = 0

                        processed += 1
                        tasks_since_restart += 1

                        mem_now = get_memory_mb()
                        restart_reasons = []
                        if tasks_since_restart >= BROWSER_RESTART_EVERY_N_TASKS:
                            restart_reasons.append(f"{tasks_since_restart}tasks")
                        if (time.time() - browser_started_at) >= BROWSER_RESTART_EVERY_SECONDS:
                            restart_reasons.append(f"age={int(time.time()-browser_started_at)}s")
                        if mem_now > 0 and mem_now > MEMORY_WARN_MB:
                            restart_reasons.append(f"mem={mem_now:.0f}MB")

                        if restart_reasons:
                            log(f"♻️ restart: {', '.join(restart_reasons)}")
                            restart_browser = True
                            inc_stat("browser_restarts")
                            break

                    if restart_browser:
                        break

                    s = get_stats()
                    log(f"📊 الدورة: {processed} | ✅={s['tasks_completed']} ❌={s['tasks_failed']} تخطي={s['tasks_skipped']} API_مؤكد={s['tasks_api_confirmed']} UI_مؤكد={s['tasks_ui_confirmed']} معلقة={s['tasks_stuck_resolved']} ملغاة_بلا_IG={s['tasks_cancelled_no_ig']} غير_مؤكد={s['tasks_uncertain_cancelled']} reverted={s['tasks_reverted']}")

                    if not page_has_break_message(pr_page):
                        fresh = open_pr_tasks(pr_page, wait_for_rows=True, max_seconds=10)
                        if fresh:
                            cab = fresh
                            last_reload_time = time.time()

        except PlaywrightTimeoutError as exc:
            log(f"⏳ مهلة: {exc}")
            time.sleep(5)
        except Exception as exc:
            log(f"❌ خطأ: {type(exc).__name__}: {str(exc)[:200]}")
            time.sleep(5)
        finally:
            try:
                if browser:
                    browser.close()
            except Exception:
                pass
            gc.collect()
            mem = get_memory_mb()
            with stats_lock:
                STATS["memory_mb"] = round(mem, 1)
            log(f"🧠 memory after close: {mem:.0f} MB")

        if restart_browser:
            log("💤 انتظار 3s قبل إعادة التشغيل")
            time.sleep(3)


app = Flask(__name__)


def start_worker_once():
    global worker_started
    with worker_lock:
        if worker_started:
            return
        worker_started = True
        t = threading.Thread(target=worker_loop, name="prsocial-web-worker", daemon=True)
        t.start()


@app.before_request
def ensure_started():
    start_worker_once()


@app.route("/")
def index():
    return jsonify(get_stats())


@app.route("/health")
def health():
    s = get_stats()
    return jsonify({
        "ok": True, "status": s.get("status"),
        "pr_logged_in": s.get("pr_logged_in"),
        "ig_logged_in": s.get("ig_logged_in"),
        "tasks_completed": s.get("tasks_completed"),
        "tasks_failed": s.get("tasks_failed"),
        "tasks_api_confirmed": s.get("tasks_api_confirmed"),
        "tasks_ui_confirmed": s.get("tasks_ui_confirmed"),
        "tasks_reverted": s.get("tasks_reverted"),
        "tasks_uncertain_cancelled": s.get("tasks_uncertain_cancelled"),
        "tasks_cancelled_no_ig": s.get("tasks_cancelled_no_ig"),
        "tasks_stuck_resolved": s.get("tasks_stuck_resolved"),
        "browser_restarts": s.get("browser_restarts"),
        "memory_mb": s.get("memory_mb"),
        "today_sum": s.get("today_sum"),
        "today_tasks": s.get("today_tasks"),
    })


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.getenv("PORT", "10000")), debug=False, threaded=True)
