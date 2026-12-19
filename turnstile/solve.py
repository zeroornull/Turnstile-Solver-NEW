"""Turnstile solve strategies: hostname-correct route stub first, real page fallback.

Every strategy reports a machine-readable ``code`` (the last Turnstile client
error, e.g. ``600010``) and a human ``detail`` so the HTTP layer can put a
useful ``errorDescription`` in ``/result``.
"""
import asyncio
import time
from dataclasses import dataclass, field
from typing import Optional, Tuple

from core.logger import get_logger
from core.templates import (
    MAIN_WORLD_HOOK_JS, TOKEN_VALUE_JS, TS_STATE_JS,
    build_route_html, route_glob,
)

logger = get_logger()

# Budgets. Each attempt re-navigates, which gives Cloudflare a fresh challenge
# (600* / 300* errors are retryable). Both strategies are tried so a site whose
# real page has no usable widget still falls back to the hostname-correct stub.
ROUTE_RETRIES = 3
ROUTE_WAIT_S = 16
REAL_RETRIES = 2
REAL_WAIT_S = 22

# Cloudflare Turnstile client error descriptions (subset that matters here).
TURNSTILE_ERRORS = {
    '110100': 'invalid sitekey',
    '110110': 'sitekey not found',
    '110200': 'domain not authorized for this sitekey',
    '110600': 'challenge timed out',
    '110620': 'interaction timed out',
    '200100': 'clock/cache problem',
    '200500': 'widget iframe load error',
    '300': 'generic challenge failure (bot detected)',
    '600010': 'generic challenge failure (bot detected: no WebGL/hostile browser fingerprint)',
    '600': 'generic challenge failure (bot detected)',
    '400020': 'invalid sitekey',
    '400021': 'sitekey domain mismatch',
    '400070': 'sitekey disabled',
}

_INTERSTITIAL_JS = """() => {
  const html = document.documentElement ? document.documentElement.outerHTML : '';
  const t = (document.title || '').toLowerCase();
  return /just a moment|attention required|checking your browser|verifying you are human/.test(t)
    || /_cf_chl_opt|__cf_chl_|challenge-platform/.test(html);
}"""

# A page "has a Turnstile widget" when any of these are present. Modern
# integrations (e.g. New API's React sign-in) render the widget explicitly
# with turnstile.render() into a plain <div>; there is no .cf-turnstile
# markup and no cf-turnstile-response input in the DOM until the widget is
# embedded, so also look for the challenges.cloudflare.com iframe and the
# turnstile global.
WIDGET_PRESENT_JS = """() => {
  const q = (s) => !!document.querySelector(s);
  const iframes = [...document.querySelectorAll('iframe')].map(f => f.src || '');
  return q('.cf-turnstile') || q('[name="cf-turnstile-response"]') || q('[data-sitekey]')
    || iframes.some(s => s.indexOf('challenges.cloudflare.com') >= 0)
    || typeof window.turnstile !== 'undefined';
}"""


def turnstile_error_text(code: str) -> str:
    if not code:
        return 'unknown error'
    if code in TURNSTILE_ERRORS:
        return f'{code} ({TURNSTILE_ERRORS[code]})'
    for prefix, text in TURNSTILE_ERRORS.items():
        if code.startswith(prefix) and len(prefix) <= 3:
            return f'{code} ({text})'
    return f'{code} (generic challenge failure)'


@dataclass
class SolveError:
    """Accumulated failure diagnostics for a solve attempt."""
    code: str = ''
    detail: str = ''
    strategies: list = field(default_factory=list)

    def note(self, code: str) -> None:
        if code:
            self.code = str(code)

    def finish(self) -> 'SolveError':
        if not self.detail:
            if self.code:
                self.detail = f'Turnstile error {turnstile_error_text(self.code)}'
            else:
                self.detail = 'Turnstile widget did not produce a token (challenge timed out)'
        if self.strategies:
            self.detail += ' | tried: ' + ', '.join(self.strategies)
            if self.code:
                self.detail += f' | last_code={self.code}'
        return self


@dataclass
class SolveResult:
    token: Optional[str] = None
    method: str = 'failed'
    error: Optional[SolveError] = None

    @property
    def ok(self) -> bool:
        return bool(self.token)


async def _challenge_frames(page):
    """challenges.cloudflare.com frames that are actually the ~300x65 widget."""
    out = []
    for fr in page.frames:
        if 'challenges.cloudflare.com' not in (fr.url or ''):
            continue
        try:
            box = await (await fr.frame_element()).bounding_box()
        except Exception:
            continue
        if box and box['width'] >= 200 and box['height'] >= 40:
            out.append((fr, box))
    return out


async def _click_checkbox(page) -> bool:
    """Trusted click on the checkbox (UI lives in closed shadow roots)."""
    # 1) Humanised coordinate click at the left-edge checkbox. This works in
    #    both Chromium and Firefox/camoufox (closed shadow roots are pierced by
    #    hit-testing), unlike frame_locator which fails on Firefox.
    for _fr, box in await _challenge_frames(page):
        x, y = box['x'] + 30, box['y'] + box['height'] / 2
        try:
            await page.mouse.move(x - 30, y - 20, steps=10)
            await page.mouse.move(x, y, steps=12)
            await page.wait_for_timeout(120)
            await page.mouse.click(x, y)
            return True
        except Exception:
            continue
    # 2) CSR-aware frame_locator (Chromium, patchright >= 1.52.2).
    try:
        cb = page.frame_locator(
            "iframe[src*='challenges.cloudflare.com']").first.get_by_role('checkbox')
        if await cb.count() > 0:
            await cb.click(timeout=5000)
            return True
    except Exception:
        pass
    # 3) Positional click inside the frame's own coordinate space.
    for fr, _box in await _challenge_frames(page):
        try:
            await fr.locator('body').click(position={'x': 30, 'y': 32}, timeout=3000)
            return True
        except Exception:
            continue
    return False


async def click_turnstile_checkbox(page, attempts: int = 25) -> bool:
    """Compatibility wrapper used by cf_clearance.solve."""
    for _ in range(max(1, attempts)):
        if await _click_checkbox(page):
            return True
        await asyncio.sleep(1)
    return False


async def _wait_token(page, timeout_s: int, label: str,
                      error: Optional[SolveError] = None,
                      max_clicks: int = 3,
                      click_interval_s: float = 5.0) -> Optional[str]:
    """Wait for a token, clicking the challenge checkbox a few times.

    Cloudflare answers a bot-looking click with 600010 (top-level
    ``error-callback``). Keep the click count low and stop clicking after an
    error is reported to avoid hammering the challenge.
    """
    deadline = time.monotonic() + timeout_s
    clicks = 0
    next_click = time.monotonic()
    last_error = ''
    while time.monotonic() < deadline:
        token = await page.evaluate(TOKEN_VALUE_JS)
        if token:
            return token
        if clicks < max_clicks and time.monotonic() >= next_click:
            if await _click_checkbox(page):
                clicks += 1
                logger.debug(f"{label}: click #{clicks}")
            next_click = time.monotonic() + click_interval_s
        try:
            state = await page.evaluate(TS_STATE_JS)
            if state['error'] and state['error'] != last_error:
                last_error = state['error']
                if error is not None:
                    error.note(last_error)
                logger.debug(f"{label}: Turnstile error {last_error}")
        except Exception:
            pass
        await asyncio.sleep(0.5)
    return None


async def solve_route(page, url: str, sitekey: str, action: Optional[str] = None,
                      cdata: Optional[str] = None,
                      error: Optional[SolveError] = None) -> Tuple[Optional[str], str]:
    """Serve a controlled widget at the real hostname (correct domain binding)."""
    pattern = route_glob(url)
    page_data = build_route_html(sitekey, action, cdata)

    async def handle(route):
        await route.fulfill(status=200, content_type='text/html; charset=utf-8',
                            body=page_data)

    await page.route(pattern, handle)
    logger.info(f"Route-intercept {pattern}")
    took = time.time()
    for attempt in range(1, ROUTE_RETRIES + 1):
        try:
            await page.goto(url, wait_until='domcontentloaded', timeout=30000)
        except Exception as e:
            logger.debug(f"route goto #{attempt}: {e}")
            continue
        token = await _wait_token(page, ROUTE_WAIT_S, f'route#{attempt}', error)
        if token:
            return token, pattern
    if error is not None:
        error.strategies.append(
            f'route x{ROUTE_RETRIES} ({round(time.time() - took, 1)}s)')
    return None, pattern


async def _page_has_widget(page) -> bool:
    try:
        return bool(await page.evaluate(WIDGET_PRESENT_JS))
    except Exception:
        return False


async def solve_realpage(page, url: str, sitekey: str,
                         timeout_s: int = REAL_WAIT_S,
                         error: Optional[SolveError] = None) -> Optional[str]:
    """Solve the widget that already exists on the real page (full CF context)."""
    logger.info(f"Real-page {url}")
    took = time.time()
    for attempt in range(1, REAL_RETRIES + 1):
        try:
            await page.goto(url, wait_until='domcontentloaded', timeout=45000)
        except Exception as e:
            logger.debug(f"real goto #{attempt}: {e}")
            continue

        # Main-world hook: defines the site's otherwise-undefined
        # javascriptCallback and mirrors tokens into a readable DOM attribute.
        try:
            await page.add_script_tag(content=MAIN_WORLD_HOOK_JS)
        except Exception:
            pass

        # Wait for the widget. Modern integrations render it explicitly with
        # turnstile.render() (no .cf-turnstile markup, input appears later),
        # so check for the CF iframe / turnstile global as well.
        widget_seen = False
        for _ in range(20):
            if await _page_has_widget(page):
                widget_seen = True
                break
            await asyncio.sleep(0.5)
        if not widget_seen:
            logger.info("Real-page: no Turnstile widget found")
            continue

        token = await _wait_token(page, timeout_s, f'real#{attempt}', error)
        if token:
            return token
        logger.debug(f"real#{attempt}: no token, retrying")
    if error is not None:
        error.strategies.append(
            f'real-page x{REAL_RETRIES} ({round(time.time() - took, 1)}s)')
    return None


async def solve_detailed(page, url: str, sitekey: str,
                         action: Optional[str] = None,
                         cdata: Optional[str] = None) -> SolveResult:
    """Run the full strategy chain and keep the diagnostics."""
    error = SolveError()
    token, pattern = await solve_route(page, url, sitekey, action, cdata, error)
    if token:
        return SolveResult(token=token, method='route')
    logger.info("Route failed, trying real-page")
    try:
        await page.unroute(pattern)
    except Exception as e:
        logger.debug(f"unroute failed: {e}")
    token = await solve_realpage(page, url, sitekey, error=error)
    if token:
        return SolveResult(token=token, method='real-page')
    return SolveResult(error=error.finish())


async def solve(page, url: str, sitekey: str, action: Optional[str] = None,
                cdata: Optional[str] = None) -> Tuple[Optional[str], str]:
    """Hostname-correct stub first (fast, universal), real page as fallback."""
    result = await solve_detailed(page, url, sitekey, action, cdata)
    return result.token, result.method
