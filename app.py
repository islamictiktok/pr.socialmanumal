import json
import os
import random
import threading
import time

from flask import Flask, jsonify
from playwright.sync_api import sync_playwright, TimeoutError as PlaywrightTimeoutError

# ============================================================
# Configuration (Environment Variables)
# ============================================================
PR_BASE_URL = os.getenv("PR_BASE_URL", "https://pr.social").rstrip("/")
PR_TASKS_URL = os.getenv("PR_TASKS_URL", f"{PR_BASE_URL}/cab/tasks")

PR_COOKIES_RAW = os.getenv("PR_COOKIES_JSON", "[]")
IG_COOKIES_RAW = os.getenv("IG_COOKIES_JSON", "[]")

HEADLESS = os.getenv("HEADLESS", "true").strip().lower() not in ("0", "false", "no")
MAX_TASKS_PER_CYCLE = max(1, min(5, int(os.getenv("MAX_TASKS_PER_CYCLE", "3"))))
LOOP_IDLE_SECONDS = max(20, int(os.getenv("LOOP_IDLE_SECONDS", "60")))
DEFAULT_COOLDOWN = max(5, int(os.getenv("DEFAULT_COOLDOWN", "8")))
VERIFY_WAIT_SECONDS = max(3, int(os.getenv("VERIFY_WAIT_SECONDS", "6")))
BLOCK_HEAVY_MEDIA = os.getenv("BLOCK_HEAVY_MEDIA", "true").strip().lower() not in ("0", "false", "no")

# ============================================================
# Runtime State
# ============================================================
STATS = {
    "status": "starting",
    "pr_logged_in": False,
    "ig_logged_in": False,
    "tasks_completed": 0,
    "tasks_failed": 0,
    "last_log": "Initializing...",
    "started_at": None,
}

stats_lock = threading.RLock()
worker_lock = threading.Lock()
worker_started = False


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
# Cookie Normalization Helpers
# ============================================================
def parse_cookies(raw_json, default_domain):
    """
    Accepts either:
    1) A JSON list of cookie dicts (from browser cookie exporter extensions)
    2) A JSON dict of {name: value} pairs (e.g. {"sessionid": "..."})
    """
    try:
        parsed = json.loads(raw_json or "[]")
    except Exception as exc:
        log(f"⚠️ خطأ في قراءة JSON الكوكيز ({default_domain}): {exc}")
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
# Low-RAM Context & Route Optimization
# ============================================================
def apply_low_ram_routing(context):
    """Block heavy media/fonts/analytics to keep Chromium RAM footprint low."""
    if not BLOCK_HEAVY_MEDIA:
        return

    blocked_types = {"image", "media", "font"}
    blocked_domains = (
        "google-analytics.com",
        "googletagmanager.com",
        "doubleclick.net",
        "hotjar.com",
        "clarity.ms",
        "facebook.com/tr",
        "cdninstagram.com/v/",
    )

    def _route_handler(route):
        req = route.request
        url_lower = req.url.lower()
        if req.resource_type in blocked_types or any(d in url_lower for d in blocked_domains):
            try:
                route.abort()
                return
            except Exception:
                pass
        try:
            route.continue_()
        except Exception:
            pass

    try:
        context.route("**/*", _route_handler)
    except Exception:
        pass


def dismiss_ig_popups(ig_page):
    """Dismiss common Instagram login/cookie/notification dialogs if visible."""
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
            if loc.count() > 0 and loc.is_visible(timeout=800):
                loc.click(timeout=1500)
                ig_page.wait_for_timeout(500)
        except Exception:
            pass


# ============================================================
# Instagram Browser Actions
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
            log(f"❌ جلسة إنستغرام غير صالحة أو تطلب تحقق: {ig_page.url}")
            set_stat("ig_logged_in", False)
            return False
        log("✅ جلسة إنستغرام صالحة ونشطة")
        set_stat("ig_logged_in", True)
        return True
    except Exception as exc:
        log(f"❌ تعذر فتح إنستغرام للتحقق من الجلسة: {exc}")
        set_stat("ig_logged_in", False)
        return False


def perform_ig_follow(ig_page, target):
    url = extract_ig_target_url(target)
    if not url:
        return False, "invalid_target"

    try:
        ig_page.goto(url, wait_until="domcontentloaded", timeout=35000)
        ig_page.wait_for_timeout(random.randint(2500, 4000))
        dismiss_ig_popups(ig_page)

        # Wait briefly for action controls to render
        try:
            ig_page.locator("header button, header [role='button'], main button, main [role='button']").first.wait_for(
                state="visible", timeout=7000
            )
        except Exception:
            pass

        # Check if already following / requested
        already_loc = ig_page.locator(
            "header button:has-text('Following'), header [role='button']:has-text('Following'), "
            "header button:has-text('Requested'), header [role='button']:has-text('Requested'), "
            "header button:has-text('تتابع'), header [role='button']:has-text('تتابَع'), "
            "header button:has-text('تم الطلب')"
        )
        if already_loc.count() > 0:
            return True, "already_following"

        # Broaden selector to cover both <button> and [role='button'] inside or near profile header
        follow_candidates = ig_page.locator(
            "header button, header [role='button'], main section button, main section [role='button']"
        )
        total = follow_candidates.count()
        for idx in range(min(total, 12)):
            btn = follow_candidates.nth(idx)
            try:
                if not btn.is_visible():
                    continue
                txt = (btn.inner_text(timeout=1000) or "").strip()
                aria = (btn.get_attribute("aria-label") or "").strip()
                label_combined = f"{txt} {aria}".lower()

                if any(bad in label_combined for bad in ("following", "requested", "unfollow", "تتابع", "إلغاء المتابعة", "message", "مراسلة")):
                    continue

                if any(good in label_combined for good in ("follow", "follow back", "متابعة", "رد المتابعة")):
                    btn.click(timeout=8000)
                    ig_page.wait_for_timeout(random.randint(2200, 3500))
                    return True, "followed"
            except Exception:
                continue

        return False, "follow_button_not_found"
    except Exception as exc:
        return False, f"ig_follow_error: {type(exc).__name__}: {str(exc)[:140]}"


def perform_ig_like(ig_page, target):
    url = extract_ig_target_url(target)
    if not url:
        return False, "invalid_post_url"

    try:
        ig_page.goto(url, wait_until="domcontentloaded", timeout=35000)
        ig_page.wait_for_timeout(random.randint(2500, 4000))
        dismiss_ig_popups(ig_page)

        unlike_loc = ig_page.locator("svg[aria-label='Unlike'], svg[aria-label='إلغاء الإعجاب']")
        if unlike_loc.count() > 0:
            return True, "already_liked"

        like_svg = ig_page.locator("svg[aria-label='Like'], svg[aria-label='إعجاب']").first
        if like_svg.count() == 0:
            return False, "like_button_not_found"

        like_svg.locator("xpath=ancestor::*[@role='button'][1]").click(timeout=8000)
        ig_page.wait_for_timeout(random.randint(2200, 3500))
        return True, "liked"
    except Exception as exc:
        return False, f"ig_like_error: {type(exc).__name__}: {str(exc)[:140]}"


# ============================================================
# PR.SOCIAL Web Tasks Extraction & Execution
# ============================================================
def read_cab_data(pr_page):
    try:
        loc = pr_page.locator("script#cab-data")
        if loc.count() == 0:
            return None
        raw = loc.first.text_content(timeout=4000)
        if not raw:
            return None
        return json.loads(raw)
    except Exception as exc:
        log(f"⚠️ تعذر قراءة cab-data من الصفحة ({pr_page.url}): {exc}")
        return None


def open_pr_tasks(pr_page):
    try:
        pr_page.goto(PR_TASKS_URL, wait_until="domcontentloaded", timeout=45000)

        # Wait up to ~10s for script#cab-data to appear (handles slow render / challenge)
        cab = None
        for _ in range(10):
            cab = read_cab_data(pr_page)
            if cab and isinstance(cab, dict):
                break
            pr_page.wait_for_timeout(1000)

        if not cab:
            try:
                title = (pr_page.title() or "").strip()
            except Exception:
                title = ""
            log(
                f"⚠️ لم يظهر cab-data بعد في ({pr_page.url}) [title={title[:60]}]؛ "
                "قد تكون الصفحة قيد التحميل أو تواجه فحص متصفح"
            )
            return None

        frame = cab.get("frame") if isinstance(cab.get("frame"), dict) else {}
        if frame.get("ok") is False:
            log(f"❌ جلسة PR.SOCIAL غير صالحة أو تم التحويل ({pr_page.url})")
            set_stat("pr_logged_in", False)
            return None

        user = (frame.get("user") or {}).get("username") or "unknown"
        log(f"✅ جلسة PR.SOCIAL نشطة للحساب: {user}")
        set_stat("pr_logged_in", True)
        return cab
    except Exception as exc:
        log(f"⚠️ خطأ أثناء فتح صفحة مهام PR.SOCIAL ({pr_page.url}): {type(exc).__name__}: {str(exc)[:140]}")
        return None


def switch_to_instagram_filter(pr_page):
    try:
        ig_tab = pr_page.locator("[data-net='instagram'], a[href*='net=instagram'], button:has-text('Instagram')").first
        if ig_tab.count() > 0:
            ig_tab.click(timeout=5000)
            pr_page.wait_for_timeout(1500)
    except Exception:
        pass


def click_task_action_and_verify(pr_page, ig_page, row):
    task_id = row.get("id")
    action = str(row.get("action") or "").lower()
    target = str(row.get("target") or "").strip()

    log(f"▶️ بدء المهمة #{task_id} | {action} | {target}")

    # 1. Locate task card in UI if rendered and click start/perform button so PR.SOCIAL registers task start
    card = pr_page.locator(f"[data-id='{task_id}'], [data-task-id='{task_id}']").first
    if card.count() == 0 and target:
        card = pr_page.locator(f"text={target}").first.locator("xpath=ancestor::*[self::div or self::article or self::li][1]")

    if card.count() > 0:
        start_btn = card.locator("button, a").first
        try:
            with pr_page.context.expect_page(timeout=3500) as popup_info:
                start_btn.click(timeout=5000)
            popup = popup_info.value
            popup.close()
        except Exception:
            try:
                start_btn.click(timeout=5000)
            except Exception:
                pass
        pr_page.wait_for_timeout(1200)

    # 2. Perform action on Instagram using authenticated IG context
    if action == "follow":
        ok, reason = perform_ig_follow(ig_page, target)
    elif action == "like":
        ok, reason = perform_ig_like(ig_page, target)
    else:
        log(f"⚠️ نوع مهمة غير مدعوم حالياً: {action}")
        return False

    if not ok:
        log(f"❌ فشل التنفيذ على إنستغرام للمهمة #{task_id}: {reason}")
        return False

    log(f"✅ تم التنفيذ على إنستغرام ({reason})؛ جاري التحقق في PR.SOCIAL...")
    pr_page.wait_for_timeout(VERIFY_WAIT_SECONDS * 1000)

    # 3. Click Check / Verify button on the task card
    verified = False
    if card.count() > 0:
        check_btn = card.locator(
            "button:has-text('Check'), button:has-text('Verify'), "
            "button:has-text('تحقق'), button:has-text('فحص'), button:has-text('تأكيد')"
        ).first
        if check_btn.count() > 0:
            try:
                check_btn.click(timeout=6000)
                pr_page.wait_for_timeout(3000)
                verified = True
            except Exception as exc:
                log(f"⚠️ تعذر النقر على زر التحقق للمهمة #{task_id}: {exc}")

    if not verified:
        any_check = pr_page.locator(
            "button:has-text('Check'), button:has-text('Verify'), "
            "button:has-text('تحقق'), button:has-text('فحص')"
        ).first
        if any_check.count() > 0:
            try:
                any_check.click(timeout=6000)
                pr_page.wait_for_timeout(3000)
                verified = True
            except Exception:
                pass

    return verified


def launch_low_ram_browser(playwright_obj):
    return playwright_obj.chromium.launch(
        headless=HEADLESS,
        args=[
            "--no-sandbox",
            "--disable-setuid-sandbox",
            "--disable-dev-shm-usage",
            "--disable-gpu",
            "--disable-extensions",
            "--disable-background-networking",
            "--disable-component-update",
            "--disable-default-apps",
            "--disable-sync",
            "--metrics-recording-only",
            "--mute-audio",
            "--no-first-run",
            "--js-flags=--max-old-space-size=256",
            "--disable-blink-features=AutomationControlled",
        ],
    )


def worker_loop():
    set_stat("started_at", time.strftime("%Y-%m-%d %H:%M:%S"))
    pr_cookies = parse_cookies(PR_COOKIES_RAW, ".pr.social")
    ig_cookies = parse_cookies(IG_COOKIES_RAW, ".instagram.com")

    if not pr_cookies or not ig_cookies:
        set_stat("status", "missing_cookies")
        log("🛑 يجب ضبط PR_COOKIES_JSON و IG_COOKIES_JSON في متغيرات البيئة")
        return

    while True:
        browser = None
        try:
            with sync_playwright() as p:
                browser = launch_low_ram_browser(p)

                # Single browser context with two tabs to save memory vs two full contexts
                ctx = browser.new_context(
                    viewport={"width": 1024, "height": 720},
                    locale="ar",
                    user_agent=(
                        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                        "AppleWebKit/537.36 (KHTML, like Gecko) "
                        "Chrome/131.0.0.0 Safari/537.36"
                    ),
                )
                apply_low_ram_routing(ctx)
                ctx.add_cookies(pr_cookies + ig_cookies)

                pr_page = ctx.new_page()
                ig_page = ctx.new_page()

                set_stat("status", "verifying_sessions")
                if not verify_ig_session(ig_page):
                    set_stat("status", "ig_session_invalid")
                    browser.close()
                    time.sleep(LOOP_IDLE_SECONDS)
                    continue

                cab = open_pr_tasks(pr_page)
                if not cab:
                    set_stat("status", "pr_session_invalid")
                    browser.close()
                    time.sleep(LOOP_IDLE_SECONDS)
                    continue

                set_stat("status", "running")
                log("🚀 بدء حلقة تنفيذ المهام من واجهة الموقع (وضع استهلاك منخفض للذاكرة)")

                while True:
                    cab = open_pr_tasks(pr_page)
                    if not cab:
                        time.sleep(LOOP_IDLE_SECONDS)
                        continue

                    page_data = cab.get("page", {})
                    cooldown = max(DEFAULT_COOLDOWN, int(page_data.get("cooldown_sec") or DEFAULT_COOLDOWN))
                    switch_to_instagram_filter(pr_page)

                    rows = page_data.get("list", {}).get("rows", [])
                    ig_rows = [
                        r for r in rows
                        if r.get("platform") == "instagram" and r.get("action") in ("follow", "like")
                    ]

                    if not ig_rows:
                        log(f"ℹ️ لا توجد مهام إنستغرام متاحة حالياً؛ انتظار {LOOP_IDLE_SECONDS}s")
                        time.sleep(LOOP_IDLE_SECONDS)
                        continue

                    log(f"📋 تم العثور على {len(ig_rows)} مهمة إنستغرام في الصفحة")
                    processed = 0

                    for row in ig_rows[:MAX_TASKS_PER_CYCLE]:
                        ok = click_task_action_and_verify(pr_page, ig_page, row)
                        if ok:
                            inc_stat("tasks_completed")
                            log(f"🎉 اكتمل التحقق من المهمة #{row.get('id')}")
                        else:
                            inc_stat("tasks_failed")
                            log(f"⚠️ لم يكتمل التحقق من المهمة #{row.get('id')}")

                        processed += 1
                        wait_time = cooldown + random.randint(2, 5)
                        log(f"⏳ انتظار التهدئة {wait_time}s قبل المهمة التالية...")
                        time.sleep(wait_time)

                    log(f"✅ انتهت الدورة (نُفذ {processed} مهام)؛ راحة {LOOP_IDLE_SECONDS}s")
                    time.sleep(LOOP_IDLE_SECONDS)

        except PlaywrightTimeoutError as exc:
            log(f"⏳ مهلة تحميل في المتصفح: {exc}؛ إعادة تهيئة المتصفح لتفريغ الذاكرة")
            try:
                if browser:
                    browser.close()
            except Exception:
                pass
            time.sleep(15)
        except Exception as exc:
            log(f"❌ خطأ في حلقة المتصفح: {type(exc).__name__}: {str(exc)[:220]}؛ إعادة تشغيل المتصفح")
            try:
                if browser:
                    browser.close()
            except Exception:
                pass
            time.sleep(20)


# ============================================================
# Flask Health & Status Server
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
    })


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.getenv("PORT", "10000")), debug=False, threaded=True)
