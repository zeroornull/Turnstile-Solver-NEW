#!/usr/bin/env python3
"""Invisible Playwright Turnstile solver service.

API-compatible with Turnstile-Solver-NEW:

    GET /turnstile?url=...&sitekey=...  -> {"errorId":0,"taskId":"..."}
    GET /result?id=...                  -> processing / ready / error

Uses the patched Firefox engine bundled with invisible_playwright, headed
under Xvfb. One browser session is solved at a time to keep memory bounded.
"""

import argparse
import io
import json
import logging
import os
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

from PIL import Image
from invisible_playwright import InvisiblePlaywright

SOLVE_TIMEOUT_S = float(os.environ.get("INVISIBLE_SOLVER_TIMEOUT_S", "120"))
CLICK_X_OFFSET = 22.0
TASK_TTL_S = 3600

TASKS: dict = {}
TASKS_LOCK = threading.Lock()
SOLVE_LOCK = threading.Lock()

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
log = logging.getLogger("invisible-solver")

HOOK_JS = """(() => {
  const root = document.documentElement;
  const capture = (t) => {
    try { root.setAttribute('data-ts-token', t || ''); } catch (e) {}
  };
  if (typeof window.javascriptCallback !== 'function') {
    window.javascriptCallback = capture;
  }
  const mirror = () => {
    const vals = [...document.querySelectorAll('input[name="cf-turnstile-response"]')]
      .map((e) => e.value).filter((v) => v && v.length);
    if (vals.length) capture(vals[0]);
  };
  try {
    new MutationObserver(mirror).observe(root, {
      subtree: true, childList: true, attributes: true,
      attributeFilter: ['value']
    });
  } catch (e) {}
  document.addEventListener('DOMContentLoaded', mirror);
})();"""

TOKEN_JS = """() => {
  const vals = [...document.querySelectorAll('input[name="cf-turnstile-response"]')]
    .map((e) => e.value).filter((v) => v && v.length);
  return vals[0] || document.documentElement.getAttribute('data-ts-token') || '';
}"""


def _cleanup_tasks() -> None:
    cutoff = time.time() - TASK_TTL_S
    with TASKS_LOCK:
        stale = [tid for tid, task in TASKS.items() if task.get("created", 0) < cutoff]
        for tid in stale:
            TASKS.pop(tid, None)
    if stale:
        log.info("cleaned up %d stale tasks", len(stale))


def _new_task(url: str, sitekey: str) -> str:
    _cleanup_tasks()
    task_id = uuid.uuid4().hex
    with TASKS_LOCK:
        TASKS[task_id] = {
            "status": "processing",
            "created": time.time(),
            "url": url,
            "sitekey": sitekey,
        }
    return task_id


def _set_task(task_id: str, **fields) -> None:
    with TASKS_LOCK:
        task = TASKS.get(task_id)
        if task is not None:
            task.update(fields)


def _frame_box(page):
    for frame in list(page.frames):
        if "challenges.cloudflare.com" not in (frame.url or ""):
            continue
        try:
            box = frame.frame_element().bounding_box()
            if box and box["width"] >= 200 and box["height"] >= 40:
                return box
        except Exception:
            continue
    return None


def _widget_state(page, box) -> str:
    """Classify the widget from its left 60 CSS px.

    Spinner: green dots present, almost no dark pixels.
    Ready checkbox: dark square border, no green pixels.
    """
    try:
        dpr = float(page.evaluate("() => window.devicePixelRatio || 1"))
        png = page.screenshot(timeout=5000)
        image = Image.open(io.BytesIO(png)).convert("RGB")
        x0 = max(0, int(box["x"] * dpr))
        y0 = max(0, int(box["y"] * dpr))
        x1 = min(image.width, int((box["x"] + box["width"]) * dpr))
        y1 = min(image.height, int((box["y"] + box["height"]) * dpr))
        crop = image.crop((x0, y0, x1, y1))
        if crop.width < 40 or crop.height < 20:
            return "unknown"
        left = crop.crop((0, 0, min(crop.width, int(60 * dpr)), crop.height))
        pixels = (
            list(left.get_flattened_data())
            if hasattr(left, "get_flattened_data")
            else list(left.getdata())
        )
        green = sum(1 for r, g, b in pixels if g > 120 and g > r + 30 and g > b + 30)
        dark = sum(1 for r, g, b in pixels if max(r, g, b) < 100)
        red = sum(1 for r, g, b in pixels if r > 150 and g < 100 and b < 100)
        if red > 30:
            return "failed"
        if green >= 20:
            return "spinner"
        if dark >= 180:
            return "ready"
        return "other"
    except Exception as exc:
        log.debug("widget state probe failed: %s", exc)
        return "unknown"


def _click_checkbox(page, box) -> bool:
    x = box["x"] + CLICK_X_OFFSET
    y = box["y"] + box["height"] / 2
    try:
        page.mouse.move(x - 20, y - 10)
        page.mouse.move(x, y)
        page.wait_for_timeout(120)
        page.mouse.click(x, y)
        return True
    except Exception as exc:
        log.debug("mouse click failed: %s", exc)
        return False


def _read_token(page) -> str:
    try:
        return page.evaluate(TOKEN_JS) or ""
    except Exception:
        return ""


def _solve_once(url: str, sitekey: str, timeout_s: float = SOLVE_TIMEOUT_S):
    started = time.time()
    deadline = started + timeout_s
    last_error = ""
    attempt = 0

    with InvisiblePlaywright(seed=42, headless=False) as browser:
        page = browser.new_page()
        page.set_default_timeout(15000)

        while time.time() < deadline:
            attempt += 1
            log.info("attempt %d: opening %s (sitekey=%s)", attempt, url, sitekey)
            try:
                page.goto(url, wait_until="commit", timeout=30000)
                try:
                    page.add_script_tag(content=HOOK_JS)
                except Exception as exc:
                    log.warning("attempt %d: hook inject failed: %s", attempt, exc)
            except Exception as exc:
                last_error = f"goto failed: {exc}"
                log.warning("attempt %d: %s", attempt, last_error)
                if time.time() >= deadline:
                    break
                time.sleep(2)
                continue

            ready_deadline = min(deadline, time.time() + 75.0)
            clicked = False
            failed = False
            while time.time() < ready_deadline:
                token = _read_token(page)
                if token:
                    log.info(
                        "solved in %.1fs (token len=%d%s)",
                        time.time() - started,
                        len(token),
                        ", post-click" if clicked else "",
                    )
                    return token, ""
                box = _frame_box(page)
                if box:
                    state = _widget_state(page, box)
                    if state == "ready" and not clicked:
                        clicked = _click_checkbox(page, box)
                        if clicked:
                            log.info(
                                "attempt %d clicked ready checkbox at (%.1f, %.1f)",
                                attempt,
                                box["x"] + CLICK_X_OFFSET,
                                box["y"] + box["height"] / 2,
                            )
                    elif state == "failed":
                        last_error = "Turnstile verification failed"
                        log.warning("attempt %d: %s", attempt, last_error)
                        failed = True
                        break
                    elif state == "spinner":
                        log.debug("attempt %d: widget still loading", attempt)
                time.sleep(0.8)

            if clicked and not failed:
                token_deadline = min(deadline, time.time() + 20.0)
                while time.time() < token_deadline:
                    token = _read_token(page)
                    if token:
                        log.info(
                            "solved in %.1fs (token len=%d)",
                            time.time() - started,
                            len(token),
                        )
                        return token, ""
                    time.sleep(0.5)
                last_error = "clicked checkbox but no token was issued"
                log.warning("attempt %d: %s", attempt, last_error)
            elif not clicked and not failed:
                last_error = "Turnstile checkbox never became ready"

            if time.time() >= deadline:
                break
            log.info("attempt %d did not produce a token; reloading", attempt)
            time.sleep(1.0)

    return None, last_error or "Turnstile widget did not produce a token before timeout"


def _run_task(task_id: str, url: str, sitekey: str) -> None:
    started = time.time()
    try:
        with SOLVE_LOCK:
            token, error = _solve_once(url, sitekey)
        elapsed = round(time.time() - started, 3)
        if token:
            _set_task(task_id, status="ready", elapsed=elapsed, solution={"token": token})
        else:
            _set_task(
                task_id,
                status="error",
                elapsed=elapsed,
                errorCode="ERROR_CAPTCHA_UNSOLVABLE",
                errorDescription=error,
            )
            log.error("task %s failed after %.1fs: %s", task_id[:8], elapsed, error)
    except Exception as exc:
        elapsed = round(time.time() - started, 3)
        _set_task(
            task_id,
            status="error",
            elapsed=elapsed,
            errorCode="ERROR_CAPTCHA_UNSOLVABLE",
            errorDescription=f"solver exception: {exc}",
        )
        log.exception("task %s crashed: %s", task_id[:8], exc)


class Handler(BaseHTTPRequestHandler):
    server_version = "InvisibleTurnstileSolver/1.0"

    def log_message(self, fmt, *args):
        log.debug("http %s - %s", self.address_string(), fmt % args)

    def _json(self, payload: dict, status: int = 200) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        parsed = urlparse(self.path)
        query = parse_qs(parsed.query)

        if parsed.path in ("/", "/health"):
            with TASKS_LOCK:
                active = sum(1 for t in TASKS.values() if t.get("status") == "processing")
            self._json(
                {
                    "status": "ok",
                    "service": "invisible-turnstile-solver",
                    "engine": "invisible_playwright/firefox-159",
                    "active": active,
                }
            )
            return

        if parsed.path == "/turnstile":
            url = (query.get("url") or [""])[0].strip()
            sitekey = (query.get("sitekey") or [""])[0].strip()
            if not url or not sitekey:
                self._json(
                    {
                        "errorId": 1,
                        "errorCode": "ERROR_WRONG_PAGEURL",
                        "errorDescription": "Both 'url' and 'sitekey' are required",
                    }
                )
                return
            task_id = _new_task(url, sitekey)
            threading.Thread(
                target=_run_task,
                args=(task_id, url, sitekey),
                daemon=True,
            ).start()
            self._json({"errorId": 0, "taskId": task_id})
            return

        if parsed.path == "/result":
            task_id = (query.get("id") or [""])[0]
            with TASKS_LOCK:
                task = dict(TASKS.get(task_id) or {})
            if not task:
                self._json(
                    {
                        "errorId": 1,
                        "errorCode": "ERROR_WRONG_CAPTCHA_ID",
                        "errorDescription": "Invalid task ID/Request parameter",
                    }
                )
                return
            if task["status"] == "processing":
                self._json({"status": "processing"})
                return
            if task["status"] == "ready":
                self._json(
                    {
                        "errorId": 0,
                        "status": "ready",
                        "solution": task.get("solution") or {},
                        "elapsed_time": task.get("elapsed"),
                    }
                )
                return
            description = task.get("errorDescription") or "Workers could not solve the Captcha"
            self._json(
                {
                    "errorId": 1,
                    "status": "error",
                    "errorCode": task.get("errorCode", "ERROR_CAPTCHA_UNSOLVABLE"),
                    "error": description,
                    "errorDescription": description,
                    "elapsed": task.get("elapsed"),
                }
            )
            return

        self._json({"errorId": 1, "errorDescription": "not found"}, status=404)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=5072)
    args = parser.parse_args()
    server = ThreadingHTTPServer((args.host, args.port), Handler)
    server.daemon_threads = True
    log.info("Invisible Playwright Turnstile solver listening on http://%s:%d", args.host, args.port)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
