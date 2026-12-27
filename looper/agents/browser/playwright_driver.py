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
import secrets
import time
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .driver import (
    ACTION_TIMEOUT_SECONDS,
    HOST_THROTTLE_SECONDS,
    MAX_FULL_PAGE_HEIGHT_PX,
    MAX_SESSION_TABS,
    MAX_TOTAL_TABS,
    NAVIGATE_TIMEOUT_SECONDS,
    BrowserDriverError,
    NavigationResult,
    RawSnapshot,
)
from .policy import ElementFacts, extract_host, validate_ref
from .telemetry import ConsoleEntry, InterceptRule, NetworkEntry, TabTelemetryStore, is_text_mime

logger = logging.getLogger(__name__)

_MASK_SELECTOR = (
    'input[type="password"], '
    '[autocomplete*="password"], '
    '[autocomplete="cc-number"], '
    '[autocomplete="cc-exp"], '
    '[autocomplete="cc-csc"], '
    '[autocomplete="one-time-code"]'
)

# Read-only DOM extraction script run internally by the driver to collect structured element facts.
# Clears any page-authored or stale ``data-looper-ref*`` attributes before tagging with a
# per-snapshot random nonce attribute name. No arbitrary JS execution tool is exposed to models.
_EXTRACT_ELEMENTS_JS = """\
(attrName) => {
  for (const node of document.querySelectorAll('*')) {
    for (const attr of Array.from(node.attributes)) {
      if (attr.name.startsWith('data-looper-ref')) {
        node.removeAttribute(attr.name);
      }
    }
  }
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
    el.setAttribute(attrName, ref);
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

_ACTIVE_ELEMENT_JS = """\
(attrName) => {
  const el = document.activeElement;
  if (!el || el === document.body || el === document.documentElement) return null;
  const tag = (el.tagName || '').toLowerCase();
  const type = (el.getAttribute('type') || '').toLowerCase();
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
  const form = el.closest('form');
  const inForm = Boolean(form);
  const formMethod = form ? ((form.getAttribute('method') || 'get').toLowerCase()) : '';
  const ref = attrName ? (el.getAttribute(attrName) || '') : '';
  const name = (el.getAttribute('aria-label') || el.getAttribute('name') || el.innerText || '').trim().slice(0, 200);
  const autocomplete = (el.getAttribute('autocomplete') || '').toLowerCase();
  return {
    ref,
    role,
    tag,
    name,
    input_type: type,
    in_form: inForm,
    form_method: formMethod,
    href: tag === 'a' && el.href ? el.href : '',
    value: '',
    autocomplete,
    sensitive: type === 'password' || autocomplete.includes('password'),
  };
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
    ref_attr: str = ""
    route_installed: bool = False
    request_starts: dict[int, float] = field(default_factory=dict)
    intercepted_requests: dict[int, str] = field(default_factory=dict)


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
        self._pending_opens: list[str] = []
        self._managed_pages: set[Any] = set()
        self._opening_managed_page = False
        self._popup_tasks: set[asyncio.Task[None]] = set()
        self.closed_popups: int = 0
        self._next_tab = 1
        self._restarts = 0
        self._last_host_nav: dict[str, float] = {}
        self._telemetry = TabTelemetryStore()
        self._telemetry_tasks: set[asyncio.Task[None]] = set()
        self._start_lock = asyncio.Lock()
        self._tab_lock = asyncio.Lock()

    def _attach_telemetry(self, tab: _ManagedTab) -> None:
        """Attach native console, pageerror, request, response, and requestfailed listeners."""
        page = tab.page
        tab_id = tab.tab_id

        def _on_console(msg: Any) -> None:
            try:
                loc = getattr(msg, "location", None) or {}
                src = str(loc.get("url") or "") if isinstance(loc, dict) else ""
                line_no = loc.get("lineNumber") if isinstance(loc, dict) else None
                self._telemetry.record_console(
                    tab_id,
                    level=str(getattr(msg, "type", "log") or "log"),
                    message_text=str(getattr(msg, "text", "") or ""),
                    source_url=src,
                    line_number=int(line_no) if isinstance(line_no, int) else None,
                )
            except Exception:
                logger.debug("Ignoring console telemetry error on %s", tab_id, exc_info=True)

        def _on_pageerror(err: Any) -> None:
            try:
                self._telemetry.record_console(
                    tab_id,
                    level="pageerror",
                    message_text=str(err),
                )
            except Exception:
                logger.debug("Ignoring pageerror telemetry error on %s", tab_id, exc_info=True)

        def _on_request(req: Any) -> None:
            try:
                tab.request_starts[id(req)] = time.monotonic()
            except Exception:
                pass

        async def _record_response_async(resp: Any) -> None:
            try:
                req = getattr(resp, "request", None)
                started = tab.request_starts.pop(id(req), None) if req is not None else None
                duration_ms = max(0, int((time.monotonic() - started) * 1000)) if started is not None else None
                intercepted_by = tab.intercepted_requests.pop(id(req), None) if req is not None else None
                status = int(getattr(resp, "status", 0) or 0) or None
                headers = getattr(resp, "headers", None) or {}
                mime = str(headers.get("content-type", "") or "") if isinstance(headers, dict) else ""
                body_preview: str | None = None
                if status is not None and status >= 400 and is_text_mime(mime):
                    try:
                        async with asyncio.timeout(2.0):
                            body_preview = await resp.text()
                    except Exception:
                        body_preview = ""
                req_headers = getattr(req, "headers", None) if req is not None else None
                self._telemetry.record_network(
                    tab_id,
                    method=str(getattr(req, "method", "GET") or "GET") if req is not None else "GET",
                    url=str(getattr(resp, "url", "") or ""),
                    resource_type=str(getattr(req, "resource_type", "fetch") or "fetch") if req is not None else "fetch",
                    status_code=status,
                    duration_ms=duration_ms,
                    response_mime=mime,
                    body_preview=body_preview,
                    request_headers=req_headers if isinstance(req_headers, dict) else None,
                    intercepted_by=intercepted_by,
                )
            except Exception:
                logger.debug("Ignoring network response telemetry error on %s", tab_id, exc_info=True)

        def _on_response(resp: Any) -> None:
            task = asyncio.create_task(_record_response_async(resp))
            self._telemetry_tasks.add(task)
            task.add_done_callback(self._telemetry_tasks.discard)

        def _on_requestfailed(req: Any) -> None:
            try:
                started = tab.request_starts.pop(id(req), None)
                duration_ms = max(0, int((time.monotonic() - started) * 1000)) if started is not None else None
                intercepted_by = tab.intercepted_requests.pop(id(req), None)
                req_headers = getattr(req, "headers", None)
                self._telemetry.record_network(
                    tab_id,
                    method=str(getattr(req, "method", "GET") or "GET"),
                    url=str(getattr(req, "url", "") or ""),
                    resource_type=str(getattr(req, "resource_type", "fetch") or "fetch"),
                    status_code=None,
                    duration_ms=duration_ms,
                    error_text=str(getattr(req, "failure", "") or "request_failed"),
                    request_headers=req_headers if isinstance(req_headers, dict) else None,
                    intercepted_by=intercepted_by,
                )
            except Exception:
                logger.debug("Ignoring requestfailed telemetry error on %s", tab_id, exc_info=True)

        page.on("console", _on_console)
        page.on("pageerror", _on_pageerror)
        page.on("request", _on_request)
        page.on("response", _on_response)
        page.on("requestfailed", _on_requestfailed)

    async def _ensure_route_handler(self, tab: _ManagedTab) -> None:
        if tab.route_installed:
            return
        tab_id = tab.tab_id

        async def _route_handler(route: Any) -> None:
            req = route.request
            rule = self._telemetry.match_rule(tab_id, str(req.url), str(req.method))
            if rule is None:
                await route.continue_()
                return
            tab.intercepted_requests[id(req)] = rule.rule_id
            if rule.action == "block":
                await route.abort()
                return
            if rule.action == "delay" and rule.delay_ms:
                await asyncio.sleep(rule.delay_ms / 1000.0)
                await route.continue_()
                return
            if rule.action == "mock":
                await route.fulfill(
                    status=rule.status_code or 200,
                    content_type=rule.content_type or "application/json",
                    body=rule.response_body,
                )
                return
            await route.continue_()

        await tab.page.route("**/*", _route_handler)
        tab.route_installed = True

    @property
    def profile_dir(self) -> Path:
        return self._profile_dir

    def _on_unsolicited_page(self, page: Any) -> None:
        """Close any popup page not opened by ``open_tab`` (prevents script popups bypassing tab caps)."""
        if self._opening_managed_page or page in self._managed_pages:
            return
        task = asyncio.create_task(self._close_unsolicited_page(page))
        self._popup_tasks.add(task)
        task.add_done_callback(self._popup_tasks.discard)

    async def _close_unsolicited_page(self, page: Any) -> None:
        try:
            await page.close()
            self.closed_popups += 1
        except Exception:
            logger.debug("Ignoring error while closing unsolicited popup page", exc_info=True)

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
                # Pipe transport (no --remote-debugging-port), real OS keychain (no --use-mock-keychain),
                # and downloads disabled by default.
                self._context = await self._playwright.chromium.launch_persistent_context(
                    user_data_dir=str(self._profile_dir),
                    headless=self._headless,
                    accept_downloads=False,
                    ignore_default_args=["--use-mock-keychain"],
                    args=[
                        "--disable-extensions",
                        "--no-first-run",
                        "--no-default-browser-check",
                    ],
                )
                self._context.on("page", self._on_unsolicited_page)
            except Exception as exc:
                await self._shutdown_context()
                raise BrowserDriverError("browser_unavailable", f"Could not start managed browser: {exc}") from None
            return self._context

    async def _shutdown_context(self) -> None:
        self._tabs.clear()
        self._managed_pages.clear()
        self._pending_opens.clear()
        for task in list(self._popup_tasks):
            task.cancel()
        self._popup_tasks.clear()
        for task in list(self._telemetry_tasks):
            task.cancel()
        self._telemetry_tasks.clear()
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

    async def _locate_verified(self, tab: _ManagedTab, ref: str) -> Any:
        """Validate ``ref``, locate via per-snapshot nonce attribute, and verify single matching DOM node."""
        try:
            clean_ref = validate_ref(ref)
        except ValueError as exc:
            raise BrowserDriverError("invalid_ref", str(exc)) from None
        if not tab.ref_attr:
            raise BrowserDriverError(
                "element_not_found",
                f"Element {clean_ref!r} requires a current snapshot; call browser_snapshot first",
            )
        expected = next((el for el in tab.elements if el.ref == clean_ref), None)
        if expected is None:
            raise BrowserDriverError("element_not_found", f"Element {clean_ref!r} is not in the current snapshot")
        locator = tab.page.locator(f'[{tab.ref_attr}="{clean_ref}"]')
        count = await locator.count()
        if count != 1:
            raise BrowserDriverError(
                "element_not_found",
                f"Element {clean_ref!r} matched {count} DOM nodes (expected exactly 1); re-snapshot the page",
            )
        live_meta = await locator.evaluate(
            "(el) => ({ tag: (el.tagName || '').toLowerCase(), type: (el.getAttribute('type') || '').toLowerCase() })"
        )
        if str(live_meta.get("tag") or "") != expected.tag.lower():
            raise BrowserDriverError(
                "element_not_found",
                f"Element {clean_ref!r} changed tag since snapshot; call browser_snapshot again",
            )
        if expected.tag.lower() == "input" and str(live_meta.get("type") or "") != expected.input_type.lower():
            raise BrowserDriverError(
                "element_not_found",
                f"Element {clean_ref!r} changed input type since snapshot; call browser_snapshot again",
            )
        return locator

    async def open_tab(self, session_key: str, url: str) -> NavigationResult:
        # Reserve a tab slot atomically under ``_tab_lock`` so concurrent calls cannot bypass caps.
        async with self._tab_lock:
            session_tabs = sum(1 for tab in self._tabs.values() if tab.session_key == session_key)
            session_pending = sum(1 for owner in self._pending_opens if owner == session_key)
            if session_tabs + session_pending >= self._max_session_tabs:
                raise BrowserDriverError(
                    "limit_tabs",
                    f"Session already has the maximum of {self._max_session_tabs} open tabs",
                )
            if len(self._tabs) + len(self._pending_opens) >= self._max_total_tabs:
                raise BrowserDriverError(
                    "limit_tabs",
                    f"Browser already has the maximum of {self._max_total_tabs} open tabs",
                )
            self._pending_opens.append(session_key)

        page = None
        try:
            await self._throttle_host(url)
            ctx = await self._ensure_started()
            try:
                async with asyncio.timeout(self._navigate_timeout):
                    async with self._tab_lock:
                        self._opening_managed_page = True
                        try:
                            page = await ctx.new_page()
                            self._managed_pages.add(page)
                        finally:
                            self._opening_managed_page = False
                    response = await page.goto(url, wait_until="domcontentloaded")
                    status = response.status if response is not None else 200
                    final_url = page.url
                    title = await page.title()
            except Exception as exc:
                if page is not None:
                    self._managed_pages.discard(page)
                    try:
                        await page.close()
                    except Exception:
                        pass
                await self._handle_driver_exception(exc)
                raise  # unreachable
            async with self._tab_lock:
                tab_id = f"tab-{self._next_tab}"
                self._next_tab += 1
                managed = _ManagedTab(
                    tab_id=tab_id,
                    session_key=session_key,
                    page=page,
                    url=final_url,
                    title=title,
                )
                self._tabs[tab_id] = managed
                self._attach_telemetry(managed)
            return NavigationResult(tab_id=tab_id, url=final_url, title=title, status_code=status)
        finally:
            async with self._tab_lock:
                try:
                    self._pending_opens.remove(session_key)
                except ValueError:
                    pass

    async def navigate(self, session_key: str, tab_id: str, url: str) -> NavigationResult:
        tab = self._require_tab(session_key, tab_id)
        await self._throttle_host(url)
        try:
            async with asyncio.timeout(self._navigate_timeout):
                response = await tab.page.goto(url, wait_until="domcontentloaded")
                status = response.status if response is not None else 200
                tab.url = tab.page.url
                tab.title = await tab.page.title()
                tab.ref_attr = ""
                tab.elements = ()
        except Exception as exc:
            await self._handle_driver_exception(exc)
            raise
        return NavigationResult(tab_id=tab_id, url=tab.url, title=tab.title, status_code=status)

    async def blank_or_close_tab(self, session_key: str, tab_id: str) -> None:
        tab = self._tabs.pop(tab_id, None)
        if tab is None or tab.session_key != session_key:
            return
        self._managed_pages.discard(tab.page)
        self._telemetry.clear_tab(tab_id)
        try:
            async with asyncio.timeout(self._action_timeout):
                await tab.page.close()
        except Exception:
            logger.debug("Ignoring error while closing disallowed tab %s", tab_id, exc_info=True)

    async def current_url(self, session_key: str, tab_id: str) -> str:
        tab = self._require_tab(session_key, tab_id)
        try:
            tab.url = str(tab.page.url)
        except Exception as exc:
            await self._handle_driver_exception(exc)
            raise
        return tab.url

    async def active_element(self, session_key: str, tab_id: str) -> ElementFacts | None:
        tab = self._require_tab(session_key, tab_id)
        try:
            async with asyncio.timeout(self._action_timeout):
                item = await tab.page.evaluate(_ACTIVE_ELEMENT_JS, tab.ref_attr or "")
                tab.url = tab.page.url
        except Exception as exc:
            await self._handle_driver_exception(exc)
            raise
        if not isinstance(item, dict):
            return None
        return ElementFacts(
            ref=str(item.get("ref") or ""),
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

    async def snapshot(self, session_key: str, tab_id: str) -> RawSnapshot:
        tab = self._require_tab(session_key, tab_id)
        attr_name = f"data-looper-ref-{secrets.token_hex(8)}"
        try:
            async with asyncio.timeout(self._action_timeout):
                data = await tab.page.evaluate(_EXTRACT_ELEMENTS_JS, attr_name)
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
        tab.ref_attr = attr_name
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
                    locator = await self._locate_verified(tab, ref)
                    text = await locator.inner_text()
                tab.url = tab.page.url
        except Exception as exc:
            await self._handle_driver_exception(exc)
            raise
        return tab.url, str(text or "")

    async def screenshot(
        self,
        session_key: str,
        tab_id: str,
        ref: str | None = None,
        *,
        full_page: bool = False,
    ) -> bytes:
        tab = self._require_tab(session_key, tab_id)
        try:
            async with asyncio.timeout(self._action_timeout):
                mask = [tab.page.locator(_MASK_SELECTOR)]
                if ref is None:
                    if full_page:
                        dims = await tab.page.evaluate(
                            "() => ({ w: Math.max(document.documentElement.scrollWidth, window.innerWidth || 1280), "
                            "h: Math.max(document.documentElement.scrollHeight, window.innerHeight || 720) })"
                        )
                        height = int(dims.get("h") or 720) if isinstance(dims, dict) else 720
                        width = int(dims.get("w") or 1280) if isinstance(dims, dict) else 1280
                        if height > MAX_FULL_PAGE_HEIGHT_PX:
                            data = await tab.page.screenshot(
                                type="png",
                                mask=mask,
                                clip={"x": 0, "y": 0, "width": width, "height": MAX_FULL_PAGE_HEIGHT_PX},
                            )
                        else:
                            data = await tab.page.screenshot(type="png", mask=mask, full_page=True)
                    else:
                        data = await tab.page.screenshot(type="png", mask=mask)
                else:
                    locator = await self._locate_verified(tab, ref)
                    data = await locator.screenshot(type="png", mask=mask)
        except Exception as exc:
            await self._handle_driver_exception(exc)
            raise
        return bytes(data)

    async def get_console_entries(
        self,
        session_key: str,
        tab_id: str,
        *,
        level: str | None = None,
        since_seq: int = 0,
        limit: int = 200,
    ) -> list[ConsoleEntry]:
        self._require_tab(session_key, tab_id)
        return self._telemetry.get_console(tab_id, level=level, since_seq=since_seq, limit=limit)

    async def get_network_entries(
        self,
        session_key: str,
        tab_id: str,
        *,
        status_gte: int | None = None,
        url_contains: str | None = None,
        since_seq: int = 0,
        limit: int = 200,
    ) -> list[NetworkEntry]:
        self._require_tab(session_key, tab_id)
        return self._telemetry.get_network(
            tab_id,
            status_gte=status_gte,
            url_contains=url_contains,
            since_seq=since_seq,
            limit=limit,
        )

    async def set_intercept_rule(
        self,
        session_key: str,
        tab_id: str,
        rule: InterceptRule,
    ) -> InterceptRule:
        tab = self._require_tab(session_key, tab_id)
        try:
            async with asyncio.timeout(self._action_timeout):
                await self._ensure_route_handler(tab)
        except Exception as exc:
            await self._handle_driver_exception(exc)
            raise
        return self._telemetry.set_rule(tab_id, rule)

    async def list_intercept_rules(self, session_key: str, tab_id: str) -> list[InterceptRule]:
        self._require_tab(session_key, tab_id)
        return self._telemetry.list_rules(tab_id)

    async def remove_intercept_rule(
        self,
        session_key: str,
        tab_id: str,
        rule_id: str | None = None,
    ) -> int:
        self._require_tab(session_key, tab_id)
        return self._telemetry.remove_rule(tab_id, rule_id)

    async def click(self, session_key: str, tab_id: str, ref: str) -> NavigationResult:
        tab = self._require_tab(session_key, tab_id)
        try:
            async with asyncio.timeout(self._action_timeout):
                locator = await self._locate_verified(tab, ref)
                await locator.click()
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
                    locator = await self._locate_verified(tab, ref)
                    await locator.fill(value)
                if submit_ref is not None:
                    submit_locator = await self._locate_verified(tab, submit_ref)
                    await submit_locator.click()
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
                locator = await self._locate_verified(tab, ref)
                await locator.select_option(value=value)
                tab.url = tab.page.url
                tab.title = await tab.page.title()
        except Exception as exc:
            await self._handle_driver_exception(exc)
            raise
        return NavigationResult(tab_id=tab_id, url=tab.url, title=tab.title)

    async def press(self, session_key: str, tab_id: str, key: str, ref: str | None = None) -> NavigationResult:
        tab = self._require_tab(session_key, tab_id)
        try:
            async with asyncio.timeout(self._action_timeout):
                if ref is not None:
                    locator = await self._locate_verified(tab, ref)
                    await locator.press(key)
                else:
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
        self._managed_pages.discard(tab.page)
        self._telemetry.clear_tab(tab_id)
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
