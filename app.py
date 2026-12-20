import atexit
import base64
import gc
import json
import os
import random
import re
import threading
import time

from flask import Flask, jsonify
from playwright.sync_api import TimeoutError as PlaywrightTimeoutError, sync_playwright

# ============================================================
# Configuration
# ============================================================
PR_BASE_URL = os.getenv("PR_BASE_URL", "https://pr.social").rstrip("/")
PR_TASKS_URL = os.getenv("PR_TASKS_URL", f"{PR_BASE_URL}/tasks?net=instagram")

PR_STORAGE_STATE_FILE = os.getenv("PR_STORAGE_STATE_FILE", "").strip()
IG_STORAGE_STATE_FILE = os.getenv("IG_STORAGE_STATE_FILE", "").strip()
PR_STORAGE_STATE_B64 = os.getenv("PR_STORAGE_STATE_B64", "").strip()
IG_STORAGE_STATE_B64 = os.getenv("IG_STORAGE_STATE_B64", "").strip()

PR_USER_DATA_DIR = os.getenv("PR_USER_DATA_DIR", "").strip()
IG_USER_DATA_DIR = os.getenv("IG_USER_DATA_DIR", "").strip()
USE_PERSISTENT_PROFILE = os.getenv("USE_PERSISTENT_PROFILE", "false").strip().lower() in ("1", "true", "yes")

HEADLESS = os.getenv("HEADLESS", "true").strip().lower() not in ("0", "false", "no")
MAX_TASKS_PER_CYCLE = max(1, int(os.getenv("MAX_TASKS_PER_CYCLE", "50")))
MAX_TASKS_PER_HOUR = max(1, int(os.getenv("MAX_TASKS_PER_HOUR", "8")))
HOURLY_CAP_SLEEP_SEC = max(30, int(os.getenv("HOURLY_CAP_SLEEP_SEC", "180")))

LOOP_IDLE_SECONDS = max(15, int(os.getenv("LOOP_IDLE_SECONDS", "120")))
LOOP_IDLE_MIN_SEC = max(15, int(os.getenv("LOOP_IDLE_MIN_SEC", str(max(60, LOOP_IDLE_SECONDS - 30)))))
LOOP_IDLE_MAX_SEC = max(LOOP_IDLE_MIN_SEC, int(os.getenv("LOOP_IDLE_MAX_SEC", str(LOOP_IDLE_SECONDS + 90))))

BLOCK_HEAVY_MEDIA = os.getenv("BLOCK_HEAVY_MEDIA", "false").strip().lower() in ("1", "true", "yes")

VERIFY_BUTTON_TIMEOUT = max(4, int(os.getenv("VERIFY_BUTTON_TIMEOUT", "8")))
FOLLOW_TIMEOUT = max(8, int(os.getenv("FOLLOW_TIMEOUT", "14")))
LIKE_TIMEOUT = max(6, int(os.getenv("LIKE_TIMEOUT", "12")))

POST_ACTION_WAIT_SEC = max(1, int(os.getenv("POST_ACTION_WAIT_SEC", "14")))
POST_ACTION_WAIT_MIN_SEC = max(2, int(os.getenv("POST_ACTION_WAIT_MIN_SEC", str(max(10, POST_ACTION_WAIT_SEC - 3)))))
POST_ACTION_WAIT_MAX_SEC = max(POST_ACTION_WAIT_MIN_SEC, int(os.getenv("POST_ACTION_WAIT_MAX_SEC", str(POST_ACTION_WAIT_SEC + 12))))

RELOAD_RECHECK_WAIT_SEC = max(1, int(os.getenv("RELOAD_RECHECK_WAIT_SEC", "8")))
RELOAD_RECHECK_WAIT_MIN_SEC = max(2, int(os.getenv("RELOAD_RECHECK_WAIT_MIN_SEC", str(max(5, RELOAD_RECHECK_WAIT_SEC - 2)))))
RELOAD_RECHECK_WAIT_MAX_SEC = max(RELOAD_RECHECK_WAIT_MIN_SEC, int(os.getenv("RELOAD_RECHECK_WAIT_MAX_SEC", str(RELOAD_RECHECK_WAIT_SEC + 7))))

VERIFY_RESPONSE_WAIT = max(2, int(os.getenv("VERIFY_RESPONSE_WAIT", "10")))
VERIFY_RESPONSE_WAIT_MIN_SEC = max(3, int(os.getenv("VERIFY_RESPONSE_WAIT_MIN_SEC", str(max(6, VERIFY_RESPONSE_WAIT - 3)))))
VERIFY_RESPONSE_WAIT_MAX_SEC = max(VERIFY_RESPONSE_WAIT_MIN_SEC, int(os.getenv("VERIFY_RESPONSE_WAIT_MAX_SEC", str(VERIFY_RESPONSE_WAIT + 8))))

BROWSER_RESTART_EVERY_N_TASKS = max(1, int(os.getenv("BROWSER_RESTART_EVERY_N_TASKS", "3")))
BROWSER_RESTART_EVERY_SECONDS = max(60, int(os.getenv("BROWSER_RESTART_EVERY_SECONDS", "300")))
COMPLETED_RETENTION_SEC = max(3600, int(os.getenv("COMPLETED_RETENTION_SEC", "43200")))
WATCHDOG_STALL_SECONDS = max(60, int(os.getenv("WATCHDOG_STALL_SECONDS", "180")))
STATE_FILE = os.getenv("STATE_FILE", "/tmp/bot_state.json")

# ============================================================
# Runtime State
# ============================================================
STATS = {
    "status": "starting",
    "auth_mode": "none",
    "pr_logged_in": False,
    "ig_logged_in": False,
    "pr_cookies_count": 0,
    "ig_cookies_count": 0,
    "tasks_completed": 0,
    "tasks_failed": 0,
    "hourly_completed": 0,
    "max_tasks_per_hour": MAX_TASKS_PER_HOUR,
    "last_log": "Initializing...",
    "started_at": None,
}

stats_lock = threading.RLock()
worker_lock = threading.Lock()
worker_thread = None
watchdog_started = False
last_heartbeat_at = time.time()
restart_worker_requested = False

completed_task_ids = set()
completed_task_times = {}
hourly_completion_timestamps = []
_state_lock = threading.RLock()


def jitter_sec(min_sec, max_sec):
    if max_sec <= min_sec:
        return float(min_sec)
    return round(random.uniform(float(min_sec), float(max_sec)), 2)


def log(msg):
    global last_heartbeat_at
    line = f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {msg}"
    print(line, flush=True)
    with stats_lock:
        STATS["last_log"] = str(msg)
        last_heartbeat_at = time.time()


def set_stat(key, val):
    with stats_lock:
        STATS[key] = val


def inc_stat(key, amount=1):
    with stats_lock:
        STATS[key] = int(STATS.get(key, 0)) + amount


def _prune_hourly_locked(now=None):
    if now is None:
        now = time.time()
    cutoff = now - 3600.0
    hourly_completion_timestamps[:] = [t for t in hourly_completion_timestamps if isinstance(t, (int, float)) and t >= cutoff]
    with stats_lock:
        STATS["hourly_completed"] = len(hourly_completion_timestamps)


def record_hourly_completion():
    with _state_lock:
        now = time.time()
        hourly_completion_timestamps.append(now)
        _prune_hourly_locked(now)


def hourly_cap_reached():
    with _state_lock:
        now = time.time()
        _prune_hourly_locked(now)
        count = len(hourly_completion_timestamps)
        if count >= MAX_TASKS_PER_HOUR:
            oldest = hourly_completion_timestamps[0]
            wait_sec = max(15, int((oldest + 3600.0) - now) + 5)
            return True, count, wait_sec
        return False, count, 0


def get_stats():
    with _state_lock:
        _prune_hourly_locked()
    with stats_lock:
        return dict(STATS)


def save_state():
    try:
        with _state_lock:
            now = time.time()
            for k, ts in list(completed_task_times.items()):
                if now - ts > COMPLETED_RETENTION_SEC:
                    completed_task_times.pop(k, None)
                    completed_task_ids.discard(k)
            payload = {
                "completed": [[k, v] for k, v in completed_task_times.items()],
                "hourly_completions": list(hourly_completion_timestamps),
            }
            parent = os.path.dirname(os.path.abspath(STATE_FILE))
            if parent:
                os.makedirs(parent, exist_ok=True)
            tmp = STATE_FILE + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(payload, f, ensure_ascii=False)
            os.replace(tmp, STATE_FILE)
    except Exception:
        pass


def load_state():
    if not os.path.exists(STATE_FILE):
        return
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            payload = json.load(f)
        now = time.time()
        with _state_lock:
            completed_task_times.clear()
            completed_task_ids.clear()
            hourly_completion_timestamps.clear()
            for k, ts in payload.get("completed", []):
                if isinstance(ts, (int, float)) and now - ts <= COMPLETED_RETENTION_SEC:
                    completed_task_times[k] = float(ts)
            completed_task_ids.update(completed_task_times.keys())
            for ts in payload.get("hourly_completions", []):
                if isinstance(ts, (int, float)) and now - ts <= 3600:
                    hourly_completion_timestamps.append(float(ts))
            _prune_hourly_locked(now)
    except Exception:
        pass


def mark_completed(tid):
    with _state_lock:
        completed_task_ids.add(tid)
        completed_task_times[tid] = time.time()
    save_state()


# ============================================================
# Safe Storage State Normalization (يدعم مخرجات إضافة كروم)
# ============================================================
def _normalize_cookie(c, default_domain):
    if not isinstance(c, dict):
        return None
    name = str(c.get("name") or "").strip()
    value = str(c.get("value") or "").strip()
    if not name:
        return None
    domain = str(c.get("domain") or default_domain).strip()
    path = str(c.get("path") or "/").strip() or "/"
    expires = c.get("expires", c.get("expirationDate", -1))
    try:
        expires = float(expires) if expires is not None else -1
    except Exception:
        expires = -1
    same_site = str(c.get("sameSite") or "Lax").strip().capitalize()
    if same_site not in ("Strict", "Lax", "None"):
        same_site = "Lax"
    return {
        "name": name,
        "value": value,
        "domain": domain,
        "path": path,
        "expires": expires,
        "httpOnly": bool(c.get("httpOnly", False)),
        "secure": bool(c.get("secure", True)),
        "sameSite": same_site,
    }


def normalize_storage_state_file(src_path, dst_path, default_domain):
    if not src_path or not os.path.exists(src_path):
        return None, 0
    with open(src_path, "r", encoding="utf-8") as f:
        data = json.load(f)

    if isinstance(data, list):
        raw_cookies = data
        origins = []
    elif isinstance(data, dict):
        raw_cookies = data.get("cookies") if isinstance(data.get("cookies"), list) else []
        origins = data.get("origins") if isinstance(data.get("origins"), list) else []
    else:
        raise ValueError("Invalid storage state structure")

    cookies = []
    for item in raw_cookies:
        norm = _normalize_cookie(item, default_domain)
        if norm:
            cookies.append(norm)

    normalized = {"cookies": cookies, "origins": origins}
    os.makedirs(os.path.dirname(os.path.abspath(dst_path)), exist_ok=True)
    with open(dst_path, "w", encoding="utf-8") as f:
        json.dump(normalized, f, ensure_ascii=False)
    return dst_path, len(cookies)


def materialize_storage_state(file_path, b64_raw, raw_path, normalized_path, default_domain):
    src = None
    if file_path and os.path.exists(file_path):
        src = file_path
    elif b64_raw:
        cleaned = "".join(b64_raw.split())
        raw_bytes = base64.b64decode(cleaned)
        os.makedirs(os.path.dirname(os.path.abspath(raw_path)), exist_ok=True)
        with open(raw_path, "wb") as f:
            f.write(raw_bytes)
        src = raw_path
    if not src:
        return None, 0
    return normalize_storage_state_file(src, normalized_path, default_domain)


def resolve_auth_sources():
    pr_count = 0
    ig_count = 0
    pr_state = None
    ig_state = None

    try:
        pr_state, pr_count = materialize_storage_state(
            PR_STORAGE_STATE_FILE, PR_STORAGE_STATE_B64,
            "/tmp/pr_storage_raw.json", "/tmp/pr_storage.json", ".pr.social"
        )
    except Exception as exc:
        log(f"⚠️ خطأ في جلسة PR.SOCIAL: {type(exc).__name__}: {exc}")

    try:
        ig_state, ig_count = materialize_storage_state(
            IG_STORAGE_STATE_FILE, IG_STORAGE_STATE_B64,
            "/tmp/ig_storage_raw.json", "/tmp/ig_storage.json", ".instagram.com"
        )
    except Exception as exc:
        log(f"⚠️ خطأ في جلسة Instagram: {type(exc).__name__}: {exc}")

    with stats_lock:
        STATS["pr_cookies_count"] = pr_count
        STATS["ig_cookies_count"] = ig_count

    has_pr = bool(pr_state and pr_count > 0) or bool(USE_PERSISTENT_PROFILE and PR_USER_DATA_DIR)
    has_ig = bool(ig_state and ig_count > 0) or bool(USE_PERSISTENT_PROFILE and IG_USER_DATA_DIR)

    mode = "persistent_profile" if (USE_PERSISTENT_PROFILE and PR_USER_DATA_DIR and IG_USER_DATA_DIR) else ("storage_state" if (has_pr and has_ig) else "none")
    set_stat("auth_mode", mode)
    return has_pr, has_ig, pr_state, ig_state, mode


# ============================================================
# Playwright Helpers
# ============================================================
def browser_args():
    return [
        "--no-sandbox", "--disable-setuid-sandbox",
        "--disable-dev-shm-usage", "--disable-gpu",
        "--disable-extensions", "--mute-audio", "--no-first-run",
        "--disable-blink-features=AutomationControlled",
        "--js-flags=--max-old-space-size=384",
    ]


def apply_light_stealth(context):
    try:
        context.add_init_script("""
            Object.defineProperty(navigator, 'webdriver', { get: () => undefined });
            window.chrome = window.chrome || { runtime: {} };
        """)
    except Exception:
        pass


def apply_optional_routing(context):
    if not BLOCK_HEAVY_MEDIA:
        return
    def _route(route):
        try:
            if route.request.resource_type == "media":
                route.abort()
            else:
                route.continue_()
        except Exception:
            pass
    try:
        context.route("**/*", _route)
    except Exception:
        pass


def open_context(playwright_obj, browser, user_data_dir, storage_state_path, locale, viewport):
    ua = (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    )
    if USE_PERSISTENT_PROFILE and user_data_dir:
        os.makedirs(user_data_dir, exist_ok=True)
        ctx = playwright_obj.chromium.launch_persistent_context(
            user_data_dir=user_data_dir,
            headless=HEADLESS,
            viewport=viewport,
            locale=locale,
            user_agent=ua,
            args=browser_args(),
        )
        apply_light_stealth(ctx)
        apply_optional_routing(ctx)
        return ctx, True

    kwargs = {"viewport": viewport, "locale": locale, "user_agent": ua}
    if storage_state_path and os.path.exists(storage_state_path):
        kwargs["storage_state"] = storage_state_path
    ctx = browser.new_context(**kwargs)
    apply_light_stealth(ctx)
    apply_optional_routing(ctx)
    return ctx, False


def persist_storage_state(ctx, is_persistent, target_path):
    if is_persistent or not target_path:
        return
    try:
        ctx.storage_state(path=target_path)
    except Exception:
        pass


def dismiss_ig_popups(ig_page):
    for sel in [
        "button:has-text('Allow all cookies')",
        "button:has-text('Accept all')",
        "button:has-text('Not now')",
        "button:has-text('ليس الآن')",
    ]:
        try:
            loc = ig_page.locator(sel).first
            if loc.count() > 0 and loc.is_visible(timeout=500):
                loc.click(timeout=1500)
                ig_page.wait_for_timeout(300)
        except Exception:
            pass


def verify_ig_session(ig_page):
    try:
        ig_page.goto("https://www.instagram.com/", wait_until="load", timeout=35000)
        ig_page.wait_for_timeout(1500)
        dismiss_ig_popups(ig_page)
        url = (ig_page.url or "").lower()
        ok = "accounts/login" not in url and "challenge" not in url
        set_stat("ig_logged_in", ok)
        log("✅ جلسة Instagram صالحة" if ok else "⚠️ جلسة Instagram غير صالحة أو تحتاج تحقق")
        return ok
    except Exception:
        set_stat("ig_logged_in", False)
        return False


def read_cab_data(pr_page):
    try:
        raw = pr_page.evaluate("() => document.querySelector('script#cab-data')?.textContent || null")
        return json.loads(raw) if raw else None
    except Exception:
        return None


def extract_rows(cab):
    if not isinstance(cab, dict):
        return []
    for path in [("page", "list", "rows"), ("page", "rows"), ("list", "rows"), ("rows",)]:
        obj = cab
        for k in path:
            obj = obj.get(k) if isinstance(obj, dict) else None
        if isinstance(obj, list):
            return obj
    return []


def open_pr_tasks(pr_page, max_seconds=20):
    try:
        pr_page.goto(PR_TASKS_URL, wait_until="domcontentloaded", timeout=45000)
        deadline = time.time() + max_seconds
        last = None
        while time.time() < deadline:
            cab = read_cab_data(pr_page)
            if cab and isinstance(cab, dict):
                last = cab
                if extract_rows(cab):
                    break
            pr_page.wait_for_timeout(1000)
        if not last:
            set_stat("pr_logged_in", False)
            return None
        frame = last.get("frame") if isinstance(last.get("frame"), dict) else {}
        if frame.get("ok") is False:
            set_stat("pr_logged_in", False)
            return None
        set_stat("pr_logged_in", True)
        return last
    except Exception:
        set_stat("pr_logged_in", False)
        return None


def _extract_username(target):
    if not target:
        return ""
    s = str(target).strip()
    if s.startswith("http"):
        m = re.search(r"instagram\.com/([^/?#&]+)", s)
        if not m:
            return ""
        u = m.group(1).lower()
        return "" if u in ("p", "reel", "tv", "reels", "explore", "accounts", "stories") else u
    return s.lstrip("@").strip().lower()


def perform_ig_follow(ig_page, target):
    username = _extract_username(target)
    if not username:
        return False, "invalid_target"
    try:
        ig_page.goto(f"https://www.instagram.com/{username}/", wait_until="load", timeout=30000)
        ig_page.wait_for_timeout(1500)
        dismiss_ig_popups(ig_page)
        cur = (ig_page.url or "").lower()
        if "accounts/login" in cur or "challenge" in cur:
            return False, "ig_not_logged_in"

        btn = ig_page.locator("main header button, header button").filter(
            has_text=re.compile(r"^(Follow|Follow Back|متابعة|رد المتابعة)$", re.I)
        ).first
        if btn.count() > 0 and btn.is_visible(timeout=1500):
            btn.click(timeout=5000)
            ig_page.wait_for_timeout(int(jitter_sec(POST_ACTION_WAIT_MIN_SEC, POST_ACTION_WAIT_MAX_SEC) * 1000))
            ig_page.reload(wait_until="load", timeout=25000)
            ig_page.wait_for_timeout(1200)
        return True, "follow_checked"
    except Exception as exc:
        return False, f"follow_err:{type(exc).__name__}"


def perform_ig_like(ig_page, target):
    url = str(target or "").strip()
    if not url.startswith("http"):
        return False, "invalid_post_url"
    if not url.endswith("/"):
        url += "/"
    try:
        ig_page.goto(url, wait_until="load", timeout=30000)
        ig_page.wait_for_timeout(1500)
        dismiss_ig_popups(ig_page)
        cur = (ig_page.url or "").lower()
        if "accounts/login" in cur or "challenge" in cur:
            return False, "ig_not_logged_in"

        loc = ig_page.locator("article svg[aria-label='Like'], main svg[aria-label='Like']").first
        if loc.count() > 0:
            parent = loc.locator("xpath=ancestor::button[1] | ancestor::*[@role='button'][1]").first
            (parent if parent.count() > 0 else loc).click(timeout=5000)
            ig_page.wait_for_timeout(int(jitter_sec(POST_ACTION_WAIT_MIN_SEC, POST_ACTION_WAIT_MAX_SEC) * 1000))
            ig_page.reload(wait_until="load", timeout=25000)
            ig_page.wait_for_timeout(1200)
        return True, "like_checked"
    except Exception as exc:
        return False, f"like_err:{type(exc).__name__}"


def _click_verify(pr_page):
    try:
        return bool(pr_page.evaluate(r"""
            () => {
                for (const sel of ['[data-go="check"]','[data-go="verify"]','[data-go="do-check"]','[data-go="do-verify"]']) {
                    const el = document.querySelector(sel);
                    if (el && el.getBoundingClientRect().width > 0) { el.click(); return true; }
                }
                for (const el of document.querySelectorAll('button, a, div[role="button"]')) {
                    const r = el.getBoundingClientRect();
                    if (!r.width || !r.height) continue;
                    const t = (el.textContent || '').replace(/\s+/g, ' ').trim();
                    if (t && t.length <= 50 && (t.includes('التحقق') || t === 'تحقق' || t.toLowerCase() === 'verify')) {
                        el.click(); return true;
                    }
                }
                return false;
            }
        """))
    except Exception:
        return False


def worker_loop():
    global restart_worker_requested
    set_stat("started_at", time.strftime("%Y-%m-%d %H:%M:%S"))
    has_pr, has_ig, pr_state, ig_state, mode = resolve_auth_sources()
    if not has_pr or not has_ig:
        set_stat("status", "missing_session")
        log("🛑 أضف PR_STORAGE_STATE_B64 و IG_STORAGE_STATE_B64 من الإضافة في Render")
        return

    load_state()
    log(f"🔐 وضع الجلسة: {mode}")

    while True:
        if restart_worker_requested:
            restart_worker_requested = False
            time.sleep(3)

        capped, _, h_wait = hourly_cap_reached()
        if capped:
            set_stat("status", "hourly_cap_wait")
            time.sleep(min(HOURLY_CAP_SLEEP_SEC, h_wait))
            continue

        browser = None
        pr_ctx = None
        ig_ctx = None
        try:
            with sync_playwright() as p:
                need_browser = not (USE_PERSISTENT_PROFILE and PR_USER_DATA_DIR and IG_USER_DATA_DIR)
                if need_browser:
                    browser = p.chromium.launch(headless=HEADLESS, args=browser_args())

                pr_ctx, pr_persist = open_context(p, browser, PR_USER_DATA_DIR, pr_state, "ar", {"width": 1280, "height": 800})
                pr_page = pr_ctx.pages[0] if pr_ctx.pages else pr_ctx.new_page()

                ig_ctx, ig_persist = open_context(p, browser, IG_USER_DATA_DIR, ig_state, "en-US", {"width": 1280, "height": 800})
                ig_page = ig_ctx.pages[0] if ig_ctx.pages else ig_ctx.new_page()

                set_stat("status", "verifying_sessions")
                if not verify_ig_session(ig_page):
                    set_stat("status", "ig_session_invalid")
                    time.sleep(jitter_sec(LOOP_IDLE_MIN_SEC, LOOP_IDLE_MAX_SEC))
                    continue

                cab = open_pr_tasks(pr_page, max_seconds=25)
                if not cab:
                    set_stat("status", "pr_session_invalid")
                    time.sleep(jitter_sec(LOOP_IDLE_MIN_SEC, LOOP_IDLE_MAX_SEC))
                    continue

                set_stat("status", "running")
                done_in_session = 0
                started_at = time.time()

                while done_in_session < BROWSER_RESTART_EVERY_N_TASKS:
                    if time.time() - started_at >= BROWSER_RESTART_EVERY_SECONDS:
                        break
                    capped, _, _ = hourly_cap_reached()
                    if capped:
                        break

                    cab = read_cab_data(pr_page) or open_pr_tasks(pr_page, max_seconds=20)
                    if not cab:
                        break

                    rows = [r for r in extract_rows(cab) if r.get("platform") == "instagram" and r.get("action") in ("follow", "like")]
                    row = next((r for r in rows if r.get("id") and r.get("id") not in completed_task_ids), None)
                    if not row:
                        time.sleep(jitter_sec(LOOP_IDLE_MIN_SEC, LOOP_IDLE_MAX_SEC))
                        continue

                    tid = row.get("id")
                    action = str(row.get("action") or "").lower()
                    target = str(row.get("target") or "").strip()

                    try:
                        loc = pr_page.locator("button.btn-p[data-go='start'], [data-go='start'], button:has-text('بدء')").first
                        if loc.count() > 0 and loc.is_visible(timeout=800):
                            loc.click(timeout=3000)
                    except Exception:
                        pass

                    pr_page.wait_for_timeout(VERIFY_BUTTON_TIMEOUT * 1000)
                    ok, reason = perform_ig_follow(ig_page, target) if action == "follow" else perform_ig_like(ig_page, target)
                    log(f"IG #{tid} -> ok={ok} ({reason})")

                    if reason in ("ig_not_logged_in",):
                        set_stat("status", "ig_session_invalid")
                        break

                    if ok and _click_verify(pr_page):
                        pr_page.wait_for_timeout(int(jitter_sec(VERIFY_RESPONSE_WAIT_MIN_SEC, VERIFY_RESPONSE_WAIT_MAX_SEC) * 1000))
                        mark_completed(tid)
                        record_hourly_completion()
                        inc_stat("tasks_completed")
                        done_in_session += 1
                    else:
                        inc_stat("tasks_failed")

                    persist_storage_state(pr_ctx, pr_persist, pr_state)
                    persist_storage_state(ig_ctx, ig_persist, ig_state)
                    time.sleep(jitter_sec(18, 35))

        except PlaywrightTimeoutError as exc:
            log(f"⏳ مهلة: {exc}")
            time.sleep(5)
        except Exception as exc:
            log(f"❌ خطأ: {type(exc).__name__}: {str(exc)[:200]}")
            time.sleep(5)
        finally:
            for obj in (ig_ctx, pr_ctx, browser):
                try:
                    if obj:
                        obj.close()
                except Exception:
                    pass
            gc.collect()
            save_state()


def _watchdog_loop():
    global restart_worker_requested
    while True:
        time.sleep(20)
        try:
            with stats_lock:
                st = STATS.get("status")
                hb = last_heartbeat_at
            alive = worker_thread is not None and worker_thread.is_alive()
            if st in ("running", "hourly_cap_wait") and (not alive or (time.time() - hb > WATCHDOG_STALL_SECONDS)):
                restart_worker_requested = True
        except Exception:
            pass


atexit.register(save_state)
app = Flask(__name__)


def start_worker_once():
    global worker_thread, watchdog_started
    with worker_lock:
        if worker_thread is None or not worker_thread.is_alive():
            worker_thread = threading.Thread(target=worker_loop, name="prsocial-web-worker", daemon=True)
            worker_thread.start()
        if not watchdog_started:
            watchdog_started = True
            threading.Thread(target=_watchdog_loop, name="prsocial-watchdog", daemon=True).start()


@app.before_request
def ensure_started():
    start_worker_once()


@app.route("/")
@app.route("/health")
def health():
    s = get_stats()
    return jsonify({
        "ok": True,
        "status": s.get("status"),
        "auth_mode": s.get("auth_mode"),
        "pr_logged_in": s.get("pr_logged_in"),
        "ig_logged_in": s.get("ig_logged_in"),
        "pr_cookies_count": s.get("pr_cookies_count"),
        "ig_cookies_count": s.get("ig_cookies_count"),
        "tasks_completed": s.get("tasks_completed"),
        "hourly_completed": s.get("hourly_completed"),
    })


if __name__ == "__main__":
    start_worker_once()
    app.run(host="0.0.0.0", port=int(os.getenv("PORT", "10000")), debug=False, threaded=True)
