"""Mode A managed Chromium driver backed by Playwright (lazy-imported).

Security & reliability guarantees:
- Lazy-imports ``playwright.async_api`` only when started (keeps base package deps minimal).
- Launches a persistent Chromium context under ``<runtime_root>/browser/profile-a/`` with ``0o700``
  directory permissions.
- Uses Playwright's pipe transport exclusively — never opens ``--remote-debugging-port``.
- Omits ``--use-mock-keychain`` on macOS so Chromium uses the OS keychain rather than a static key.
- Masks password and sensitive inputs before capturing screenshots.
- Enforces tab caps (4 total, 2 per session), per-host navigation throttling (1 req/s), and
  bounded timeouts via ``asyncio.timeout`` (never ``asyncio.wait_for``).
- Performs at most one automatic browser restart on crash, returning ``browser_unavailable`` if
  crashes repeat.
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .driver import (
    ACTION_TIMEOUT_SECONDS,
    HOST_THROTTLE_SECONDS,
    MAX_SESSION_TABS,
    MAX_TOTAL_TABS,
    NAVIGATE_TIMEOUT_SECONDS,
    BrowserDriverError,
    NavigationResult,
    RawSnapshot,
)
from .policy import ElementFacts, extract_host

logger = logging.getLogger(__name__)

_MASK_SELECTOR = (
    'input[type="password"], '
    '[autocomplete*="password"], '
    '[autocomplete="cc-number"], '
    '[autocomplete="cc-csc"], '
    '[autocomplete="one-time-code"]'
)

# Read-only DOM extraction script run internally by the driver to collect structured element facts.
# No arbitrary JS execution tool is exposed to models.
_EXTRACT_ELEMENTS_JS = """\
() => {
  const selector = [
    'a[href]',
    'button',
    'input',
    'textarea',
    'select',
    '[role="button"]',
    '[role="link"]',
    '[role="textbox"]',
    '[role="searchbox"]',
    '[role="combobox"]',
    '[role="checkbox"]',
    '[role="radio"]',
    '[role="switch"]',
    '[role="menuitem"]',
    '[role="option"]',
    '[role="tab"]',
  ].join(',');
  const nodes = Array.from(document.querySelectorAll(selector));
  const seen = new Set();
  const results = [];
  for (const el of nodes) {
    if (seen.has(el)) continue;
    seen.add(el);
    const style = window.getComputedStyle(el);
    if (style && (style.display === 'none' || style.visibility === 'hidden')) continue;
    const tag = (el.tagName || '').toLowerCase();
    const type = (el.getAttribute('type') || '').toLowerCase();
    if (tag === 'input' && type === 'hidden') continue;
    const explicitRole = (el.getAttribute('role') || '').toLowerCase();
    let role = explicitRole;
    if (!role) {
      if (tag === 'a') role = 'link';
      else if (tag === 'button') role = 'button';
      else if (tag === 'textarea') role = 'textbox';
      else if (tag === 'select') role = 'combobox';
      else if (tag === 'input') {
        if (type === 'submit' || type === 'button' || type === 'reset' || type === 'image') role = 'button';
        else if (type === 'checkbox') role = 'checkbox';
        else if (type === 'radio') role = 'radio';
        else if (type === 'search') role = 'searchbox';
        else role = 'textbox';
      } else {
        role = tag;
      }
    }
    let label = (el.getAttribute('aria-label') || '').trim();
    if (!label && el.id) {
      const lbl = document.querySelector(`label[for="${CSS.escape(el.id)}"]`);
      if (lbl) label = (lbl.innerText || lbl.textContent || '').trim();
    }
    if (!label) {
      label = (el.getAttribute('placeholder') || el.getAttribute('title') || el.getAttribute('name') || '').trim();
    }
    if (!label && (tag === 'a' || tag === 'button' || explicitRole)) {
      label = (el.innerText || el.textContent || '').trim();
    }
    const form = el.closest('form');
    const inForm = Boolean(form);
    const formMethod = form ? ((form.getAttribute('method') || 'get').toLowerCase()) : '';
    let href = '';
    if (tag === 'a' && el.href) {
      href = el.href;
    }
    let value = '';
    if (tag === 'input' || tag === 'textarea' || tag === 'select') {
      if (type === 'checkbox' || type === 'radio') {
        value = el.checked ? 'checked' : 'unchecked';
      } else {
        value = String(el.value || '');
      }
    }
    const autocomplete = (el.getAttribute('autocomplete') || '').toLowerCase();
    const sensitive = type === 'password' || autocomplete.includes('password');
    const idx = results.length + 1;
    const ref = `e${idx}`;
    el.setAttribute('data-looper-ref', ref);
    results.push({
      ref,
      role,
      tag,
      name: label.slice(0, 200),
      input_type: type,
      in_form: inForm,
      form_method: formMethod,
      href,
      value: sensitive ? '' : value.slice(0, 200),
      autocomplete,
      sensitive,
    });
  }
  const bodyText = (document.body ? (document.body.innerText || document.body.textContent || '') : '');
  return { elements: results, bodyText };
}
"""


def _prepare_profile_dir(profile_dir: Path) -> Path:
    """Create the managed browser profile directory with ``0o700`` permissions."""
    profile_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(profile_dir, 0o700)
    return profile_dir


@dataclass
class _ManagedTab:
    tab_id: str
    session_key: str
    page: Any
    url: str = ""
    title: str = ""
    elements: tuple[ElementFacts, ...] = field(default_factory=tuple)


class PlaywrightBrowserDriver:
    """Persistent Chromium driver using Playwright's pipe transport (Mode A)."""

    def __init__(
        self,
        runtime_root: Path,
        *,
        profile_subdir: str = "browser/profile-a",
        headless: bool = True,
        navigate_timeout: float = NAVIGATE_TIMEOUT_SECONDS,
        action_timeout: float = ACTION_TIMEOUT_SECONDS,
        host_throttle_seconds: float = HOST_THROTTLE_SECONDS,
        max_total_tabs: int = MAX_TOTAL_TABS,
        max_session_tabs: int = MAX_SESSION_TABS,
    ) -> None:
        self._runtime_root = Path(runtime_root)
        self._profile_dir = self._runtime_root / profile_subdir
        self._headless = headless
        self._navigate_timeout = navigate_timeout
        self._action_timeout = action_timeout
        self._host_throttle_seconds = host_throttle_seconds
        self._max_total_tabs = max_total_tabs
        self._max_session_tabs = max_session_tabs

        self._playwright: Any = None
        self._context: Any = None
        self._tabs: dict[str, _ManagedTab] = {}
        self._next_tab = 1
        self._restarts = 0
        self._last_host_nav: dict[str, float] = {}
        self._start_lock = asyncio.Lock()

    @property
    def profile_dir(self) -> Path:
        return self._profile_dir

    async def _ensure_started(self) -> Any:
        async with self._start_lock:
            if self._context is not None:
                return self._context
            try:
                from playwright.async_api import async_playwright
            except ImportError as exc:
                raise BrowserDriverError(
                    "browser_unavailable",
                    f"Playwright is not installed in this environment: {exc}",
                ) from None

            await asyncio.to_thread(_prepare_profile_dir, self._profile_dir)
            try:
                self._playwright = await async_playwright().start()
                # Pipe transport (no --remote-debugging-port) and real OS keychain (no --use-mock-keychain).
                self._context = await self._playwright.chromium.launch_persistent_context(
                    user_data_dir=str(self._profile_dir),
                    headless=self._headless,
                    ignore_default_args=["--use-mock-keychain"],
                    args=[
                        "--disable-extensions",
                        "--no-first-run",
                        "--no-default-browser-check",
                    ],
                )
            except Exception as exc:
                await self._shutdown_context()
                raise BrowserDriverError("browser_unavailable", f"Could not start managed browser: {exc}") from None
            return self._context

    async def _shutdown_context(self) -> None:
        self._tabs.clear()
        ctx, pw = self._context, self._playwright
        self._context = None
        self._playwright = None
        if ctx is not None:
            try:
                await ctx.close()
            except Exception:
                logger.debug("Ignoring error while closing browser context", exc_info=True)
        if pw is not None:
            try:
                await pw.stop()
            except Exception:
                logger.debug("Ignoring error while stopping Playwright", exc_info=True)

    async def _handle_driver_exception(self, exc: Exception) -> None:
        if isinstance(exc, BrowserDriverError):
            raise exc
        if isinstance(exc, TimeoutError):
            raise BrowserDriverError("timeout", "Browser operation timed out") from None
        text = str(exc).lower()
        if "timeout" in text:
            raise BrowserDriverError("timeout", f"Browser operation timed out: {exc}") from None
        if any(marker in text for marker in ("target closed", "browser has been closed", "crashed", "connection closed")):
            await self._shutdown_context()
            if self._restarts < 1:
                self._restarts += 1
                try:
                    await self._ensure_started()
                except BrowserDriverError:
                    raise
                raise BrowserDriverError(
                    "browser_unavailable",
                    "Managed browser crashed and was restarted once; open a new tab to continue",
                ) from None
            raise BrowserDriverError(
                "browser_unavailable",
                "Managed browser crashed repeatedly and is unavailable",
            ) from None
        raise BrowserDriverError("browser_unavailable", f"Browser error: {exc}") from None

    async def _throttle_host(self, url: str) -> None:
        if self._host_throttle_seconds <= 0:
            return
        host = extract_host(url)
        if not host:
            return
        now = time.monotonic()
        last = self._last_host_nav.get(host)
        if last is not None:
            wait = self._host_throttle_seconds - (now - last)
            if wait > 0:
                await asyncio.sleep(wait)
        self._last_host_nav[host] = time.monotonic()

    def _require_tab(self, session_key: str, tab_id: str) -> _ManagedTab:
        tab = self._tabs.get(tab_id)
        if tab is None or tab.session_key != session_key:
            raise BrowserDriverError("tab_not_found", f"Tab {tab_id!r} does not exist in this session")
        return tab

    async def open_tab(self, session_key: str, url: str) -> NavigationResult:
        session_tabs = [tab for tab in self._tabs.values() if tab.session_key == session_key]
        if len(session_tabs) >= self._max_session_tabs:
            raise BrowserDriverError(
                "limit_tabs",
                f"Session already has the maximum of {self._max_session_tabs} open tabs",
            )
        if len(self._tabs) >= self._max_total_tabs:
            raise BrowserDriverError(
                "limit_tabs",
                f"Browser already has the maximum of {self._max_total_tabs} open tabs",
            )
        await self._throttle_host(url)
        ctx = await self._ensure_started()
        page = None
        try:
            async with asyncio.timeout(self._navigate_timeout):
                page = await ctx.new_page()
                response = await page.goto(url, wait_until="domcontentloaded")
                status = response.status if response is not None else 200
                final_url = page.url
                title = await page.title()
        except Exception as exc:
            if page is not None:
                try:
                    await page.close()
                except Exception:
                    pass
            await self._handle_driver_exception(exc)
            raise  # unreachable
        if status >= 500:
            try:
                await page.close()
            except Exception:
                pass
            raise BrowserDriverError("site_error", f"Remote page returned HTTP {status}")
        tab_id = f"tab-{self._next_tab}"
        self._next_tab += 1
        self._tabs[tab_id] = _ManagedTab(
            tab_id=tab_id,
            session_key=session_key,
            page=page,
            url=final_url,
            title=title,
        )
        return NavigationResult(tab_id=tab_id, url=final_url, title=title, status_code=status)

    async def navigate(self, session_key: str, tab_id: str, url: str) -> NavigationResult:
        tab = self._require_tab(session_key, tab_id)
        await self._throttle_host(url)
        try:
            async with asyncio.timeout(self._navigate_timeout):
                response = await tab.page.goto(url, wait_until="domcontentloaded")
                status = response.status if response is not None else 200
                tab.url = tab.page.url
                tab.title = await tab.page.title()
        except Exception as exc:
            await self._handle_driver_exception(exc)
            raise
        if status >= 500:
            raise BrowserDriverError("site_error", f"Remote page returned HTTP {status}")
        return NavigationResult(tab_id=tab_id, url=tab.url, title=tab.title, status_code=status)

    async def blank_or_close_tab(self, session_key: str, tab_id: str) -> None:
        tab = self._tabs.pop(tab_id, None)
        if tab is None or tab.session_key != session_key:
            return
        try:
            async with asyncio.timeout(self._action_timeout):
                await tab.page.close()
        except Exception:
            logger.debug("Ignoring error while closing disallowed tab %s", tab_id, exc_info=True)

    async def snapshot(self, session_key: str, tab_id: str) -> RawSnapshot:
        tab = self._require_tab(session_key, tab_id)
        try:
            async with asyncio.timeout(self._action_timeout):
                data = await tab.page.evaluate(_EXTRACT_ELEMENTS_JS)
                tab.url = tab.page.url
                tab.title = await tab.page.title()
        except Exception as exc:
            await self._handle_driver_exception(exc)
            raise
        elements = tuple(
            ElementFacts(
                ref=str(item["ref"]),
                role=str(item.get("role") or ""),
                tag=str(item.get("tag") or ""),
                name=str(item.get("name") or ""),
                input_type=str(item.get("input_type") or ""),
                in_form=bool(item.get("in_form")),
                form_method=str(item.get("form_method") or ""),
                href=str(item.get("href") or ""),
                value=str(item.get("value") or ""),
                autocomplete=str(item.get("autocomplete") or ""),
                sensitive=bool(item.get("sensitive")),
            )
            for item in data.get("elements", ())
        )
        tab.elements = elements
        return RawSnapshot(
            url=tab.url,
            title=tab.title,
            elements=elements,
            body_text=str(data.get("bodyText") or ""),
        )

    async def extract_text(self, session_key: str, tab_id: str, ref: str | None = None) -> tuple[str, str]:
        tab = self._require_tab(session_key, tab_id)
        try:
            async with asyncio.timeout(self._action_timeout):
                if ref is None:
                    text = await tab.page.evaluate(
                        "() => document.body ? (document.body.innerText || document.body.textContent || '') : ''"
                    )
                else:
                    locator = tab.page.locator(f'[data-looper-ref="{ref}"]')
                    if await locator.count() == 0:
                        raise BrowserDriverError("element_not_found", f"Element {ref!r} was not found")
                    text = await locator.first.inner_text()
                tab.url = tab.page.url
        except Exception as exc:
            await self._handle_driver_exception(exc)
            raise
        return tab.url, str(text or "")

    async def screenshot(self, session_key: str, tab_id: str, ref: str | None = None) -> bytes:
        tab = self._require_tab(session_key, tab_id)
        try:
            async with asyncio.timeout(self._action_timeout):
                mask = [tab.page.locator(_MASK_SELECTOR)]
                if ref is None:
                    data = await tab.page.screenshot(type="png", mask=mask)
                else:
                    locator = tab.page.locator(f'[data-looper-ref="{ref}"]')
                    if await locator.count() == 0:
                        raise BrowserDriverError("element_not_found", f"Element {ref!r} was not found")
                    data = await locator.first.screenshot(type="png", mask=mask)
        except Exception as exc:
            await self._handle_driver_exception(exc)
            raise
        return bytes(data)

    async def click(self, session_key: str, tab_id: str, ref: str) -> NavigationResult:
        tab = self._require_tab(session_key, tab_id)
        try:
            async with asyncio.timeout(self._action_timeout):
                locator = tab.page.locator(f'[data-looper-ref="{ref}"]')
                if await locator.count() == 0:
                    raise BrowserDriverError("element_not_found", f"Element {ref!r} was not found")
                await locator.first.click()
                await tab.page.wait_for_load_state("domcontentloaded")
                tab.url = tab.page.url
                tab.title = await tab.page.title()
        except Exception as exc:
            await self._handle_driver_exception(exc)
            raise
        return NavigationResult(tab_id=tab_id, url=tab.url, title=tab.title)

    async def fill(
        self,
        session_key: str,
        tab_id: str,
        fields: Sequence[tuple[str, str]],
        submit_ref: str | None = None,
    ) -> NavigationResult:
        tab = self._require_tab(session_key, tab_id)
        try:
            async with asyncio.timeout(self._action_timeout):
                for ref, value in fields:
                    locator = tab.page.locator(f'[data-looper-ref="{ref}"]')
                    if await locator.count() == 0:
                        raise BrowserDriverError("element_not_found", f"Element {ref!r} was not found")
                    await locator.first.fill(value)
                if submit_ref is not None:
                    submit_locator = tab.page.locator(f'[data-looper-ref="{submit_ref}"]')
                    if await submit_locator.count() == 0:
                        raise BrowserDriverError("element_not_found", f"Element {submit_ref!r} was not found")
                    await submit_locator.first.click()
                    await tab.page.wait_for_load_state("domcontentloaded")
                tab.url = tab.page.url
                tab.title = await tab.page.title()
        except Exception as exc:
            await self._handle_driver_exception(exc)
            raise
        return NavigationResult(tab_id=tab_id, url=tab.url, title=tab.title)

    async def select(self, session_key: str, tab_id: str, ref: str, value: str) -> NavigationResult:
        tab = self._require_tab(session_key, tab_id)
        try:
            async with asyncio.timeout(self._action_timeout):
                locator = tab.page.locator(f'[data-looper-ref="{ref}"]')
                if await locator.count() == 0:
                    raise BrowserDriverError("element_not_found", f"Element {ref!r} was not found")
                await locator.first.select_option(value=value)
                tab.url = tab.page.url
                tab.title = await tab.page.title()
        except Exception as exc:
            await self._handle_driver_exception(exc)
            raise
        return NavigationResult(tab_id=tab_id, url=tab.url, title=tab.title)

    async def press(self, session_key: str, tab_id: str, key: str) -> NavigationResult:
        tab = self._require_tab(session_key, tab_id)
        try:
            async with asyncio.timeout(self._action_timeout):
                await tab.page.keyboard.press(key)
                await tab.page.wait_for_load_state("domcontentloaded")
                tab.url = tab.page.url
                tab.title = await tab.page.title()
        except Exception as exc:
            await self._handle_driver_exception(exc)
            raise
        return NavigationResult(tab_id=tab_id, url=tab.url, title=tab.title)

    async def close_tab(self, session_key: str, tab_id: str) -> None:
        tab = self._require_tab(session_key, tab_id)
        del self._tabs[tab_id]
        try:
            async with asyncio.timeout(self._action_timeout):
                await tab.page.close()
        except Exception:
            logger.debug("Ignoring error while closing tab %s", tab_id, exc_info=True)

    async def close_session_tabs(self, session_key: str) -> None:
        to_close = [tid for tid, tab in self._tabs.items() if tab.session_key == session_key]
        for tid in to_close:
            await self.blank_or_close_tab(session_key, tid)

    async def list_tabs(self, session_key: str) -> list[dict[str, str]]:
        return [
            {"tab": tab.tab_id, "url": tab.url, "title": tab.title}
            for tab in self._tabs.values()
            if tab.session_key == session_key
        ]

    async def close(self) -> None:
        await self._shutdown_context()
