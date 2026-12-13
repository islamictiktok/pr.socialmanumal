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
DEFAULT_COOLDOWN = max(5, int(os.getenv("DEFAULT_COOLDOWN", "8")))
BLOCK_HEAVY_MEDIA = os.getenv("BLOCK_HEAVY_MEDIA", "false").strip().lower() in ("1", "true", "yes")

RETRY_COOLDOWN_SEC = max(60, int(os.getenv("RETRY_COOLDOWN_SEC", "120")))
MISSING_ROW_COOLDOWN_SEC = max(120, int(os.getenv("MISSING_ROW_COOLDOWN_SEC", "600")))
RATE_LIMIT_WAIT_SEC = max(60, int(os.getenv("RATE_LIMIT_WAIT_SEC", "300")))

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
    "last_log": "Initializing...",
    "started_at": None,
    "last_cab_dump": None,
    "last_cab_dump_at": None,
    "today_sum": 0,
    "today_tasks": 0,
    "uncredited_warning": 0,
}

stats_lock = threading.RLock()
worker_lock = threading.Lock()
worker_started = False

recently_attempted = {}
missing_rows = {}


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
            if loc.count() > 0 and loc.is_visible(timeout=600):
                loc.click(timeout=1500)
                ig_page.wait_for_timeout(300)
        except Exception:
            pass


# ============================================================
# Instagram Actions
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


def _get_main_post_like_state(ig_page):
    try:
        return ig_page.evaluate(r"""
            () => {
                let container = document.querySelector('article');
                if (!container) {
                    const sections = document.querySelectorAll('section');
                    for (const s of sections) {
                        const rect = s.getBoundingClientRect();
                        if (rect.width > 200 && rect.height > 200) { container = s; break; }
                    }
                }
                if (!container) return 'no_container';
                const unlikes = container.querySelectorAll(
                    "svg[aria-label='Unlike'], svg[aria-label='إلغاء الإعجاب']"
                );
                for (const el of unlikes) {
                    const r = el.getBoundingClientRect();
                    if (r.width > 0 && r.height > 0) return 'liked';
                }
                const likes = container.querySelectorAll(
                    "svg[aria-label='Like'], svg[aria-label='إعجاب']"
                );
                for (const el of likes) {
                    const r = el.getBoundingClientRect();
                    if (r.width > 0 && r.height > 0) return 'unliked';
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
                let container = document.querySelector('article');
                if (!container) {
                    const sections = document.querySelectorAll('section');
                    for (const s of sections) {
                        const r = s.getBoundingClientRect();
                        if (r.width > 200 && r.height > 200) { container = s; break; }
                    }
                }
                if (!container) return false;
                const likes = container.querySelectorAll(
                    "svg[aria-label='Like'], svg[aria-label='إعجاب']"
                );
                for (const svg of likes) {
                    const r = svg.getBoundingClientRect();
                    if (r.width === 0 || r.height === 0) continue;
                    let btn = svg.closest("button, div[role='button'], [role='button']");
                    if (!btn) btn = svg.parentElement;
                    if (!btn) continue;
                    try { btn.scrollIntoView({block: 'center'}); btn.click(); return true; }
                    catch (e) { continue; }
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
            ig_page.wait_for_selector("article, section", timeout=10000)
        except Exception:
            pass
        ig_page.wait_for_timeout(random.randint(1800, 2500))
        dismiss_ig_popups(ig_page)

        health = _ig_page_health_check(ig_page, task_id)
        if health:
            _ig_diagnose(ig_page, task_id, health)
            return False, health

        state = _get_main_post_like_state(ig_page)
        log(f"📊 [#{task_id}] حالة الإعجاب: {state}")

        if state == 'liked':
            return True, "already_liked"
        if state != 'unliked':
            _ig_diagnose(ig_page, task_id, f"like_state_{state}")
            return False, f"like_button_not_found (state={state})"

        if not _click_main_post_like(ig_page):
            _ig_diagnose(ig_page, task_id, "click_failed")
            return False, "click_failed"

        deadline = time.time() + 6.0
        while time.time() < deadline:
            if _get_main_post_like_state(ig_page) == 'liked':
                return True, "liked_verified"
            ig_page.wait_for_timeout(400)

        final = _get_main_post_like_state(ig_page)
        return False, f"like_not_confirmed (state={final})"
    except Exception as exc:
        _ig_diagnose(ig_page, task_id, f"ig_like_error:{type(exc).__name__}")
        return False, f"ig_like_error: {type(exc).__name__}"


def perform_ig_follow(ig_page, target, task_id=""):
    url = extract_ig_target_url(target)
    if not url:
        return False, "invalid_target"

    try:
        ig_page.goto(url, wait_until="domcontentloaded", timeout=30000)
        try:
            ig_page.wait_for_selector("header, main, article, [role='main']", timeout=8000)
        except Exception:
            pass
        ig_page.wait_for_timeout(random.randint(1800, 2500))
        dismiss_ig_popups(ig_page)

        health = _ig_page_health_check(ig_page, task_id)
        if health:
            _ig_diagnose(ig_page, task_id, health)
            return False, health

        already_selectors = [
            "button:has-text('Following')",
            "button:has-text('Requested')",
            "button:has-text('تتابع')",
            "button:has-text('تتابَع')",
            "button:has-text('تم الطلب')",
            "button:has-text('متابَع')",
        ]
        for sel in already_selectors:
            try:
                loc = ig_page.locator(sel).first
                if loc.count() > 0 and loc.is_visible(timeout=400):
                    return True, "already_following"
            except Exception:
                continue

        clicked = False
        try:
            clicked = ig_page.evaluate(r"""
                () => {
                    const buttons = document.querySelectorAll('button, div[role="button"]');
                    const blocked = ['following', 'requested', 'unfollow',
                                     'message', 'تتابع', 'إلغاء', 'طلب', 'مراسلة'];
                    for (const btn of buttons) {
                        const text = (btn.innerText || '').trim().toLowerCase();
                        const aria = (btn.getAttribute('aria-label') || '').trim().toLowerCase();
                        const combined = text + ' ' + aria;
                        if (blocked.some(b => combined.includes(b))) continue;
                        if (!(combined.includes('follow') || combined.includes('متابعة')
                              || combined.includes('follow back'))) continue;
                        const r = btn.getBoundingClientRect();
                        if (r.width === 0 || r.height === 0) continue;
                        try { btn.scrollIntoView({block: 'center'}); btn.click(); return true; }
                        catch (e) {}
                    }
                    return false;
                }
            """)
        except Exception:
            clicked = False

        if not clicked:
            follow_selectors = [
                "button:has-text('Follow')",
                "button:has-text('متابعة')",
                "div[role='button']:has-text('Follow')",
                "div[role='button']:has-text('متابعة')",
            ]
            blocked_words = (
                "following", "requested", "unfollow", "message",
                "مراسلة", "تتابع", "إلغاء", "طلب",
            )
            for sel in follow_selectors:
                try:
                    candidates = ig_page.locator(sel)
                    for i in range(min(candidates.count(), 6)):
                        btn = candidates.nth(i)
                        try:
                            if not btn.is_visible(timeout=250):
                                continue
                            txt = (btn.inner_text(timeout=400) or "").strip().lower()
                            aria = (btn.get_attribute("aria-label") or "").strip().lower()
                            combined = f"{txt} {aria}"
                            if any(b in combined for b in blocked_words):
                                continue
                            if not any(g in combined for g in (
                                "follow", "متابعة", "follow back"
                            )):
                                continue
                            btn.scroll_into_view_if_needed(timeout=2000)
                            btn.click(timeout=5000)
                            clicked = True
                            break
                        except Exception:
                            continue
                    if clicked:
                        break
                except Exception:
                    continue

        if not clicked:
            _ig_diagnose(ig_page, task_id, "follow_button_not_found")
            return False, "follow_button_not_found"

        deadline = time.time() + 12.0
        while time.time() < deadline:
            for sel in already_selectors:
                try:
                    loc = ig_page.locator(sel).first
                    if loc.count() > 0 and loc.is_visible(timeout=300):
                        return True, "followed"
                except Exception:
                    continue
            ig_page.wait_for_timeout(400)

        return False, "follow_not_confirmed"
    except Exception as exc:
        _ig_diagnose(ig_page, task_id, f"ig_follow_error:{type(exc).__name__}")
        return False, f"ig_follow_error: {type(exc).__name__}"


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
    paths = [
        ("page", "list", "rows"),
        ("page", "rows"),
        ("list", "rows"),
        ("rows",),
    ]
    for path in paths:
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
    else:
        log(f"🔬 [{label}] rows فارغة - page keys={list(page.keys()) if isinstance(page, dict) else '?'}")

    with stats_lock:
        STATS["last_cab_dump"] = {
            "state": state,
            "cooldown": cooldown,
            "used": used,
            "today": today,
            "rows_count": len(rows),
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
                if wait_for_rows:
                    rows = extract_rows(cab)
                    if rows:
                        break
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
        body_txt = (pr_page.locator("body").inner_text(timeout=2000) or "").lower()
        return any(phrase in body_txt for phrase in break_phrases)
    except Exception:
        return False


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
            if loc.count() > 0 and loc.is_visible(timeout=800):
                loc.click(timeout=timeout_ms)
                return True
        except Exception:
            continue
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

    try:
        txt = pr_page.locator("body").inner_text(timeout=1200) or ""
        m = re.search(
            r"(?:انتظر|انتظار|wait|cooldown|بعد)\s*(\d{1,2})\s*(?:ث|s|sec)",
            txt, re.IGNORECASE,
        )
        if m:
            return float(m.group(1))
    except Exception:
        pass
    return float(default_sec)


def _row_exists(pr_page, task_id, target):
    """فحص سريع: هل الصف موجود في DOM؟"""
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
        # ✅ فحص إضافي: هل المهمة مفتوحة في اللوحة (بعد "التالي")؟
        # لو "بدء" أو "التالي" ظاهر، نحن في وضع المهمة ولسنا في القائمة
        try:
            if target:
                body_text = pr_page.locator("main, .content, .tasks, #cab").first.inner_text(timeout=800) or ""
                if target in body_text:
                    # تحقق من وجود زر بدء/التالي (يعني في وضع المهمة)
                    start_or_next = pr_page.locator(
                        "button.btn-p[data-go='start'], [data-go='start'], "
                        "button.btn-p[data-go='next'], [data-go='next']"
                    ).first
                    if start_or_next.count() > 0 and start_or_next.is_visible(timeout=300):
                        return True
        except Exception:
            pass
        return False
    except Exception:
        return False


def _is_task_in_panel(pr_page, target):
    """فحص هل المهمة معروضة في لوحة المهمة (بعد auto-advance)"""
    if not target:
        return False
    try:
        body_text = pr_page.locator("main, .content, .tasks, #cab").first.inner_text(timeout=1000) or ""
        return target in body_text
    except Exception:
        return False


# ============================================================
# Core task execution
# ============================================================
def click_task_action_and_verify(pr_page, browser, ig_cookies, row, site_wait_sec=0.0):
    """
    Returns:
        True  = success
        False = failed
        None  = skipped (not counted)
    """
    task_id = row.get("id")
    action = str(row.get("action") or "").lower()
    target = str(row.get("target") or "").strip()

    now = time.time()

    if task_id in recently_attempted:
        elapsed = now - recently_attempted[task_id]
        if elapsed < RETRY_COOLDOWN_SEC:
            log(f"⏭️ تخطي #{task_id} (حاولنا منذ {int(elapsed)}s)")
            return None

    # ✅ فحص الصف
    row_exists = _row_exists(pr_page, task_id, target)
    in_panel = _is_task_in_panel(pr_page, target) if target else False

    if not row_exists and not in_panel:
        # ═══════════════════════════════════════════════════════
        # 🔴 الإصلاح الجوهري: أضف إلى recently_attempted فوراً
        # لمنع الحلقة اللانهائية
        # ═══════════════════════════════════════════════════════
        log(f"⏭️ صف #{task_id} غير موجود (مسحوب أو stale) - تخطي")
        missing_rows[task_id] = now
        recently_attempted[task_id] = now  # ✅ هذا يمنع التكرار
        return None

    recently_attempted[task_id] = now
    log(f"▶️ بدء المهمة #{task_id} | {action} | {target}")

    # cooldown
    if site_wait_sec > 0:
        log(f"⏱️ cooldown {site_wait_sec:g}s")
        pr_page.wait_for_timeout(int(site_wait_sec * 1000))

    # اختيار الصف — إلا لو المهمة بالفعل في اللوحة
    if row_exists:
        row_btn = pr_page.locator(
            f"button.trow[data-row='{task_id}'], [data-row='{task_id}'], "
            f"[data-id='{task_id}'], [data-task-id='{task_id}']"
        ).first
        if row_btn.count() == 0 and target:
            row_btn = pr_page.locator("button.trow").filter(has_text=target).first
        if row_btn.count() == 0 and target:
            row_btn = pr_page.get_by_text(target, exact=False).first

        if row_btn.count() > 0:
            try:
                if row_btn.is_visible(timeout=1000):
                    row_btn.click(timeout=4000)
                    pr_page.wait_for_timeout(500)
            except Exception:
                pass
    else:
        log(f"ℹ️ المهمة #{task_id} بالفعل في اللوحة (auto-advanced)")

    # زر بدء
    started = _click_if_visible(
        pr_page,
        [
            "button.btn-p[data-go='start']",
            "[data-go='start']",
            "button:has-text('بدء')",
            "a:has-text('بدء')",
            "button:has-text('Start')",
        ],
    )
    if started:
        log(f"✅ بدء #{task_id}")
        pr_page.wait_for_timeout(500)

    # تحديد target
    resolved_target = target

    if action == "follow":
        if not target.startswith("@"):
            log(f"⚠️ هدف المتابعة غير صالح: '{target}'")
            _click_if_visible(pr_page, [
                "button.btn-p[data-go='next']", "[data-go='next']",
                "button:has-text('المهمة التالية')",
            ])
            return False
        resolved_target = target

    elif action == "like":
        try:
            qb_link = pr_page.locator(
                "a.qb[data-go='do-open'], a[data-go='do-open']"
            ).first
            if qb_link.count() == 0:
                log(f"⚠️ لا يوجد do-open لـ #{task_id}")
                _click_if_visible(pr_page, [
                    "button.btn-p[data-go='next']", "[data-go='next']",
                    "button:has-text('المهمة التالية')",
                ])
                return False
            href_val = (qb_link.get_attribute("href") or "").strip()
            if not href_val or not any(p in href_val for p in ("/p/", "/reel/", "/tv/")):
                log(f"⚠️ do-open غير صالح: '{href_val[:80]}'")
                _click_if_visible(pr_page, [
                    "button.btn-p[data-go='next']", "[data-go='next']",
                    "button:has-text('المهمة التالية')",
                ])
                return False
            resolved_target = href_val
            log(f"🔗 do-open: {resolved_target}")
        except Exception as exc:
            log(f"⚠️ فشل قراءة do-open: {exc}")
            return False
    else:
        log(f"⚠️ action غير مدعوم: {action} (تخطي)")
        return None

    # تنفيذ Instagram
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

    log(f"🔒 إغلاق تبويب IG لـ #{task_id}")

    if not ok:
        log(f"❌ فشل #{task_id}: {reason}")
        _click_if_visible(pr_page, [
            "button.btn-p[data-go='next']", "[data-go='next']",
            "button:has-text('المهمة التالية')",
            "a:has-text('المهمة التالية')",
        ])
        return False

    log(f"✅ IG أكد ({reason})؛ التحقق...")

    # ═══════════════════════════════════════════════════════════
    # ✅ بحث محسّن عن زر التحقق — انتظر حتى 5 ثواني
    # ═══════════════════════════════════════════════════════════
    check_selectors = [
        "[data-go='check']",
        "[data-go='verify']",
        "[data-go='do-check']",
        "[data-go='do-verify']",
        "button:has-text('التحقق من متابعتي')",
        "button:has-text('التحقق من الإعجاب')",
        "button:has-text('التحقق')",
        "button:has-text('تحقق')",
        "button:has-text('تأكيد')",
        "button:has-text('تم')",
        "button:has-text('أكملت')",
        "button:has-text('Check')",
        "button:has-text('Verify')",
        "button:has-text('Confirm')",
        "button.act",
        "a.act",
    ]

    checked = False
    check_deadline = time.time() + 5.0
    while time.time() < check_deadline:
        if _click_if_visible(pr_page, check_selectors, timeout_ms=2000):
            checked = True
            break
        # هل ظهر "التالي" قبل زر التحقق؟ (auto-verify)
        next_visible = False
        try:
            nxt = pr_page.locator("button.btn-p[data-go='next'], [data-go='next']").first
            if nxt.count() > 0 and nxt.is_visible(timeout=500):
                next_visible = True
        except Exception:
            pass
        if next_visible:
            break
        pr_page.wait_for_timeout(400)

    if checked:
        log(f"🔘 تحقق #{task_id}")
        pr_page.wait_for_timeout(2500)
    else:
        log(f"ℹ️ زر التحقق لم يظهر لـ #{task_id} (auto-verify محتمل)")

    # زر التالي
    next_clicked = _click_if_visible(pr_page, [
        "button.btn-p[data-go='next']",
        "[data-go='next']",
        "button:has-text('المهمة التالية')",
        "a:has-text('المهمة التالية')",
    ])
    if next_clicked:
        log(f"⏭️ التالي بعد #{task_id}")

    return bool(checked or next_clicked)


def launch_browser(playwright_obj):
    return playwright_obj.chromium.launch(
        headless=HEADLESS,
        args=[
            "--no-sandbox",
            "--disable-setuid-sandbox",
            "--disable-dev-shm-usage",
            "--disable-gpu",
            "--disable-extensions",
            "--mute-audio",
            "--no-first-run",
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

                # ============ الحلقة الداخلية ============
                while True:
                    cab = read_cab_data(pr_page)

                    need_reload = (
                        not cab
                        or not extract_rows(cab)
                        or (time.time() - last_reload_time) > 300
                    )

                    if need_reload:
                        log("🔄 إعادة تحميل...")
                        fresh_cab = open_pr_tasks(pr_page, wait_for_rows=True, max_seconds=20)
                        if fresh_cab:
                            cab = fresh_cab
                            last_reload_time = time.time()
                        elif not cab:
                            cab = fresh_cab

                    if not cab:
                        log("⚠️ لا cab-data - إعادة المحاولة")
                        time.sleep(15)
                        continue

                    page_data = cab.get("page", {}) if isinstance(cab.get("page"), dict) else {}
                    state = page_data.get("state", "")

                    # ═══════════════════════════════════════════════════════
                    # ✅ تتبع الرصيد — هل المهام تُسجل؟
                    # ═══════════════════════════════════════════════════════
                    today = page_data.get("today", {}) if isinstance(page_data.get("today"), dict) else {}
                    current_sum = today.get("sum", 0) if isinstance(today.get("sum"), (int, float)) else 0
                    current_tasks = today.get("tasks", 0) if isinstance(today.get("tasks"), (int, float)) else 0

                    with stats_lock:
                        STATS["today_sum"] = current_sum
                        STATS["today_tasks"] = current_tasks

                    if current_sum > last_today_sum or current_tasks > last_today_tasks:
                        delta = current_tasks - last_today_tasks
                        if last_today_tasks > 0 or last_today_sum > 0:
                            log(f"💰 تقدم مسجل: ${current_sum:.4f} / {current_tasks} مهمة (+{delta})")
                        last_today_sum = current_sum
                        last_today_tasks = current_tasks
                        completed_since_check = 0
                    elif completed_since_check > 0:
                        with stats_lock:
                            STATS["uncredited_warning"] += 1
                        log(f"⚠️ {completed_since_check} مهمة اكتملت لكن today.tasks لم يزد — قد لا يرفض PR.SOCIAL التحقق")

                    if state and state not in ("ok", "idle", ""):
                        log(f"🚫 state={state} - انتظار {RATE_LIMIT_WAIT_SEC}s")
                        dump_cab_diagnostics(cab, "rate_limit")
                        time.sleep(RATE_LIMIT_WAIT_SEC)
                        continue

                    if page_has_break_message(pr_page):
                        log(f"☕ استراحة؛ انتظار {LOOP_IDLE_SECONDS}s")
                        dump_cab_diagnostics(cab, "break")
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
                            pr_page.wait_for_timeout(3000)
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

                    processed = 0
                    consecutive_skips = 0

                    while processed < MAX_TASKS_PER_CYCLE:
                        if page_has_break_message(pr_page):
                            log("☕ استراحة وسط الدورة")
                            break

                        fresh_cab = read_cab_data(pr_page)
                        if not fresh_cab:
                            log("⚠️ cab-data اختفت — إيقاف الدورة")
                            break

                        fresh_rows = extract_rows(fresh_cab)
                        fresh_ig = [
                            r for r in fresh_rows
                            if r.get("platform") == "instagram"
                            and r.get("action") in ("follow", "like")
                        ]

                        if not fresh_ig:
                            log(f"☕ لا مهام جديدة بعد {processed} مهمة")
                            break

                        # ═══════════════════════════════════════════════════
                        # ✅ اختيار مهمة: تجاوز recently_attempted و missing_rows
                        # ═══════════════════════════════════════════════════
                        next_row = None
                        for r in fresh_ig:
                            tid = r.get("id")
                            if not tid:
                                continue
                            # تجاوز المحاولات الحديثة
                            if tid in recently_attempted:
                                if time.time() - recently_attempted[tid] < RETRY_COOLDOWN_SEC:
                                    continue
                            # تجاوز الصفوف المفقودة (cooldown أطول)
                            if tid in missing_rows:
                                if time.time() - missing_rows[tid] < MISSING_ROW_COOLDOWN_SEC:
                                    continue
                            next_row = r
                            break

                        if not next_row:
                            log(f"⏸️ كل المهام ({len(fresh_ig)}) تمت محاولتها — reload")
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
                                log(f"⏸️ {consecutive_skips} تخطيات متتالية — reload قسري")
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

                        processed += 1

                    log(f"📊 الدورة: {processed} مهمة")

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
        "today_sum": s.get("today_sum"),
        "today_tasks": s.get("today_tasks"),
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
        "today_sum": s.get("today_sum"),
        "today_tasks": s.get("today_tasks"),
        "uncredited_warning": s.get("uncredited_warning"),
    })


if __name__ == "__main__":
    app.run(
        host="0.0.0.0",
        port=int(os.getenv("PORT", "10000")),
        debug=False,
        threaded=True,
    )
