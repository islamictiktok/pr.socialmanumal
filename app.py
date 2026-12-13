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

RETRY_COOLDOWN_SEC = max(60, int(os.getenv("RETRY_COOLDOWN_SEC", "180")))
MISSING_ROW_COOLDOWN_SEC = max(120, int(os.getenv("MISSING_ROW_COOLDOWN_SEC", "600")))
RATE_LIMIT_WAIT_SEC = max(60, int(os.getenv("RATE_LIMIT_WAIT_SEC", "300")))
MAX_ATTEMPTS_PER_TASK = max(1, int(os.getenv("MAX_ATTEMPTS_PER_TASK", "2")))
FOLLOW_CONFIRM_TIMEOUT = max(12, int(os.getenv("FOLLOW_CONFIRM_TIMEOUT", "20")))
LIKE_CONFIRM_TIMEOUT = max(6, int(os.getenv("LIKE_CONFIRM_TIMEOUT", "12")))
MODAL_LOAD_WAIT_MS = max(2000, int(os.getenv("MODAL_LOAD_WAIT_MS", "3500")))

# ============================================================
# Runtime State
# ============================================================
STATS = {
    "status": "starting",
    "pr_logged_in": False,
    "ig_logged_in": False,
    "tasks_completed": 0,
    "tasks_failed": 0,
    "tasks_skipped": 0,
    "tasks_no_verify_button": 0,
    "tasks_stuck_resolved": 0,
    "tasks_verified_after_fail": 0,
    "tasks_url_mismatch": 0,
    "last_log": "Initializing...",
    "started_at": None,
    "last_cab_dump": None,
    "last_cab_dump_at": None,
    "today_sum": 0,
    "today_tasks": 0,
    "uncredited_warning": 0,
    "unsupported_tasks": {},
}

stats_lock = threading.RLock()
worker_lock = threading.Lock()
worker_started = False

recently_attempted = {}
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
    except Exception as exc:
        log(f"⚠️ خطأ في JSON الكوكيز ({default_domain}): {exc}")
        return []

    cookies = []

    if isinstance(parsed, dict):
        for name, value in parsed.items():
            if name and value is not None:
                cookies.append({
                    "name": str(name).strip(),
                    "value": str(value).strip(),
                    "domain": default_domain,
                    "path": "/",
                    "secure": True,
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
            "name": name,
            "value": value,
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
# Routing
# ============================================================
def apply_optional_routing(context):
    if not BLOCK_HEAVY_MEDIA:
        return
    blocked_types = {"media"}

    def _route_handler(route):
        try:
            if route.request.resource_type in blocked_types:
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
    popup_selectors = [
        "button:has-text('Allow all cookies')",
        "button:has-text('Accept all')",
        "button:has-text('السماح بجميع ملفات تعريف الارتباط')",
        "button:has-text('Not now')",
        "button:has-text('Not Now')",
        "button:has-text('ليس الآن')",
        "[role='dialog'] button:has-text('Close')",
    ]
    for sel in popup_selectors:
        try:
            loc = ig_page.locator(sel).first
            if loc.count() > 0 and loc.is_visible(timeout=500):
                loc.click(timeout=1500)
                ig_page.wait_for_timeout(250)
        except Exception:
            pass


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
            log(f"❌ جلسة إنستغرام غير صالحة: {ig_page.url}")
            set_stat("ig_logged_in", False)
            return False
        log("✅ جلسة إنستغرام صالحة")
        set_stat("ig_logged_in", True)
        return True
    except Exception as exc:
        log(f"❌ فشل التحقق من إنستغرام: {exc}")
        set_stat("ig_logged_in", False)
        return False


def _ig_diagnose(ig_page, task_id, reason):
    try:
        title = (ig_page.title() or "")[:60]
    except Exception:
        title = ""
    try:
        body = " ".join((ig_page.locator("body").inner_text(timeout=1500) or "").split())[:200]
    except Exception:
        body = ""
    log(f"🔬 [تشخيص #{task_id}] reason={reason} | url={ig_page.url[:80]} | title={title}")
    log(f"🔬 [تشخيص #{task_id}] body={body}")


def _ig_page_health_check(ig_page, task_id):
    cur_url = (ig_page.url or "").lower()
    if "accounts/login" in cur_url:
        return "ig_not_logged_in"
    if "challenge" in cur_url:
        return "ig_challenge"
    if "/accounts/suspended" in cur_url:
        return "ig_suspended"
    try:
        body = (ig_page.locator("body").inner_text(timeout=1500) or "").lower()
    except Exception:
        return None
    if "sorry, this page isn" in body or "isn't available" in body or "غير متاحة" in body:
        return "profile_not_available"
    if "try again later" in body or "suspicious" in body or "unusual activity" in body:
        return "ig_rate_limited"
    if "captcha" in body or "verify you" in body:
        return "ig_captcha"
    return None


# ═══════════════════════════════════════════════════════════════
# ✅ FOLLOW — إصلاح حرج: scope إلى header + URL verification
# ═══════════════════════════════════════════════════════════════
def _check_follow_state_js(ig_page):
    """Returns: 'following' | 'follow' | 'unknown'"""
    try:
        return ig_page.evaluate(r"""
            () => {
                // ابحث داخل main header (البروفايل) فقط
                const scopes = [
                    document.querySelector('main header'),
                    document.querySelector('main > div > div > div > header'),
                    document.querySelector('header'),
                ].filter(Boolean);

                for (const scope of scopes) {
                    // Following?
                    const followingSels = [
                        "button:not([type])",
                        "div[role='button']",
                    ];
                    const btns = scope.querySelectorAll("button, div[role='button']");
                    for (const btn of btns) {
                        const txt = (btn.innerText || '').trim().toLowerCase();
                        const aria = (btn.getAttribute('aria-label') || '').trim().toLowerCase();
                        const combined = txt + ' ' + aria;
                        if (combined.includes('following') || combined.includes('requested')
                            || combined.includes('تتابع') || combined.includes('تم الطلب')
                            || combined.includes('متابَع')) {
                            const r = btn.getBoundingClientRect();
                            if (r.width > 0 && r.height > 0) return 'following';
                        }
                    }
                    // Follow?
                    for (const btn of btns) {
                        const txt = (btn.innerText || '').trim().toLowerCase();
                        const aria = (btn.getAttribute('aria-label') || '').trim().toLowerCase();
                        const combined = txt + ' ' + aria;
                        if ((combined.includes('follow') && !combined.includes('following'))
                            || (combined.includes('متابعة') && !combined.includes('إلغاء') && !combined.includes('تتابع'))) {
                            const r = btn.getBoundingClientRect();
                            if (r.width > 0 && r.height > 0) return 'follow';
                        }
                    }
                }
                return 'unknown';
            }
        """)
    except Exception:
        return 'unknown'


def _click_follow_header_js(ig_page):
    """ينقر زر المتابعة في header البروفايل فقط (ليس الاقتراحات)"""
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
                        const combined = txt + ' ' + aria;
                        
                        // Skip blocked
                        if (combined.includes('following') || combined.includes('requested')
                            || combined.includes('unfollow') || combined.includes('message')
                            || combined.includes('تتابع') || combined.includes('إلغاء')
                            || combined.includes('مراسلة') || combined.includes('طلب')) continue;
                        
                        // Must be Follow
                        if (!(combined.includes('follow') || combined.includes('متابعة'))) continue;
                        
                        const r = btn.getBoundingClientRect();
                        if (r.width === 0 || r.height === 0) continue;
                        
                        // Full event dispatch
                        const x = r.left + r.width / 2;
                        const y = r.top + r.height / 2;
                        const opts = {bubbles: true, cancelable: true, view: window, clientX: x, clientY: y};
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


def perform_ig_follow(ig_page, target, task_id=""):
    url = extract_ig_target_url(target)
    if not url:
        return False, "invalid_target"

    expected_username = target.lstrip("@").strip().lower()

    try:
        ig_page.goto(url, wait_until="domcontentloaded", timeout=30000)

        # انتظار هيكل الصفحة
        try:
            ig_page.wait_for_selector("main, header", timeout=10000)
        except Exception:
            pass

        # ✅ انتظار تحميل كامل (React hydration)
        ig_page.wait_for_timeout(2800)
        dismiss_ig_popups(ig_page)
        ig_page.wait_for_timeout(800)

        # ✅ التحقق من URL — هل نحن على البروفايل الصحيح؟
        actual_url = (ig_page.url or "").lower()
        if expected_username and expected_username not in actual_url:
            log(f"🚨 [#{task_id}] URL mismatch: expected @{expected_username}, got {actual_url[:80]}")
            inc_stat("tasks_url_mismatch")
            return False, f"url_mismatch (want @{expected_username})"

        health = _ig_page_health_check(ig_page, task_id)
        if health:
            _ig_diagnose(ig_page, task_id, health)
            return False, health

        # ✅ فحص الحالة الأولية
        initial_state = _check_follow_state_js(ig_page)
        log(f"📊 [#{task_id}] حالة المتابعة: {initial_state} (@{expected_username})")

        if initial_state == 'following':
            return True, "already_following"

        if initial_state == 'unknown':
            _ig_diagnose(ig_page, task_id, "follow_button_not_found")
            return False, "follow_button_not_found"

        # ✅ النقر على Follow (scoped للheader)
        log(f"👆 [#{task_id}] النقر على Follow...")
        clicked = _click_follow_header_js(ig_page)

        if not clicked:
            # Fallback: Playwright locator (scoped)
            try:
                btn = ig_page.locator(
                    "main header button, header button, "
                    "main header div[role='button'], header div[role='button']"
                ).filter(
                    has_text=re.compile(r'^(Follow|Follow Back|متابعة|رد المتابعة)$', re.I)
                ).first
                if btn.count() > 0 and btn.is_visible(timeout=500):
                    btn.scroll_into_view_if_needed(timeout=2000)
                    btn.click(timeout=5000)
                    clicked = True
                    log(f"✅ [#{task_id}] Playwright click نجح")
            except Exception as exc:
                log(f"⚠️ [#{task_id}] Playwright fallback فشل: {exc}")

        if not clicked:
            _ig_diagnose(ig_page, task_id, "click_failed")
            return False, "click_failed"

        # ✅ التحقق من التأكيد (20s)
        log(f"⏳ [#{task_id}] انتظار التأكيد...")
        deadline = time.time() + FOLLOW_CONFIRM_TIMEOUT
        last_state = None
        while time.time() < deadline:
            state = _check_follow_state_js(ig_page)
            if state == 'following':
                return True, "followed_verified"
            if state != last_state:
                log(f"📊 [#{task_id}] الحالة الآن: {state}")
                last_state = state
            ig_page.wait_for_timeout(400)

        # Retry مرة واحدة
        log(f"🔄 [#{task_id}] retry follow click")
        try:
            if _click_follow_header_js(ig_page):
                ig_page.wait_for_timeout(4000)
                final_state = _check_follow_state_js(ig_page)
                if final_state == 'following':
                    return True, "followed_after_retry"
        except Exception:
            pass

        _ig_diagnose(ig_page, task_id, "follow_not_confirmed")
        return False, "follow_not_confirmed"
    except Exception as exc:
        _ig_diagnose(ig_page, task_id, f"ig_follow_error:{type(exc).__name__}")
        return False, f"ig_follow_error: {type(exc).__name__}"


# ═══════════════════════════════════════════════════════════════
# ✅ LIKE — مُحسَّن
# ═══════════════════════════════════════════════════════════════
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

                const unlikeLabels = ['Unlike', 'إلغاء الإعجاب', 'إلغاء الاعجاب'];
                for (const label of unlikeLabels) {
                    const els = container.querySelectorAll(`[aria-label="${label}"], svg[aria-label="${label}"]`);
                    for (const el of els) {
                        const r = el.getBoundingClientRect();
                        if (r.width > 0 && r.height > 0) return 'liked';
                    }
                }
                const likeLabels = ['Like', 'إعجاب'];
                for (const label of likeLabels) {
                    const els = container.querySelectorAll(`[aria-label="${label}"], svg[aria-label="${label}"]`);
                    for (const el of els) {
                        const r = el.getBoundingClientRect();
                        if (r.width > 0 && r.height > 0) return 'unliked';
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

                const likeLabels = ['Like', 'إعجاب'];
                for (const label of likeLabels) {
                    const svgs = container.querySelectorAll(`svg[aria-label="${label}"]`);
                    for (const svg of svgs) {
                        const r = svg.getBoundingClientRect();
                        if (r.width === 0 || r.height === 0) continue;
                        let btn = svg.closest('button, div[role="button"], [role="button"]');
                        if (!btn) btn = svg.parentElement;
                        if (!btn) continue;
                        try {
                            btn.scrollIntoView({block: 'center'});
                            const rect = btn.getBoundingClientRect();
                            const x = rect.left + rect.width / 2;
                            const y = rect.top + rect.height / 2;
                            const opts = {bubbles: true, cancelable: true, view: window, clientX: x, clientY: y};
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

        ig_page.wait_for_timeout(2400)
        dismiss_ig_popups(ig_page)
        ig_page.wait_for_timeout(1000)

        health = _ig_page_health_check(ig_page, task_id)
        if health:
            _ig_diagnose(ig_page, task_id, health)
            return False, health

        state = _get_main_post_like_state(ig_page)
        log(f"📊 [#{task_id}] حالة الإعجاب الأولية: {state}")

        if state == 'liked':
            return True, "already_liked"

        if state in ('unknown', 'no_container'):
            try:
                has_unlike = ig_page.locator(
                    "svg[aria-label='Unlike'], svg[aria-label='إلغاء الإعجاب']"
                ).count() > 0
                has_like = ig_page.locator(
                    "svg[aria-label='Like'], svg[aria-label='إعجاب']"
                ).count() > 0
                if has_unlike and not has_like:
                    return True, "already_liked_fallback"
                if has_like:
                    state = 'unliked'
                else:
                    _ig_diagnose(ig_page, task_id, f"like_not_found (state={state})")
                    return False, f"like_button_not_found (state={state})"
            except Exception as e:
                _ig_diagnose(ig_page, task_id, f"like_state_{state}:{e}")
                return False, f"like_button_not_found (state={state})"

        log(f"👆 [#{task_id}] النقر على Like...")
        clicked = _click_main_post_like(ig_page)

        if not clicked:
            log(f"🔄 [#{task_id}] JS فشل - Playwright fallback")
            try:
                for sel in [
                    "article svg[aria-label='Like']",
                    "main svg[aria-label='Like']",
                    "svg[aria-label='Like']",
                ]:
                    loc = ig_page.locator(sel).first
                    if loc.count() > 0 and loc.is_visible(timeout=500):
                        parent = loc.locator(
                            "xpath=ancestor::button[1] | ancestor::*[@role='button'][1]"
                        ).first
                        if parent.count() > 0 and parent.is_visible():
                            parent.scroll_into_view_if_needed(timeout=2000)
                            parent.click(timeout=5000)
                        else:
                            loc.scroll_into_view_if_needed(timeout=2000)
                            loc.click(timeout=5000)
                        clicked = True
                        log(f"✅ [#{task_id}] Playwright click نجح")
                        break
            except Exception as exc:
                log(f"⚠️ [#{task_id}] Playwright فشل: {exc}")

        if not clicked:
            _ig_diagnose(ig_page, task_id, "click_failed")
            return False, "click_failed"

        log(f"⏳ [#{task_id}] انتظار التأكيد...")
        deadline = time.time() + LIKE_CONFIRM_TIMEOUT
        last_state = None
        while time.time() < deadline:
            current = _get_main_post_like_state(ig_page)
            if current == 'liked':
                return True, "liked_verified"
            if current != last_state:
                log(f"📊 [#{task_id}] الحالة الآن: {current}")
                last_state = current
            ig_page.wait_for_timeout(400)

        # Retry
        log(f"🔄 [#{task_id}] retry like click")
        try:
            if _click_main_post_like(ig_page):
                ig_page.wait_for_timeout(3000)
                if _get_main_post_like_state(ig_page) == 'liked':
                    return True, "liked_after_retry"
        except Exception:
            pass

        final = _get_main_post_like_state(ig_page)
        _ig_diagnose(ig_page, task_id, f"like_not_confirmed (state={final})")
        return False, f"like_not_confirmed (state={final})"
    except Exception as exc:
        _ig_diagnose(ig_page, task_id, f"ig_like_error:{type(exc).__name__}")
        return False, f"ig_like_error: {type(exc).__name__}"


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
        if not raw:
            return None
        return json.loads(raw)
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


def dump_cab_diagnostics(cab, label=""):
    if not isinstance(cab, dict):
        log(f"🔬 [{label}] cab-data غير dict")
        return
    page = cab.get("page", {}) if isinstance(cab.get("page"), dict) else {}
    state = page.get("state", "?")
    cooldown = page.get("cooldown_sec", "?")
    used = page.get("used", [])
    today = page.get("today", {})
    log(f"🔬 [{label}] state={state} cooldown={cooldown}s used={used} today={today}")
    rows = extract_rows(cab)
    if rows:
        breakdown = {}
        for r in rows:
            k = f"{r.get('platform')}:{r.get('action')}"
            breakdown[k] = breakdown.get(k, 0) + 1
        log(f"🔬 [{label}] rows={len(rows)} breakdown={breakdown}")
    with stats_lock:
        STATS["last_cab_dump"] = {
            "state": state, "cooldown": cooldown, "used": used,
            "today": today, "rows_count": len(rows),
        }
        STATS["last_cab_dump_at"] = time.strftime("%Y-%m-%d %H:%M:%S")


def open_pr_tasks(pr_page, wait_for_rows=True, max_seconds=20):
    try:
        pr_page.goto(PR_TASKS_URL, wait_until="domcontentloaded", timeout=45000)
        deadline = time.time() + max_seconds
        last_cab = None
        while time.time() < deadline:
            cab = read_cab_data(pr_page)
            if cab and isinstance(cab, dict):
                last_cab = cab
                if wait_for_rows and not extract_rows(cab):
                    pass
                else:
                    break
            pr_page.wait_for_timeout(1000)

        if not last_cab:
            log("⚠️ cab-data لم يظهر")
            return None

        frame = last_cab.get("frame") if isinstance(last_cab.get("frame"), dict) else {}
        if frame.get("ok") is False:
            log("❌ جلسة PR.SOCIAL غير صالحة")
            set_stat("pr_logged_in", False)
            return None

        user = (frame.get("user") or {}).get("username") or "unknown"
        log(f"✅ جلسة PR.SOCIAL نشطة: {user}")
        set_stat("pr_logged_in", True)
        return last_cab
    except Exception as exc:
        log(f"⚠️ خطأ فتح صفحة المهام: {type(exc).__name__}: {str(exc)[:140]}")
        return None


def page_has_break_message(pr_page):
    break_phrases = (
        "استراحة", "خذ استراحة", "راحة", "انتظار",
        "لا توجد مهام", "no tasks", "take a break", "break",
        "limit reached", "الحد المسموح", "مهامك اليومية",
    )
    try:
        body_txt = (pr_page.locator("body").inner_text(timeout=1500) or "").lower()
        return any(phrase in body_txt for phrase in break_phrases)
    except Exception:
        return False


STUCK_PHRASES = (
    "قيد التنفيذ",
    "لديك مهمة أخرى قيد التنفيذ",
    "مهمة قيد التنفيذ",
)


def _is_task_stuck(pr_page):
    try:
        body = pr_page.locator("body").inner_text(timeout=1500) or ""
    except Exception:
        return False
    return any(phrase in body for phrase in STUCK_PHRASES)


def resolve_stuck_task(pr_page):
    if not _is_task_stuck(pr_page):
        return False

    log("⚠️ مهمة معلقة مكتشفة — محاولة إغلاقها")

    opened = _click_if_visible(pr_page, [
        "button:has-text('فتح تلك المهمة')",
        "button:has-text('مواصلة')",
        "a:has-text('فتح تلك المهمة')",
        "button:has-text('Open that task')",
    ], timeout_ms=3000)

    if opened:
        log("📂 فُتحت المهمة المعلقة")
        pr_page.wait_for_timeout(2000)

    checked = _click_if_visible(pr_page, [
        "button:has-text('التحقق من متابعتي')",
        "button:has-text('التحقق من الإعجاب')",
        "button:has-text('التحقق')",
        "button:has-text('تحقق')",
        "[data-go='check']",
        "[data-go='verify']",
        "button.act",
    ], timeout_ms=3000)

    if checked:
        log("🔘 ضغط تحقق — انتظار النتيجة...")
        pr_page.wait_for_timeout(4000)
        inc_stat("tasks_stuck_resolved")
        if not _is_task_stuck(pr_page):
            log("✅ المهمة المعلقة حُلّت بالتحقق")
            return True

    log("⚠️ محاولة إلغاء المهمة")
    cancelled = _click_if_visible(pr_page, [
        "button:has-text('إلغاء المهمة')",
        "a:has-text('إلغاء المهمة')",
        "button:has-text('الرابط لا يعمل')",
        "a:has-text('الرابط لا يعمل')",
        "button:has-text('Cancel task')",
    ], timeout_ms=3000)

    if cancelled:
        pr_page.wait_for_timeout(1500)
        _click_if_visible(pr_page, [
            "button:has-text('تأكيد')",
            "button:has-text('نعم')",
            "button:has-text('حسناً')",
            "button:has-text('Confirm')",
        ], timeout_ms=2000)
        pr_page.wait_for_timeout(1500)
        log("🚫 تم إلغاء المهمة")
        inc_stat("tasks_stuck_resolved")
        return True

    _click_if_visible(pr_page, [
        "[role='dialog'] button[aria-label='Close']",
        "button[aria-label='إغلاق']",
        "button[aria-label='Close']",
    ], timeout_ms=2000)

    log("⚠️ reload قسري")
    try:
        pr_page.reload(wait_until="domcontentloaded", timeout=25000)
        pr_page.wait_for_timeout(3000)
    except Exception:
        pass
    return True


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
            if loc.count() > 0 and loc.is_visible(timeout=600):
                loc.click(timeout=timeout_ms)
                return True
        except Exception:
            continue
    return False


def _verify_button_visible(page):
    selectors = [
        "[data-go='check']", "[data-go='verify']",
        "[data-go='do-check']", "[data-go='do-verify']",
        "button[data-go*='check']", "button[data-go*='verif']",
        "a[data-go*='check']", "a[data-go*='verif']",
        "button:has-text('التحقق من متابعتي')",
        "button:has-text('التحقق من الإعجاب')",
        "a:has-text('التحقق من متابعتي')",
        "a:has-text('التحقق')",
        "div[role='button']:has-text('التحقق')",
        "button:has-text('التحقق')",
        "button:has-text('تحقق')",
        "button:has-text('Check')",
        "button:has-text('Verify')",
        "button.act", "a.act",
    ]
    for sel in selectors:
        try:
            loc = page.locator(sel).first
            if loc.count() > 0 and loc.is_visible(timeout=250):
                return True
        except Exception:
            pass
    return False


def _has_ig_link_on_page(page):
    """فحص وجود رابط Instagram (do-open)"""
    try:
        loc = page.locator(
            "a.qb[data-go='do-open'], a[data-go='do-open'], "
            "a[href*='instagram.com/p/'], a[href*='instagram.com/reel/'], "
            "a[href*='instagram.com/tv/']"
        ).first
        return loc.count() > 0
    except Exception:
        return False


def _has_target_on_page(page, target):
    """فحص هل @username ظاهر في الصفحة"""
    if not target:
        return False
    try:
        body = page.locator("main, .content, .tasks, #cab, [role='dialog']").first.inner_text(timeout=1000) or ""
        return target in body or target.lstrip("@") in body
    except Exception:
        return False


def get_site_wait_seconds(cab, pr_page, default_sec=0):
    try:
        if isinstance(cab, dict):
            for container_key in ("page", "settings", "config", "frame"):
                sub = cab.get(container_key)
                if isinstance(sub, dict):
                    for k in ("cooldown_sec", "cooldown", "wait", "wait_seconds",
                              "delay", "timer", "interval", "check_delay"):
                        val = sub.get(k)
                        if isinstance(val, (int, float)) and val >= 0:
                            return float(val)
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
        return False
    except Exception:
        return False


def _is_task_in_panel(pr_page, target):
    try:
        if target:
            body_text = pr_page.locator("main, .content, .tasks, #cab").first.inner_text(timeout=800) or ""
            if target in body_text:
                return True
        for sel in [
            "button.btn-p[data-go='start']", "[data-go='start']",
            "[data-go='next']",
            "[data-go='verify']", "[data-go='check']",
            "button:has-text('المهمة التالية')",
        ]:
            try:
                loc = pr_page.locator(sel).first
                if loc.count() > 0 and loc.is_visible(timeout=200):
                    return True
            except Exception:
                continue
        return False
    except Exception:
        return False


# ═══════════════════════════════════════════════════════════════
# ✅ CORE: إزالة auto-complete skip — تنفيذ Instagram دائماً
# ═══════════════════════════════════════════════════════════════
def click_task_action_and_verify(pr_page, browser, ig_cookies, row, site_wait_sec=0.0):
    task_id = row.get("id")
    action = str(row.get("action") or "").lower()
    target = str(row.get("target") or "").strip()
    now = time.time()

    if task_id in completed_task_ids:
        log(f"⏭️ تخطي #{task_id} (نُفذت)")
        return None

    attempts = task_attempts.get(task_id, 0)
    if attempts >= MAX_ATTEMPTS_PER_TASK:
        log(f"⏭️ تخطي #{task_id} نهائياً ({attempts} محاولات)")
        completed_task_ids.add(task_id)
        return None

    if task_id in recently_attempted:
        elapsed = now - recently_attempted[task_id]
        if elapsed < RETRY_COOLDOWN_SEC:
            log(f"⏭️ تخطي #{task_id} (حاولنا منذ {int(elapsed)}s)")
            return None

    if task_id in missing_rows:
        elapsed = now - missing_rows[task_id]
        if elapsed < MISSING_ROW_COOLDOWN_SEC:
            log(f"⏭️ تخطي #{task_id} (صف مفقود منذ {int(elapsed)}s)")
            return None

    row_exists = _row_exists(pr_page, task_id, target)
    in_panel = _is_task_in_panel(pr_page, target)

    if not row_exists and not in_panel:
        log(f"⏭️ صف #{task_id} غير موجود (مسحوب)")
        missing_rows[task_id] = now
        recently_attempted[task_id] = now
        return None

    recently_attempted[task_id] = now
    task_attempts[task_id] = attempts + 1
    log(f"▶️ بدء #{task_id} | {action} | {target or '(بدون target)'} (محاولة {attempts+1}/{MAX_ATTEMPTS_PER_TASK})")

    if site_wait_sec > 0:
        log(f"⏱️ cooldown {site_wait_sec:g}s")
        pr_page.wait_for_timeout(int(site_wait_sec * 1000))

    # اختيار الصف
    if row_exists:
        row_btn = pr_page.locator(
            f"button.trow[data-row='{task_id}'], [data-row='{task_id}'], "
            f"[data-id='{task_id}'], [data-task-id='{task_id}']"
        ).first
        if row_btn.count() == 0 and target:
            row_btn = pr_page.locator("button.trow").filter(has_text=target).first
        if row_btn.count() > 0:
            try:
                if row_btn.is_visible(timeout=800):
                    row_btn.click(timeout=4000)
                    pr_page.wait_for_timeout(500)
            except Exception:
                pass

    started = _click_if_visible(pr_page, [
        "button.btn-p[data-go='start']",
        "[data-go='start']",
        "button:has-text('بدء')",
        "a:has-text('بدء')",
        "button:has-text('Start')",
    ])
    if started:
        log(f"✅ بدء #{task_id}")

    # ✅ انتظار تحميل modal كاملاً (3.5s افتراضي)
    log(f"⏳ انتظار تحميل modal {MODAL_LOAD_WAIT_MS}ms...")
    pr_page.wait_for_timeout(MODAL_LOAD_WAIT_MS)

    # ═══════════════════════════════════════════════════════════
    # ✅ الإصلاح الجوهري: لا نتخطى Instagram بناءً على "next"
    # نفحص:
    #   - verify button (أقوى إشارة على وجود مهمة حقيقية)
    #   - Instagram link (do-open)
    #   - target مذكور في الصفحة
    # إذا أي منها موجود → نُتابع Instagram
    # إذا لم يوجد أي منها بعد 3.5s → تخطي
    # ═══════════════════════════════════════════════════════════
    has_verify = _verify_button_visible(pr_page)
    has_ig_link = _has_ig_link_on_page(pr_page)
    has_target_on_page = _has_target_on_page(pr_page, target) if target else False

    modal_info = f"verify={has_verify} ig_link={has_ig_link} target_on_page={has_target_on_page}"
    log(f"📊 [#{task_id}] فحص modal: {modal_info}")

    # تحديد target والمتابعة
    resolved_target = target

    if action == "follow":
        if not target.startswith("@"):
            log(f"⏭️ هدف غير صالح: '{target}' - تخطي")
            _click_if_visible(pr_page, [
                "button.btn-p[data-go='next']", "[data-go='next']",
                "button:has-text('المهمة التالية')",
            ])
            return None
        resolved_target = target

    elif action == "like":
        qb_link = None
        for attempt in range(3):
            qb_link = pr_page.locator(
                "a.qb[data-go='do-open'], a[data-go='do-open']"
            ).first
            if qb_link.count() > 0:
                break
            # Fallback: أي رابط Instagram بوست
            qb_link = pr_page.locator(
                "a[href*='instagram.com/p/'], "
                "a[href*='instagram.com/reel/'], "
                "a[href*='instagram.com/tv/']"
            ).first
            if qb_link.count() > 0:
                break
            pr_page.wait_for_timeout(800)

        if not qb_link or qb_link.count() == 0:
            # قبل التخطي — نحاول مرة أخيرة
            if has_verify or has_target_on_page:
                log(f"⚠️ [#{task_id}] do-open غير موجود لكن verify/target ظاهر — انتظار أطول")
                pr_page.wait_for_timeout(2000)
                qb_link = pr_page.locator(
                    "a.qb[data-go='do-open'], a[data-go='do-open'], "
                    "a[href*='instagram.com/p/'], a[href*='instagram.com/reel/']"
                ).first

        if not qb_link or qb_link.count() == 0:
            log(f"⏭️ لا رابط بوست لـ #{task_id} - تخطي")
            inc_stat("tasks_skipped")
            missing_rows[task_id] = time.time()
            _click_if_visible(pr_page, [
                "button.btn-p[data-go='next']", "[data-go='next']",
                "button:has-text('المهمة التالية')",
            ])
            return None

        href_val = (qb_link.get_attribute("href") or "").strip()
        if not href_val or not any(p in href_val for p in ("/p/", "/reel/", "/tv/")):
            log(f"⏭️ رابط غير صالح: '{href_val[:80]}' - تخطي")
            inc_stat("tasks_skipped")
            missing_rows[task_id] = time.time()
            _click_if_visible(pr_page, [
                "button.btn-p[data-go='next']", "[data-go='next']",
                "button:has-text('المهمة التالية')",
            ])
            return None

        resolved_target = href_val
        log(f"🔗 رابط البوست: {resolved_target}")

    else:
        log(f"⏭️ action غير مدعوم: {action}")
        return None

    # ═══════════════════════════════════════════════════════════
    # ✅ تنفيذ Instagram — دائماً (لا auto-complete skip)
    # ═══════════════════════════════════════════════════════════
    if not (has_verify or has_ig_link or has_target_on_page):
        # لم نجد أي دليل على مهمة حقيقية
        log(f"⚠️ [#{task_id}] لا دليل على مهمة حقيقية (لا verify ولا IG link ولا target) — تخطي")
        inc_stat("tasks_no_verify_button")
        missing_rows[task_id] = time.time()
        _click_if_visible(pr_page, [
            "button.btn-p[data-go='next']", "[data-go='next']",
            "button:has-text('المهمة التالية')",
        ])
        return None

    ig_ctx = None
    ig_page = None
    ok = False
    reason = "unknown"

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
            ok, reason = perform_ig_follow(ig_page, resolved_target, task_id=task_id)
        elif action == "like":
            ok, reason = perform_ig_like(ig_page, resolved_target, task_id=task_id)
    finally:
        _close_temp_ig(ig_ctx, ig_page)

    log(f"🔒 إغلاق تبويب IG لـ #{task_id} | النتيجة: {'نجاح' if ok else 'فشل'} ({reason})")

    # ═══════════════════════════════════════════════════════════
    # عند الفشل: التحقق أولاً — لكن بحذر
    # ═══════════════════════════════════════════════════════════
    if not ok:
        log(f"❌ فشل IG #{task_id}: {reason}")

        # حالات خاصة: URL mismatch أو challenge → لا نثق بـ PR.SOCIAL
        if reason.startswith("url_mismatch") or reason in ("ig_challenge", "ig_captcha", "ig_suspended"):
            log(f"🚫 خطأ خطير ({reason}) — إلغاء المهمة، لا نثق بـ PR.SOCIAL")
            _click_if_visible(pr_page, [
                "button:has-text('إلغاء المهمة')",
                "a:has-text('إلغاء المهمة')",
                "button:has-text('الرابط لا يعمل')",
            ], timeout_ms=3000)
            pr_page.wait_for_timeout(1500)
            _click_if_visible(pr_page, [
                "button:has-text('تأكيد')",
                "button:has-text('نعم')",
                "button:has-text('Confirm')",
            ], timeout_ms=2000)
            _click_if_visible(pr_page, [
                "button.btn-p[data-go='next']", "[data-go='next']",
            ])
            return False

        # حالات أخرى: نثق بـ PR.SOCIAL (قد يكون IG lagged)
        log(f"🔄 محاولة التحقق رغم فشل IG...")
        verified = _click_if_visible(pr_page, [
            "button:has-text('التحقق من متابعتي')",
            "button:has-text('التحقق من الإعجاب')",
            "button:has-text('التحقق')",
            "button:has-text('تحقق')",
            "[data-go='check']",
            "[data-go='verify']",
            "button.act",
        ], timeout_ms=3000)

        if verified:
            log(f"🔘 ضغط تحقق بعد الفشل #{task_id}")
            pr_page.wait_for_timeout(4000)
            if not _is_task_stuck(pr_page):
                log(f"⚠️ PR.SOCIAL قبل التحقق رغم فشل IG — قد يكون IG lagged")
                inc_stat("tasks_verified_after_fail")
                completed_task_ids.add(task_id)
                _click_if_visible(pr_page, [
                    "button.btn-p[data-go='next']", "[data-go='next']",
                    "button:has-text('المهمة التالية')",
                ])
                return True

        # إلغاء
        log(f"🚫 إلغاء المهمة #{task_id}")
        cancelled = _click_if_visible(pr_page, [
            "button:has-text('إلغاء المهمة')",
            "a:has-text('إلغاء المهمة')",
            "button:has-text('الرابط لا يعمل')",
        ], timeout_ms=3000)

        if cancelled:
            pr_page.wait_for_timeout(1500)
            _click_if_visible(pr_page, [
                "button:has-text('تأكيد')",
                "button:has-text('نعم')",
                "button:has-text('Confirm')",
            ], timeout_ms=2000)
            pr_page.wait_for_timeout(1500)

        _click_if_visible(pr_page, [
            "button.btn-p[data-go='next']", "[data-go='next']",
        ])
        return False

    # ═══════════════════════════════════════════════════════════
    # النجاح: التحقق + التالي
    # ═══════════════════════════════════════════════════════════
    log(f"✅ IG أكد ({reason})؛ الضغط على التحقق...")

    checked = _click_if_visible(pr_page, [
        "[data-go='check']", "[data-go='verify']",
        "[data-go='do-check']", "[data-go='do-verify']",
        "button:has-text('التحقق من متابعتي')",
        "button:has-text('التحقق من الإعجاب')",
        "button:has-text('التحقق')",
        "button:has-text('تحقق')",
        "button:has-text('Check')",
        "button:has-text('Verify')",
        "button.act",
    ], timeout_ms=3000)

    if checked:
        log(f"🔘 تحقق #{task_id}")
        pr_page.wait_for_timeout(2000)

    next_clicked = _click_if_visible(pr_page, [
        "button.btn-p[data-go='next']", "[data-go='next']",
        "button:has-text('المهمة التالية')",
    ])
    if next_clicked:
        log(f"⏭️ التالي بعد #{task_id}")

    if checked or next_clicked:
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
        log("🛑 يجب ضبط PR_COOKIES_JSON و IG_COOKIES_JSON")
        return

    consecutive_empty = 0
    last_reload_time = 0
    last_today_sum = 0.0
    last_today_tasks = 0
    completed_since_check = 0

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

                while True:
                    # فحص المهام المعلقة
                    if _is_task_stuck(pr_page):
                        log("🔍 مهمة معلقة — محاولة حلها")
                        resolve_stuck_task(pr_page)
                        cab = open_pr_tasks(pr_page, wait_for_rows=True, max_seconds=15)
                        if cab:
                            last_reload_time = time.time()
                        continue

                    cab = read_cab_data(pr_page)
                    need_reload = (
                        not cab
                        or not extract_rows(cab)
                        or (time.time() - last_reload_time) > 300
                    )

                    if need_reload:
                        fresh_cab = open_pr_tasks(pr_page, wait_for_rows=True, max_seconds=20)
                        if fresh_cab:
                            cab = fresh_cab
                            last_reload_time = time.time()

                    if not cab:
                        log("⚠️ لا cab-data")
                        time.sleep(15)
                        continue

                    page_data = cab.get("page", {}) if isinstance(cab.get("page"), dict) else {}
                    state = page_data.get("state", "")

                    today = page_data.get("today", {}) if isinstance(page_data.get("today"), dict) else {}
                    current_sum = today.get("sum", 0) if isinstance(today.get("sum"), (int, float)) else 0
                    current_tasks = today.get("tasks", 0) if isinstance(today.get("tasks"), (int, float)) else 0

                    with stats_lock:
                        STATS["today_sum"] = current_sum
                        STATS["today_tasks"] = current_tasks

                    if current_sum > last_today_sum or current_tasks > last_today_tasks:
                        delta_t = current_tasks - last_today_tasks
                        if last_today_tasks > 0 or last_today_sum > 0:
                            log(f"💰 تقدم: ${current_sum:.4f} / {current_tasks} مهمة (+{delta_t})")
                        last_today_sum = current_sum
                        last_today_tasks = current_tasks
                        completed_since_check = 0
                    elif completed_since_check > 0:
                        with stats_lock:
                            STATS["uncredited_warning"] += 1
                        log(f"⚠️ {completed_since_check} مهمة لم تُسجل (ربما معلقة)")
                        completed_since_check = 0
                        if _is_task_stuck(pr_page):
                            log("🔍 مهمة معلقة بعد التحذير")
                            resolve_stuck_task(pr_page)
                            continue

                    if state and state not in ("ok", "idle", ""):
                        log(f"🚫 state={state} - انتظار {RATE_LIMIT_WAIT_SEC}s")
                        dump_cab_diagnostics(cab, "rate_limit")
                        time.sleep(RATE_LIMIT_WAIT_SEC)
                        continue

                    if page_has_break_message(pr_page):
                        log(f"☕ استراحة؛ انتظار {LOOP_IDLE_SECONDS}s")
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
                        if consecutive_empty == 1:
                            dump_cab_diagnostics(cab, "empty")
                        log(f"☕ لا مهام IG ({consecutive_empty})؛ انتظار {LOOP_IDLE_SECONDS}s")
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
                    log(f"📋 مهام IG: {len(ig_rows)} من إجمالي {len(rows)} | {breakdown}")

                    unsupported = {
                        k: v for k, v in breakdown.items()
                        if k not in ("instagram:follow", "instagram:like")
                    }
                    if unsupported:
                        log(f"📊 مهام غير مدعومة: {unsupported}")
                        with stats_lock:
                            STATS["unsupported_tasks"] = unsupported

                    processed = 0
                    consecutive_skips = 0

                    while processed < MAX_TASKS_PER_CYCLE:
                        if _is_task_stuck(pr_page):
                            log("🔍 مهمة معلقة قبل مهمة جديدة")
                            resolve_stuck_task(pr_page)
                            pr_page.wait_for_timeout(1500)
                            break

                        if page_has_break_message(pr_page):
                            log("☕ استراحة")
                            break

                        fresh_cab = read_cab_data(pr_page)
                        if not fresh_cab:
                            log("⚠️ cab-data اختفت")
                            break

                        fresh_rows = extract_rows(fresh_cab)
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
                                if time.time() - recently_attempted[tid] < RETRY_COOLDOWN_SEC:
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
                            log(f"⏸️ كل المهام ({len(fresh_ig)}) حاولناها")
                            break

                        site_wait_sec = get_site_wait_seconds(fresh_cab, pr_page, default_sec=0.0)

                        result = click_task_action_and_verify(
                            pr_page, browser, ig_cookies, next_row,
                            site_wait_sec=site_wait_sec,
                        )

                        if result is None:
                            inc_stat("tasks_skipped")
                            consecutive_skips += 1
                            if consecutive_skips >= 3:
                                log(f"⏸️ {consecutive_skips} تخطيات - reload")
                                reload_cab = open_pr_tasks(pr_page, wait_for_rows=True, max_seconds=15)
                                if reload_cab:
                                    cab = reload_cab
                                    last_reload_time = time.time()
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
                            pr_page.wait_for_timeout(1000)
                            if _is_task_stuck(pr_page):
                                log("🔍 مهمة معلقة بعد الفشل")
                                resolve_stuck_task(pr_page)
                                break

                        processed += 1

                    s = get_stats()
                    log(f"📊 الدورة: {processed} مهمة | مكتمل={s['tasks_completed']} فشل={s['tasks_failed']} تخطي={s['tasks_skipped']} معلقة={s['tasks_stuck_resolved']} تحقق_بعد_فشل={s['tasks_verified_after_fail']} url_mismatch={s['tasks_url_mismatch']}")

                    if not page_has_break_message(pr_page):
                        fresh_cab = open_pr_tasks(pr_page, wait_for_rows=True, max_seconds=10)
                        if fresh_cab:
                            cab = fresh_cab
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
            log(f"❌ خطأ: {type(exc).__name__}: {str(exc)[:220]}")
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
        "ok": True,
        "status": s.get("status"),
        "pr_logged_in": s.get("pr_logged_in"),
        "ig_logged_in": s.get("ig_logged_in"),
        "tasks_completed": s.get("tasks_completed"),
        "tasks_failed": s.get("tasks_failed"),
        "tasks_skipped": s.get("tasks_skipped"),
        "tasks_no_verify_button": s.get("tasks_no_verify_button"),
        "tasks_stuck_resolved": s.get("tasks_stuck_resolved"),
        "tasks_verified_after_fail": s.get("tasks_verified_after_fail"),
        "tasks_url_mismatch": s.get("tasks_url_mismatch"),
        "today_sum": s.get("today_sum"),
        "today_tasks": s.get("today_tasks"),
        "unsupported_tasks": s.get("unsupported_tasks"),
    })


@app.route("/debug")
def debug():
    s = get_stats()
    return jsonify({
        "last_cab_dump": s.get("last_cab_dump"),
        "last_cab_dump_at": s.get("last_cab_dump_at"),
        "last_log": s.get("last_log"),
        "recently_attempted_count": len(recently_attempted),
        "missing_rows_count": len(missing_rows),
        "completed_task_ids_count": len(completed_task_ids),
        "today_sum": s.get("today_sum"),
        "today_tasks": s.get("today_tasks"),
        "uncredited_warning": s.get("uncredited_warning"),
        "unsupported_tasks": s.get("unsupported_tasks"),
    })


if __name__ == "__main__":
    app.run(
        host="0.0.0.0",
        port=int(os.getenv("PORT", "10000")),
        debug=False,
        threaded=True,
    )
