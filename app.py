import json
import os
import re
import gc
import atexit
import base64
import random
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

# إضافات storage_state (تُستخدم للتهيئة الأولية فقط إذا كان البروفايل فارغاً)
PR_STORAGE_STATE_FILE = os.getenv("PR_STORAGE_STATE_FILE", "").strip()
IG_STORAGE_STATE_FILE = os.getenv("IG_STORAGE_STATE_FILE", "").strip()
PR_STORAGE_STATE_B64 = os.getenv("PR_STORAGE_STATE_B64", "").strip()
IG_STORAGE_STATE_B64 = os.getenv("IG_STORAGE_STATE_B64", "").strip()

# مجلدات البروفايل الثابت (على Render المجاني ضعها في /tmp؛ وعلى Disk/VPS/جهاز ضع مساراً دائماً)
PR_USER_DATA_DIR = os.getenv("PR_USER_DATA_DIR", "/tmp/pr_profile").strip()
IG_USER_DATA_DIR = os.getenv("IG_USER_DATA_DIR", "/tmp/ig_profile").strip()
USE_PERSISTENT_PROFILE = os.getenv("USE_PERSISTENT_PROFILE", "true").strip().lower() not in ("0", "false", "no")

# ثبات البصمة وبروكسي إنستغرام (اختياري)
DEFAULT_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)
PR_USER_AGENT = os.getenv("PR_USER_AGENT", DEFAULT_UA).strip() or DEFAULT_UA
IG_USER_AGENT = os.getenv("IG_USER_AGENT", DEFAULT_UA).strip() or DEFAULT_UA
IG_LOCALE = os.getenv("IG_LOCALE", "en-US").strip() or "en-US"
IG_FIXED_VIEWPORT = os.getenv("IG_FIXED_VIEWPORT", "true").strip().lower() not in ("0", "false", "no")

IG_PROXY_SERVER = os.getenv("IG_PROXY_SERVER", "").strip()
IG_PROXY_USERNAME = os.getenv("IG_PROXY_USERNAME", "").strip()
IG_PROXY_PASSWORD = os.getenv("IG_PROXY_PASSWORD", "").strip()

# إعدادات السلوك وتقليل الشكوك
IG_RELOAD_ON_VERIFY = os.getenv("IG_RELOAD_ON_VERIFY", "false").strip().lower() in ("1", "true", "yes")
IG_CIRCUIT_BREAKER_SEC = max(120, int(os.getenv("IG_CIRCUIT_BREAKER_SEC", "1800")))
IG_RISK_STREAK_THRESHOLD = max(2, int(os.getenv("IG_RISK_STREAK_THRESHOLD", "2")))
TASK_PACING_MIN_SEC = max(5, int(os.getenv("TASK_PACING_MIN_SEC", "15")))
TASK_PACING_MAX_SEC = max(TASK_PACING_MIN_SEC, int(os.getenv("TASK_PACING_MAX_SEC", "45")))

HEADLESS = os.getenv("HEADLESS", "true").strip().lower() not in ("0", "false", "no")
MAX_TASKS_PER_CYCLE = max(1, int(os.getenv("MAX_TASKS_PER_CYCLE", "50")))
MAX_TASKS_PER_HOUR = max(1, int(os.getenv("MAX_TASKS_PER_HOUR", "10")))
HOURLY_CAP_SLEEP_SEC = max(30, int(os.getenv("HOURLY_CAP_SLEEP_SEC", "180")))

LOOP_IDLE_SECONDS = max(15, int(os.getenv("LOOP_IDLE_SECONDS", "120")))
LOOP_IDLE_MIN_SEC = max(15, int(os.getenv("LOOP_IDLE_MIN_SEC", str(max(60, LOOP_IDLE_SECONDS - 30)))))
LOOP_IDLE_MAX_SEC = max(LOOP_IDLE_MIN_SEC, int(os.getenv("LOOP_IDLE_MAX_SEC", str(LOOP_IDLE_SECONDS + 90))))

BLOCK_HEAVY_MEDIA = os.getenv("BLOCK_HEAVY_MEDIA", "false").strip().lower() in ("1", "true", "yes")

VERIFY_PERSISTENCE = os.getenv("VERIFY_PERSISTENCE", "true").strip().lower() in ("1", "true", "yes")
PERSISTENCE_WAIT_SEC = max(1, int(os.getenv("PERSISTENCE_WAIT_SEC", "2")))

RETRY_COOLDOWN_SEC = max(30, int(os.getenv("RETRY_COOLDOWN_SEC", "180")))
SKIP_COOLDOWN_SEC = max(10, int(os.getenv("SKIP_COOLDOWN_SEC", "30")))
MISSING_ROW_COOLDOWN_SEC = max(20, int(os.getenv("MISSING_ROW_COOLDOWN_SEC", "60")))
RATE_LIMIT_WAIT_SEC = max(60, int(os.getenv("RATE_LIMIT_WAIT_SEC", "600")))
MAX_ATTEMPTS_PER_TASK = max(1, int(os.getenv("MAX_ATTEMPTS_PER_TASK", "2")))

VERIFY_BUTTON_TIMEOUT = max(4, int(os.getenv("VERIFY_BUTTON_TIMEOUT", "8")))
FOLLOW_TIMEOUT = max(8, int(os.getenv("FOLLOW_TIMEOUT", "14")))
LIKE_TIMEOUT = max(6, int(os.getenv("LIKE_TIMEOUT", "12")))

POST_ACTION_WAIT_SEC = max(1, int(os.getenv("POST_ACTION_WAIT_SEC", "12")))
POST_ACTION_WAIT_MIN_SEC = max(2, int(os.getenv("POST_ACTION_WAIT_MIN_SEC", str(max(8, POST_ACTION_WAIT_SEC - 3)))))
POST_ACTION_WAIT_MAX_SEC = max(POST_ACTION_WAIT_MIN_SEC, int(os.getenv("POST_ACTION_WAIT_MAX_SEC", str(POST_ACTION_WAIT_SEC + 10))))

RELOAD_RECHECK_WAIT_SEC = max(1, int(os.getenv("RELOAD_RECHECK_WAIT_SEC", "8")))
RELOAD_RECHECK_WAIT_MIN_SEC = max(2, int(os.getenv("RELOAD_RECHECK_WAIT_MIN_SEC", str(max(5, RELOAD_RECHECK_WAIT_SEC - 2)))))
RELOAD_RECHECK_WAIT_MAX_SEC = max(RELOAD_RECHECK_WAIT_MIN_SEC, int(os.getenv("RELOAD_RECHECK_WAIT_MAX_SEC", str(RELOAD_RECHECK_WAIT_SEC + 7))))

VERIFY_RESPONSE_WAIT = max(2, int(os.getenv("VERIFY_RESPONSE_WAIT", "10")))
VERIFY_RESPONSE_WAIT_MIN_SEC = max(3, int(os.getenv("VERIFY_RESPONSE_WAIT_MIN_SEC", str(max(6, VERIFY_RESPONSE_WAIT - 3)))))
VERIFY_RESPONSE_WAIT_MAX_SEC = max(VERIFY_RESPONSE_WAIT_MIN_SEC, int(os.getenv("VERIFY_RESPONSE_WAIT_MAX_SEC", str(VERIFY_RESPONSE_WAIT + 8))))

# ============================================================
# Strict Memory / Recovery Config
# ============================================================
MEMORY_MAX_MB = max(180, int(os.getenv("MEMORY_MAX_MB", "310")))
JS_HEAP_MAX_MB = max(160, int(os.getenv("JS_HEAP_MAX_MB", "256")))
MAX_STATE_ENTRIES = max(200, int(os.getenv("MAX_STATE_ENTRIES", "2000")))
BROWSER_RESTART_EVERY_N_TASKS = max(1, int(os.getenv("BROWSER_RESTART_EVERY_N_TASKS", "3")))
BROWSER_RESTART_EVERY_SECONDS = max(60, int(os.getenv("BROWSER_RESTART_EVERY_SECONDS", "300")))
CLEANUP_INTERVAL_SEC = max(30, int(os.getenv("CLEANUP_INTERVAL_SEC", "75")))
COMPLETED_RETENTION_SEC = max(3600, int(os.getenv("COMPLETED_RETENTION_SEC", "43200")))
WATCHDOG_STALL_SECONDS = max(90, int(os.getenv("WATCHDOG_STALL_SECONDS", "240")))
STATE_FILE = os.getenv("STATE_FILE", "bot_state.json")

# ============================================================
# Runtime State
# ============================================================
STATS = {
    "status": "starting", "auth_mode": "persistent_profile",
    "pr_logged_in": False, "ig_logged_in": False,
    "tasks_completed": 0, "tasks_failed": 0, "tasks_skipped": 0,
    "tasks_no_verify_button": 0, "tasks_stuck_resolved": 0,
    "tasks_verified_after_fail": 0, "tasks_url_mismatch": 0,
    "tasks_no_url": 0, "tasks_reverted": 0,
    "hourly_completed": 0, "max_tasks_per_hour": MAX_TASKS_PER_HOUR,
    "last_log": "Initializing...", "started_at": None,
    "today_sum": 0, "today_tasks": 0, "uncredited_warning": 0,
    "unsupported_tasks": {},
    "ig_risk_streak": 0,
    "ig_circuit_open_until": 0.0,
    "ig_proxy_enabled": bool(IG_PROXY_SERVER),
}

stats_lock = threading.RLock()
worker_lock = threading.Lock()
worker_started = False
worker_thread = None
watchdog_started = False
last_heartbeat_at = time.time()

recently_attempted = {}
attempted_reasons = {}
missing_rows = {}
task_attempts = {}
completed_task_ids = set()
completed_task_times = {}
hourly_completion_timestamps = []

_state_lock = threading.RLock()
_FORCE_RELOAD_FLAG = False
_state_save_failed_logged = False


def jitter_sec(min_sec, max_sec):
    if max_sec <= min_sec:
        return float(min_sec)
    return round(random.uniform(float(min_sec), float(max_sec)), 2)


def touch_heartbeat():
    global last_heartbeat_at
    with stats_lock:
        last_heartbeat_at = time.time()


def sleep_with_heartbeat(seconds, step=15.0):
    remaining = max(0.0, float(seconds))
    while remaining > 0:
        chunk = min(step, remaining)
        time.sleep(chunk)
        remaining -= chunk
        touch_heartbeat()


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


def log(msg):
    line = f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {msg}"
    print(line, flush=True)
    with stats_lock:
        STATS["last_log"] = str(msg)
    touch_heartbeat()


def set_stat(key, val):
    with stats_lock:
        STATS[key] = val


def inc_stat(key, amount=1):
    with stats_lock:
        STATS[key] = int(STATS.get(key, 0)) + amount


def get_stats():
    with _state_lock:
        _prune_hourly_locked()
    with stats_lock:
        return dict(STATS)


# ============================================================
# Risk / Circuit Breaker Helpers
# ============================================================
def record_ig_outcome(ok, reason):
    risk_reasons = {
        "ig_challenge", "ig_captcha", "ig_suspended", "ig_rate_limited",
        "ig_not_logged_in", "follow_reverted_after_reload",
        "follow_reverted_after_recheck", "like_reverted_after_reload",
        "like_reverted_after_recheck",
    }
    with stats_lock:
        if ok and reason not in risk_reasons:
            STATS["ig_risk_streak"] = 0
            return False

        if reason in risk_reasons:
            streak = int(STATS.get("ig_risk_streak", 0)) + 1
            STATS["ig_risk_streak"] = streak
            hard_block = reason in ("ig_challenge", "ig_captcha", "ig_suspended", "ig_rate_limited", "ig_not_logged_in")
            if hard_block or streak >= IG_RISK_STREAK_THRESHOLD:
                until = time.time() + IG_CIRCUIT_BREAKER_SEC
                STATS["ig_circuit_open_until"] = max(float(STATS.get("ig_circuit_open_until", 0.0)), until)
                STATS["ig_risk_streak"] = 0
                return True
    return False


def ig_circuit_open():
    now = time.time()
    with stats_lock:
        until = float(STATS.get("ig_circuit_open_until", 0.0))
        if until > now:
            return True, int(until - now)
        STATS["ig_circuit_open_until"] = 0.0
        return False, 0


def _build_ig_proxy():
    if not IG_PROXY_SERVER:
        return None
    proxy = {"server": IG_PROXY_SERVER}
    if IG_PROXY_USERNAME:
        proxy["username"] = IG_PROXY_USERNAME
    if IG_PROXY_PASSWORD:
        proxy["password"] = IG_PROXY_PASSWORD
    return proxy


# ============================================================
# Memory / State Persistence Helpers
# ============================================================
def _read_cgroup_memory_mb():
    for path in (
        "/sys/fs/cgroup/memory.current",
        "/sys/fs/cgroup/memory/memory.usage_in_bytes",
    ):
        try:
            if os.path.exists(path):
                with open(path, "r") as f:
                    val = int(f.read().strip())
                    if val > 0:
                        return val / (1024.0 * 1024.0)
        except Exception:
            pass
    return 0.0


def get_memory_mb():
    cg = _read_cgroup_memory_mb()
    if cg > 0:
        return cg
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


def _trim_dict_to_cap(d, cap):
    if len(d) <= cap:
        return
    items = sorted(d.items(), key=lambda kv: kv[1] if isinstance(kv[1], (int, float)) else 0.0)
    for k, _ in items[:len(d) - cap]:
        d.pop(k, None)


def _request_force_reload():
    global _FORCE_RELOAD_FLAG
    _FORCE_RELOAD_FLAG = True


def _consume_force_reload():
    global _FORCE_RELOAD_FLAG
    v = _FORCE_RELOAD_FLAG
    _FORCE_RELOAD_FLAG = False
    return v


def _prune_state_locked(now=None):
    if now is None:
        now = time.time()
    _prune_hourly_locked(now)
    for d in (recently_attempted, missing_rows):
        for k, ts in list(d.items()):
            if not isinstance(ts, (int, float)) or now - ts > 3600:
                d.pop(k, None)
    _trim_dict_to_cap(recently_attempted, MAX_STATE_ENTRIES)
    _trim_dict_to_cap(missing_rows, MAX_STATE_ENTRIES)

    for k in list(task_attempts.keys()):
        if k not in recently_attempted:
            task_attempts.pop(k, None)
    for k in list(attempted_reasons.keys()):
        if k not in recently_attempted:
            attempted_reasons.pop(k, None)
    for k, ts in list(completed_task_times.items()):
        if not isinstance(ts, (int, float)) or now - ts > COMPLETED_RETENTION_SEC:
            completed_task_times.pop(k, None)
            completed_task_ids.discard(k)
    _trim_dict_to_cap(completed_task_times, MAX_STATE_ENTRIES)
    completed_task_ids.intersection_update(completed_task_times.keys())


def save_state():
    global _state_save_failed_logged
    try:
        with _state_lock:
            _prune_state_locked()
            data = {
                "saved_at": time.time(),
                "completed": [[k, v] for k, v in completed_task_times.items()],
                "recently_attempted": [[k, v] for k, v in recently_attempted.items()],
                "missing_rows": [[k, v] for k, v in missing_rows.items()],
                "task_attempts": [[k, v] for k, v in task_attempts.items() if k in recently_attempted],
                "attempted_reasons": [[k, v] for k, v in attempted_reasons.items() if k in recently_attempted],
                "hourly_completions": list(hourly_completion_timestamps),
            }
            parent = os.path.dirname(os.path.abspath(STATE_FILE))
            if parent:
                os.makedirs(parent, exist_ok=True)
            tmp = STATE_FILE + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False)
            os.replace(tmp, STATE_FILE)
    except Exception as exc:
        if not _state_save_failed_logged:
            _state_save_failed_logged = True
            log(f"⚠️ تعذر حفظ الحالة: {type(exc).__name__}")


def load_state():
    global completed_task_ids
    if not os.path.exists(STATE_FILE):
        return False
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception as exc:
        log(f"⚠️ تعذر قراءة ملف الحالة: {type(exc).__name__}")
        return False
    try:
        with _state_lock:
            completed_task_times.clear()
            completed_task_ids.clear()
            recently_attempted.clear()
            missing_rows.clear()
            task_attempts.clear()
            attempted_reasons.clear()
            hourly_completion_timestamps.clear()
            now = time.time()
            for pair in data.get("completed", []):
                if isinstance(pair, list) and len(pair) == 2:
                    k, ts = pair
                    if isinstance(ts, (int, float)) and now - ts <= COMPLETED_RETENTION_SEC:
                        completed_task_times[k] = float(ts)
            for pair in data.get("recently_attempted", []):
                if isinstance(pair, list) and len(pair) == 2:
                    k, ts = pair
                    if isinstance(ts, (int, float)) and now - ts <= 3600:
                        recently_attempted[k] = float(ts)
            for pair in data.get("missing_rows", []):
                if isinstance(pair, list) and len(pair) == 2:
                    k, ts = pair
                    if isinstance(ts, (int, float)) and now - ts <= 3600:
                        missing_rows[k] = float(ts)
            for pair in data.get("task_attempts", []):
                if isinstance(pair, list) and len(pair) == 2:
                    k, v = pair
                    if k in recently_attempted:
                        task_attempts[k] = int(v)
            for pair in data.get("attempted_reasons", []):
                if isinstance(pair, list) and len(pair) == 2:
                    k, v = pair
                    if k in recently_attempted:
                        attempted_reasons[k] = str(v)
            for ts in data.get("hourly_completions", []):
                if isinstance(ts, (int, float)) and now - ts <= 3600:
                    hourly_completion_timestamps.append(float(ts))
            _prune_state_locked(now)
            completed_task_ids.update(completed_task_times.keys())
        log(f"♻️ تم استرجاع حالة سابقة: مكتمل={len(completed_task_ids)} محاولات={len(recently_attempted)} آخر_ساعة={len(hourly_completion_timestamps)}")
        return True
    except Exception as exc:
        log(f"⚠️ خطأ أثناء استرجاع الحالة: {type(exc).__name__}")
        return False


def cleanup_memory(reason=""):
    try:
        with _state_lock:
            before = len(recently_attempted) + len(missing_rows) + len(completed_task_times)
            _prune_state_locked()
            after = len(recently_attempted) + len(missing_rows) + len(completed_task_times)
        gc.collect()
        save_state()
        mem = get_memory_mb()
        tag = f" ({reason})" if reason else ""
        log(f"🧹 تنظيف ذاكرة{tag} | removed={max(0, before - after)} | completed={len(completed_task_ids)} attempts={len(recently_attempted)} missing={len(missing_rows)} mem={mem:.0f}MB")
    except Exception as exc:
        log(f"⚠️ خطأ في تنظيف الذاكرة: {type(exc).__name__}")


def mark_completed(tid):
    with _state_lock:
        completed_task_ids.add(tid)
        completed_task_times[tid] = time.time()
        _trim_dict_to_cap(completed_task_times, MAX_STATE_ENTRIES)
        completed_task_ids.intersection_update(completed_task_times.keys())
    save_state()


# ============================================================
# Cookies & Persistent Profile Helpers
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


def _extract_initial_cookies(file_path, b64_raw, raw_cookies_json, default_domain):
    src_data = None
    if file_path and os.path.exists(file_path):
        try:
            with open(file_path, "r", encoding="utf-8") as f:
                src_data = json.load(f)
        except Exception:
            src_data = None
    elif b64_raw:
        try:
            cleaned = "".join(b64_raw.split())
            raw_bytes = base64.b64decode(cleaned)
            src_data = json.loads(raw_bytes.decode("utf-8"))
        except Exception as exc:
            log(f"⚠️ خطأ فك Base64 لـ {default_domain}: {type(exc).__name__}")
            src_data = None

    if isinstance(src_data, dict):
        raw_cookies = src_data.get("cookies") if isinstance(src_data.get("cookies"), list) else []
        cookies = parse_cookies(json.dumps(raw_cookies, ensure_ascii=False), default_domain)
        if cookies:
            return cookies
    elif isinstance(src_data, list):
        cookies = parse_cookies(json.dumps(src_data, ensure_ascii=False), default_domain)
        if cookies:
            return cookies

    return parse_cookies(raw_cookies_json, default_domain)


def _profile_is_initialized(user_data_dir):
    marker = os.path.join(user_data_dir, ".profile_ready")
    return os.path.exists(marker) and os.path.isdir(os.path.join(user_data_dir, "Default"))


def _clear_stale_locks(user_data_dir):
    for lock_name in ("SingletonLock", "SingletonCookie", "SingletonSocket"):
        p = os.path.join(user_data_dir, lock_name)
        try:
            if os.path.lexists(p):
                os.unlink(p)
        except Exception:
            pass


def _persistent_args():
    return [
        "--no-sandbox", "--disable-setuid-sandbox",
        "--disable-dev-shm-usage", "--disable-gpu",
        "--disable-extensions", "--mute-audio", "--no-first-run",
        "--disable-blink-features=AutomationControlled",
        "--disable-background-timer-throttling",
        "--disable-backgrounding-occluded-windows",
        "--disable-renderer-backgrounding",
        "--disable-ipc-flooding-protection",
        f"--js-flags=--max-old-space-size={JS_HEAP_MAX_MB}",
    ]


def _close_context_safely(ctx, user_data_dir=None):
    if ctx:
        try:
            for pg in list(ctx.pages):
                try:
                    if not pg.is_closed():
                        pg.close()
                except Exception:
                    pass
        except Exception:
            pass
        try:
            ctx.close()
        except Exception:
            pass
    if USE_PERSISTENT_PROFILE and user_data_dir:
        _clear_stale_locks(user_data_dir)


def ensure_persistent_profile(playwright_obj, user_data_dir, locale, user_agent, cookies, domain_label, proxy=None):
    os.makedirs(user_data_dir, exist_ok=True)
    _clear_stale_locks(user_data_dir)

    if _profile_is_initialized(user_data_dir):
        return True

    if not cookies:
        return False

    log(f"💉 تهيئة البروفايل الثابت لـ {domain_label} مرة واحدة ({user_data_dir})")
    ctx = None
    try:
        kwargs = {
            "user_data_dir": user_data_dir,
            "headless": HEADLESS,
            "viewport": {"width": 1280, "height": 800},
            "locale": locale,
            "user_agent": user_agent,
            "args": _persistent_args(),
        }
        if proxy:
            kwargs["proxy"] = proxy
        ctx = playwright_obj.chromium.launch_persistent_context(**kwargs)
        apply_light_stealth(ctx)
        ctx.add_cookies(cookies)
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        target_url = "https://www.instagram.com/" if "instagram" in domain_label.lower() else PR_TASKS_URL
        try:
            page.goto(target_url, wait_until="domcontentloaded", timeout=25000)
            page.wait_for_timeout(1500)
        except Exception:
            pass
        with open(os.path.join(user_data_dir, ".profile_ready"), "w", encoding="utf-8") as f:
            f.write(time.strftime("%Y-%m-%d %H:%M:%S"))
        return True
    except Exception as exc:
        log(f"⚠️ فشل تهيئة بروفايل {domain_label}: {type(exc).__name__}")
        return False
    finally:
        _close_context_safely(ctx, user_data_dir)
        gc.collect()


def open_persistent_context(playwright_obj, user_data_dir, locale, user_agent, viewport, proxy=None):
    os.makedirs(user_data_dir, exist_ok=True)
    _clear_stale_locks(user_data_dir)
    kwargs = {
        "user_data_dir": user_data_dir,
        "headless": HEADLESS,
        "viewport": viewport,
        "locale": locale,
        "user_agent": user_agent,
        "args": _persistent_args(),
    }
    if proxy:
        kwargs["proxy"] = proxy
    ctx = playwright_obj.chromium.launch_persistent_context(**kwargs)
    apply_light_stealth(ctx)
    apply_optional_routing(ctx)
    return ctx


# ============================================================
# Routing & Stealth Helpers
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


def apply_light_stealth(context):
    try:
        context.add_init_script("""
            Object.defineProperty(navigator, 'webdriver', { get: () => undefined });
            window.chrome = window.chrome || { runtime: {} };
        """)
    except Exception:
        pass


def new_ig_context(playwright_obj, browser, ig_cookies):
    if IG_FIXED_VIEWPORT:
        vp = {"width": 1280, "height": 800}
    else:
        viewports = [
            {"width": 1280, "height": 800},
            {"width": 1366, "height": 768},
            {"width": 1440, "height": 900},
        ]
        vp = random.choice(viewports)

    if USE_PERSISTENT_PROFILE and IG_USER_DATA_DIR:
        return open_persistent_context(
            playwright_obj, IG_USER_DATA_DIR, IG_LOCALE, IG_USER_AGENT, vp, proxy=_build_ig_proxy()
        )

    kwargs = {
        "viewport": vp,
        "locale": IG_LOCALE,
        "user_agent": IG_USER_AGENT,
    }
    proxy = _build_ig_proxy()
    if proxy:
        kwargs["proxy"] = proxy
    ctx = browser.new_context(**kwargs)
    apply_light_stealth(ctx)
    apply_optional_routing(ctx)
    ctx.add_cookies(ig_cookies)
    return ctx


def _close_temp_ig(ig_ctx, ig_page):
    try:
        if ig_page and not ig_page.is_closed():
            ig_page.close()
    except Exception:
        pass
    _close_context_safely(ig_ctx, IG_USER_DATA_DIR)
    gc.collect()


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
                ig_page.wait_for_timeout(random.randint(200, 500))
        except Exception:
            pass


def _wait_ig_full_load(ig_page, timeout_ms=30000):
    try:
        ig_page.wait_for_load_state("load", timeout=min(timeout_ms, 15000))
    except Exception:
        pass
    try:
        ig_page.wait_for_load_state("domcontentloaded", timeout=min(timeout_ms, 10000))
    except Exception:
        pass
    ig_page.wait_for_timeout(random.randint(1000, 2200))
    dismiss_ig_popups(ig_page)
    ig_page.wait_for_timeout(random.randint(400, 900))


# ============================================================
# Target Helpers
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
        ig_page.goto("https://www.instagram.com/", wait_until="load", timeout=35000)
        _wait_ig_full_load(ig_page, timeout_ms=20000)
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
        if "try again later" in body or "suspicious" in body or "automated behavior" in body:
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
                        if (/\d/.test(txt)) continue;
                        if (txt.length > 25) continue;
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
                        if (/\d/.test(txt)) continue;
                        if (txt.length > 25) continue;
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
                        if (/\d/.test(txt)) continue;
                        if (txt.length > 25) continue;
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


def perform_ig_follow(ig_page, target, task_id="", browser=None, ig_cookies=None):
    username = _extract_username_from_target(target)
    if not username:
        return False, "invalid_target"

    url = f"https://www.instagram.com/{username}/"

    try:
        ig_page.goto(url, wait_until="load", timeout=30000)
        try:
            ig_page.wait_for_selector("main, header", timeout=10000)
        except Exception:
            pass
        _wait_ig_full_load(ig_page, timeout_ms=20000)

        actual_username = _extract_username_from_url(ig_page.url)
        if actual_username and actual_username != username:
            inc_stat("tasks_url_mismatch")
            log(f"🚨 [#{task_id}] URL mismatch: want @{username}, got @{actual_username}")
            return False, "url_mismatch"

        health = _ig_page_health_check(ig_page, task_id)
        if health:
            _ig_diagnose(ig_page, task_id, health)
            return False, health

        initial = _check_follow_state_js(ig_page)
        log(f"📊 [#{task_id}] حالة UI: {initial} (@{username})")

        if initial == 'following':
            return True, "already_following"
        if initial == 'unknown':
            return False, "follow_button_not_found"

        ig_page.wait_for_timeout(random.randint(1200, 2800))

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

        deadline = time.time() + FOLLOW_TIMEOUT
        ui_confirmed = False
        while time.time() < deadline:
            if _check_follow_state_js(ig_page) == 'following':
                ui_confirmed = True
                break
            ig_page.wait_for_timeout(450)

        if not ui_confirmed:
            return False, "follow_not_confirmed_ui"

        post_wait = jitter_sec(POST_ACTION_WAIT_MIN_SEC, POST_ACTION_WAIT_MAX_SEC)
        log(f"⏳ [#{task_id}] انتظار {post_wait}s للتحقق")
        ig_page.wait_for_timeout(int(post_wait * 1000))

        if not IG_RELOAD_ON_VERIFY:
            state_now = _check_follow_state_js(ig_page)
            if state_now == 'follow':
                inc_stat("tasks_reverted")
                return False, "follow_reverted_after_reload"
            return True, "followed_verified_soft"

        try:
            ig_page.reload(wait_until="load", timeout=25000)
            _wait_ig_full_load(ig_page, timeout_ms=20000)
        except Exception as exc:
            log(f"⚠️ [#{task_id}] reload فشل: {exc}")

        final_state = _check_follow_state_js(ig_page)
        log(f"🔍 [#{task_id}] بعد {post_wait}s+reload: {final_state}")

        if final_state == 'follow':
            log(f"❌ [#{task_id}] REVERTED بعد reload")
            inc_stat("tasks_reverted")
            return False, "follow_reverted_after_reload"

        if final_state != 'following':
            log(f"⚠️ [#{task_id}] حالة غير معروفة بعد reload")
            return False, "follow_state_unknown"

        recheck_wait = jitter_sec(RELOAD_RECHECK_WAIT_MIN_SEC, RELOAD_RECHECK_WAIT_MAX_SEC)
        ig_page.wait_for_timeout(int(recheck_wait * 1000))
        recheck_state = _check_follow_state_js(ig_page)
        log(f"🔍 [#{task_id}] إعادة فحص بعد {recheck_wait}s: {recheck_state}")

        if recheck_state == 'follow':
            log(f"❌ [#{task_id}] REVERTED بعد إعادة الفحص")
            inc_stat("tasks_reverted")
            return False, "follow_reverted_after_recheck"

        if recheck_state != 'following':
            log(f"⚠️ [#{task_id}] حالة غير مؤكدة بعد إعادة الفحص")
            return False, "follow_recheck_unknown"

        return True, "followed_verified_reload"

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
                    const el = container.querySelector(`[aria-label="${label}"], svg[aria-label="${label}"]`);
                    if (el) {
                        const r = el.getBoundingClientRect();
                        if (r.width > 0 && r.height > 0) return 'liked';
                    }
                }
                for (const label of ['Like', 'إعجاب']) {
                    const el = container.querySelector(`[aria-label="${label}"], svg[aria-label="${label}"]`);
                    if (el) {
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


def perform_ig_like(ig_page, target, task_id="", browser=None, ig_cookies=None):
    url = extract_ig_target_url(target)
    if not url:
        return False, "invalid_post_url"
    if not url.endswith("/"):
        url = url + "/"

    try:
        ig_page.goto(url, wait_until="load", timeout=30000)
        try:
            ig_page.wait_for_selector("article, main section, [role='main']", timeout=12000)
        except Exception:
            pass
        _wait_ig_full_load(ig_page, timeout_ms=20000)

        health = _ig_page_health_check(ig_page, task_id)
        if health:
            _ig_diagnose(ig_page, task_id, health)
            return False, health

        state = _get_main_post_like_state(ig_page)
        log(f"📊 [#{task_id}] حالة الإعجاب: {state}")

        if state == 'liked':
            return True, "already_liked"
        if state in ('unknown', 'no_container'):
            return False, "like_button_not_found"

        ig_page.wait_for_timeout(random.randint(1200, 2600))

        log(f"👆 [#{task_id}] النقر على Like")
        clicked = False
        click_method = "none"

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

        deadline = time.time() + LIKE_TIMEOUT
        ui_confirmed = False
        while time.time() < deadline:
            if _get_main_post_like_state(ig_page) == 'liked':
                ui_confirmed = True
                break
            ig_page.wait_for_timeout(450)

        if not ui_confirmed:
            return False, "like_not_confirmed"

        post_wait = jitter_sec(POST_ACTION_WAIT_MIN_SEC, POST_ACTION_WAIT_MAX_SEC)
        log(f"⏳ [#{task_id}] انتظار {post_wait}s للتحقق")
        ig_page.wait_for_timeout(int(post_wait * 1000))

        if not IG_RELOAD_ON_VERIFY:
            state_now = _get_main_post_like_state(ig_page)
            if state_now == 'unliked':
                inc_stat("tasks_reverted")
                return False, "like_reverted_after_reload"
            return True, "liked_verified_soft"

        try:
            ig_page.reload(wait_until="load", timeout=25000)
            _wait_ig_full_load(ig_page, timeout_ms=20000)
        except Exception as exc:
            log(f"⚠️ [#{task_id}] reload فشل: {exc}")

        final_state = _get_main_post_like_state(ig_page)
        log(f"🔍 [#{task_id}] بعد {post_wait}s+reload: {final_state}")

        if final_state == 'unliked':
            log(f"❌ [#{task_id}] REVERTED بعد reload")
            inc_stat("tasks_reverted")
            return False, "like_reverted_after_reload"

        if final_state != 'liked':
            log(f"⚠️ [#{task_id}] حالة غير معروفة بعد reload")
            return False, "like_state_unknown"

        recheck_wait = jitter_sec(RELOAD_RECHECK_WAIT_MIN_SEC, RELOAD_RECHECK_WAIT_MAX_SEC)
        ig_page.wait_for_timeout(int(recheck_wait * 1000))
        recheck_state = _get_main_post_like_state(ig_page)
        log(f"🔍 [#{task_id}] إعادة فحص بعد {recheck_wait}s: {recheck_state}")

        if recheck_state == 'unliked':
            log(f"❌ [#{task_id}] REVERTED بعد إعادة الفحص")
            inc_stat("tasks_reverted")
            return False, "like_reverted_after_recheck"

        if recheck_state != 'liked':
            log(f"⚠️ [#{task_id}] حالة غير مؤكدة بعد إعادة الفحص")
            return False, "like_recheck_unknown"

        return True, "liked_verified_reload"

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


# ============================================================
# Stuck detection & resolution
# ============================================================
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
        if _has_open_stuck_button(pr_page):
            return True
        body = pr_page.locator("body").inner_text(timeout=1200) or ""
        return ("لديك مهمة أخرى قيد التنفيذ" in body
                or "مهمة أخرى قيد التنفيذ" in body)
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
    elif ("إعجاب" in head or "لايك" in head or "أعجب" in head) and "إلغاء الإعجاب" not in head:
        action = "like"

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

    if action == "like" and not target and ig_url:
        target = ig_url

    if action == "follow" and not target and ig_url:
        m = re.search(r'instagram\.com/([^/?#&]+)', ig_url)
        if m:
            u = m.group(1).lower()
            if u not in ("p", "reel", "tv", "reels", "explore", "accounts", "stories"):
                target = f"@{u}"

    return action, target


def _resolve_stuck_task(pr_page, browser, ig_cookies, playwright_obj=None):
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

    if _has_start_button_js(pr_page):
        _click_if_visible(pr_page, [
            "button.btn-p[data-go='start']", "[data-go='start']",
            "button:has-text('بدء')", "a:has-text('بدء')",
        ])
        pr_page.wait_for_timeout(800)

    deadline = time.time() + 8
    while time.time() < deadline:
        if _has_verify_button_js(pr_page):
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
                _request_force_reload()
                return True
            pr_page.wait_for_timeout(400)
        try:
            pr_page.reload(wait_until="domcontentloaded", timeout=20000)
            pr_page.wait_for_timeout(2000)
        except Exception:
            pass
        inc_stat("tasks_stuck_resolved")
        _request_force_reload()
        return True

    action, target = _extract_stuck_info(pr_page)
    log(f"🎯 مهمة معلقة: action={action} target={target or '(غير معروف)'}")

    exec_action = action
    exec_target = target

    if (browser or USE_PERSISTENT_PROFILE) and (not exec_action or not exec_target):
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

    ig_ok = False
    ig_reason = "skipped"

    cb_open, cb_rem = ig_circuit_open()
    if cb_open:
        log(f"🛑 Circuit Breaker مفعل لـ IG ({cb_rem}s متبقية) — إلغاء المعلقة")
        _cancel_task(pr_page, "stuck")
        _request_force_reload()
        return True

    if exec_action in ("follow", "like") and exec_target and (browser or USE_PERSISTENT_PROFILE):
        log(f"🔄 تنفيذ {exec_action} على IG: {exec_target[:80]}")
        ig_ctx = None
        ig_page = None
        try:
            ig_ctx = new_ig_context(playwright_obj, browser, ig_cookies)
            ig_page = ig_ctx.pages[0] if ig_ctx.pages else ig_ctx.new_page()
            if exec_action == "follow":
                ig_ok, ig_reason = perform_ig_follow(ig_page, exec_target, task_id="stuck")
            elif exec_action == "like":
                ig_ok, ig_reason = perform_ig_like(ig_page, exec_target, task_id="stuck")
        except Exception as e:
            log(f"⚠️ خطأ IG للمعلقة: {type(e).__name__}")
            ig_reason = f"error_{type(e).__name__}"
        finally:
            _close_temp_ig(ig_ctx, ig_page)

        if record_ig_outcome(ig_ok, ig_reason):
            log(f"🛑 تفعيل Circuit Breaker لـ IG لمدة {IG_CIRCUIT_BREAKER_SEC}s بسبب {ig_reason}")

        log(f"🔒 IG للمعلقة: {'✓ مؤكد' if ig_ok else '✗ فشل'} ({ig_reason})")
    else:
        log("⚠️ لا يمكن تحديد إجراء/هدف للمهمة المعلقة")

    if ig_ok is True:
        log("🔘 ضغط تحقق على المهمة المعلقة (IG مؤكد)")
        verified = False
        deadline = time.time() + 5
        while time.time() < deadline:
            if _click_verify_button(pr_page):
                verified = True
                break
            pr_page.wait_for_timeout(500)

        if verified:
            wait_sec = jitter_sec(VERIFY_RESPONSE_WAIT_MIN_SEC, VERIFY_RESPONSE_WAIT_MAX_SEC)
            log(f"⏳ انتظار استجابة PR.SOCIAL بعد التحقق ({wait_sec}s)...")
            check_deadline = time.time() + max(wait_sec, 8)
            while time.time() < check_deadline:
                if not _task_is_stuck_initial(pr_page):
                    inc_stat("tasks_stuck_resolved")
                    record_hourly_completion()
                    log("✅✅ حُلّت: IG مؤكد + تحقق")
                    _request_force_reload()
                    return True
                pr_page.wait_for_timeout(500)

        log("🚫 التحقق لم يحل المهمة المعلقة رغم تأكيد IG - إلغاء")
        _cancel_task(pr_page, "stuck")
    else:
        log(f"🚫 IG لم يتأكد ({ig_reason}) - إلغاء بدون تحقق")
        _cancel_task(pr_page, "stuck")

    deadline = time.time() + 5
    while time.time() < deadline:
        if not _task_is_stuck_initial(pr_page):
            inc_stat("tasks_stuck_resolved")
            log("✅ حُلّت بالإلغاء")
            _request_force_reload()
            return True
        pr_page.wait_for_timeout(400)

    log("🔄 reload")
    try:
        pr_page.reload(wait_until="domcontentloaded", timeout=25000)
        pr_page.wait_for_timeout(2500)
    except Exception:
        pass
    inc_stat("tasks_stuck_resolved")
    _request_force_reload()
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
        loc = pr_page.locator(
            "a[href*='instagram.com/p/'], a[href*='instagram.com/reel/'], a[href*='instagram.com/tv/']"
        ).first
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
    try:
        body = pr_page.locator("main, [role='dialog']").first.inner_text(timeout=1200) or ""
        m = re.search(r'(https?://(?:www\.)?instagram\.com/(?:p|reel|tv)/[^\s\'"<>]+)', body)
        if m:
            return m.group(1).rstrip('.,;:!?')
    except Exception:
        pass
    return None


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


# ============================================================
# CORE
# ============================================================
def click_task_action_and_verify(pr_page, browser, ig_cookies, row, site_wait_sec=0.0, playwright_obj=None):
    task_id = row.get("id")
    action = str(row.get("action") or "").lower()
    target = str(row.get("target") or "").strip()
    now = time.time()

    cb_open, cb_rem = ig_circuit_open()
    if cb_open:
        log(f"🛑 Circuit Breaker مفعل لـ IG ({cb_rem}s متبقية) — تخطي مؤقت لـ #{task_id}")
        return None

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
        save_state()
        return None

    recently_attempted[task_id] = now
    task_attempts[task_id] = attempts + 1
    log(f"▶️ بدء #{task_id} | {action} | {target or '(بدون)'} (محاولة {attempts+1}/{MAX_ATTEMPTS_PER_TASK})")
    save_state()

    if site_wait_sec > 0:
        pr_page.wait_for_timeout(int(site_wait_sec * 1000))

    if _task_is_stuck_initial(pr_page):
        log(f"⚠️ stuck قبل #{task_id}")
        _resolve_stuck_task(pr_page, browser, ig_cookies, playwright_obj=playwright_obj)
        attempted_reasons[task_id] = "skip"
        save_state()
        return None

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
                    pr_page.wait_for_timeout(random.randint(300, 700))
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
            _resolve_stuck_task(pr_page, browser, ig_cookies, playwright_obj=playwright_obj)
            attempted_reasons[task_id] = "skip"
            save_state()
            return None

        log(f"⏭️ لا زر تحقق بعد {VERIFY_BUTTON_TIMEOUT}s")
        inc_stat("tasks_no_verify_button")
        missing_rows[task_id] = time.time()
        attempted_reasons[task_id] = "skip"
        save_state()
        _click_if_visible(pr_page, ["[data-go='next']", "button:has-text('المهمة التالية')"])
        return None

    if action == "follow":
        username = _extract_username_from_target(target)
        if not username:
            log(f"⏭️ هدف غير صالح: '{target}' - تخطي")
            inc_stat("tasks_skipped")
            attempted_reasons[task_id] = "skip"
            missing_rows[task_id] = time.time()
            save_state()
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
            save_state()
            _click_if_visible(pr_page, ["[data-go='next']"])
            return None
        ig_target = ig_url
        log(f"🔗 Post: {ig_url[:80]}")
    else:
        log(f"⏭️ action غير مدعوم: {action}")
        return None

    ig_ctx = None
    ig_page = None
    ok = False
    reason = "unknown"

    try:
        ig_ctx = new_ig_context(playwright_obj, browser, ig_cookies)
        ig_page = ig_ctx.pages[0] if ig_ctx.pages else ig_ctx.new_page()

        if action == "follow":
            ok, reason = perform_ig_follow(ig_page, ig_target, task_id=task_id)
        elif action == "like":
            ok, reason = perform_ig_like(ig_page, ig_target, task_id=task_id)
    finally:
        _close_temp_ig(ig_ctx, ig_page)

    if record_ig_outcome(ok, reason):
        log(f"🛑 تفعيل Circuit Breaker لـ IG لمدة {IG_CIRCUIT_BREAKER_SEC}s بسبب {reason}")

    log(f"🔒 IG #{task_id} | {'✓ نجاح' if ok else '✗ فشل'} ({reason})")

    if not ok:
        if reason in ("url_mismatch", "ig_challenge", "ig_captcha", "ig_suspended", "ig_rate_limited"):
            log(f"🚫 خطأ حرج ({reason}) - إلغاء")
            _cancel_task(pr_page, task_id)
            attempted_reasons[task_id] = "mismatch"
            save_state()
            return False

        log(f"🚫 IG لم يؤكد ({reason}) - إلغاء بدون تحقق")
        _cancel_task(pr_page, task_id)
        attempted_reasons[task_id] = "fail"
        save_state()
        _click_if_visible(pr_page, ["[data-go='next']", "button:has-text('المهمة التالية')"])
        return False

    log(f"✅ IG أكد ({reason}) - تحقق...")

    checked = False
    deadline = time.time() + 5
    while time.time() < deadline:
        if _click_verify_button(pr_page):
            checked = True
            break
        pr_page.wait_for_timeout(400)

    if checked:
        wait_sec = jitter_sec(VERIFY_RESPONSE_WAIT_MIN_SEC, VERIFY_RESPONSE_WAIT_MAX_SEC)
        log(f"🔘 تحقق #{task_id} (انتظار {wait_sec}s)")
        pr_page.wait_for_timeout(int(wait_sec * 1000))
    else:
        log(f"⚠️ زر التحقق لم يُضغط")

    next_clicked = _click_if_visible(pr_page, [
        "button.btn-p[data-go='next']", "[data-go='next']",
        "button:has-text('المهمة التالية')",
    ])
    if next_clicked:
        log(f"⏭️ التالي")

    if checked:
        mark_completed(task_id)
        record_hourly_completion()
        pacing = jitter_sec(TASK_PACING_MIN_SEC, TASK_PACING_MAX_SEC)
        log(f"🧘 تهدئة بعد المهمة: {pacing}s")
        sleep_with_heartbeat(pacing)
        return True

    return False


def launch_browser(playwright_obj):
    return playwright_obj.chromium.launch(
        headless=HEADLESS,
        args=_persistent_args(),
    )


# ============================================================
# Worker Loop & Watchdog
# ============================================================
def worker_loop():
    set_stat("started_at", time.strftime("%Y-%m-%d %H:%M:%S"))
    pr_cookies = _extract_initial_cookies(PR_STORAGE_STATE_FILE, PR_STORAGE_STATE_B64, PR_COOKIES_RAW, ".pr.social")
    ig_cookies = _extract_initial_cookies(IG_STORAGE_STATE_FILE, IG_STORAGE_STATE_B64, IG_COOKIES_RAW, ".instagram.com")

    load_state()
    cleanup_memory("startup")
    last_cleanup_time = time.time()

    profiles_bootstrapped = False

    while True:
        cb_open, cb_rem = ig_circuit_open()
        if cb_open:
            set_stat("status", "ig_circuit_open")
            sleep_for = min(120, cb_rem)
            log(f"🛑 IG Circuit Breaker مفتوح ({cb_rem}s متبقية) — انتظار {sleep_for}s")
            sleep_with_heartbeat(sleep_for)
            continue

        capped, h_count, h_wait = hourly_cap_reached()
        if capped:
            set_stat("status", "hourly_cap_wait")
            sleep_for = min(HOURLY_CAP_SLEEP_SEC, h_wait)
            log(f"⏸️ وصلنا حد الساعة ({h_count}/{MAX_TASKS_PER_HOUR}) — انتظار {sleep_for}s")
            sleep_with_heartbeat(sleep_for)
            continue

        browser = None
        pr_ctx = None
        restart_browser_reason = None
        try:
            with sync_playwright() as p:
                if USE_PERSISTENT_PROFILE and PR_USER_DATA_DIR and IG_USER_DATA_DIR:
                    if not profiles_bootstrapped:
                        ok_pr = ensure_persistent_profile(
                            p, PR_USER_DATA_DIR, "ar", PR_USER_AGENT, pr_cookies, "PR.SOCIAL"
                        )
                        ok_ig = ensure_persistent_profile(
                            p, IG_USER_DATA_DIR, IG_LOCALE, IG_USER_AGENT, ig_cookies, "Instagram",
                            proxy=_build_ig_proxy(),
                        )
                        if not ok_pr or not ok_ig:
                            set_stat("status", "missing_cookies")
                            log("🛑 يجب ضبط COOKIES أو STORAGE_STATE لتهيئة البروفايل الثابت")
                            return
                        profiles_bootstrapped = True
                        set_stat("auth_mode", "persistent_profile")

                    pr_ctx = open_persistent_context(
                        p, PR_USER_DATA_DIR, "ar", PR_USER_AGENT, {"width": 1280, "height": 800}
                    )
                    pr_page = pr_ctx.pages[0] if pr_ctx.pages else pr_ctx.new_page()
                else:
                    if not pr_cookies or not ig_cookies:
                        set_stat("status", "missing_cookies")
                        log("🛑 يجب ضبط COOKIES أو STORAGE_STATE")
                        return
                    browser = launch_browser(p)
                    pr_ctx = browser.new_context(
                        viewport={"width": 1280, "height": 800},
                        locale="ar",
                        user_agent=PR_USER_AGENT,
                    )
                    apply_light_stealth(pr_ctx)
                    pr_ctx.add_cookies(pr_cookies)
                    pr_page = pr_ctx.new_page()

                set_stat("status", "verifying_sessions")
                ig_ctx_check = None
                ig_page_check = None
                try:
                    ig_ctx_check = new_ig_context(p, browser, ig_cookies)
                    ig_page_check = ig_ctx_check.pages[0] if ig_ctx_check.pages else ig_ctx_check.new_page()
                    if not verify_ig_session(ig_page_check):
                        set_stat("status", "ig_session_invalid")
                        record_ig_outcome(False, "ig_not_logged_in")
                        _close_temp_ig(ig_ctx_check, ig_page_check)
                        _close_context_safely(pr_ctx, PR_USER_DATA_DIR)
                        if browser:
                            try:
                                browser.close()
                            except Exception:
                                pass
                        pr_ctx = None
                        browser = None
                        sleep_with_heartbeat(jitter_sec(LOOP_IDLE_MIN_SEC, LOOP_IDLE_MAX_SEC))
                        continue
                finally:
                    _close_temp_ig(ig_ctx_check, ig_page_check)

                cab = open_pr_tasks(pr_page, wait_for_rows=True, max_seconds=25)
                if not cab:
                    set_stat("status", "pr_session_invalid")
                    _close_context_safely(pr_ctx, PR_USER_DATA_DIR)
                    if browser:
                        try:
                            browser.close()
                        except Exception:
                            pass
                    pr_ctx = None
                    browser = None
                    sleep_with_heartbeat(jitter_sec(LOOP_IDLE_MIN_SEC, LOOP_IDLE_MAX_SEC))
                    continue

                set_stat("status", "running")
                log("🚀 بدء الحلقة")
                last_reload_time = time.time()

                consecutive_empty = 0
                last_today_sum = 0.0
                last_today_tasks = 0
                completed_since_check = 0
                force_reload = False

                tasks_since_restart = 0
                browser_started_at = time.time()

                while True:
                    cb_open, cb_rem = ig_circuit_open()
                    if cb_open:
                        restart_browser_reason = f"ig_circuit_{cb_rem}s"
                        log(f"🛑 إيقاف الحلقة مؤقتاً بسبب IG Circuit Breaker ({cb_rem}s)")
                        break

                    capped, h_count, h_wait = hourly_cap_reached()
                    if capped:
                        restart_browser_reason = f"hourly_cap_{h_count}/{MAX_TASKS_PER_HOUR}"
                        log(f"⏸️ بلوغ حد الساعة ({h_count}/{MAX_TASKS_PER_HOUR}) — إيقاف مؤقت")
                        break

                    if time.time() - last_cleanup_time > CLEANUP_INTERVAL_SEC:
                        cleanup_memory("periodic")
                        last_cleanup_time = time.time()

                    mem_now = get_memory_mb()
                    if mem_now >= MEMORY_MAX_MB:
                        restart_browser_reason = f"memory_{mem_now:.0f}MB"
                        log(f"♻️ إعادة تشغيل المتصفح: {restart_browser_reason}")
                        break

                    if tasks_since_restart >= BROWSER_RESTART_EVERY_N_TASKS:
                        restart_browser_reason = f"tasks_{tasks_since_restart}"
                        log(f"♻️ إعادة تشغيل المتصفح: {restart_browser_reason}")
                        break

                    if time.time() - browser_started_at >= BROWSER_RESTART_EVERY_SECONDS:
                        restart_browser_reason = f"age_{int(time.time() - browser_started_at)}s"
                        log(f"♻️ إعادة تشغيل المتصفح: {restart_browser_reason}")
                        break

                    if _task_is_stuck_initial(pr_page):
                        log("🔍 stuck at cycle start")
                        _resolve_stuck_task(pr_page, browser, ig_cookies, playwright_obj=p)
                        _consume_force_reload()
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
                        sleep_with_heartbeat(10)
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
                        sleep_with_heartbeat(RATE_LIMIT_WAIT_SEC)
                        continue

                    if page_has_break_message(pr_page):
                        idle = jitter_sec(LOOP_IDLE_MIN_SEC, LOOP_IDLE_MAX_SEC)
                        log(f"☕ استراحة {idle}s")
                        sleep_with_heartbeat(idle)
                        continue

                    rows = extract_rows(cab)
                    ig_rows = [
                        r for r in rows
                        if r.get("platform") == "instagram"
                        and r.get("action") in ("follow", "like")
                    ]

                    if not ig_rows:
                        consecutive_empty += 1
                        idle = jitter_sec(LOOP_IDLE_MIN_SEC, LOOP_IDLE_MAX_SEC)
                        log(f"☕ لا مهام IG ({consecutive_empty}) — انتظار {idle}s")
                        try:
                            pr_page.reload(wait_until="domcontentloaded", timeout=25000)
                            pr_page.wait_for_timeout(2500)
                            last_reload_time = time.time()
                        except Exception:
                            pass
                        sleep_with_heartbeat(idle)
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
                        cb_open, cb_rem = ig_circuit_open()
                        if cb_open:
                            restart_browser_reason = f"ig_circuit_{cb_rem}s"
                            break

                        capped, h_count, _ = hourly_cap_reached()
                        if capped:
                            restart_browser_reason = f"hourly_cap_{h_count}/{MAX_TASKS_PER_HOUR}"
                            log(f"⏸️ بلوغ حد الساعة ({h_count}/{MAX_TASKS_PER_HOUR})")
                            break

                        if time.time() - last_cleanup_time > CLEANUP_INTERVAL_SEC:
                            cleanup_memory("periodic_task")
                            last_cleanup_time = time.time()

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
                                mark_completed(tid)
                                continue
                            next_row = r
                            break

                        if not next_row:
                            log(f"⏸️ كل المهام ({len(fresh_ig)}) في cooldown")
                            break

                        site_wait = get_site_wait_seconds(fresh, default_sec=0.0)

                        result = click_task_action_and_verify(
                            pr_page, browser, ig_cookies, next_row,
                            site_wait_sec=site_wait, playwright_obj=p,
                        )

                        if _consume_force_reload():
                            log("🔄 إعادة تحميل قائمة المهام بعد حل مهمة معلقة")
                            force_reload = True
                            break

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
                        tasks_since_restart += 1

                        mem_now = get_memory_mb()
                        if mem_now >= MEMORY_MAX_MB:
                            restart_browser_reason = f"memory_{mem_now:.0f}MB"
                            log(f"♻️ إعادة تشغيل المتصفح: {restart_browser_reason}")
                            break

                        if tasks_since_restart >= BROWSER_RESTART_EVERY_N_TASKS:
                            restart_browser_reason = f"tasks_{tasks_since_restart}"
                            log(f"♻️ إعادة تشغيل المتصفح: {restart_browser_reason}")
                            break

                        if time.time() - browser_started_at >= BROWSER_RESTART_EVERY_SECONDS:
                            restart_browser_reason = f"age_{int(time.time() - browser_started_at)}s"
                            log(f"♻️ إعادة تشغيل المتصفح: {restart_browser_reason}")
                            break

                    if restart_browser_reason:
                        break

                    s = get_stats()
                    log(f"📊 الدورة: {processed} | مكتمل={s['tasks_completed']} آخر_ساعة={s['hourly_completed']}/{MAX_TASKS_PER_HOUR} فشل={s['tasks_failed']} تخطي={s['tasks_skipped']} بلا_تحقق={s['tasks_no_verify_button']} بلا_url={s['tasks_no_url']} معلقة={s['tasks_stuck_resolved']} mismatch={s['tasks_url_mismatch']} reverted={s['tasks_reverted']}")

                    if not force_reload and not page_has_break_message(pr_page):
                        fresh = open_pr_tasks(pr_page, wait_for_rows=True, max_seconds=10)
                        if fresh:
                            cab = fresh
                            last_reload_time = time.time()

                if restart_browser_reason:
                    log(f"♻️ إنهاء جلسة المتصفح: {restart_browser_reason}")
                    _close_context_safely(pr_ctx, PR_USER_DATA_DIR)
                    if browser:
                        try:
                            browser.close()
                        except Exception:
                            pass
                    pr_ctx = None
                    browser = None
                    gc.collect()
                    cleanup_memory("before_browser_restart")
                    sleep_with_heartbeat(jitter_sec(4, 10))

        except MemoryError as exc:
            log(f"🧠 MemoryError: {exc} - إعادة تشغيل العملية")
            _close_context_safely(pr_ctx, PR_USER_DATA_DIR)
            if browser:
                try:
                    browser.close()
                except Exception:
                    pass
            save_state()
            os._exit(1)
        except PlaywrightTimeoutError as exc:
            log(f"⏳ مهلة: {exc}")
            _close_context_safely(pr_ctx, PR_USER_DATA_DIR)
            if browser:
                try:
                    browser.close()
                except Exception:
                    pass
            sleep_with_heartbeat(5)
        except Exception as exc:
            log(f"❌ خطأ: {type(exc).__name__}: {str(exc)[:200]}")
            _close_context_safely(pr_ctx, PR_USER_DATA_DIR)
            if browser:
                try:
                    browser.close()
                except Exception:
                    pass
            sleep_with_heartbeat(5)
        finally:
            _close_context_safely(pr_ctx, PR_USER_DATA_DIR)
            if browser:
                try:
                    browser.close()
                except Exception:
                    pass
            pr_ctx = None
            browser = None
            if USE_PERSISTENT_PROFILE and IG_USER_DATA_DIR:
                _clear_stale_locks(IG_USER_DATA_DIR)
            gc.collect()
            save_state()
            try:
                log(f"🧠 الذاكرة بعد إغلاق المتصفح: {get_memory_mb():.0f}MB")
            except Exception:
                pass


def _watchdog_loop():
    while True:
        time.sleep(20)
        try:
            with stats_lock:
                st = STATS.get("status")
                hb = last_heartbeat_at
            alive = worker_thread is not None and worker_thread.is_alive()
            if st in ("running", "hourly_cap_wait", "ig_circuit_open") and (not alive or (time.time() - hb > WATCHDOG_STALL_SECONDS)):
                stalled_for = int(time.time() - hb)
                print(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] 🛡️ Watchdog: توقف أو تعليق ({stalled_for}s, alive={alive}) - إعادة تشغيل العملية", flush=True)
                save_state()
                os._exit(1)
        except Exception:
            pass


atexit.register(save_state)


# ============================================================
# Flask
# ============================================================
app = Flask(__name__)


def start_worker_once():
    global worker_started, worker_thread, watchdog_started
    with worker_lock:
        if worker_thread is None or not worker_thread.is_alive():
            worker_started = True
            worker_thread = threading.Thread(
                target=worker_loop,
                name="prsocial-web-worker",
                daemon=True,
            )
            worker_thread.start()
        if not watchdog_started:
            watchdog_started = True
            threading.Thread(
                target=_watchdog_loop,
                name="prsocial-watchdog",
                daemon=True,
            ).start()


@app.before_request
def ensure_started():
    start_worker_once()


@app.route("/")
def index():
    return jsonify(get_stats())


@app.route("/health")
def health():
    s = get_stats()
    cb_open, cb_rem = ig_circuit_open()
    return jsonify({
        "ok": True, "status": s.get("status"),
        "auth_mode": s.get("auth_mode"),
        "pr_logged_in": s.get("pr_logged_in"),
        "ig_logged_in": s.get("ig_logged_in"),
        "ig_proxy_enabled": s.get("ig_proxy_enabled"),
        "ig_circuit_open": cb_open,
        "ig_circuit_remaining_sec": cb_rem,
        "tasks_completed": s.get("tasks_completed"),
        "hourly_completed": s.get("hourly_completed"),
        "max_tasks_per_hour": s.get("max_tasks_per_hour"),
        "tasks_failed": s.get("tasks_failed"),
        "tasks_skipped": s.get("tasks_skipped"),
        "tasks_reverted": s.get("tasks_reverted"),
        "tasks_url_mismatch": s.get("tasks_url_mismatch"),
        "tasks_stuck_resolved": s.get("tasks_stuck_resolved"),
        "today_sum": s.get("today_sum"),
        "today_tasks": s.get("today_tasks"),
        "memory_mb": round(get_memory_mb(), 1),
    })


if __name__ == "__main__":
    start_worker_once()
    app.run(
        host="0.0.0.0",
        port=int(os.getenv("PORT", "10000")),
        debug=False,
        threaded=True,
    )
