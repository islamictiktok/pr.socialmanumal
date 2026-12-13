"""
Read-only PR.SOCIAL diagnostic monitor.
This app observes page loading, cab-data, task links, duplicate URLs and browser errors.
It does NOT click buttons, follow/like accounts, verify tasks, or submit interactions.

Render environment variables:
  PR_SOCIAL_URL       Required: dashboard/page URL to inspect
  CHECK_INTERVAL      Optional: seconds between checks (default 60)
  PAGE_TIMEOUT_MS     Optional: navigation timeout (default 30000)
  PORT                Set automatically by Render
"""

import json
import logging
import os
import threading
import time
from collections import Counter, deque
from datetime import datetime, timezone
from urllib.parse import urlparse

from flask import Flask, jsonify

app = Flask(__name__)

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s %(levelname)s %(message)s",
)
log = logging.getLogger("diagnostic-monitor")

TARGET_URL = os.getenv("PR_SOCIAL_URL", "").strip()
CHECK_INTERVAL = max(15, int(os.getenv("CHECK_INTERVAL", "60")))
PAGE_TIMEOUT_MS = max(5000, int(os.getenv("PAGE_TIMEOUT_MS", "30000")))

_lock = threading.Lock()
_stop_event = threading.Event()
_worker = None
_browser = None
_playwright = None

_state = {
    "running": False,
    "last_check": None,
    "last_success": None,
    "last_error": None,
    "checks": 0,
    "successes": 0,
    "failures": 0,
    "last_result": None,
    "recent_results": deque(maxlen=20),
}


def utc_now():
    return datetime.now(timezone.utc).isoformat()


def safe_url(value):
    """Remove query strings/fragments so logs do not expose tokens."""
    try:
        p = urlparse(value)
        return f"{p.scheme}://{p.netloc}{p.path}"
    except Exception:
        return ""


def inspect_page(page):
    """Read-only inspection: no clicks, form submissions, or task actions."""
    started = time.perf_counter()
    response = page.goto(
        TARGET_URL,
        wait_until="domcontentloaded",
        timeout=PAGE_TIMEOUT_MS,
    )
    navigation_ms = round((time.perf_counter() - started) * 1000, 2)

    # Allow the page's own scripts a short time to populate its diagnostic data.
    page.wait_for_timeout(800)

    data = page.evaluate("""() => {
      const cabElement = document.querySelector('script#cab-data');
      let cab = null;
      let cabError = null;

      if (cabElement) {
        try {
          cab = JSON.parse(cabElement.textContent || '{}');
        } catch (e) {
          cabError = String(e);
        }
      }

      const anchors = Array.from(document.querySelectorAll('a[href]'));
      const taskLinks = anchors
        .filter(a => {
          const marker = (a.getAttribute('data-go') || '').toLowerCase();
          const cls = (a.className || '').toString().toLowerCase();
          return marker.includes('open') || cls.includes('qb');
        })
        .map(a => ({
          text: (a.innerText || a.getAttribute('aria-label') || '').trim().slice(0, 120),
          href: a.href,
          dataGo: a.getAttribute('data-go'),
          className: (a.className || '').toString().slice(0, 120)
        }));

      const resourceEntries = performance.getEntriesByType('resource');
      const slowResources = resourceEntries
        .filter(x => x.duration > 1000)
        .sort((a, b) => b.duration - a.duration)
        .slice(0, 10)
        .map(x => ({
          name: x.name.split('?')[0].slice(0, 220),
          durationMs: Math.round(x.duration),
          transferSize: x.transferSize || 0
        }));

      return {
        title: document.title,
        pageUrl: location.origin + location.pathname,
        readyState: document.readyState,
        cabFound: !!cabElement,
        cab,
        cabParseError: cabError,
        taskLinks,
        resourceCount: resourceEntries.length,
        slowResources
      };
    }""")

    status = response.status if response else None
    data["httpStatus"] = status
    data["navigationMs"] = navigation_ms
    data["checkedAt"] = utc_now()

    # Identify repeated task destinations without opening or acting on them.
    normalized = [safe_url(x.get("href", "")) for x in data.get("taskLinks", [])]
    counts = Counter(x for x in normalized if x)
    data["duplicateTaskUrls"] = [
        {"url": url, "count": count}
        for url, count in counts.items()
        if count > 1
    ]

    # Keep cab-data useful while avoiding accidental disclosure of arbitrary fields.
    cab = data.get("cab")
    if isinstance(cab, dict):
        data["cabSummary"] = {
            key: cab.get(key)
            for key in ("cooldown_sec", "task_id", "task_type", "status")
            if key in cab
        }
    else:
        data["cabSummary"] = None
        data["cab"] = None

    return data


def browser_worker():
    global _playwright, _browser

    try:
        from playwright.sync_api import sync_playwright

        with sync_playwright() as p:
            _playwright = p
            _browser = p.chromium.launch(
                headless=True,
                args=["--no-sandbox", "--disable-dev-shm-usage"],
            )
            context = _browser.new_context(
                viewport={"width": 1365, "height": 900},
                ignore_https_errors=False,
            )
            page = context.new_page()
            page.set_default_timeout(PAGE_TIMEOUT_MS)

            page_errors = deque(maxlen=30)
            console_errors = deque(maxlen=30)
            page.on("pageerror", lambda exc: page_errors.append(str(exc)[:500]))
            page.on(
                "console",
                lambda msg: console_errors.append(msg.text[:500])
                if msg.type == "error" else None,
            )

            while not _stop_event.is_set():
                check_started = time.perf_counter()
                try:
                    result = inspect_page(page)
                    result["pageErrors"] = list(page_errors)
                    result["consoleErrors"] = list(console_errors)

                    with _lock:
                        _state["checks"] += 1
                        _state["successes"] += 1
                        _state["last_check"] = utc_now()
                        _state["last_success"] = _state["last_check"]
                        _state["last_error"] = None
                        _state["last_result"] = result
                        _state["recent_results"].append({
                            "at": result["checkedAt"],
                            "ok": True,
                            "httpStatus": result.get("httpStatus"),
                            "navigationMs": result.get("navigationMs"),
                            "taskLinkCount": len(result.get("taskLinks", [])),
                        })

                    log.info(
                        "Inspection OK | HTTP=%s | navigation=%.2fms | task_links=%s | duplicates=%s",
                        result.get("httpStatus"),
                        result.get("navigationMs", 0),
                        len(result.get("taskLinks", [])),
                        len(result.get("duplicateTaskUrls", [])),
                    )

                except Exception as exc:
                    message = f"{type(exc).__name__}: {exc}"[:1000]
                    with _lock:
                        _state["checks"] += 1
                        _state["failures"] += 1
                        _state["last_check"] = utc_now()
                        _state["last_error"] = message
                        _state["recent_results"].append({
                            "at": _state["last_check"],
                            "ok": False,
                            "error": message,
                        })
                    log.exception("Inspection failed")

                elapsed = time.perf_counter() - check_started
                _stop_event.wait(max(1, CHECK_INTERVAL - elapsed))

            context.close()

    except Exception:
        log.exception("Monitor worker stopped unexpectedly")
        with _lock:
            _state["last_error"] = "Worker startup/runtime failure; see application logs."
    finally:
        try:
            if _browser:
                _browser.close()
        except Exception:
            pass
        _browser = None
        _playwright = None
        with _lock:
            _state["running"] = False


def start_worker():
    global _worker

    if not TARGET_URL:
        return False, "Set PR_SOCIAL_URL in the environment variables."

    parsed = urlparse(TARGET_URL)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return False, "PR_SOCIAL_URL must be a valid http:// or https:// URL."

    with _lock:
        if _state["running"] and _worker and _worker.is_alive():
            return True, "Monitor is already running."

        _stop_event.clear()
        _state["running"] = True
        _worker = threading.Thread(target=browser_worker, daemon=True, name="diagnostic-monitor")
        _worker.start()

    return True, "Read-only diagnostic monitor started."


@app.get("/")
def home():
    return jsonify({
        "service": "PR.SOCIAL Read-only Diagnostic Monitor",
        "mode": "read_only",
        "does_not": [
            "click task buttons",
            "follow or like Instagram accounts",
            "verify or submit tasks",
        ],
        "endpoints": ["/health", "/status", "/start", "/stop"],
    })


@app.get("/health")
def health():
    with _lock:
        running = bool(_state["running"])
    return jsonify({
        "ok": True,
        "running": running,
        "time": utc_now(),
    })


@app.get("/status")
def status():
    with _lock:
        snapshot = {
            key: value
            for key, value in _state.items()
            if key != "recent_results"
        }
        snapshot["recent_results"] = list(_state["recent_results"])
    snapshot["targetConfigured"] = bool(TARGET_URL)
    snapshot["target"] = safe_url(TARGET_URL) if TARGET_URL else None
    snapshot["checkIntervalSeconds"] = CHECK_INTERVAL
    return jsonify(snapshot)


@app.get("/start")
def start():
    ok, message = start_worker()
    return jsonify({"ok": ok, "message": message}), (200 if ok else 400)


@app.get("/stop")
def stop():
    _stop_event.set()
    return jsonify({"ok": True, "message": "Stop requested. The current page inspection will finish first."})


# Start automatically on service boot, unless explicitly disabled.
if os.getenv("AUTO_START", "1").lower() in ("1", "true", "yes"):
    if TARGET_URL:
        start_worker()
    else:
        log.warning("PR_SOCIAL_URL is not configured; monitor will remain idle.")


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.getenv("PORT", "10000")))
