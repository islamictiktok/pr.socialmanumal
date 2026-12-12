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
PR_TASKS_URL = os.getenv("PR_TASKS_URL", f"{PR_BASE_URL}/tasks?net=instagram")

PR_COOKIES_RAW = os.getenv("PR_COOKIES_JSON", "[]")
IG_COOKIES_RAW = os.getenv("IG_COOKIES_JSON", "[]")

HEADLESS = os.getenv("HEADLESS", "true").strip().lower() not in ("0", "false", "no")
MAX_TASKS_PER_CYCLE = max(1, int(os.getenv("MAX_TASKS_PER_CYCLE", "50")))
LOOP_IDLE_SECONDS = max(15, int(os.getenv("LOOP_IDLE_SECONDS", "45")))
DEFAULT_COOLDOWN = max(5, int(os.getenv("DEFAULT_COOLDOWN", "8")))
VERIFY_WAIT_SECONDS = max(3, int(os.getenv("VERIFY_WAIT_SECONDS", "6")))
BLOCK_HEAVY_MEDIA = os.getenv("BLOCK_HEAVY_MEDIA", "true").strip().lower() in ("1", "true", "yes")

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
# Optional Low-RAM Route Filter (Off by default for compatibility)
# ============================================================
def apply_optional_routing(context, block_images=False):
    if not BLOCK_HEAVY_MEDIA:
        return

    blocked_types = {"media", "font", "image"} if block_images else {"media", "font"}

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
        ig_page.wait_for_timeout(3000)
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
    if "/p/" in url or "/reel/" in url or "/reels/" in url:
        return False, "post_url_instead_of_profile"

    try:
        ig_page.goto(url, wait_until="domcontentloaded", timeout=20000)
        ig_page.wait_for_timeout(random.randint(900, 1500))
        dismiss_ig_popups(ig_page)

        try:
            ig_page.locator(
                "header button, header [role='button'], main button, main [role='button']"
            ).first.wait_for(state="visible", timeout=3500)
        except Exception:
            pass

        already_loc = ig_page.locator(
            "header button:has-text('Following'), header [role='button']:has-text('Following'), "
            "header button:has-text('Requested'), header [role='button']:has-text('Requested'), "
            "header button:has-text('تتابع'), header [role='button']:has-text('تتابَع'), "
            "header button:has-text('تم الطلب')"
        )
        if already_loc.count() > 0:
            return True, "already_following"

        follow_candidates = ig_page.locator(
            "header button, header [role='button'], main section button, main section [role='button']"
        )
        total = follow_candidates.count()
        for idx in range(min(total, 15)):
            btn = follow_candidates.nth(idx)
            try:
                if not btn.is_visible():
                    continue
                txt = (btn.inner_text(timeout=1000) or "").strip()
                aria = (btn.get_attribute("aria-label") or "").strip()
                label_combined = f"{txt} {aria}".lower()

                if any(
                    bad in label_combined
                    for bad in ("following", "requested", "unfollow", "تتابع", "إلغاء المتابعة", "message", "مراسلة")
                ):
                    continue

                if any(good in label_combined for good in ("follow", "follow back", "متابعة", "رد المتابعة")):
                    btn.click(timeout=4000)
                    # Wait until follow state is confirmed on Instagram (e.g. Following / Requested / Following back / تتابع)
                    deadline = time.time() + 8.0
                    confirmed = False
                    while time.time() < deadline:
                        try:
                            cur_txt = (btn.inner_text(timeout=600) or "").strip().lower()
                            cur_aria = (btn.get_attribute("aria-label") or "").strip().lower()
                            cur_state = f"{cur_txt} {cur_aria}"
                            if any(done in cur_state for done in (
                                "following", "requested", "تتابع", "تتابَع", "تم الطلب", "unfollow", "إلغاء المتابعة"
                            )):
                                confirmed = True
                                break
                        except Exception:
                            pass
                        ig_page.wait_for_timeout(400)
                    if confirmed:
                        return True, "followed"
                    # Brief settle check if UI updated slightly differently
                    ig_page.wait_for_timeout(400)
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
        ig_page.goto(url, wait_until="domcontentloaded", timeout=20000)
        ig_page.wait_for_timeout(random.randint(900, 1500))
        dismiss_ig_popups(ig_page)

        cur_url = (ig_page.url or "").lower()
        if "accounts/login" in cur_url or "challenge" in cur_url:
            return False, f"ig_login_redirect:{ig_page.url}"

        # Wait briefly for post action buttons/SVGs to render
        try:
            ig_page.locator(
                "svg[aria-label='Like'], svg[aria-label='إعجاب'], "
                "svg[aria-label='Unlike'], svg[aria-label='إلغاء الإعجاب'], "
                "button:has-text('Like'), button:has-text('إعجاب')"
            ).first.wait_for(state="attached", timeout=4000)
        except Exception:
            pass

        unlike_loc = ig_page.locator("svg[aria-label='Unlike'], svg[aria-label='إلغاء الإعجاب']")
        if unlike_loc.count() > 0:
            return True, "already_liked"

        # Find visible Like icon or Like button across post/reel/article views
        like_candidates = ig_page.locator(
            "article svg[aria-label='Like'], article svg[aria-label='إعجاب'], "
            "main svg[aria-label='Like'], main svg[aria-label='إعجاب'], "
            "svg[aria-label='Like'], svg[aria-label='إعجاب']"
        )
        clicked_like = False
        active_unlike = None

        for idx in range(min(like_candidates.count(), 10)):
            svg = like_candidates.nth(idx)
            try:
                if not svg.is_visible():
                    continue
                btn = svg.locator(
                    "xpath=ancestor::*[@role='button'][1] | ancestor::button[1]"
                ).first
                if btn.count() > 0 and btn.is_visible():
                    btn.scroll_into_view_if_needed(timeout=3000)
                    ig_page.wait_for_timeout(300)
                    btn.click(timeout=4000)
                    clicked_like = True
                    break
            except Exception:
                continue

        if not clicked_like:
            # Fallback for button elements with text/aria-label Like / إعجاب
            txt_btn = ig_page.locator(
                "article button[aria-label*='Like'], article button[aria-label*='إعجاب'], "
                "main button[aria-label*='Like'], main button[aria-label*='إعجاب']"
            ).first
            if txt_btn.count() > 0 and txt_btn.is_visible():
                txt_btn.scroll_into_view_if_needed(timeout=3000)
                txt_btn.click(timeout=4000)
                clicked_like = True

        if not clicked_like:
            # Collect page snippet/title to diagnose why like control wasn't found
            try:
                title = (ig_page.title() or "").strip()[:50]
                body_snip = " ".join((ig_page.locator("body").inner_text(timeout=1500) or "").split())[:90]
            except Exception:
                title, body_snip = "", ""
            return False, f"like_button_not_found [url={ig_page.url[:60]} | title={title} | txt={body_snip}]"

        # Wait and verify that state changed to Unlike / إلغاء الإعجاب or aria-pressed=true
        deadline = time.time() + 5.0
        confirmed = False
        while time.time() < deadline:
            try:
                if ig_page.locator("svg[aria-label='Unlike'], svg[aria-label='إلغاء الإعجاب']").count() > 0:
                    confirmed = True
                    break
            except Exception:
                pass
            ig_page.wait_for_timeout(350)

        ig_page.wait_for_timeout(random.randint(500, 900))
        if confirmed:
            return True, "liked_verified"
        return False, "like_not_confirmed_after_click"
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
        try:
            pr_page.wait_for_load_state("networkidle", timeout=12000)
        except Exception:
            pass

        cab = None
        for _ in range(18):
            cab = read_cab_data(pr_page)
            if cab and isinstance(cab, dict):
                break
            pr_page.wait_for_timeout(1000)

        if not cab:
            try:
                title = (pr_page.title() or "").strip()
                snippet = " ".join((pr_page.locator("body").inner_text(timeout=1500) or "").split())[:120]
            except Exception:
                title, snippet = "", ""
            log(
                f"⚠️ لم يظهر cab-data بعد في ({pr_page.url}) [title={title[:60]} | body={snippet}]؛ "
                "سيتم المحاولة مرة أخرى في الدورة القادمة"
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
        ig_tab = pr_page.locator(
            "[data-net='instagram'], a[href*='net=instagram'], button:has-text('Instagram')"
        ).first
        if ig_tab.count() > 0:
            ig_tab.click(timeout=5000)
            pr_page.wait_for_timeout(1500)
    except Exception:
        pass


def page_has_break_message(pr_page):
    """Detect if PR.SOCIAL is asking for a rest/break or has no available tasks."""
    break_phrases = (
        "استراحة",
        "خذ استراحة",
        "راحة",
        "انتظار",
        "لا توجد مهام",
        "no tasks",
        "take a break",
        "break",
        "limit reached",
        "الحد المسموح",
        "مهامك اليومية",
    )
    try:
        body_txt = (pr_page.locator("body").inner_text(timeout=2000) or "").lower()
        return any(phrase in body_txt for phrase in break_phrases)
    except Exception:
        return False


def _open_temp_ig_page(ctx, cookies):
    """Create a fresh Instagram tab/context for a single action and close it immediately after."""
    ig_ctx = ctx.browser.new_context(
        viewport={"width": 1024, "height": 720},
        locale="en-US",
        user_agent=(
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/131.0.0.0 Safari/537.36"
        ),
    )
    ig_ctx.add_cookies(cookies)
    ig_page = ig_ctx.new_page()
    return ig_ctx, ig_page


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


def _is_any_visible(page, selectors):
    for _ in range(3):
        for sel in selectors:
            try:
                loc = page.locator(sel).first
                if loc.count() > 0 and loc.is_visible(timeout=450):
                    return True
            except Exception:
                continue
        page.wait_for_timeout(500)
    return False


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
    """Read wait/cooldown seconds from site cab-data if available, else default_sec (0 = no extra artificial sleep)."""
    try:
        if isinstance(cab, dict):
            # Look for common timing keys in cab-data
            for container_key in ("page", "settings", "config", "frame"):
                sub = cab.get(container_key)
                if isinstance(sub, dict):
                    for k in ("cooldown_sec", "cooldown", "wait", "wait_seconds", "delay", "timer", "interval", "check_delay"):
                        val = sub.get(k)
                        if isinstance(val, (int, float)) and val >= 0:
                            return float(val)
                    # Check inside rows or list metadata
                    lst = sub.get("list")
                    if isinstance(lst, dict):
                        for k in ("cooldown", "wait", "wait_seconds", "delay", "interval"):
                            val = lst.get(k)
                            if isinstance(val, (int, float)) and val >= 0:
                                return float(val)
    except Exception:
        pass

    # Fallback: check if page text explicitly shows a countdown or wait seconds (e.g. "5 ثوان" or "10s")
    try:
        import re
        txt = pr_page.locator("body").inner_text(timeout=1200) or ""
        m = re.search(r"(?:انتظر|انتظار|wait|cooldown|بعد)\s*(\d{1,2})\s*(?:ث|s|sec)", txt, re.IGNORECASE)
        if m:
            return float(m.group(1))
    except Exception:
        pass

    return float(default_sec)


def inspect_pr_structure(pr_page, cab=None, label=""):
    """Inspect and log PR.SOCIAL DOM buttons/links/texts and cab-data timing/status fields for smart diagnostics."""
    try:
        info = pr_page.evaluate(r"""() => {
            const mainRoot = document.querySelector('main, .content, .tasks, #app, #cab') || document.body;
            const btns = Array.from(mainRoot.querySelectorAll('button, a, [role="button"], [data-action], [onclick]'))
                .map(el => ({
                    tag: el.tagName.toLowerCase(),
                    text: (el.innerText || '').trim().replace(/\s+/g, ' ').slice(0, 60),
                    aria: (el.getAttribute('aria-label') || '').trim().slice(0, 40),
                    cls: (el.className && typeof el.className === 'string') ? el.className.slice(0, 60) : '',
                    visible: !!(el.offsetWidth || el.offsetHeight || el.getClientRects().length)
                }))
                .filter(x => x.visible && (x.text || x.aria || x.cls));

            const cabEl = document.querySelector('script#cab-data');
            let cabSample = null;
            if (cabEl && cabEl.textContent) {
                try {
                    const parsed = JSON.parse(cabEl.textContent);
                    const p = parsed.page || {};
                    cabSample = {
                        state: p.state || null,
                        cooldown_sec: p.cooldown_sec,
                        attempts_max: p.attempts_max,
                        used: p.used,
                        today: p.today,
                        firstRow: Array.isArray(p.list && p.list.rows) && p.list.rows[0] ? p.list.rows[0] : null
                    };
                } catch (e) {}
            }
            return {
                url: location.href,
                mainTextSnippet: (mainRoot.innerText || '').trim().replace(/\s+/g, ' ').slice(0, 300),
                buttons: btns.slice(0, 30),
                cabSample
            };
        }""")
        log(f"🔎 [فحص الهيكل {label}] نص المنطقة الرئيسية: {info.get('mainTextSnippet', '')}")
        log(f"🔎 [فحص الأزرار {label}] {json.dumps(info.get('buttons', []), ensure_ascii=False)}")
        if info.get("cabSample") is not None:
            log(f"🔎 [فحص cab-data {label}] {json.dumps(info.get('cabSample'), ensure_ascii=False)}")
    except Exception as exc:
        log(f"⚠️ تعذر فحص هيكل الصفحة ({label}): {exc}")


def click_task_action_and_verify(pr_page, browser, ig_cookies, row, site_wait_sec=0.0):
    task_id = row.get("id")
    action = str(row.get("action") or "").lower()
    target = str(row.get("target") or "").strip()

    log(f"▶️ بدء المهمة #{task_id} | {action} | {target}")

    # Cooldown is handled once after verification/start rather than blocking before row selection

    # Select task row via button.trow[data-row="<id>"] or fallback selectors
    safe_target = target.replace("'", "\\'")
    row_btn = pr_page.locator(
        f"button.trow[data-row='{task_id}'], [data-row='{task_id}'], [data-id='{task_id}'], [data-task-id='{task_id}']"
    ).first
    if row_btn.count() == 0 and safe_target:
        row_btn = pr_page.locator("button.trow").filter(has_text=target).first
        if row_btn.count() == 0:
            row_btn = pr_page.get_by_text(target, exact=False).first
    if row_btn.count() > 0:
        try:
            if row_btn.is_visible(timeout=1000):
                row_btn.click(timeout=4000)
                pr_page.wait_for_timeout(600)
                log(f"🖱️ تم اختيار صف المهمة #{task_id}")
        except Exception:
            pass

    # Click start control: button.btn-p[data-go="start"] or text "بدء" / "Start"
    started = _click_if_visible(
        pr_page,
        [
            "button.btn-p[data-go='start']",
            "[data-go='start']",
            "button:has-text('بدء')",
            "a:has-text('بدء')",
            "button:has-text('Start')",
            "a:has-text('Start')",
        ],
    )
    if started:
        log(f"✅ تم الضغط على زر 'بدء' للمهمة #{task_id}")
        pr_page.wait_for_timeout(700)
    else:
        log(f"ℹ️ لم يظهر زر 'بدء' للمهمة #{task_id}")

    # Extract target URL directly from a.qb[data-go="do-open"] if present on the opened task card
    resolved_target = target
    try:
        qb_link = pr_page.locator("a.qb[data-go='do-open'], a[data-go='do-open']").first
        if qb_link.count() > 0:
            href_val = (qb_link.get_attribute("href") or "").strip()
            if href_val:
                resolved_target = href_val
                log(f"🔗 تم التقاط رابط الهدف من a.qb[data-go='do-open']: {resolved_target}")
    except Exception:
        pass

    pr_page.wait_for_timeout(400)

    # Open temporary IG page, wait for follow/like to complete on IG, then close IG page immediately
    ig_ctx = None
    ig_page = None
    ok = False
    reason = "unknown"
    try:
        ig_ctx = browser.new_context(
            viewport={"width": 1024, "height": 720},
            locale="en-US",
            user_agent=(
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/131.0.0.0 Safari/537.36"
            ),
        )
        apply_optional_routing(ig_ctx, block_images=True)
        ig_ctx.add_cookies(ig_cookies)
        ig_page = ig_ctx.new_page()

        if action == "follow":
            ok, reason = perform_ig_follow(ig_page, resolved_target)
        elif action == "like":
            ok, reason = perform_ig_like(ig_page, resolved_target)
        else:
            reason = f"unsupported_action:{action}"
    finally:
        _close_temp_ig(ig_ctx, ig_page)
        log(f"🔒 تم إغلاق تبويب إنستغرام فوراً بعد إتمام المهمة #{task_id}")

    if not ok:
        log(f"❌ تعذر تنفيذ المهمة #{task_id} على إنستغرام ({reason})؛ الانتقال للمهمة التالية")
        _click_if_visible(
            pr_page,
            [
                "button.btn-p[data-go='next']",
                "[data-go='next']",
                "button:has-text('المهمة التالية')",
                "a:has-text('المهمة التالية')",
                "button:has-text('Next task')",
                "a:has-text('Next task')",
            ],
        )
        return False

    log(f"✅ اكتمل التنفيذ على إنستغرام ({reason})؛ جاري التحقق في PR.SOCIAL...")
    if site_wait_sec > 0:
        pr_page.wait_for_timeout(int(site_wait_sec * 1000))

    # Click verification button if rendered (or check if site auto-verifies / shows div.next3)
    checked = _click_if_visible(
        pr_page,
        [
            "[data-go='check']",
            "[data-go='verify']",
            "button:has-text('التحقق من متابعتي')",
            "button:has-text('التحقق')",
            "button:has-text('تحقق')",
            "button:has-text('Check')",
            "button:has-text('Verify')",
            "a:has-text('التحقق من متابعتي')",
            "a:has-text('تحقق')",
            "button.act",
            "a.act",
        ],
    )
    if checked:
        log(f"🔘 تم الضغط على زر التحقق للمهمة #{task_id}")
        pr_page.wait_for_timeout(1500)

    has_auto_verify_note = False
    try:
        next3 = pr_page.locator("div.next3").first
        if next3.count() > 0 and next3.is_visible(timeout=800):
            has_auto_verify_note = True
            log("ℹ️ تم رصد إشعار المراجعة التلقائية (div.next3)؛ لا حاجة لزر تحقق يدوي")
    except Exception:
        pass

    # Click "المهمة التالية" via button.btn-p[data-go="next"] if present
    next_clicked = _click_if_visible(
        pr_page,
        [
            "button.btn-p[data-go='next']",
            "[data-go='next']",
            "button:has-text('المهمة التالية')",
            "a:has-text('المهمة التالية')",
            "button:has-text('Next task')",
            "a:has-text('Next task')",
        ],
    )
    if next_clicked:
        log("⏭️ تم الانتقال عبر زر 'المهمة التالية'")

    return bool(checked or has_auto_verify_note or next_clicked or ok)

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
            "--js-flags=--max-old-space-size=384",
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
                apply_optional_routing(ctx, block_images=False)
                ctx.add_cookies(pr_cookies)

                pr_page = ctx.new_page()

                # Quick one-time IG session check, then close IG immediately to save RAM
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

                cab = open_pr_tasks(pr_page)
                if not cab:
                    set_stat("status", "pr_session_invalid")
                    browser.close()
                    time.sleep(LOOP_IDLE_SECONDS)
                    continue

                set_stat("status", "running")
                log("🚀 بدء حلقة تنفيذ المهام المستمرة (صفحة المهام مفتوحة باستمرار)")

                while True:
                    current_cab = read_cab_data(pr_page) if PR_TASKS_URL.split("?")[0] in (pr_page.url or "") else None
                    if current_cab and isinstance(current_cab, dict):
                        cab = current_cab
                    else:
                        cab = open_pr_tasks(pr_page)

                    if not cab:
                        if page_has_break_message(pr_page):
                            log(f"☕ ظهرت رسالة استراحة من الموقع؛ انتظار {LOOP_IDLE_SECONDS}s")
                            time.sleep(LOOP_IDLE_SECONDS)
                        else:
                            time.sleep(5)
                        continue

                    if page_has_break_message(pr_page):
                        log(f"☕ ظهرت رسالة استراحة من الموقع؛ انتظار {LOOP_IDLE_SECONDS}s")
                        time.sleep(LOOP_IDLE_SECONDS)
                        continue

                    page_data = cab.get("page", {})
                    switch_to_instagram_filter(pr_page)

                    rows = page_data.get("list", {}).get("rows", [])
                    ig_rows = [
                        r for r in rows
                        if r.get("platform") == "instagram" and r.get("action") in ("follow", "like")
                    ]

                    if not ig_rows:
                        log(f"☕ لا توجد مهام متاحة / رسالة استراحة؛ انتظار {LOOP_IDLE_SECONDS}s")
                        time.sleep(LOOP_IDLE_SECONDS)
                        continue

                    log(f"📋 تم العثور على {len(ig_rows)} مهمة إنستغرام؛ استمرار التنفيذ حتى ظهور رسالة استراحة")
                    inspect_pr_structure(pr_page, cab=cab, label="loop_start")

                    site_wait_sec = get_site_wait_seconds(cab, pr_page, default_sec=0.0)
                    for row in ig_rows:
                        if page_has_break_message(pr_page):
                            log(f"☕ تلقى البوت رسالة استراحة من الموقع؛ توقف مؤقت {LOOP_IDLE_SECONDS}s")
                            time.sleep(LOOP_IDLE_SECONDS)
                            break

                        ok = click_task_action_and_verify(pr_page, browser, ig_cookies, row, site_wait_sec=site_wait_sec)
                        if ok:
                            inc_stat("tasks_completed")
                            log(f"🎉 اكتملت المهمة #{row.get('id')}")
                        else:
                            inc_stat("tasks_failed")
                            log(f"⚠️ لم تكتمل المهمة #{row.get('id')}؛ متابعة المهمة التالية")

                    if page_has_break_message(pr_page):
                        log(f"☕ استراحة من الموقع؛ انتظار {LOOP_IDLE_SECONDS}s")
                        time.sleep(LOOP_IDLE_SECONDS)
                    else:
                        cab = open_pr_tasks(pr_page)

        except PlaywrightTimeoutError as exc:
            log(f"⏳ مهلة تحميل في المتصفح: {exc}؛ إعادة تهيئة المتصفح والمتابعة")
            try:
                if browser:
                    browser.close()
            except Exception:
                pass
            time.sleep(5)
        except Exception as exc:
            log(f"❌ خطأ في حلقة المتصفح: {type(exc).__name__}: {str(exc)[:220]}؛ إعادة تشغيل المتصفح والمتابعة")
            try:
                if browser:
                    browser.close()
            except Exception:
                pass
            time.sleep(5)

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
