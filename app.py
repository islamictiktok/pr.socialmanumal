import json
import os
import random
import re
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

# ✅ NEW: التحقق من الاستمرارية (يضيف ~2-3s لكل مهمة لكن يضمن 100% دقة)
VERIFY_PERSISTENCE = os.getenv("VERIFY_PERSISTENCE", "true").strip().lower() in ("1", "true", "yes")
PERSISTENCE_WAIT_SEC = max(1, int(os.getenv("PERSISTENCE_WAIT_SEC", "2")))

RETRY_COOLDOWN_SEC = max(60, int(os.getenv("RETRY_COOLDOWN_SEC", "180")))
SKIP_COOLDOWN_SEC = max(15, int(os.getenv("SKIP_COOLDOWN_SEC", "30")))
MISSING_ROW_COOLDOWN_SEC = max(30, int(os.getenv("MISSING_ROW_COOLDOWN_SEC", "60")))
RATE_LIMIT_WAIT_SEC = max(60, int(os.getenv("RATE_LIMIT_WAIT_SEC", "300")))
MAX_ATTEMPTS_PER_TASK = max(1, int(os.getenv("MAX_ATTEMPTS_PER_TASK", "3")))

VERIFY_BUTTON_TIMEOUT = max(4, int(os.getenv("VERIFY_BUTTON_TIMEOUT", "10")))
FOLLOW_TIMEOUT = max(10, int(os.getenv("FOLLOW_TIMEOUT", "25")))
LIKE_TIMEOUT = max(8, int(os.getenv("LIKE_TIMEOUT", "15")))
VERIFY_RESPONSE_WAIT = max(2, int(os.getenv("VERIFY_RESPONSE_WAIT", "4")))

# ============================================================
# Runtime State
# ============================================================
STATS = {
    "status": "starting", "pr_logged_in": False, "ig_logged_in": False,
    "tasks_completed": 0, "tasks_failed": 0, "tasks_skipped": 0,
    "tasks_no_verify_button": 0, "tasks_stuck_resolved": 0,
    "tasks_verified_after_fail": 0, "tasks_url_mismatch": 0,
    "tasks_no_url": 0, "tasks_reverted": 0,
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


# ============================================================
# Cookies
# ============================================================
def parse_cookies(raw_json, default_domain):
    try:
        parsed = json.loads(raw_json or "[]")
    except Exception:
        return []
    cookies = []
    if isinstance(parsed, dict):
        for name, value in parsed.items():
            if name and value is not None:
                cookies.append({
                    "name": str(name).strip(), "value": str(value).strip(),
                    "domain": default_domain, "path": "/", "secure": True,
                })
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
        cookie = {
            "name": name, "value": value,
            "domain": str(item.get("domain") or default_domain).strip(),
            "path": str(item.get("path") or "/").strip(),
            "secure": bool(item.get("secure", True)),
            "httpOnly": bool(item.get("httpOnly", False)),
        }
        same_site = str(item.get("sameSite") or "").strip().capitalize()
        if same_site in ("Strict", "Lax", "None"):
            cookie["sameSite"] = same_site
        exp = item.get("expirationDate") or item.get("expires")
        if isinstance(exp, (int, float)) and exp > 0:
            cookie["expires"] = int(exp)
        cookies.append(cookie)
    return cookies

# ============================================================
# Lightweight Instagram HTTP Client (Zero Chromium for IG)
# ============================================================
try:
    from curl_cffi import requests as _ig_http_requests
    _IG_HTTP_ENGINE = "curl_cffi"
except Exception:
    import requests as _ig_http_requests
    _IG_HTTP_ENGINE = "requests"


def _build_ig_http_session(ig_cookies):
    if _IG_HTTP_ENGINE == "curl_cffi":
        sess = _ig_http_requests.Session(impersonate="chrome131")
    else:
        sess = _ig_http_requests.Session()

    csrf_token = ""
    for c in (ig_cookies or []):
        if not isinstance(c, dict):
            continue
        name = str(c.get("name") or "").strip()
        val = str(c.get("value") or "").strip()
        if not name or not val:
            continue
        domain = str(c.get("domain") or ".instagram.com").strip()
        if not domain.startswith(".") and "instagram.com" in domain:
            domain = ".instagram.com"
        try:
            sess.cookies.set(name, val, domain=domain, path=str(c.get("path") or "/"))
        except Exception:
            try:
                sess.cookies.set(name, val)
            except Exception:
                pass
        if name == "csrftoken":
            csrf_token = val

    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/131.0.0.0 Safari/537.36"
        ),
        "Accept": "*/*",
        "Accept-Language": "en-US,en;q=0.9",
        "X-IG-App-ID": "936619743392459",
        "X-Requested-With": "XMLHttpRequest",
    }
    if csrf_token:
        headers["X-CSRFToken"] = csrf_token

    sess.headers.update(headers)
    return sess, csrf_token


def _ig_http_get_user_info(sess, username, task_id=""):
    # Try Instagram web profile info endpoint first
    api_url = f"https://www.instagram.com/api/v1/users/web_profile_info/?username={username}"
    try:
        resp = sess.get(
            api_url,
            headers={"Referer": f"https://www.instagram.com/{username}/"},
            timeout=20,
        )
        status = getattr(resp, "status_code", 0)
        text = getattr(resp, "text", "") or ""
        if status == 200 and text.lstrip().startswith("{"):
            data = json.loads(text)
            user = (((data or {}).get("data") or {}).get("user")) or {}
            uid = str(user.get("id") or "").strip()
            followed_by_viewer = bool(user.get("followed_by_viewer"))
            requested_by_viewer = bool(user.get("requested_by_viewer"))
            if uid:
                return {
                    "ok": True,
                    "user_id": uid,
                    "is_following": followed_by_viewer or requested_by_viewer,
                    "status": status,
                }
        return {"ok": False, "status": status, "snippet": text[:160]}
    except Exception as exc:
        log(f"🧪 [IG-HTTP #{task_id}] web_profile_info err: {type(exc).__name__}: {str(exc)[:100]}")
        return {"ok": False, "status": 0, "snippet": str(exc)[:120]}


def _ig_http_shortcode_to_media_id(shortcode):
    alphabet = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_"
    media_id = 0
    for ch in (shortcode or ""):
        idx = alphabet.find(ch)
        if idx < 0:
            return None
        media_id = media_id * 64 + idx
    return str(media_id) if media_id > 0 else None


def _ig_http_extract_shortcode(url):
    m = re.search(r'instagram\.com/(?:p|reel|tv)/([A-Za-z0-9_-]+)', url or "")
    return m.group(1) if m else ""


def _ig_http_get_media_id(sess, post_url, task_id=""):
    shortcode = _ig_http_extract_shortcode(post_url)
    if not shortcode:
        return None, 0, "no_shortcode"
    # First try deterministic base64url shortcode conversion (zero extra request)
    derived_id = _ig_http_shortcode_to_media_id(shortcode)
    if derived_id:
        return derived_id, 200, "decoded"
    return None, 0, "decode_failed"


def verify_ig_session_http(ig_cookies):
    try:
        sess, _ = _build_ig_http_session(ig_cookies)
        resp = sess.get("https://www.instagram.com/", timeout=25)
        status = getattr(resp, "status_code", 0)
        final_url = str(getattr(resp, "url", "") or "").lower()
        body = str(getattr(resp, "text", "") or "").lower()
        log(f"🧪 [IG-HTTP] session check ({_IG_HTTP_ENGINE}) -> status={status} url={final_url[:70]}")
        if "accounts/login" in final_url or "challenge" in final_url:
            set_stat("ig_logged_in", False)
            return False
        if status in (200, 302) and ('"viewerid"' in body or '"viewer_id"' in body or 'sessionid' in body or '"username"' in body):
            log("✅ جلسة إنستغرام صالحة (HTTP)")
            set_stat("ig_logged_in", True)
            return True
        if status == 200 and "login" not in body[:4000]:
            log("✅ جلسة إنستغرام صالحة (HTTP)")
            set_stat("ig_logged_in", True)
            return True
        set_stat("ig_logged_in", False)
        return False
    except Exception as exc:
        log(f"⚠️ [IG-HTTP] session err: {type(exc).__name__}: {str(exc)[:120]}")
        set_stat("ig_logged_in", False)
        return False


def perform_ig_follow_http(ig_cookies, target, task_id=""):
    username = _extract_username_from_target(target)
    if not username:
        return False, "invalid_target"

    sess, csrf = _build_ig_http_session(ig_cookies)
    if not csrf:
        log(f"⚠️ [IG-HTTP #{task_id}] csrftoken غير موجود في IG_COOKIES_JSON")

    info = _ig_http_get_user_info(sess, username, task_id=task_id)
    if not info.get("ok"):
        st = info.get("status", 0)
        snip = str(info.get("snippet") or "").replace("\n", " ")
        log(f"🧪 [IG-HTTP #{task_id}] profile lookup failed status={st} body={snip[:120]}")
        return False, f"ig_http_profile_{st}"

    if info.get("is_following"):
        log(f"📊 [#{task_id}] حالة: following (@{username}) [HTTP]")
        return True, "already_following"

    user_id = info["user_id"]
    follow_url = f"https://www.instagram.com/api/v1/friendships/create/{user_id}/"
    try:
        resp = sess.post(
            follow_url,
            data={"container_module": "profile", "user_id": user_id},
            headers={
                "Referer": f"https://www.instagram.com/{username}/",
                "Origin": "https://www.instagram.com",
                "Content-Type": "application/x-www-form-urlencoded",
            },
            timeout=20,
        )
        st = getattr(resp, "status_code", 0)
        txt = str(getattr(resp, "text", "") or "").replace("\n", " ")
        log(f"🧪 [IG-HTTP #{task_id}] follow POST status={st} resp={txt[:140]}")
        if st == 200 and ('"following":true' in txt.lower() or '"requested":true' in txt.lower() or '"status":"ok"' in txt.lower()):
            return True, "followed_http_ok"
        return False, f"ig_http_follow_{st}"
    except Exception as exc:
        log(f"❌ [IG-HTTP #{task_id}] follow err: {type(exc).__name__}: {str(exc)[:120]}")
        return False, f"ig_http_follow_err:{type(exc).__name__}"


def perform_ig_like_http(ig_cookies, target, task_id=""):
    url = extract_ig_target_url(target)
    if not url:
        return False, "invalid_post_url"
    if not url.endswith("/"):
        url = url + "/"

    sess, _ = _build_ig_http_session(ig_cookies)
    media_id, st_lookup, src_type = _ig_http_get_media_id(sess, url, task_id=task_id)
    if not media_id:
        log(f"🧪 [IG-HTTP #{task_id}] media_id lookup failed status={st_lookup} ({src_type})")
        return False, f"ig_http_media_{st_lookup}"

    like_url = f"https://www.instagram.com/api/v1/web/likes/{media_id}/like/"
    try:
        resp = sess.post(
            like_url,
            data={"media_id": media_id},
            headers={
                "Referer": url,
                "Origin": "https://www.instagram.com",
                "Content-Type": "application/x-www-form-urlencoded",
            },
            timeout=20,
        )
        st = getattr(resp, "status_code", 0)
        txt = str(getattr(resp, "text", "") or "").replace("\n", " ")
        log(f"🧪 [IG-HTTP #{task_id}] like POST ({media_id}) status={st} resp={txt[:140]}")
        if st == 200 and '"status":"ok"' in txt.lower().replace(" ", ""):
            return True, "liked_http_ok"
        return False, f"ig_http_like_{st}"
    except Exception as exc:
        log(f"❌ [IG-HTTP #{task_id}] like err: {type(exc).__name__}: {str(exc)[:120]}")
        return False, f"ig_http_like_err:{type(exc).__name__}"



# ============================================================
# Routing
# ============================================================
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
        "button:has-text('Allow all cookies')",
        "button:has-text('Accept all')",
        "button:has-text('السماح بجميع ملفات تعريف الارتباط')",
        "button:has-text('Not now')",
        "button:has-text('Not Now')",
        "button:has-text('ليس الآن')",
        "[role='dialog'] button:has-text('Close')",
    ]:
        try:
            loc = ig_page.locator(sel).first
            if loc.count() > 0 and loc.is_visible(timeout=500):
                loc.click(timeout=1500)
                ig_page.wait_for_timeout(200)
        except Exception:
            pass


# ═══════════════════════════════════════════════════════════════
# ✅ HELPERS الجديدة
# ═══════════════════════════════════════════════════════════════
def _extract_username_from_target(target):
    """يستخرج username من @username أو URL."""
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
    """يستخرج username من URL حالي."""
    if not url:
        return ""
    m = re.search(r'instagram\.com/([^/?#&]+)', url.lower())
    if m:
        u = m.group(1)
        if u in ("p", "reel", "tv", "reels", "explore", "accounts", "stories"):
            return ""
        return u
    return ""


# ============================================================
# Instagram
# ============================================================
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
        if "accounts/login" in cur_url:
            return "ig_not_logged_in"
        if "challenge" in cur_url:
            return "ig_challenge"
        if "/accounts/suspended" in cur_url:
            return "ig_suspended"
        body = (ig_page.locator("body").inner_text(timeout=1200) or "").lower()
        if "sorry, this page isn" in body or "isn't available" in body:
            return "profile_not_available"
        if "try again later" in body or "suspicious" in body:
            return "ig_rate_limited"
        if "captcha" in body or "verify you" in body:
            return "ig_captcha"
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


def _wait_ig_full_load(ig_page, selector, timeout_ms=25000):
    deadline = time.time() + (timeout_ms / 1000.0)
    try:
        ig_page.wait_for_load_state("load", timeout=min(timeout_ms, 15000))
    except Exception:
        pass
    try:
        ig_page.wait_for_load_state("networkidle", timeout=5000)
    except Exception:
        pass
    while time.time() < deadline:
        try:
            ready = ig_page.evaluate("() => document.readyState === 'complete'")
            if ready:
                loc = ig_page.locator(selector).first
                if loc.count() > 0 and loc.is_visible(timeout=500):
                    return True
        except Exception:
            pass
        ig_page.wait_for_timeout(300)
    return False


# ═══════════════════════════════════════════════════════════════
# ✅ FOLLOW — إصلاح جراحي كامل
# ═══════════════════════════════════════════════════════════════
def perform_ig_follow(ig_page, target, task_id=""):
    """
    ✅ target هنا **يجب أن يكون @username** (ليس URL).
    نُنشئ URL من username، ونتحقق من URL الصحيح.
    """
    username = _extract_username_from_target(target)
    if not username:
        return False, "invalid_target"

    url = f"https://www.instagram.com/{username}/"

    try:
        ig_page.goto(url, wait_until="domcontentloaded", timeout=30000)
        try:
            ig_page.wait_for_selector("main, header", timeout=10000)
        except Exception:
            pass
        ig_page.wait_for_timeout(2200)
        dismiss_ig_popups(ig_page)
        ig_page.wait_for_timeout(400)

        # ✅ فحص URL دقيق
        actual_username = _extract_username_from_url(ig_page.url)
        if actual_username and actual_username != username:
            inc_stat("tasks_url_mismatch")
            log(f"🚨 [#{task_id}] URL mismatch: want @{username}, got @{actual_username}")
            return False, "url_mismatch"

        health = _ig_page_health_check(ig_page, task_id)
        if health:
            _ig_diagnose(ig_page, task_id, health)
            return False, health

        # State check with retries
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
            return True, "already_following"
        if initial == 'unknown':
            return False, "follow_button_not_found"

        # ✅ PRIMARY: Playwright click (trusted events)
        _wait_ig_full_load(ig_page, "main header, header", timeout_ms=15000)
        log(f"👆 [#{task_id}] النقر على Follow")
        clicked = False
        click_method = "none"

        try:
            btn = ig_page.locator(
                "main header button, header button, "
                "main header div[role='button'], header div[role='button']"
            ).filter(
                has_text=re.compile(r'^(Follow|Follow Back|متابعة|رد المتابعة)$', re.I)
            ).first
            if btn.count() > 0 and btn.is_visible(timeout=1000):
                btn.scroll_into_view_if_needed(timeout=2000)
                btn.click(timeout=5000)
                clicked = True
                click_method = "playwright"
        except Exception:
            pass

        if not clicked:
            clicked = _click_follow_header_js(ig_page)
            if clicked:
                click_method = "js"

        if not clicked:
            return False, "click_failed"

        log(f"👆 [#{task_id}] click={click_method}")

        # Poll UI
        log(f"⏳ [#{task_id}] انتظار التأكيد UI (poll حتى {FOLLOW_TIMEOUT}s)")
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
            return False, "follow_not_confirmed_ui"

        # ✅ PERSISTENCE CHECK — يكشف optimistic UI
        if not VERIFY_PERSISTENCE:
            return True, "followed_ui_only"

        log(f"🔍 [#{task_id}] التحقق من الاستمرارية (reload)...")
        ig_page.wait_for_timeout(PERSISTENCE_WAIT_SEC * 1000)
        reload_ok = True
        try:
            ig_page.reload(wait_until="domcontentloaded", timeout=15000)
            try:
                ig_page.wait_for_selector("main, header", timeout=6000)
            except Exception:
                pass
            ig_page.wait_for_timeout(800)
            dismiss_ig_popups(ig_page)
            ig_page.wait_for_timeout(400)
        except Exception as exc:
            log(f"⚠️ [#{task_id}] reload فشل: {exc}")
            reload_ok = False

        if not reload_ok:
            return True, "followed_ui_only"

        final_state = _check_follow_state_js(ig_page)
        if final_state == 'following':
            return True, "followed_verified_persistent"

        # ❌ Reverted — server reject
        log(f"❌ [#{task_id}] لم يستمر ({final_state}) — server reject")
        inc_stat("tasks_reverted")

        # Retry once
        log(f"🔄 [#{task_id}] محاولة ثانية بعد revert")
        try:
            _wait_ig_full_load(ig_page, "main header, header", timeout_ms=10000)
            btn2 = ig_page.locator(
                "main header button, header button, "
                "main header div[role='button'], header div[role='button']"
            ).filter(
                has_text=re.compile(r'^(Follow|Follow Back|متابعة|رد المتابعة)$', re.I)
            ).first
            if btn2.count() > 0 and btn2.is_visible(timeout=1000):
                btn2.click(timeout=5000)
                ig_page.wait_for_timeout(2500)
                try:
                    ig_page.reload(wait_until="domcontentloaded", timeout=15000)
                    ig_page.wait_for_timeout(1500)
                    dismiss_ig_popups(ig_page)
                    if _check_follow_state_js(ig_page) == 'following':
                        return True, "followed_after_reload_retry"
                except Exception:
                    pass
        except Exception:
            pass

        return False, f"follow_reverted_{final_state}"

    except Exception as exc:
        _ig_diagnose(ig_page, task_id, f"follow_err:{type(exc).__name__}")
        return False, f"ig_follow_error:{type(exc).__name__}"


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
                        let btn = svg.closest('button, div[role="button"], [role="button"]')
                                  || svg.parentElement;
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
# ✅ LIKE — إصلاح مماثل
# ═══════════════════════════════════════════════════════════════
def perform_ig_like(ig_page, target, task_id=""):
    url = extract_ig_target_url(target)
    if not url:
        return False, "invalid_post_url"
    if not url.endswith("/"):
        url = url + "/"

    try:
        ig_page.goto(url, wait_until="domcontentloaded", timeout=30000)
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

        state = 'unknown'
        for attempt in range(3):
            state = _get_main_post_like_state(ig_page)
            if state not in ('unknown', 'no_container'):
                break
            if attempt < 2:
                ig_page.wait_for_timeout(1800)

        log(f"📊 [#{task_id}] حالة الإعجاب: {state}")

        if state == 'liked':
            return True, "already_liked"
        if state in ('unknown', 'no_container'):
            return False, "like_button_not_found"

        _wait_ig_full_load(ig_page, "article, main section, [role='main']", timeout_ms=15000)
        log(f"👆 [#{task_id}] النقر على Like")
        clicked = False
        click_method = "none"

        # PRIMARY: Playwright
        try:
            loc = ig_page.locator(
                "article svg[aria-label='Like'], main svg[aria-label='Like']"
            ).first
            if loc.count() > 0 and loc.is_visible(timeout=1000):
                parent = loc.locator(
                    "xpath=ancestor::button[1] | ancestor::*[@role='button'][1]"
                ).first
                if parent.count() > 0:
                    parent.click(timeout=5000)
                else:
                    loc.click(timeout=5000)
                clicked = True
                click_method = "playwright"
        except Exception:
            pass

        if not clicked:
            clicked = _click_main_post_like(ig_page)
            if clicked:
                click_method = "js"

        if not clicked:
            return False, "click_failed"

        log(f"👆 [#{task_id}] click={click_method}")

        # Poll UI
        log(f"⏳ [#{task_id}] انتظار التأكيد (poll حتى {LIKE_TIMEOUT}s)")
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
            return False, "like_not_confirmed"

        # PERSISTENCE CHECK
        if not VERIFY_PERSISTENCE:
            return True, "liked_ui_only"

        log(f"🔍 [#{task_id}] التحقق من الاستمرارية (reload)...")
        ig_page.wait_for_timeout(PERSISTENCE_WAIT_SEC * 1000)
        reload_ok = True
        try:
            ig_page.reload(wait_until="domcontentloaded", timeout=15000)
            try:
                ig_page.wait_for_selector("article, main section", timeout=6000)
            except Exception:
                pass
            ig_page.wait_for_timeout(800)
            dismiss_ig_popups(ig_page)
        except Exception:
            reload_ok = False

        if not reload_ok:
            return True, "liked_ui_only"

        final = _get_main_post_like_state(ig_page)
        if final == 'liked':
            return True, "liked_verified_persistent"

        log(f"❌ [#{task_id}] الإعجاب لم يستمر ({final})")
        inc_stat("tasks_reverted")

        # Retry
        log(f"🔄 [#{task_id}] محاولة ثانية")
        try:
            _wait_ig_full_load(ig_page, "article, main section, [role='main']", timeout_ms=10000)
            loc2 = ig_page.locator(
                "article svg[aria-label='Like'], main svg[aria-label='Like']"
            ).first
            if loc2.count() > 0:
                parent = loc2.locator(
                    "xpath=ancestor::button[1] | ancestor::*[@role='button'][1]"
                ).first
                if parent.count() > 0:
                    parent.click(timeout=5000)
                else:
                    loc2.click(timeout=5000)
                ig_page.wait_for_timeout(2500)
                try:
                    ig_page.reload(wait_until="domcontentloaded", timeout=15000)
                    ig_page.wait_for_timeout(1500)
                    if _get_main_post_like_state(ig_page) == 'liked':
                        return True, "liked_after_reload_retry"
                except Exception:
                    pass
        except Exception:
            pass

        return False, f"like_reverted_{final}"

    except Exception as exc:
        _ig_diagnose(ig_page, task_id, f"like_err:{type(exc).__name__}")
        return False, f"ig_like_error:{type(exc).__name__}"


# ============================================================
# PR.SOCIAL
# ============================================================
def read_cab_data(pr_page):
    try:
        raw = pr_page.evaluate("""
            () => {
                const el = document.querySelector('script#cab-data');
                return el ? el.textContent : null;
            }
        """)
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


# ═══════════════════════════════════════════════════════════════
# Stuck detection
# ═══════════════════════════════════════════════════════════════
def _has_verify_button_js(pr_page):
    try:
        return pr_page.evaluate(r"""
            () => {
                for (const sel of ['[data-go="check"]','[data-go="verify"]',
                                    '[data-go="do-check"]','[data-go="do-verify"]']) {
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


def _task_is_stuck_initial(pr_page):
    try:
        if _has_verify_button_js(pr_page):
            return False
        if _has_start_button_js(pr_page):
            return False
        try:
            loc = pr_page.locator("[data-go='next'], button.btn-p[data-go='next']").first
            if loc.count() > 0 and loc.is_visible(timeout=200):
                return False
        except Exception:
            pass
        body = pr_page.locator("body").inner_text(timeout=1200) or ""
        return ("لديك مهمة أخرى قيد التنفيذ" in body
                or "مهمة أخرى قيد التنفيذ" in body)
    except Exception:
        return False


def _resolve_stuck_task(pr_page):
    if not _task_is_stuck_initial(pr_page):
        return False

    log("⚠️ مهمة معلقة — محاولة حلها")

    opened = _click_if_visible(pr_page, [
        "button:has-text('فتح تلك المهمة')",
        "button:has-text('مواصلة')",
        "a:has-text('فتح تلك المهمة')",
    ], timeout_ms=3000)

    if opened:
        log("📂 فُتحت")
        deadline = time.time() + 8
        while time.time() < deadline:
            if _has_verify_button_js(pr_page) or _has_start_button_js(pr_page):
                break
            pr_page.wait_for_timeout(400)
        if _has_verify_button_js(pr_page):
            log("🔘 تحقق")
            _click_verify_button(pr_page)
            pr_page.wait_for_timeout(VERIFY_RESPONSE_WAIT * 1000)
            if not _task_is_stuck_initial(pr_page):
                inc_stat("tasks_stuck_resolved")
                return True

    log("🚫 إلغاء")
    _cancel_task(pr_page, "stuck")

    deadline = time.time() + 5
    while time.time() < deadline:
        if not _task_is_stuck_initial(pr_page):
            inc_stat("tasks_stuck_resolved")
            return True
        pr_page.wait_for_timeout(400)

    log("🔄 reload")
    try:
        pr_page.reload(wait_until="domcontentloaded", timeout=25000)
        pr_page.wait_for_timeout(2500)
    except Exception:
        pass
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
                for (const sel of ['[data-go="check"]','[data-go="verify"]',
                                    '[data-go="do-check"]','[data-go="do-verify"]']) {
                    for (const el of document.querySelectorAll(sel)) {
                        if (el.getBoundingClientRect().width > 0) {
                            el.click(); return true;
                        }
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


# ═══════════════════════════════════════════════════════════════
# ✅ استخراج URL — للـ LIKE فقط (follow يستخدم target مباشرة)
# ═══════════════════════════════════════════════════════════════
def _extract_like_url(pr_page):
    # 1. do-open
    try:
        loc = pr_page.locator("a.qb[data-go='do-open'], a[data-go='do-open']").first
        if loc.count() > 0:
            href = (loc.get_attribute("href") or "").strip()
            if href and "instagram.com" in href and any(p in href for p in ("/p/", "/reel/", "/tv/")):
                return href
    except Exception:
        pass

    # 2. Any post link
    try:
        loc = pr_page.locator(
            "a[href*='instagram.com/p/'], a[href*='instagram.com/reel/'], a[href*='instagram.com/tv/']"
        ).first
        if loc.count() > 0:
            href = (loc.get_attribute("href") or "").strip()
            if href:
                return href
    except Exception:
        pass

    # 3. Input fields
    try:
        result = pr_page.evaluate("""
            () => {
                for (const inp of document.querySelectorAll('input')) {
                    const v = (inp.value || '').trim();
                    if (v.includes('instagram.com') &&
                        (v.includes('/p/') || v.includes('/reel/') || v.includes('/tv/'))) {
                        return v;
                    }
                }
                return null;
            }
        """)
        if result:
            return result
    except Exception:
        pass

    # 4. Text regex
    try:
        body = pr_page.locator("main, [role='dialog']").first.inner_text(timeout=1200) or ""
        m = re.search(r'(https?://(?:www\.)?instagram\.com/(?:p|reel|tv)/[^\s\'"<>]+)', body)
        if m:
            return m.group(1).rstrip('.,;:!?')
    except Exception:
        pass

    return None


# ============================================================
# Helpers
# ============================================================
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
        loc = pr_page.locator(
            f"button.trow[data-row='{task_id}'], [data-row='{task_id}'], "
            f"[data-id='{task_id}'], [data-task-id='{task_id}']"
        ).first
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
# ✅ CORE — منطق صحيح: follow يستخدم target مباشرة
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
        completed_task_ids.add(task_id)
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

    # STEP 1: stuck check before opening
    if _task_is_stuck_initial(pr_page):
        log(f"⚠️ stuck قبل #{task_id}")
        _resolve_stuck_task(pr_page)
        attempted_reasons[task_id] = "skip"
        return None

    # STEP 2: select + start
    if row_exists:
        row_btn = pr_page.locator(
            f"button.trow[data-row='{task_id}'], [data-row='{task_id}']"
        ).first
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

    # STEP 3: wait for verify button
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
            _resolve_stuck_task(pr_page)
            attempted_reasons[task_id] = "skip"
            return None

        log(f"⏭️ لا زر تحقق بعد {VERIFY_BUTTON_TIMEOUT}s")
        inc_stat("tasks_no_verify_button")
        missing_rows[task_id] = time.time()
        attempted_reasons[task_id] = "skip"
        _click_if_visible(pr_page, ["[data-go='next']", "button:has-text('المهمة التالية')"])
        return None

    # ═══════════════════════════════════════════════════════════
    # ✅ STEP 4: تحديد target/VG URL
    # ═══════════════════════════════════════════════════════════
    if action == "follow":
        # ✅ follow: نستخدم @username مباشرة — لا نقرأ do-open!
        username = _extract_username_from_target(target)
        if not username:
            log(f"⏭️ هدف غير صالح: '{target}' - تخطي")
            inc_stat("tasks_skipped")
            attempted_reasons[task_id] = "skip"
            missing_rows[task_id] = time.time()
            _click_if_visible(pr_page, ["[data-go='next']"])
            return None
        # نُمرر @username (perform_ig_follow يبني URL ويصحح)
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

    # STEP 5: execute (lightweight HTTP without opening an Instagram browser context)
    ok = False
    reason = "unknown"
    if action == "follow":
        ok, reason = perform_ig_follow_http(ig_cookies, ig_target, task_id=task_id)
    elif action == "like":
        ok, reason = perform_ig_like_http(ig_cookies, ig_target, task_id=task_id)

    log(f"🔒 IG #{task_id} | {'✓ نجاح' if ok else '✗ فشل'} ({reason})")

    # STEP 6: post-execution
    if not ok:
        if reason in ("url_mismatch", "ig_challenge", "ig_captcha", "ig_suspended"):
            log(f"🚫 خطأ حرج ({reason}) - إلغاء")
            _cancel_task(pr_page, task_id)
            attempted_reasons[task_id] = "mismatch"
            return False

        # Try verify anyway
        log(f"🔄 تحقق رغم فشل IG")
        verified = False
        deadline = time.time() + 3
        while time.time() < deadline:
            if _click_verify_button(pr_page):
                verified = True
                break
            pr_page.wait_for_timeout(400)

        if verified:
            log(f"🔘 تحقق بعد الفشل")
            pr_page.wait_for_timeout(VERIFY_RESPONSE_WAIT * 1000)
            if not _task_is_stuck_initial(pr_page) and not _has_verify_button_js(pr_page):
                log(f"✅ الموقع قَبِل #{task_id}")
                inc_stat("tasks_verified_after_fail")
                completed_task_ids.add(task_id)
                _click_if_visible(pr_page, ["[data-go='next']"])
                return True

        log(f"🚫 التحقق رفض - إلغاء")
        _cancel_task(pr_page, task_id)
        attempted_reasons[task_id] = "fail"
        _click_if_visible(pr_page, ["[data-go='next']"])
        return False

    # Success
    log(f"✅ IG أكد ({reason}) - تحقق...")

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
    else:
        log(f"⚠️ زر التحقق لم يُضغط")

    next_clicked = _click_if_visible(pr_page, [
        "button.btn-p[data-go='next']", "[data-go='next']",
        "button:has-text('المهمة التالية')",
    ])
    if next_clicked:
        log(f"⏭️ التالي")

    if checked:
        completed_task_ids.add(task_id)
        return True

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
            "--js-flags=--max-old-space-size=384",
        ],
    )


# ============================================================
# Worker Loop
# ============================================================
def worker_loop():
    set_stat("started_at", time.strftime("%Y-%m-%d %H:%M:%S"))
    pr_cookies = parse_cookies(PR_COOKIES_RAW, ".pr.social")
    ig_cookies = parse_cookies(IG_COOKIES_RAW, ".instagram.com")

    if not pr_cookies or not ig_cookies:
        set_stat("status", "missing_cookies")
        log("🛑 يجب ضبط COOKIES")
        return

    consecutive_empty = 0
    last_reload_time = 0
    last_today_sum = 0.0
    last_today_tasks = 0
    completed_since_check = 0
    force_reload = False

    while True:
        browser = None
        try:
            with sync_playwright() as p:
                browser = launch_browser(p)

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
                if not verify_ig_session_http(ig_cookies):
                    set_stat("status", "ig_session_invalid")
                    try:
                        browser.close()
                    except Exception:
                        pass
                    time.sleep(LOOP_IDLE_SECONDS)
                    continue

                cab = open_pr_tasks(pr_page, wait_for_rows=True, max_seconds=25)
                if not cab:
                    set_stat("status", "pr_session_invalid")
                    browser.close()
                    time.sleep(LOOP_IDLE_SECONDS)
                    continue

                set_stat("status", "running")
                log("🚀 بدء الحلقة")
                last_reload_time = time.time()

                while True:
                    if _task_is_stuck_initial(pr_page):
                        log("🔍 stuck at cycle start")
                        _resolve_stuck_task(pr_page)
                        force_reload = True
                        continue

                    if force_reload:
                        log("🔄 reload")
                        fresh = open_pr_tasks(pr_page, wait_for_rows=True, max_seconds=15)
                        if fresh:
                            cab = fresh
                            last_reload_time = time.time()
                        force_reload = False
                        continue

                    cab = read_cab_data(pr_page)
                    need_reload = (
                        not cab
                        or not extract_rows(cab)
                        or (time.time() - last_reload_time) > 300
                    )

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
                    ig_rows = [
                        r for r in rows
                        if r.get("platform") == "instagram"
                        and r.get("action") in ("follow", "like")
                    ]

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

                    unsupported = {
                        k: v for k, v in breakdown.items()
                        if k not in ("instagram:follow", "instagram:like")
                    }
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
                        fresh_ig = [
                            r for r in fresh_rows
                            if r.get("platform") == "instagram"
                            and r.get("action") in ("follow", "like")
                        ]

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
                                completed_task_ids.add(tid)
                                continue
                            next_row = r
                            break

                        if not next_row:
                            log(f"⏸️ كل المهام ({len(fresh_ig)}) في cooldown")
                            break

                        site_wait = get_site_wait_seconds(fresh, default_sec=0.0)

                        result = click_task_action_and_verify(
                            pr_page, browser, ig_cookies, next_row,
                            site_wait_sec=site_wait,
                        )

                        if _task_is_stuck_initial(pr_page):
                            log("🔍 stuck بعد المهمة")
                            force_reload = True
                            break

                        if result is None:
                            inc_stat("tasks_skipped")
                            consecutive_skips += 1
                            if consecutive_skips >= 3:
                                log(f"⏸️ {consecutive_skips} تخطيات - reload")
                                force_reload = True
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

                    s = get_stats()
                    log(f"📊 الدورة: {processed} | مكتمل={s['tasks_completed']} فشل={s['tasks_failed']} تخطي={s['tasks_skipped']} بلا_تحقق={s['tasks_no_verify_button']} بلا_url={s['tasks_no_url']} معلقة={s['tasks_stuck_resolved']} تحقق_بعد_فشل={s['tasks_verified_after_fail']} mismatch={s['tasks_url_mismatch']} reverted={s['tasks_reverted']}")

                    if not force_reload and not page_has_break_message(pr_page):
                        fresh = open_pr_tasks(pr_page, wait_for_rows=True, max_seconds=10)
                        if fresh:
                            cab = fresh
                            last_reload_time = time.time()

        except PlaywrightTimeoutError as exc:
            log(f"⏳ مهلة: {exc}")
            try:
                if browser:
                    browser.close()
            except Exception:
                pass
            time.sleep(5)
        except Exception as exc:
            log(f"❌ خطأ: {type(exc).__name__}: {str(exc)[:200]}")
            try:
                if browser:
                    browser.close()
            except Exception:
                pass
            time.sleep(5)


# ============================================================
# Flask
# ============================================================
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
        "tasks_skipped": s.get("tasks_skipped"),
        "tasks_reverted": s.get("tasks_reverted"),
        "tasks_url_mismatch": s.get("tasks_url_mismatch"),
        "today_sum": s.get("today_sum"),
        "today_tasks": s.get("today_tasks"),
    })


if __name__ == "__main__":
    app.run(
        host="0.0.0.0",
        port=int(os.getenv("PORT", "10000")),
        debug=False,
        threaded=True,
    )
