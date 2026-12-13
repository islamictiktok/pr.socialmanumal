import json
import os
import random
import re
import threading
import time

from flask import Flask, jsonify
from playwright.sync_api import sync_playwright, TimeoutError as PlaywrightTimeoutError

# ============================================================
# Configuration (Environment Variables)
# ============================================================
PR_BASE_URL = os.getenv("PR_BASE_URL", "https://pr.social").rstrip("/")
PR_TASKS_URL = os.getenv("PR_TASKS_URL", f"{PR_BASE_URL}/tasks?net=instagram")

PR_COOKIES_RAW = os.getenv("PR_COOKIES_JSON", "[]")
IG_COOKIES_RAW = os.getenv("IG_COOKIES_JSON", "[]")

HEADLESS = os.getenv("HEADLESS", "true").strip().lower() not in ("0", "false", "no")
MAX_TASKS_PER_CYCLE = max(1, int(os.getenv("MAX_TASKS_PER_CYCLE", "50")))
LOOP_IDLE_SECONDS = max(15, int(os.getenv("LOOP_IDLE_SECONDS", "45")))
DEFAULT_COOLDOWN = max(2, int(os.getenv("DEFAULT_COOLDOWN", "5")))
BLOCK_HEAVY_MEDIA = os.getenv("BLOCK_HEAVY_MEDIA", "true").strip().lower() in ("1", "true", "yes")
IG_ACTION_DELAY_MIN = max(0.3, float(os.getenv("IG_ACTION_DELAY_MIN", "0.7")))
IG_ACTION_DELAY_MAX = max(IG_ACTION_DELAY_MIN, float(os.getenv("IG_ACTION_DELAY_MAX", "1.4")))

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
# Lightweight Context & Routing Setup
# ============================================================
def apply_fast_routing(context):
    if not BLOCK_HEAVY_MEDIA:
        return

    blocked_types = {"media", "font", "image"}

    def _route_handler(route):
        if route.request.resource_type in blocked_types:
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


def launch_light_browser(playwright_obj):
    return playwright_obj.chromium.launch(
        headless=HEADLESS,
        args=[
            "--no-sandbox",
            "--disable-setuid-sandbox",
            "--disable-dev-shm-usage",
            "--disable-gpu",
            "--disable-extensions",
            "--disable-background-networking",
            "--disable-default-apps",
            "--disable-sync",
            "--disable-translate",
            "--metrics-recording-only",
            "--mute-audio",
            "--no-first-run",
            "--renderer-process-limit=2",
            "--js-flags=--max-old-space-size=256",
            "--disable-blink-features=AutomationControlled",
        ],
    )


def dismiss_ig_popups(ig_page):
    popup_selectors = (
        "button:has-text('Allow all cookies')",
        "button:has-text('Accept all')",
        "button:has-text('السماح بجميع ملفات تعريف الارتباط')",
        "button:has-text('Not now')",
        "button:has-text('Not Now')",
        "button:has-text('ليس الآن')",
        "[role='dialog'] button:has-text('Close')",
    )
    for sel in popup_selectors:
        try:
            loc = ig_page.locator(sel).first
            if loc.count() > 0 and loc.is_visible(timeout=200):
                loc.click(timeout=900)
                ig_page.wait_for_timeout(150)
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
        ig_page.goto("https://www.instagram.com/", wait_until="domcontentloaded", timeout=20000)
        ig_page.wait_for_timeout(800)
        dismiss_ig_popups(ig_page)
        url = (ig_page.url or "").lower()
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
    if "/p/" in url or "/reel/" in url or "/reels/" in url:
        return False, "post_url_instead_of_profile"

    try:
        ig_page.goto(url, wait_until="domcontentloaded", timeout=15000)
        dismiss_ig_popups(ig_page)

        cur_url = (ig_page.url or "").lower()
        if "accounts/login" in cur_url or "challenge" in cur_url:
            return False, f"ig_login_redirect:{ig_page.url}"

        # Fast check via single DOM evaluation for existing state or Follow/Follow Back button
        state = ig_page.evaluate(r"""() => {
            const root = document.querySelector('header, main') || document.body;
            const txtAll = (root.innerText || '').toLowerCase();
            if (txtAll.includes("user not found") || txtAll.includes("sorry, this page isn't available") || txtAll.includes("الصفحة غير متوفرة")) {
                return { status: "unavailable" };
            }
            const els = Array.from(root.querySelectorAll('button, [role="button"]'));
            for (const el of els) {
                const rect = el.getBoundingClientRect();
                if (rect.width === 0 || rect.height === 0) continue;
                const t = ((el.innerText || '') + ' ' + (el.getAttribute('aria-label') || '')).trim().toLowerCase();
                if (!t) continue;
                if (t.includes('following') || t.includes('requested') || t.includes('تتابع') || t.includes('تتابَع') || t.includes('تم الطلب')) {
                    return { status: "already_following" };
                }
            }
            for (let i = 0; i < els.length; i++) {
                const el = els[i];
                const rect = el.getBoundingClientRect();
                if (rect.width === 0 || rect.height === 0) continue;
                const t = ((el.innerText || '') + ' ' + (el.getAttribute('aria-label') || '')).trim().toLowerCase();
                if (!t) continue;
                if (t.includes('unfollow') || t.includes('إلغاء المتابعة') || t.includes('message') || t.includes('مراسلة')) continue;
                if (t === 'follow' || t.startsWith('follow ') || t.includes('follow back') || t.includes('متابعة') || t.includes('رد المتابعة')) {
                    el.setAttribute('data-prbot-follow', '1');
                    return { status: "found_button", label: t };
                }
            }
            return { status: "not_found_yet" };
        }""")

        if state.get("status") == "already_following":
            return True, "already_following"
        if state.get("status") == "unavailable":
            return False, "profile_unavailable"

        # If not yet rendered, wait up to 3.5s for Follow/Following button
        if state.get("status") != "found_button":
            try:
                ig_page.locator("header button, header [role='button'], main section button").first.wait_for(
                    state="visible", timeout=3500
                )
            except Exception:
                pass
            state = ig_page.evaluate(r"""() => {
                const root = document.querySelector('header, main') || document.body;
                const els = Array.from(root.querySelectorAll('button, [role="button"]'));
                for (const el of els) {
                    const rect = el.getBoundingClientRect();
                    if (rect.width === 0 || rect.height === 0) continue;
                    const t = ((el.innerText || '') + ' ' + (el.getAttribute('aria-label') || '')).trim().toLowerCase();
                    if (t.includes('following') || t.includes('requested') || t.includes('تتابع') || t.includes('تتابَع') || t.includes('تم الطلب')) {
                        return { status: "already_following" };
                    }
                }
                for (const el of els) {
                    const rect = el.getBoundingClientRect();
                    if (rect.width === 0 || rect.height === 0) continue;
                    const t = ((el.innerText || '') + ' ' + (el.getAttribute('aria-label') || '')).trim().toLowerCase();
                    if (!t || t.includes('unfollow') || t.includes('إلغاء المتابعة') || t.includes('message') || t.includes('مراسلة')) continue;
                    if (t === 'follow' || t.startsWith('follow ') || t.includes('follow back') || t.includes('متابعة') || t.includes('رد المتابعة')) {
                        el.setAttribute('data-prbot-follow', '1');
                        return { status: "found_button", label: t };
                    }
                }
                return { status: "not_found" };
            }""")
            if state.get("status") == "already_following":
                return True, "already_following"
            if state.get("status") != "found_button":
                return False, "follow_button_not_found"

        ig_page.wait_for_timeout(int(random.uniform(IG_ACTION_DELAY_MIN, IG_ACTION_DELAY_MAX) * 1000))
        btn = ig_page.locator("[data-prbot-follow='1']").first
        btn.click(timeout=3500)

        # Wait up to 4.5s for button state to switch to Following / Requested / تتابع
        deadline = time.time() + 4.5
        while time.time() < deadline:
            try:
                cur = ((btn.inner_text(timeout=300) or "") + " " + (btn.get_attribute("aria-label") or "")).lower()
                if any(done in cur for done in ("following", "requested", "تتابع", "تتابَع", "تم الطلب", "unfollow", "إلغاء المتابعة")):
                    ig_page.wait_for_timeout(300)
                    return True, "followed"
            except Exception:
                pass
            ig_page.wait_for_timeout(200)

        ig_page.wait_for_timeout(400)
        return True, "followed"
    except Exception as exc:
        return False, f"ig_follow_error: {type(exc).__name__}: {str(exc)[:140]}"


def perform_ig_like(ig_page, target):
    url = extract_ig_target_url(target)
    if not url:
        return False, "invalid_post_url"

    try:
        ig_page.goto(url, wait_until="domcontentloaded", timeout=15000)
        dismiss_ig_popups(ig_page)

        cur_url = (ig_page.url or "").lower()
        if "accounts/login" in cur_url or "challenge" in cur_url:
            return False, f"ig_login_redirect:{ig_page.url}"

        try:
            ig_page.locator(
                "svg[aria-label='Like'], svg[aria-label='إعجاب'], "
                "svg[aria-label='Unlike'], svg[aria-label='إلغاء الإعجاب']"
            ).first.wait_for(state="attached", timeout=3500)
        except Exception:
            pass

        if ig_page.locator("svg[aria-label='Unlike'], svg[aria-label='إلغاء الإعجاب']").count() > 0:
            return True, "already_liked"

        like_candidates = ig_page.locator(
            "article svg[aria-label='Like'], article svg[aria-label='إعجاب'], "
            "main svg[aria-label='Like'], main svg[aria-label='إعجاب'], "
            "svg[aria-label='Like'], svg[aria-label='إعجاب']"
        )
        for idx in range(min(like_candidates.count(), 8)):
            svg = like_candidates.nth(idx)
            try:
                if not svg.is_visible():
                    continue
                btn = svg.locator("xpath=ancestor::*[@role='button'][1] | ancestor::button[1]").first
                if btn.count() > 0 and btn.is_visible():
                    ig_page.wait_for_timeout(int(random.uniform(IG_ACTION_DELAY_MIN, IG_ACTION_DELAY_MAX) * 1000))
                    btn.scroll_into_view_if_needed(timeout=1500)
                    btn.click(timeout=3500)

                    deadline = time.time() + 3.5
                    while time.time() < deadline:
                        if ig_page.locator("svg[aria-label='Unlike'], svg[aria-label='إلغاء الإعجاب']").count() > 0:
                            ig_page.wait_for_timeout(250)
                            return True, "liked_verified"
                        ig_page.wait_for_timeout(200)
                    return True, "liked"
            except Exception:
                continue

        return False, "like_button_not_found"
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
        raw = loc.first.text_content(timeout=2000)
        if not raw:
            return None
        return json.loads(raw)
    except Exception as exc:
        log(f"⚠️ تعذر قراءة cab-data من الصفحة ({pr_page.url}): {exc}")
        return None


def open_pr_tasks(pr_page):
    try:
        pr_page.goto(PR_TASKS_URL, wait_until="domcontentloaded", timeout=25000)
        cab = None
        for _ in range(12):
            cab = read_cab_data(pr_page)
            if cab and isinstance(cab, dict):
                break
            pr_page.wait_for_timeout(400)

        if not cab:
            try:
                title = (pr_page.title() or "").strip()
                snippet = " ".join((pr_page.locator("body").inner_text(timeout=1000) or "").split())[:100]
            except Exception:
                title, snippet = "", ""
            log(f"⚠️ لم يظهر cab-data بعد في ({pr_page.url}) [title={title[:50]} | body={snippet}]")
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
        ig_tab = pr_page.locator(
            "[data-net='instagram']:not(.on), button.nrow:has-text('Instagram'):not(.on)"
        ).first
        if ig_tab.count() > 0 and ig_tab.is_visible(timeout=300):
            ig_tab.click(timeout=2000)
            pr_page.wait_for_timeout(400)
    except Exception:
        pass


def page_has_break_message(pr_page):
    break_phrases = (
        "استراحة",
        "خذ استراحة",
        "راحة",
        "لا توجد مهام",
        "no tasks",
        "take a break",
        "limit reached",
        "الحد المسموح",
    )
    try:
        body_txt = (pr_page.locator("body").inner_text(timeout=900) or "").lower()
        return any(phrase in body_txt for phrase in break_phrases)
    except Exception:
        return False


def _click_if_visible(page, selectors, timeout_ms=2200):
    for sel in selectors:
        try:
            loc = page.locator(sel).first
            if loc.count() > 0 and loc.is_visible(timeout=300):
                loc.click(timeout=timeout_ms)
                return True
        except Exception:
            continue
    return False


def get_site_wait_seconds(cab, pr_page, default_sec=DEFAULT_COOLDOWN):
    try:
        if isinstance(cab, dict):
            page_obj = cab.get("page")
            if isinstance(page_obj, dict):
                val = page_obj.get("cooldown_sec")
                if isinstance(val, (int, float)) and val >= 0:
                    return float(val)
    except Exception:
        pass

    try:
        txt = pr_page.locator("body").inner_text(timeout=700) or ""
        m = re.search(r"(?:انتظر|انتظار|wait|cooldown|بعد)\s*(\d{1,2})\s*(?:ث|s|sec)", txt, re.IGNORECASE)
        if m:
            return float(m.group(1))
    except Exception:
        pass

    return float(default_sec)


def execute_single_task(pr_page, ig_page, row, cooldown_sec=5.0):
    task_id = row.get("id")
    action = str(row.get("action") or "").lower()
    target = str(row.get("target") or "").strip()

    log(f"▶️ بدء المهمة #{task_id} | {action} | {target}")

    row_btn = pr_page.locator(
        f"button.trow[data-row='{task_id}'], [data-row='{task_id}'], [data-id='{task_id}']"
    ).first
    if row_btn.count() > 0:
        try:
            if row_btn.is_visible(timeout=400):
                row_btn.click(timeout=2000)
                pr_page.wait_for_timeout(200)
        except Exception:
            pass

    started = _click_if_visible(
        pr_page,
        [
            "button.btn-p[data-go='start']",
            "[data-go='start']",
            "button:has-text('بدء')",
            "button:has-text('Start')",
        ],
    )
    if started:
        pr_page.wait_for_timeout(250)

    resolved_target = target
    try:
        qb_link = pr_page.locator("a.qb[data-go='do-open'], a[data-go='do-open']").first
        if qb_link.count() > 0:
            href_val = (qb_link.get_attribute("href") or "").strip()
            if href_val:
                resolved_target = href_val
    except Exception:
        pass

    if action == "follow":
        ok, reason = perform_ig_follow(ig_page, resolved_target)
    elif action == "like":
        ok, reason = perform_ig_like(ig_page, resolved_target)
    else:
        ok, reason = False, f"unsupported_action:{action}"

    if not ok:
        log(f"❌ تعذر تنفيذ المهمة #{task_id} ({reason})؛ الانتقال للتالية")
        _click_if_visible(
            pr_page,
            [
                "button.btn-p[data-go='next']",
                "[data-go='next']",
                "button:has-text('المهمة التالية')",
                "button:has-text('Next task')",
            ],
        )
        return False

    log(f"✅ تم التنفيذ على إنستغرام ({reason}) للمهمة #{task_id}؛ التحقق في PR.SOCIAL...")

    # Respect cooldown once cleanly before clicking verify/next so PR.SOCIAL accepts the action
    if cooldown_sec > 0:
        pr_page.wait_for_timeout(int(cooldown_sec * 1000))

    checked = _click_if_visible(
        pr_page,
        [
            "[data-go='check']",
            "[data-go='verify']",
            "button:has-text('التحقق')",
            "button:has-text('تحقق')",
            "button:has-text('Check')",
            "button:has-text('Verify')",
            "button.act",
        ],
    )
    if checked:
        pr_page.wait_for_timeout(450)

    next_clicked = _click_if_visible(
        pr_page,
        [
            "button.btn-p[data-go='next']",
            "[data-go='next']",
            "button:has-text('المهمة التالية')",
            "button:has-text('Next task')",
        ],
    )
    if next_clicked:
        pr_page.wait_for_timeout(250)

    return True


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
                browser = launch_light_browser(p)

                # Single reusable context & two tabs (pr_page + ig_page) to minimize RAM & startup overhead
                ctx = browser.new_context(
                    viewport={"width": 1152, "height": 720},
                    locale="ar",
                    user_agent=(
                        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                        "AppleWebKit/537.36 (KHTML, like Gecko) "
                        "Chrome/131.0.0.0 Safari/537.36"
                    ),
                )
                apply_fast_routing(ctx)
                ctx.add_cookies(pr_cookies)
                ctx.add_cookies(ig_cookies)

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
                log("🚀 بدء حلقة تنفيذ المهام السريعة والخفيفة")

                while True:
                    if page_has_break_message(pr_page):
                        log(f"☕ ظهرت رسالة استراحة من الموقع؛ انتظار {LOOP_IDLE_SECONDS}s")
                        time.sleep(LOOP_IDLE_SECONDS)
                        cab = open_pr_tasks(pr_page)
                        continue

                    current_cab = read_cab_data(pr_page) if PR_TASKS_URL.split("?")[0] in (pr_page.url or "") else None
                    if current_cab and isinstance(current_cab, dict):
                        cab = current_cab
                    else:
                        cab = open_pr_tasks(pr_page)

                    if not cab:
                        time.sleep(4)
                        continue

                    switch_to_instagram_filter(pr_page)
                    page_data = cab.get("page", {})
                    rows = page_data.get("list", {}).get("rows", [])
                    ig_rows = [
                        r for r in rows
                        if r.get("platform") == "instagram" and r.get("action") in ("follow", "like")
                    ][:MAX_TASKS_PER_CYCLE]

                    if not ig_rows:
                        log(f"☕ لا توجد مهام إنستغرام متاحة حالياً؛ انتظار {LOOP_IDLE_SECONDS}s")
                        time.sleep(LOOP_IDLE_SECONDS)
                        continue

                    log(f"📋 تم العثور على {len(ig_rows)} مهمة إنستغرام؛ جاري التنفيذ...")
                    cooldown_sec = get_site_wait_seconds(cab, pr_page, default_sec=DEFAULT_COOLDOWN)

                    for row in ig_rows:
                        if page_has_break_message(pr_page):
                            log(f"☕ تلقى البوت رسالة استراحة أثناء التنفيذ؛ انتظار {LOOP_IDLE_SECONDS}s")
                            time.sleep(LOOP_IDLE_SECONDS)
                            break

                        ok = execute_single_task(pr_page, ig_page, row, cooldown_sec=cooldown_sec)
                        if ok:
                            inc_stat("tasks_completed")
                            log(f"🎉 اكتملت المهمة #{row.get('id')}")
                        else:
                            inc_stat("tasks_failed")

                    cab = open_pr_tasks(pr_page)

        except PlaywrightTimeoutError as exc:
            log(f"⏳ مهلة تحميل: {exc}؛ إعادة تشغيل المتصفح")
            try:
                if browser:
                    browser.close()
            except Exception:
                pass
            time.sleep(3)
        except Exception as exc:
            log(f"❌ خطأ في الحلقة: {type(exc).__name__}: {str(exc)[:200]}؛ إعادة تشغيل المتصفح")
            try:
                if browser:
                    browser.close()
            except Exception:
                pass
            time.sleep(3)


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
        t = threading.Thread(target=worker_loop, name="prsocial-light-worker", daemon=True)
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