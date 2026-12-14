import json
import os
import re
import threading
import time
import urllib.request

from flask import Flask, jsonify
from lightpanda import CDPServer
from playwright.sync_api import sync_playwright, TimeoutError as PlaywrightTimeoutError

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

MAX_TASKS_PER_CYCLE = max(1, int(os.getenv("MAX_TASKS_PER_CYCLE", "4")))
LOOP_IDLE_SECONDS = max(15, int(os.getenv("LOOP_IDLE_SECONDS", "45")))
TASK_DELAY_SECONDS = max(2, int(os.getenv("TASK_DELAY_SECONDS", "4")))

RETRY_COOLDOWN_SEC = max(60, int(os.getenv("RETRY_COOLDOWN_SEC", "180")))
SKIP_COOLDOWN_SEC = max(15, int(os.getenv("SKIP_COOLDOWN_SEC", "30")))
MISSING_ROW_COOLDOWN_SEC = max(30, int(os.getenv("MISSING_ROW_COOLDOWN_SEC", "60")))
RATE_LIMIT_WAIT_SEC = max(60, int(os.getenv("RATE_LIMIT_WAIT_SEC", "300")))
MAX_ATTEMPTS_PER_TASK = max(1, int(os.getenv("MAX_ATTEMPTS_PER_TASK", "2")))

FOLLOW_TIMEOUT = max(8, int(os.getenv("FOLLOW_TIMEOUT", "18")))
LIKE_TIMEOUT = max(8, int(os.getenv("LIKE_TIMEOUT", "15")))

# ============================================================
# Runtime State
# ============================================================
STATS = {
    "status": "starting",
    "mode": "lightpanda_cdp",
    "pr_logged_in": False,
    "ig_logged_in": False,
    "tasks_completed": 0,
    "tasks_failed": 0,
    "tasks_skipped": 0,
    "tasks_no_url": 0,
    "tasks_challenge": 0,
    "last_log": "Initializing...",
    "started_at": None,
    "today_sum": 0,
    "today_tasks": 0,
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
# Cookies & PR.SOCIAL HTTP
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


def cookies_to_header(cookies):
    pairs = []
    for c in cookies or []:
        name = str(c.get("name") or "").strip()
        value = str(c.get("value") or "").strip()
        if name and value:
            pairs.append(f"{name}={value}")
    return "; ".join(pairs)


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


def fetch_pr_cab_http(pr_cookies):
    cookie_hdr = cookies_to_header(pr_cookies)
    if not cookie_hdr:
        return None
    headers = {
        "Cookie": cookie_hdr,
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/131.0.0.0 Safari/537.36"
        ),
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Referer": f"{PR_BASE_URL}/",
    }
    try:
        if curl_requests is not None:
            resp = curl_requests.get(
                PR_TASKS_URL,
                headers=headers,
                impersonate="chrome131",
                timeout=20,
            )
            if resp.status_code == 200 and resp.text:
                cab = _parse_cab_from_html(resp.text)
                if isinstance(cab, dict):
                    return cab
    except Exception:
        pass

    try:
        req = urllib.request.Request(PR_TASKS_URL, headers=headers)
        with urllib.request.urlopen(req, timeout=20) as resp:
            html_text = resp.read().decode("utf-8", errors="ignore")
            cab = _parse_cab_from_html(html_text)
            if isinstance(cab, dict):
                return cab
    except Exception:
        pass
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


# ============================================================
# Instagram Helpers (Lightpanda CDP)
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


def extract_like_target_from_row(row):
    for key in ("url", "link", "post_url", "target_url", "href", "target"):
        val = str(row.get(key) or "").strip()
        if val and ("/p/" in val or "/reel/" in val or "/tv/" in val):
            return val
    return ""


def _new_ig_page(browser, ig_cookies):
    ctx = browser.new_context()
    try:
        ctx.add_cookies(ig_cookies)
    except Exception:
        pass
    page = ctx.new_page()
    return ctx, page


def _close_ig_session(ctx, page):
    try:
        if page and not page.is_closed():
            page.close()
    except Exception:
        pass
    try:
        if ctx:
            ctx.close()
    except Exception:
        pass


def _check_ig_blocked(page):
    try:
        cur = (page.url or "").lower()
        if "accounts/login" in cur:
            return "ig_not_logged_in"
        if "challenge" in cur or "checkpoint" in cur:
            return "ig_challenge"
        txt = (page.evaluate("() => (document.body && document.body.innerText) ? document.body.innerText : ''") or "").lower()
        if "challenge" in txt or "checkpoint" in txt or "try again later" in txt:
            return "ig_challenge"
    except Exception:
        pass
    return None


def verify_ig_session_lp(browser, ig_cookies):
    ctx = None
    page = None
    try:
        ctx, page = _new_ig_page(browser, ig_cookies)
        page.goto("https://www.instagram.com/", wait_until="domcontentloaded", timeout=25000)
        page.wait_for_timeout(1500)
        blocked = _check_ig_blocked(page)
        if blocked:
            set_stat("ig_logged_in", False)
            if blocked == "ig_challenge":
                inc_stat("tasks_challenge")
            log(f"⚠️ فحص جلسة إنستغرام عبر Lightpanda: {blocked}")
            return False
        set_stat("ig_logged_in", True)
        log("✅ جلسة إنستغرام صالحة عبر Lightpanda")
        return True
    except Exception as exc:
        set_stat("ig_logged_in", False)
        log(f"⚠️ خطأ فحص جلسة إنستغرام (Lightpanda): {type(exc).__name__}")
        return False
    finally:
        _close_ig_session(ctx, page)


def perform_ig_follow_lp(browser, ig_cookies, target, task_id=""):
    username = _extract_username_from_target(target)
    if not username:
        return False, "invalid_target"

    ctx = None
    page = None
    try:
        ctx, page = _new_ig_page(browser, ig_cookies)
        url = f"https://www.instagram.com/{username}/"
        page.goto(url, wait_until="domcontentloaded", timeout=30000)
        page.wait_for_timeout(4500)

        blocked = _check_ig_blocked(page)
        if blocked:
            if blocked == "ig_challenge":
                inc_stat("tasks_challenge")
            return False, blocked

        state = page.evaluate(r"""
            () => {
                const btns = Array.from(document.querySelectorAll('button, div[role="button"], a[role="button"], span'));
                for (const b of btns) {
                    const t = ((b.innerText || b.textContent || '') + ' ' + (b.getAttribute('aria-label') || '')).trim().toLowerCase();
                    if (!t || t.length > 40) continue;
                    if (t === 'following' || t === 'requested' || t.startsWith('following') || t.includes('تتابع') || t.includes('تم الطلب') || t.includes('متابَع')) {
                        return 'already_following';
                    }
                }
                for (const b of btns) {
                    const raw = ((b.innerText || b.textContent || '') + ' ' + (b.getAttribute('aria-label') || '')).trim();
                    const low = raw.toLowerCase();
                    if (!low || low.length > 40) continue;
                    if (
                        low === 'follow' || low === 'follow back' ||
                        low.startsWith('follow ') || low.startsWith('follow back') ||
                        low === 'متابعة' || low === 'رد المتابعة' ||
                        (low.includes('متابعة') && !low.includes('إلغاء') && !low.includes('تتابع'))
                    ) {
                        const clickable = b.closest('button, div[role="button"], a[role="button"]') || b;
                        clickable.click();
                        return 'clicked';
                    }
                }
                return 'not_found';
            }
        """)

        if state == "already_following":
            return True, "already_following"
        if state != "clicked":
            try:
                diag = page.evaluate(r"""
                    () => {
                        const title = document.title || '';
                        const curUrl = location.href || '';
                        const btns = Array.from(document.querySelectorAll('button, [role="button"]'))
                            .map(el => ((el.innerText || el.textContent || el.getAttribute('aria-label') || '')).trim().replace(/\s+/g, ' '))
                            .filter(Boolean)
                            .slice(0, 12);
                        const txt = ((document.body && document.body.innerText) || '').replace(/\s+/g, ' ').trim().slice(0, 140);
                        return { title, curUrl, btnCount: btns.length, sampleBtns: btns, textSnippet: txt };
                    }
                """)
                log(f"🔬 [LP #{task_id}] follow_not_found | {diag}")
            except Exception:
                pass
            return False, f"follow_{state}"

        deadline = time.time() + FOLLOW_TIMEOUT
        while time.time() < deadline:
            blocked_now = _check_ig_blocked(page)
            if blocked_now:
                if blocked_now == "ig_challenge":
                    inc_stat("tasks_challenge")
                return False, blocked_now

            confirmed = page.evaluate(r"""
                () => {
                    const btns = Array.from(document.querySelectorAll('button, div[role="button"], a[role="button"], span'));
                    for (const b of btns) {
                        const t = ((b.innerText || b.textContent || '') + ' ' + (b.getAttribute('aria-label') || '')).trim().toLowerCase();
                        if (!t || t.length > 40) continue;
                        if (t === 'following' || t === 'requested' || t.startsWith('following') || t.includes('تتابع') || t.includes('تم الطلب') || t.includes('متابَع')) {
                            return true;
                        }
                    }
                    return false;
                }
            """)
            if confirmed:
                return True, "followed_lp"
            page.wait_for_timeout(500)

        return False, "follow_not_confirmed"
    except Exception as exc:
        return False, f"lp_follow_err:{type(exc).__name__}"
    finally:
        _close_ig_session(ctx, page)


def perform_ig_like_lp(browser, ig_cookies, post_url, task_id=""):
    if not post_url:
        return False, "invalid_post_url"

    ctx = None
    page = None
    try:
        ctx, page = _new_ig_page(browser, ig_cookies)
        page.goto(post_url, wait_until="domcontentloaded", timeout=25000)
        page.wait_for_timeout(1800)

        blocked = _check_ig_blocked(page)
        if blocked:
            if blocked == "ig_challenge":
                inc_stat("tasks_challenge")
            return False, blocked

        state = page.evaluate(r"""
            () => {
                const els = Array.from(document.querySelectorAll('[aria-label], svg[aria-label]'));
                for (const el of els) {
                    const lbl = (el.getAttribute('aria-label') || '').trim().toLowerCase();
                    if (lbl === 'unlike' || lbl === 'إلغاء الإعجاب' || lbl === 'إلغاء الاعجاب') {
                        return 'already_liked';
                    }
                }
                for (const el of els) {
                    const lbl = (el.getAttribute('aria-label') || '').trim().toLowerCase();
                    if (lbl === 'like' || lbl === 'إعجاب') {
                        const targetBtn = el.closest('button, div[role="button"], [role="button"]') || el;
                        targetBtn.click();
                        return 'clicked';
                    }
                }
                return 'not_found';
            }
        """)

        if state == "already_liked":
            return True, "already_liked"
        if state != "clicked":
            return False, f"like_{state}"

        deadline = time.time() + LIKE_TIMEOUT
        while time.time() < deadline:
            blocked_now = _check_ig_blocked(page)
            if blocked_now:
                if blocked_now == "ig_challenge":
                    inc_stat("tasks_challenge")
                return False, blocked_now

            confirmed = page.evaluate(r"""
                () => {
                    const els = Array.from(document.querySelectorAll('[aria-label], svg[aria-label]'));
                    for (const el of els) {
                        const lbl = (el.getAttribute('aria-label') || '').trim().toLowerCase();
                        if (lbl === 'unlike' || lbl === 'إلغاء الإعجاب' || lbl === 'إلغاء الاعجاب') {
                            return true;
                        }
                    }
                    return false;
                }
            """)
            if confirmed:
                return True, "liked_lp"
            page.wait_for_timeout(400)

        return False, "like_not_confirmed"
    except Exception as exc:
        return False, f"lp_like_err:{type(exc).__name__}"
    finally:
        _close_ig_session(ctx, page)


# ============================================================
# Worker Loop (PR HTTP + Lightpanda CDP)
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
    last_reload_time = 0.0

    while True:
        try:
            set_stat("status", "starting_lightpanda")
            with CDPServer() as server, sync_playwright() as p:
                browser = p.chromium.connect_over_cdp(server.ws_endpoint)
                try:
                    set_stat("status", "verifying_sessions")
                    verify_ig_session_lp(browser, ig_cookies)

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
                    log(f"✅ PR.SOCIAL (HTTP): {user} | 🚀 تشغيل مع Lightpanda CDP")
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
                            with stats_lock:
                                STATS["unsupported_tasks"] = unsupported

                        processed = 0
                        now = time.time()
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
                                break

                            next_row = None
                            now = time.time()
                            for r in fresh_ig:
                                tid = r.get("id")
                                if not tid or tid in completed_task_ids:
                                    continue
                                if tid in recently_attempted:
                                    elapsed = now - recently_attempted[tid]
                                    reason = attempted_reasons.get(tid, "fail")
                                    cd = SKIP_COOLDOWN_SEC if reason in ("skip", "no_url") else RETRY_COOLDOWN_SEC
                                    if elapsed < cd:
                                        continue
                                if tid in missing_rows:
                                    if now - missing_rows[tid] < MISSING_ROW_COOLDOWN_SEC:
                                        continue
                                if task_attempts.get(tid, 0) >= MAX_ATTEMPTS_PER_TASK:
                                    completed_task_ids.add(tid)
                                    continue
                                next_row = r
                                break

                            if not next_row:
                                log(f"⏸️ كل المهام ({len(fresh_ig)}) في cooldown")
                                break

                            tid = next_row.get("id")
                            action = str(next_row.get("action") or "").lower()
                            target = str(next_row.get("target") or "").strip()
                            attempts = task_attempts.get(tid, 0)

                            recently_attempted[tid] = time.time()
                            task_attempts[tid] = attempts + 1
                            log(f"▶️ بدء #{tid} | {action} | {target or '(بدون)'} (محاولة {attempts+1}/{MAX_ATTEMPTS_PER_TASK})")

                            site_wait = get_site_wait_seconds(cab, default_sec=0.0)
                            if site_wait > 0:
                                time.sleep(min(site_wait, 10.0))

                            if action == "follow":
                                ok, reason = perform_ig_follow_lp(browser, ig_cookies, target, task_id=tid)
                            elif action == "like":
                                post_url = extract_like_target_from_row(next_row)
                                if not post_url:
                                    log(f"⏭️ لا رابط بوست للمهمة #{tid} - تخطي")
                                    inc_stat("tasks_no_url")
                                    inc_stat("tasks_skipped")
                                    attempted_reasons[tid] = "no_url"
                                    missing_rows[tid] = time.time()
                                    processed += 1
                                    continue
                                ok, reason = perform_ig_like_lp(browser, ig_cookies, post_url, task_id=tid)
                            else:
                                inc_stat("tasks_skipped")
                                processed += 1
                                continue

                            log(f"🔒 Lightpanda #{tid} | {'✓ نجاح' if ok else '✗ فشل'} ({reason})")
                            if ok:
                                inc_stat("tasks_completed")
                                completed_task_ids.add(tid)
                            else:
                                inc_stat("tasks_failed")
                                attempted_reasons[tid] = "fail"

                            processed += 1
                            time.sleep(TASK_DELAY_SECONDS)

                        s = get_stats()
                        log(
                            f"📊 الدورة: {processed} | مكتمل={s['tasks_completed']} "
                            f"فشل={s['tasks_failed']} تخطي={s['tasks_skipped']} "
                            f"بلا_url={s['tasks_no_url']} تحديات={s['tasks_challenge']}"
                        )
                        time.sleep(LOOP_IDLE_SECONDS)
                finally:
                    try:
                        browser.close()
                    except Exception:
                        pass

        except PlaywrightTimeoutError as exc:
            log(f"⏳ مهلة Lightpanda: {exc}")
            time.sleep(5)
        except Exception as exc:
            log(f"❌ خطأ في الحلقة: {type(exc).__name__}: {str(exc)[:200]}")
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
        t = threading.Thread(target=worker_loop, name="prsocial-lp-worker", daemon=True)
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
        "tasks_challenge": s.get("tasks_challenge"),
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
