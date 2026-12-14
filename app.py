import json
import os
import re
import threading
import time
import urllib.parse
import urllib.request

from flask import Flask, jsonify

try:
    from curl_cffi import requests as curl_requests
except Exception:
    curl_requests = None

# ============================================================
# Configuration
# ============================================================
PR_BASE_URL = os.getenv("PR_BASE_URL", "https://pr.social").rstrip("/")
PR_TASKS_URL = os.getenv("PR_TASKS_URL", f"{PR_BASE_URL}/tasks?net=instagram")

PR_COOKIES_RAW = os.getenv("PR_COOKIES_JSON", "[]")
IG_COOKIES_RAW = os.getenv("IG_COOKIES_JSON", "[]")

MAX_TASKS_PER_CYCLE = max(1, int(os.getenv("MAX_TASKS_PER_CYCLE", "6")))
LOOP_IDLE_SECONDS = max(15, int(os.getenv("LOOP_IDLE_SECONDS", "45")))
TASK_DELAY_SECONDS = max(2, int(os.getenv("TASK_DELAY_SECONDS", "4")))

RETRY_COOLDOWN_SEC = max(60, int(os.getenv("RETRY_COOLDOWN_SEC", "180")))
SKIP_COOLDOWN_SEC = max(15, int(os.getenv("SKIP_COOLDOWN_SEC", "30")))
MISSING_ROW_COOLDOWN_SEC = max(30, int(os.getenv("MISSING_ROW_COOLDOWN_SEC", "60")))
RATE_LIMIT_WAIT_SEC = max(60, int(os.getenv("RATE_LIMIT_WAIT_SEC", "300")))
MAX_ATTEMPTS_PER_TASK = max(1, int(os.getenv("MAX_ATTEMPTS_PER_TASK", "3")))

IG_APP_ID = os.getenv("IG_APP_ID", "936619743392459")
DEFAULT_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)

# ============================================================
# Runtime State
# ============================================================
STATS = {
    "status": "starting",
    "mode": "http_no_browser",
    "pr_logged_in": False,
    "ig_logged_in": False,
    "tasks_completed": 0,
    "tasks_failed": 0,
    "tasks_skipped": 0,
    "tasks_no_url": 0,
    "tasks_checkpoint_or_login": 0,
    "last_log": "Initializing...",
    "started_at": None,
    "today_sum": 0,
    "today_tasks": 0,
    "uncredited_warning": 0,
    "unsupported_tasks": {},
    "last_ig_status": None,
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
# Cookies & HTTP Helpers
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
        cookies.append({
            "name": name,
            "value": value,
            "domain": str(item.get("domain") or default_domain).strip(),
            "path": str(item.get("path") or "/").strip(),
            "secure": bool(item.get("secure", True)),
        })
    return cookies


def cookies_to_dict(cookies):
    out = {}
    for c in cookies or []:
        name = str(c.get("name") or "").strip()
        value = str(c.get("value") or "").strip()
        if name and value:
            out[name] = value
    return out


def cookies_to_header(cookies):
    pairs = [f"{k}={v}" for k, v in cookies_to_dict(cookies).items()]
    return "; ".join(pairs)


def http_request(method, url, headers=None, data=None, cookies_dict=None, timeout=20):
    hdrs = dict(headers or {})
    if cookies_dict and "Cookie" not in hdrs and "cookie" not in hdrs:
        hdrs["Cookie"] = "; ".join(f"{k}={v}" for k, v in cookies_dict.items())
    if "User-Agent" not in hdrs:
        hdrs["User-Agent"] = DEFAULT_UA

    if curl_requests is not None:
        try:
            resp = curl_requests.request(
                method=method.upper(),
                url=url,
                headers=hdrs,
                data=data,
                cookies=cookies_dict,
                impersonate="chrome131",
                timeout=timeout,
                allow_redirects=True,
            )
            return resp.status_code, resp.text or "", str(getattr(resp, "url", url) or url)
        except Exception as exc:
            log(f"⚠️ curl_cffi خطأ ({method} {url[:60]}): {type(exc).__name__}")

    encoded_data = None
    if data is not None:
        if isinstance(data, bytes):
            encoded_data = data
        elif isinstance(data, dict):
            encoded_data = urllib.parse.urlencode(data).encode("utf-8")
        else:
            encoded_data = str(data).encode("utf-8")

    req = urllib.request.Request(url, data=encoded_data, headers=hdrs, method=method.upper())
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read().decode("utf-8", errors="ignore")
            return resp.getcode() or 200, body, resp.geturl() or url
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="ignore") if exc.fp else ""
        return exc.code, body, url
    except Exception as exc:
        log(f"⚠️ HTTP خطأ ({method} {url[:60]}): {type(exc).__name__}")
        return 0, "", url


# ============================================================
# PR.SOCIAL HTTP
# ============================================================
def _parse_cab_from_html(html_text):
    if not html_text:
        return None
    m = re.search(
        r'<script[^>]*id=["\']cab-data["\'][^>]*>(.*?)</script>',
        html_text,
        re.S | re.I,
    )
    if not m:
        return None
    raw = m.group(1).strip()
    if not raw:
        return None
    return json.loads(raw)


def fetch_pr_cab_http(pr_cookies, url=None):
    target_url = url or PR_TASKS_URL
    cookie_hdr = cookies_to_header(pr_cookies)
    if not cookie_hdr:
        return None
    headers = {
        "Cookie": cookie_hdr,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Referer": f"{PR_BASE_URL}/",
    }
    status, body, _ = http_request("GET", target_url, headers=headers, timeout=25)
    if status != 200 or not body:
        return None
    try:
        cab = _parse_cab_from_html(body)
        return cab if isinstance(cab, dict) else None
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


def _extract_csrf_from_html(html_text, cookies_dict):
    if cookies_dict.get("csrftoken"):
        return cookies_dict["csrftoken"]
    if html_text:
        m = re.search(r'"csrf_token"\s*:\s*"([^"]+)"', html_text)
        if m:
            return m.group(1)
        m = re.search(r'name=["\']csrfmiddlewaretoken["\'][^>]*value=["\']([^"\']+)["\']', html_text)
        if m:
            return m.group(1)
    return ""


def _try_pr_action_http(pr_cookies, task_id, action_kind):
    """
    محاولة خفيفة لإرسال بدء/تحقق/إلغاء عبر HTTP إذا كان للواجهة مسار واضح في cab-data أو HTML.
    """
    cookie_hdr = cookies_to_header(pr_cookies)
    headers = {
        "Cookie": cookie_hdr,
        "Accept": "application/json, text/javascript, */*; q=0.01",
        "X-Requested-With": "XMLHttpRequest",
        "Referer": PR_TASKS_URL,
    }
    status, html_body, _ = http_request(
        "GET",
        PR_TASKS_URL,
        headers={"Cookie": cookie_hdr, "Referer": f"{PR_BASE_URL}/"},
        timeout=20,
    )
    if status != 200:
        return False, None

    csrf = _extract_csrf_from_html(html_body, cookies_to_dict(pr_cookies))
    if csrf:
        headers["X-CSRFToken"] = csrf

    endpoints_by_kind = {
        "start": [f"{PR_BASE_URL}/tasks/start", f"{PR_BASE_URL}/api/tasks/start"],
        "verify": [f"{PR_BASE_URL}/tasks/check", f"{PR_BASE_URL}/tasks/verify", f"{PR_BASE_URL}/api/tasks/check"],
        "cancel": [f"{PR_BASE_URL}/tasks/cancel", f"{PR_BASE_URL}/api/tasks/cancel"],
    }
    for ep in endpoints_by_kind.get(action_kind, []):
        st, txt, _ = http_request(
            "POST",
            ep,
            headers=headers,
            data={"id": str(task_id), "task_id": str(task_id), "row": str(task_id)},
            timeout=15,
        )
        if st == 200 and txt:
            try:
                parsed = json.loads(txt)
                if isinstance(parsed, dict):
                    return True, parsed
            except Exception:
                pass
    return False, None


# ============================================================
# Instagram HTTP (No Browser)
# ============================================================
def _extract_username_from_target(target):
    if not target:
        return ""
    s = str(target).strip()
    if s.startswith("http://") or s.startswith("https://"):
        m = re.search(r"instagram\.com/([^/?#&]+)", s.lower())
        if m:
            u = m.group(1)
            if u in ("p", "reel", "tv", "reels", "explore", "accounts", "stories", "direct"):
                return ""
            return u
        return ""
    return s.lstrip("@").strip().lower()


def _extract_shortcode_from_url(target):
    if not target:
        return ""
    m = re.search(r"instagram\.com/(?:p|reel|tv)/([^/?#&]+)", str(target))
    return m.group(1).strip() if m else ""


def _ig_headers(ig_cookies_dict, referer="https://www.instagram.com/", csrf=""):
    token = csrf or ig_cookies_dict.get("csrftoken", "")
    hdrs = {
        "User-Agent": DEFAULT_UA,
        "Referer": referer,
        "Origin": "https://www.instagram.com",
        "X-IG-App-ID": IG_APP_ID,
        "X-Requested-With": "XMLHttpRequest",
        "Accept": "*/*",
    }
    if token:
        hdrs["X-CSRFToken"] = token
    return hdrs


def _refresh_ig_csrf(ig_cookies_dict):
    status, body, final_url = http_request(
        "GET",
        "https://www.instagram.com/",
        headers={"User-Agent": DEFAULT_UA, "Accept": "text/html,*/*;q=0.8"},
        cookies_dict=ig_cookies_dict,
        timeout=20,
    )
    if status != 200:
        return "", False, f"http_{status}"
    low_url = (final_url or "").lower()
    low_body = (body or "").lower()
    if "accounts/login" in low_url or '"viewer":null' in low_body:
        return "", False, "ig_not_logged_in"
    if "challenge" in low_url or "checkpoint" in low_body:
        return "", False, "ig_challenge"

    csrf = ig_cookies_dict.get("csrftoken", "")
    m = re.search(r'"csrf_token"\s*:\s*"([^"]+)"', body)
    if m and m.group(1):
        csrf = m.group(1)
        ig_cookies_dict["csrftoken"] = csrf
    return csrf, True, "ok"


def verify_ig_session_http(ig_cookies_dict):
    if not ig_cookies_dict.get("sessionid"):
        set_stat("ig_logged_in", False)
        log("⚠️ جلسة إنستغرام غير صالحة (لا يوجد sessionid)")
        return False
    _, ok, reason = _refresh_ig_csrf(ig_cookies_dict)
    if ok:
        set_stat("ig_logged_in", True)
        log("✅ جلسة إنستغرام صالحة (HTTP)")
        return True
    set_stat("ig_logged_in", False)
    if reason == "ig_challenge":
        inc_stat("tasks_checkpoint_or_login")
    log(f"⚠️ فحص جلسة إنستغرام فشل ({reason})")
    return False


def _fetch_ig_user_id(username, ig_cookies_dict, csrf):
    url = f"https://www.instagram.com/api/v1/users/web_profile_info/?username={urllib.parse.quote(username)}"
    hdrs = _ig_headers(ig_cookies_dict, referer=f"https://www.instagram.com/{username}/", csrf=csrf)
    status, body, final_url = http_request("GET", url, headers=hdrs, cookies_dict=ig_cookies_dict, timeout=20)
    if "challenge" in (final_url or "").lower() or "checkpoint_required" in (body or "").lower():
        return None, status, "ig_challenge"
    if status != 200:
        return None, status, f"profile_http_{status}"
    try:
        data = json.loads(body)
        user = ((data or {}).get("data") or {}).get("user") or {}
        uid = user.get("id")
        if uid:
            if user.get("followed_by_viewer"):
                return str(uid), 200, "already_following"
            return str(uid), 200, "ok"
        return None, 200, "user_id_missing"
    except Exception:
        return None, status, "profile_json_error"


def perform_ig_follow_http(target, ig_cookies_dict, task_id=""):
    username = _extract_username_from_target(target)
    if not username:
        return False, "invalid_target"

    csrf, ok_sess, sess_reason = _refresh_ig_csrf(ig_cookies_dict)
    if not ok_sess:
        if sess_reason == "ig_challenge":
            inc_stat("tasks_checkpoint_or_login")
        return False, sess_reason

    user_id, _, info_status = _fetch_ig_user_id(username, ig_cookies_dict, csrf)
    if info_status == "already_following":
        return True, "already_following"
    if not user_id:
        return False, info_status

    follow_url = f"https://www.instagram.com/api/v1/friendships/create/{user_id}/"
    hdrs = _ig_headers(ig_cookies_dict, referer=f"https://www.instagram.com/{username}/", csrf=csrf)
    hdrs["Content-Type"] = "application/x-www-form-urlencoded"
    payload = {"container_module": "profile", "user_id": str(user_id)}

    status, body, final_url = http_request(
        "POST",
        follow_url,
        headers=hdrs,
        data=payload,
        cookies_dict=ig_cookies_dict,
        timeout=20,
    )
    set_stat("last_ig_status", f"follow:{status}")

    if "challenge" in (final_url or "").lower() or "checkpoint_required" in (body or "").lower():
        inc_stat("tasks_checkpoint_or_login")
        return False, f"ig_challenge_{status}"

    if status == 200:
        try:
            res = json.loads(body or "{}")
            if res.get("status") == "ok" or res.get("result") or res.get("friendship_status"):
                return True, f"followed_http_{status}"
            return False, f"ig_reject_200:{str(res)[:100]}"
        except Exception:
            return False, "follow_parse_error"

    return False, f"follow_http_{status}"


def _fetch_ig_media_id(shortcode, ig_cookies_dict, csrf):
    # محاولة استخراج media_id من صفحة المنشور عبر HTTP
    post_url = f"https://www.instagram.com/p/{shortcode}/"
    status, body, final_url = http_request(
        "GET",
        post_url,
        headers={"User-Agent": DEFAULT_UA, "Accept": "text/html,*/*;q=0.8"},
        cookies_dict=ig_cookies_dict,
        timeout=20,
    )
    if "challenge" in (final_url or "").lower() or "checkpoint_required" in (body or "").lower():
        return None, status, "ig_challenge"
    if status != 200 or not body:
        return None, status, f"post_http_{status}"

    for pattern in [
        r'"media_id"\s*:\s*"(\d+)"',
        r'"id"\s*:\s*"(\d+)"\s*,\s*"shortcode"\s*:\s*"' + re.escape(shortcode) + r'"',
        r'instagram://media\?id=(\d+)',
    ]:
        m = re.search(pattern, body)
        if m:
            return m.group(1), 200, "ok"

    return None, 200, "media_id_not_found"


def perform_ig_like_http(target, ig_cookies_dict, task_id=""):
    shortcode = _extract_shortcode_from_url(target)
    if not shortcode:
        return False, "invalid_post_url"

    csrf, ok_sess, sess_reason = _refresh_ig_csrf(ig_cookies_dict)
    if not ok_sess:
        if sess_reason == "ig_challenge":
            inc_stat("tasks_checkpoint_or_login")
        return False, sess_reason

    media_id, _, media_status = _fetch_ig_media_id(shortcode, ig_cookies_dict, csrf)
    if not media_id:
        return False, media_status

    like_url = f"https://www.instagram.com/api/v1/web/likes/{media_id}/like/"
    hdrs = _ig_headers(ig_cookies_dict, referer=f"https://www.instagram.com/p/{shortcode}/", csrf=csrf)
    hdrs["Content-Type"] = "application/x-www-form-urlencoded"

    status, body, final_url = http_request(
        "POST",
        like_url,
        headers=hdrs,
        data={"media_id": str(media_id)},
        cookies_dict=ig_cookies_dict,
        timeout=20,
    )
    set_stat("last_ig_status", f"like:{status}")

    if "challenge" in (final_url or "").lower() or "checkpoint_required" in (body or "").lower():
        inc_stat("tasks_checkpoint_or_login")
        return False, f"ig_challenge_{status}"

    if status == 200:
        try:
            res = json.loads(body or "{}")
            if res.get("status") == "ok":
                return True, f"liked_http_{status}"
            return False, f"ig_like_reject_200:{str(res)[:100]}"
        except Exception:
            return False, "like_parse_error"

    return False, f"like_http_{status}"


# ============================================================
# Task Execution (HTTP Only)
# ============================================================
def extract_like_target_from_row(row):
    for key in ("url", "link", "post_url", "target_url", "href", "target"):
        val = str(row.get(key) or "").strip()
        if val and ("/p/" in val or "/reel/" in val or "/tv/" in val):
            return val
    return ""


def process_single_task_http(pr_cookies, ig_cookies_dict, row, site_wait_sec=0.0):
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

    recently_attempted[task_id] = now
    task_attempts[task_id] = attempts + 1
    log(f"▶️ بدء #{task_id} | {action} | {target or '(بدون)'} (محاولة {attempts+1}/{MAX_ATTEMPTS_PER_TASK})")

    if site_wait_sec > 0:
        time.sleep(min(site_wait_sec, 10.0))

    if action == "follow":
        username = _extract_username_from_target(target)
        if not username:
            log(f"⏭️ هدف غير صالح #{task_id}: '{target}' - تخطي")
            inc_stat("tasks_skipped")
            attempted_reasons[task_id] = "skip"
            missing_rows[task_id] = time.time()
            return None

        _try_pr_action_http(pr_cookies, task_id, "start")
        ok, reason = perform_ig_follow_http(f"@{username}", ig_cookies_dict, task_id=task_id)
    elif action == "like":
        post_target = extract_like_target_from_row(row)
        if not post_target:
            log(f"⏭️ لا رابط بوست للمهمة #{task_id} - تخطي")
            inc_stat("tasks_no_url")
            attempted_reasons[task_id] = "no_url"
            missing_rows[task_id] = time.time()
            return None

        _try_pr_action_http(pr_cookies, task_id, "start")
        ok, reason = perform_ig_like_http(post_target, ig_cookies_dict, task_id=task_id)
    else:
        log(f"⏭️ action غير مدعوم #{task_id}: {action}")
        return None

    log(f"🔒 IG HTTP #{task_id} | {'✓ نجاح' if ok else '✗ فشل'} ({reason})")

    if not ok:
        if "challenge" in reason or "not_logged_in" in reason:
            _try_pr_action_http(pr_cookies, task_id, "cancel")
        attempted_reasons[task_id] = "fail"
        return False

    verified_ok, _ = _try_pr_action_http(pr_cookies, task_id, "verify")
    if verified_ok:
        log(f"🔘 تم إرسال طلب تحقق #{task_id}")
    completed_task_ids.add(task_id)
    return True


# ============================================================
# Worker Loop (HTTP Only)
# ============================================================
def worker_loop():
    set_stat("started_at", time.strftime("%Y-%m-%d %H:%M:%S"))
    pr_cookies = parse_cookies(PR_COOKIES_RAW, ".pr.social")
    ig_cookies = parse_cookies(IG_COOKIES_RAW, ".instagram.com")
    ig_cookies_dict = cookies_to_dict(ig_cookies)

    if not pr_cookies or not ig_cookies_dict:
        set_stat("status", "missing_cookies")
        log("🛑 يجب ضبط PR_COOKIES_JSON و IG_COOKIES_JSON")
        return

    consecutive_empty = 0
    last_reload_time = 0.0
    last_today_sum = 0.0
    last_today_tasks = 0
    completed_since_check = 0

    while True:
        try:
            set_stat("status", "verifying_sessions")
            verify_ig_session_http(ig_cookies_dict)

            cab = fetch_pr_cab_http(pr_cookies)
            if not cab:
                set_stat("pr_logged_in", False)
                set_stat("status", "pr_session_invalid")
                log("⚠️ تعذر قراءة cab-data من PR.SOCIAL عبر HTTP")
                time.sleep(LOOP_IDLE_SECONDS)
                continue

            frame = cab.get("frame") if isinstance(cab.get("frame"), dict) else {}
            if frame.get("ok") is False:
                set_stat("pr_logged_in", False)
                set_stat("status", "pr_session_invalid")
                log("⚠️ جلسة PR.SOCIAL غير صالحة")
                time.sleep(LOOP_IDLE_SECONDS)
                continue

            user = (frame.get("user") or {}).get("username") or "unknown"
            set_stat("pr_logged_in", True)
            set_stat("status", "running")
            log(f"✅ PR.SOCIAL (HTTP): {user} | 🚀 بدء الحلقة بدون متصفح")
            last_reload_time = time.time()

            while True:
                if (time.time() - last_reload_time) > 180 or not cab:
                    fresh = fetch_pr_cab_http(pr_cookies)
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
                    break

                rows = extract_rows(cab)
                ig_rows = [
                    r for r in rows
                    if r.get("platform") == "instagram"
                    and r.get("action") in ("follow", "like")
                ]

                if not ig_rows:
                    consecutive_empty += 1
                    log(f"☕ لا مهام IG ({consecutive_empty})")
                    time.sleep(LOOP_IDLE_SECONDS)
                    fresh = fetch_pr_cab_http(pr_cookies)
                    if fresh:
                        cab = fresh
                        last_reload_time = time.time()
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
                while processed < MAX_TASKS_PER_CYCLE:
                    fresh = fetch_pr_cab_http(pr_cookies)
                    if fresh:
                        cab = fresh
                        last_reload_time = time.time()

                    fresh_rows = extract_rows(cab)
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
                        if not tid or tid in completed_task_ids:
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

                    site_wait = get_site_wait_seconds(cab, default_sec=0.0)
                    result = process_single_task_http(pr_cookies, ig_cookies_dict, next_row, site_wait_sec=site_wait)

                    if result is None:
                        inc_stat("tasks_skipped")
                    elif result:
                        inc_stat("tasks_completed")
                        completed_since_check += 1
                        log(f"🎉 اكتملت #{next_row.get('id')}")
                    else:
                        inc_stat("tasks_failed")
                        log(f"⚠️ فشلت #{next_row.get('id')}")

                    processed += 1
                    time.sleep(TASK_DELAY_SECONDS)

                s = get_stats()
                log(
                    f"📊 الدورة: {processed} | مكتمل={s['tasks_completed']} "
                    f"فشل={s['tasks_failed']} تخطي={s['tasks_skipped']} "
                    f"بلا_url={s['tasks_no_url']} تحديات={s['tasks_checkpoint_or_login']} "
                    f"last_ig={s['last_ig_status']}"
                )
                time.sleep(LOOP_IDLE_SECONDS)

        except Exception as exc:
            log(f"❌ خطأ في الحلقة: {type(exc).__name__}: {str(exc)[:200]}")
            time.sleep(10)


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
        t = threading.Thread(target=worker_loop, name="prsocial-http-worker", daemon=True)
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
        "mode": s.get("mode"),
        "status": s.get("status"),
        "pr_logged_in": s.get("pr_logged_in"),
        "ig_logged_in": s.get("ig_logged_in"),
        "tasks_completed": s.get("tasks_completed"),
        "tasks_failed": s.get("tasks_failed"),
        "tasks_skipped": s.get("tasks_skipped"),
        "tasks_checkpoint_or_login": s.get("tasks_checkpoint_or_login"),
        "last_ig_status": s.get("last_ig_status"),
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
