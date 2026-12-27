"""Browser driver protocol and deterministic ``FakeBrowserDriver`` for tests."""

from __future__ import annotations

import asyncio
import base64
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Protocol

from .policy import ElementFacts, validate_ref
from .telemetry import ConsoleEntry, InterceptRule, NetworkEntry, TabTelemetryStore

MAX_TOTAL_TABS = 4
MAX_SESSION_TABS = 2
NAVIGATE_TIMEOUT_SECONDS = 30.0
ACTION_TIMEOUT_SECONDS = 10.0
HOST_THROTTLE_SECONDS = 1.0
MAX_FULL_PAGE_HEIGHT_PX = 16_000

# A valid 1x1 transparent PNG used by FakeBrowserDriver.
_MINIMAL_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNkYAAAAAYAAjCB0C8AAAAASUVORK5CYII="
)


class BrowserDriverError(RuntimeError):
    """Typed failure raised by a browser driver."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass(frozen=True)
class NavigationResult:
    """Result of opening, navigating, or interacting with a tab."""

    tab_id: str
    url: str
    title: str
    status_code: int = 200


@dataclass(frozen=True)
class RawSnapshot:
    """Raw element facts and text captured from a tab."""

    url: str
    title: str
    elements: tuple[ElementFacts, ...]
    body_text: str = ""


class BrowserDriver(Protocol):
    """Async protocol implemented by ``PlaywrightBrowserDriver`` and ``FakeBrowserDriver``."""

    async def open_tab(self, session_key: str, url: str) -> NavigationResult: ...

    async def navigate(self, session_key: str, tab_id: str, url: str) -> NavigationResult: ...

    async def blank_or_close_tab(self, session_key: str, tab_id: str) -> None: ...

    async def current_url(self, session_key: str, tab_id: str) -> str: ...

    async def active_element(self, session_key: str, tab_id: str) -> ElementFacts | None: ...

    async def snapshot(self, session_key: str, tab_id: str) -> RawSnapshot: ...

    async def extract_text(self, session_key: str, tab_id: str, ref: str | None = None) -> tuple[str, str]: ...

    async def screenshot(
        self,
        session_key: str,
        tab_id: str,
        ref: str | None = None,
        *,
        full_page: bool = False,
    ) -> bytes: ...

    async def get_console_entries(
        self,
        session_key: str,
        tab_id: str,
        *,
        level: str | None = None,
        since_seq: int = 0,
        limit: int = 200,
    ) -> list[ConsoleEntry]: ...

    async def get_network_entries(
        self,
        session_key: str,
        tab_id: str,
        *,
        status_gte: int | None = None,
        url_contains: str | None = None,
        since_seq: int = 0,
        limit: int = 200,
    ) -> list[NetworkEntry]: ...

    async def set_intercept_rule(
        self,
        session_key: str,
        tab_id: str,
        rule: InterceptRule,
    ) -> InterceptRule: ...

    async def list_intercept_rules(self, session_key: str, tab_id: str) -> list[InterceptRule]: ...

    async def remove_intercept_rule(
        self,
        session_key: str,
        tab_id: str,
        rule_id: str | None = None,
    ) -> int: ...

    async def click(self, session_key: str, tab_id: str, ref: str) -> NavigationResult: ...

    async def fill(
        self,
        session_key: str,
        tab_id: str,
        fields: Sequence[tuple[str, str]],
        submit_ref: str | None = None,
    ) -> NavigationResult: ...

    async def select(self, session_key: str, tab_id: str, ref: str, value: str) -> NavigationResult: ...

    async def press(self, session_key: str, tab_id: str, key: str, ref: str | None = None) -> NavigationResult: ...

    async def close_tab(self, session_key: str, tab_id: str) -> None: ...

    async def close_session_tabs(self, session_key: str) -> None: ...

    async def list_tabs(self, session_key: str) -> list[dict[str, str]]: ...

    async def close(self) -> None: ...


@dataclass
class FakePage:
    """Deterministic page registered in ``FakeBrowserDriver``."""

    url: str
    title: str
    elements: list[ElementFacts] = field(default_factory=list)
    body_text: str = ""
    redirect_to: str | None = None
    status_code: int = 200
    active_ref: str | None = None
    on_click: Callable[[FakePage, str], str | None] | None = None
    on_fill: Callable[[FakePage, Sequence[tuple[str, str]], str | None], str | None] | None = None
    on_press: Callable[[FakePage, str, str | None], str | None] | None = None


@dataclass
class _FakeTab:
    tab_id: str
    session_key: str
    url: str
    title: str
    elements: list[ElementFacts]
    body_text: str
    active_ref: str | None = None
    element_texts: dict[str, str] = field(default_factory=dict)


class FakeBrowserDriver:
    """In-memory deterministic driver implementing ``BrowserDriver`` for tests."""

    def __init__(
        self,
        pages: dict[str, FakePage] | None = None,
        *,
        max_total_tabs: int = MAX_TOTAL_TABS,
        max_session_tabs: int = MAX_SESSION_TABS,
        fail_screenshots: bool = False,
    ) -> None:
        self.pages: dict[str, FakePage] = dict(pages or {})
        self.max_total_tabs = max_total_tabs
        self.max_session_tabs = max_session_tabs
        self.fail_screenshots = fail_screenshots
        self.crash_remaining: int = 0
        self.restarts: int = 0
        self.executed_writes: list[tuple[str, str, object]] = []
        self.telemetry = TabTelemetryStore()
        self._tabs: dict[str, _FakeTab] = {}
        self._next_tab = 1
        self._tab_lock = asyncio.Lock()

    def emit_console(
        self,
        tab_id: str,
        *,
        level: str = "log",
        message_text: str,
        source_url: str = "",
        line_number: int | None = None,
    ) -> ConsoleEntry:
        """Test helper: append a simulated console entry for ``tab_id``."""
        return self.telemetry.record_console(
            tab_id,
            level=level,
            message_text=message_text,
            source_url=source_url,
            line_number=line_number,
        )

    def emit_network(
        self,
        tab_id: str,
        *,
        method: str = "GET",
        url: str,
        resource_type: str = "fetch",
        status_code: int | None = 200,
        duration_ms: int | None = 12,
        error_text: str = "",
        response_mime: str = "application/json",
        body_preview: str | bytes | None = None,
        request_headers: Mapping[str, str] | None = None,
        intercepted_by: str | None = None,
    ) -> NetworkEntry:
        """Test helper: append a simulated network entry for ``tab_id`` (evaluating active intercept rules)."""
        matched = self.telemetry.match_rule(tab_id, url, method)
        if matched is not None:
            intercepted_by = matched.rule_id
            if matched.action == "block":
                status_code = None
                error_text = "net::ERR_BLOCKED_BY_CLIENT"
            elif matched.action == "mock":
                status_code = matched.status_code
                response_mime = matched.content_type
                body_preview = matched.response_body
            elif matched.action == "delay" and matched.delay_ms:
                duration_ms = (duration_ms or 0) + matched.delay_ms
        return self.telemetry.record_network(
            tab_id,
            method=method,
            url=url,
            resource_type=resource_type,
            status_code=status_code,
            duration_ms=duration_ms,
            error_text=error_text,
            response_mime=response_mime,
            body_preview=body_preview,
            request_headers=request_headers,
            intercepted_by=intercepted_by,
        )

    def register_page(self, page: FakePage) -> None:
        self.pages[page.url] = page

    def _maybe_crash(self) -> None:
        if self.crash_remaining > 0:
            self.crash_remaining -= 1
            if self.restarts >= 1:
                raise BrowserDriverError("browser_unavailable", "Browser process crashed again after restart")
            self.restarts += 1
            self._tabs.clear()

    def _resolve_page(self, url: str) -> FakePage:
        page = self.pages.get(url)
        if page is None:
            return FakePage(url=url, title=f"Page {url}", body_text=f"Content of {url}")
        if page.redirect_to:
            target = self.pages.get(page.redirect_to)
            if target is not None:
                return target
            return FakePage(url=page.redirect_to, title=f"Redirected {page.redirect_to}", body_text="")
        return page

    def _require_tab(self, session_key: str, tab_id: str) -> _FakeTab:
        tab = self._tabs.get(tab_id)
        if tab is None or tab.session_key != session_key:
            raise BrowserDriverError("tab_not_found", f"Tab {tab_id!r} does not exist in this session")
        return tab

    async def open_tab(self, session_key: str, url: str) -> NavigationResult:
        async with self._tab_lock:
            self._maybe_crash()
            session_tabs = [tab for tab in self._tabs.values() if tab.session_key == session_key]
            if len(session_tabs) >= self.max_session_tabs:
                raise BrowserDriverError(
                    "limit_tabs",
                    f"Session already has the maximum of {self.max_session_tabs} open tabs",
                )
            if len(self._tabs) >= self.max_total_tabs:
                raise BrowserDriverError(
                    "limit_tabs",
                    f"Browser already has the maximum of {self.max_total_tabs} open tabs",
                )
            page = self._resolve_page(url)
            tab_id = f"tab-{self._next_tab}"
            self._next_tab += 1
            self._tabs[tab_id] = _FakeTab(
                tab_id=tab_id,
                session_key=session_key,
                url=page.url,
                title=page.title,
                elements=list(page.elements),
                body_text=page.body_text,
                active_ref=page.active_ref,
            )
            return NavigationResult(tab_id=tab_id, url=page.url, title=page.title, status_code=page.status_code)

    async def navigate(self, session_key: str, tab_id: str, url: str) -> NavigationResult:
        self._maybe_crash()
        tab = self._require_tab(session_key, tab_id)
        page = self._resolve_page(url)
        tab.url = page.url
        tab.title = page.title
        tab.elements = list(page.elements)
        tab.body_text = page.body_text
        tab.active_ref = page.active_ref
        return NavigationResult(tab_id=tab_id, url=page.url, title=page.title, status_code=page.status_code)

    async def blank_or_close_tab(self, session_key: str, tab_id: str) -> None:
        tab = self._tabs.get(tab_id)
        if tab is not None and tab.session_key == session_key:
            del self._tabs[tab_id]
            self.telemetry.clear_tab(tab_id)

    async def current_url(self, session_key: str, tab_id: str) -> str:
        self._maybe_crash()
        tab = self._require_tab(session_key, tab_id)
        return tab.url

    async def active_element(self, session_key: str, tab_id: str) -> ElementFacts | None:
        self._maybe_crash()
        tab = self._require_tab(session_key, tab_id)
        if not tab.active_ref:
            return None
        for index, el in enumerate(tab.elements, start=1):
            if f"e{index}" == tab.active_ref or el.ref == tab.active_ref:
                return el
        return None

    async def snapshot(self, session_key: str, tab_id: str) -> RawSnapshot:
        self._maybe_crash()
        tab = self._require_tab(session_key, tab_id)
        return RawSnapshot(url=tab.url, title=tab.title, elements=tuple(tab.elements), body_text=tab.body_text)

    @staticmethod
    def _validate_ref(ref: str) -> str:
        try:
            return validate_ref(ref)
        except ValueError as exc:
            raise BrowserDriverError("invalid_ref", str(exc)) from None

    async def extract_text(self, session_key: str, tab_id: str, ref: str | None = None) -> tuple[str, str]:
        self._maybe_crash()
        tab = self._require_tab(session_key, tab_id)
        if ref is None:
            return tab.url, tab.body_text
        clean_ref = self._validate_ref(ref)
        for index, el in enumerate(tab.elements, start=1):
            if f"e{index}" == clean_ref or el.ref == clean_ref:
                return tab.url, tab.element_texts.get(clean_ref, el.name or el.value)
        raise BrowserDriverError("element_not_found", f"Element {ref!r} was not found")

    async def screenshot(
        self,
        session_key: str,
        tab_id: str,
        ref: str | None = None,
        *,
        full_page: bool = False,
    ) -> bytes:
        del full_page
        self._maybe_crash()
        tab = self._require_tab(session_key, tab_id)
        if ref is not None:
            self._validate_ref(ref)
            self._find_element_index(tab, ref)
        if self.fail_screenshots:
            raise BrowserDriverError("screenshot_failed", "Simulated screenshot capture failure")
        return _MINIMAL_PNG

    async def get_console_entries(
        self,
        session_key: str,
        tab_id: str,
        *,
        level: str | None = None,
        since_seq: int = 0,
        limit: int = 200,
    ) -> list[ConsoleEntry]:
        self._maybe_crash()
        self._require_tab(session_key, tab_id)
        return self.telemetry.get_console(tab_id, level=level, since_seq=since_seq, limit=limit)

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
        self._maybe_crash()
        self._require_tab(session_key, tab_id)
        return self.telemetry.get_network(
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
        self._maybe_crash()
        self._require_tab(session_key, tab_id)
        return self.telemetry.set_rule(tab_id, rule)

    async def list_intercept_rules(self, session_key: str, tab_id: str) -> list[InterceptRule]:
        self._maybe_crash()
        self._require_tab(session_key, tab_id)
        return self.telemetry.list_rules(tab_id)

    async def remove_intercept_rule(
        self,
        session_key: str,
        tab_id: str,
        rule_id: str | None = None,
    ) -> int:
        self._maybe_crash()
        self._require_tab(session_key, tab_id)
        return self.telemetry.remove_rule(tab_id, rule_id)

    def _find_element_index(self, tab: _FakeTab, ref: str) -> int:
        clean_ref = self._validate_ref(ref)
        for index, el in enumerate(tab.elements, start=1):
            if f"e{index}" == clean_ref or el.ref == clean_ref:
                return index - 1
        raise BrowserDriverError("element_not_found", f"Element {ref!r} was not found")

    async def click(self, session_key: str, tab_id: str, ref: str) -> NavigationResult:
        self._maybe_crash()
        tab = self._require_tab(session_key, tab_id)
        idx = self._find_element_index(tab, ref)
        el = tab.elements[idx]
        tab.active_ref = ref
        self.executed_writes.append(("click", tab_id, ref))
        page = self.pages.get(tab.url)
        if page is not None and page.on_click is not None:
            next_url = page.on_click(page, ref)
            if next_url:
                return await self.navigate(session_key, tab_id, next_url)
        if el.href:
            return await self.navigate(session_key, tab_id, el.href)
        return NavigationResult(tab_id=tab_id, url=tab.url, title=tab.title)

    async def fill(
        self,
        session_key: str,
        tab_id: str,
        fields: Sequence[tuple[str, str]],
        submit_ref: str | None = None,
    ) -> NavigationResult:
        self._maybe_crash()
        tab = self._require_tab(session_key, tab_id)
        for ref, value in fields:
            idx = self._find_element_index(tab, ref)
            el = tab.elements[idx]
            tab.elements[idx] = ElementFacts(
                ref=el.ref,
                role=el.role,
                tag=el.tag,
                name=el.name,
                input_type=el.input_type,
                in_form=el.in_form,
                form_method=el.form_method,
                href=el.href,
                value=value,
                autocomplete=el.autocomplete,
                sensitive=el.sensitive,
                selector_hint=el.selector_hint,
            )
            tab.active_ref = ref
        if submit_ref is not None:
            self._find_element_index(tab, submit_ref)
        self.executed_writes.append(("fill", tab_id, (list(fields), submit_ref)))
        page = self.pages.get(tab.url)
        if page is not None and page.on_fill is not None:
            next_url = page.on_fill(page, fields, submit_ref)
            if next_url:
                return await self.navigate(session_key, tab_id, next_url)
        return NavigationResult(tab_id=tab_id, url=tab.url, title=tab.title)

    async def select(self, session_key: str, tab_id: str, ref: str, value: str) -> NavigationResult:
        self._maybe_crash()
        tab = self._require_tab(session_key, tab_id)
        idx = self._find_element_index(tab, ref)
        el = tab.elements[idx]
        tab.elements[idx] = ElementFacts(
            ref=el.ref,
            role=el.role,
            tag=el.tag,
            name=el.name,
            input_type=el.input_type,
            in_form=el.in_form,
            form_method=el.form_method,
            href=el.href,
            value=value,
            autocomplete=el.autocomplete,
            sensitive=el.sensitive,
            selector_hint=el.selector_hint,
        )
        tab.active_ref = ref
        self.executed_writes.append(("select", tab_id, (ref, value)))
        return NavigationResult(tab_id=tab_id, url=tab.url, title=tab.title)

    async def press(self, session_key: str, tab_id: str, key: str, ref: str | None = None) -> NavigationResult:
        self._maybe_crash()
        tab = self._require_tab(session_key, tab_id)
        if ref is not None:
            self._find_element_index(tab, ref)
            tab.active_ref = ref
        self.executed_writes.append(("press", tab_id, (key, ref)))
        page = self.pages.get(tab.url)
        if page is not None and page.on_press is not None:
            next_url = page.on_press(page, key, ref)
            if next_url:
                return await self.navigate(session_key, tab_id, next_url)
        return NavigationResult(tab_id=tab_id, url=tab.url, title=tab.title)

    async def close_tab(self, session_key: str, tab_id: str) -> None:
        tab = self._tabs.get(tab_id)
        if tab is None or tab.session_key != session_key:
            raise BrowserDriverError("tab_not_found", f"Tab {tab_id!r} does not exist in this session")
        del self._tabs[tab_id]
        self.telemetry.clear_tab(tab_id)

    async def close_session_tabs(self, session_key: str) -> None:
        for tab_id in [tid for tid, tab in self._tabs.items() if tab.session_key == session_key]:
            del self._tabs[tab_id]
            self.telemetry.clear_tab(tab_id)

    async def list_tabs(self, session_key: str) -> list[dict[str, str]]:
        return [
            {"tab": tab.tab_id, "url": tab.url, "title": tab.title}
            for tab in self._tabs.values()
            if tab.session_key == session_key
        ]

    async def close(self) -> None:
        self._tabs.clear()
