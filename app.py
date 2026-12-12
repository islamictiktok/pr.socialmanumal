import json
import os
import random
import re
import threading
import time
from urllib.parse import urlparse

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
MAX_TASKS_PER_CYCLE = max(1, int(os.getenv("MAX_TASKS_PER_CYCLE", "5")))
LOOP_IDLE_SECONDS = max(10, int(os.getenv("LOOP_IDLE_SECONDS", "45")))
DEFAULT_COOLDOWN = max(5, int(os.getenv("DEFAULT_COOLDOWN", "8")))
VERIFY_WAIT_SECONDS = max(3, int(os.getenv("VERIFY_WAIT_SECONDS", "6")))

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
        ig_page.wait_for_timeout(3000)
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

        # Check if already following
        already_loc = ig_page.locator(
            "header button:has-text('Following'), header button:has-text('Requested'), "
            "header button:has-text('تتابع'), header button:has-text('تم الطلب')"
        )
        if already_loc.count() > 0:
            return True, "already_following"

        follow_btn = ig_page.locator(
            "header button:has-text('Follow'), header button:has-text('متابعة')"
        ).first
        if follow_btn.count() == 0:
            return False, "follow_button_not_found"

        follow_btn.click(timeout=10000)
        ig_page.wait_for_timeout(random.randint(2500, 4000))
        return True, "followed"
    except Exception as exc:
        return False, f"ig_follow_error: {type(exc).__name__}: {str(exc)[:140]}"


def perform_ig_like(ig_page, target):
    url = extract_ig_target_url(target)
    if not url:
        return False, "invalid_post_url"

    try:
        ig_page.goto(url, wait_until="domcontentloaded", timeout=35000)
        ig_page.wait_for_timeout(random.randint(2500, 4000))

        unlike_loc = ig_page.locator("svg[aria-label='Unlike'], svg[aria-label='إلغاء الإعجاب']")
        if unlike_loc.count() > 0:
            return True, "already_liked"

        like_svg = ig_page.locator("svg[aria-label='Like'], svg[aria-label='إعجاب']").first
        if like_svg.count() == 0:
            return False, "like_button_not_found"

        like_svg.locator("xpath=ancestor::*[@role='button'][1]").click(timeout=10000)
        ig_page.wait_for_timeout(random.randint(2500, 4000))
        return True, "liked"
    except Exception as exc:
        return False, f"ig_like_error: {type(exc).__name__}: {str(exc)[:140]}"


# ============================================================
# PR.SOCIAL Web Tasks Extraction & Execution
# ============================================================
def read_cab_data(pr_page):
    try:
        raw = pr_page.locator("script#cab-data").text_content(timeout=10000)
        if not raw:
            return None
        return json.loads(raw)
    except Exception as exc:
        log(f"⚠️ تعذر قراءة cab-data من الصفحة: {exc}")
        return None


def open_pr_tasks(pr_page):
    try:
        pr_page.goto(PR_TASKS_URL, wait_until="domcontentloaded", timeout=40000)
        pr_page.wait_for_timeout(3500)

        cab = read_cab_data(pr_page)
        if not cab or not cab.get("frame", {}).get("ok"):
            log(f"❌ جلسة PR.SOCIAL غير صالحة أو لم يتم تحميل الصفحة ({pr_page.url})")
            set_stat("pr_logged_in", False)
            return None

        user = cab.get("frame", {}).get("user", {}).get("username", "unknown")
        log(f"✅ جلسة PR.SOCIAL نشطة للحساب: {user}")
        set_stat("pr_logged_in", True)
        return cab
    except Exception as exc:
        log(f"❌ خطأ أثناء فتح صفحة مهام PR.SOCIAL: {exc}")
        set_stat("pr_logged_in", False)
        return None


def switch_to_instagram_filter(pr_page):
    try:
        ig_tab = pr_page.locator("[data-net='instagram'], a[href*='net=instagram'], button:has-text('Instagram')").first
        if ig_tab.count() > 0:
            ig_tab.click(timeout=5000)
            pr_page.wait_for_timeout(2000)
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
            with pr_page.context.expect_page(timeout=4000) as popup_info:
                start_btn.click(timeout=5000)
            popup = popup_info.value
            popup.close()
        except Exception:
            try:
                start_btn.click(timeout=5000)
            except Exception:
                pass
        pr_page.wait_for_timeout(1500)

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
                pr_page.wait_for_timeout(3500)
                verified = True
            except Exception as exc:
                log(f"⚠️ تعذر النقر على زر التحقق للمهمة #{task_id}: {exc}")

    if not verified:
        # Fallback: click any visible check/verify button on page
        any_check = pr_page.locator(
            "button:has-text('Check'), button:has-text('Verify'), "
            "button:has-text('تحقق'), button:has-text('فحص')"
        ).first
        if any_check.count() > 0:
            try:
                any_check.click(timeout=6000)
                pr_page.wait_for_timeout(3500)
                verified = True
            except Exception:
                pass

    return verified


def worker_loop():
    set_stat("started_at", time.strftime("%Y-%m-%d %H:%M:%S"))
    pr_cookies = parse_cookies(PR_COOKIES_RAW, ".pr.social")
    ig_cookies = parse_cookies(IG_COOKIES_RAW, ".instagram.com")

    if not pr_cookies or not ig_cookies:
        set_stat("status", "missing_cookies")
        log("🛑 يجب ضبط PR_COOKIES_JSON و IG_COOKIES_JSON في متغيرات البيئة")
        return

    with sync_playwright() as p:
        browser = p.chromium.launch(
            headless=HEADLESS,
            args=[
                "--no-sandbox",
                "--disable-dev-shm-usage",
                "--disable-gpu",
                "--disable-blink-features=AutomationControlled",
            ],
        )

        # Separate browser contexts so PR.SOCIAL and Instagram cookies stay isolated
        pr_context = browser.new_context(
            viewport={"width": 1280, "height": 800},
            locale="ar",
            user_agent=(
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/131.0.0.0 Safari/537.36"
            ),
        )
        ig_context = browser.new_context(
            viewport={"width": 1280, "height": 800},
            locale="en-US",
            user_agent=(
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/131.0.0.0 Safari/537.36"
            ),
        )

        pr_context.add_cookies(pr_cookies)
        ig_context.add_cookies(ig_cookies)

        pr_page = pr_context.new_page()
        ig_page = ig_context.new_page()

        set_stat("status", "verifying_sessions")
        if not verify_ig_session(ig_page):
            set_stat("status", "ig_session_invalid")
            browser.close()
            return

        cab = open_pr_tasks(pr_page)
        if not cab:
            set_stat("status", "pr_session_invalid")
            browser.close()
            return

        set_stat("status", "running")
        log("🚀 بدء حلقة تنفيذ المهام من واجهة الموقع")

        while True:
            try:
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
                log(f"⏳ مهلة تحميل في المتصفح: {exc}")
                time.sleep(15)
            except Exception as exc:
                log(f"❌ خطأ غير متوقع في حلقة المتصفح: {type(exc).__name__}: {exc}")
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
