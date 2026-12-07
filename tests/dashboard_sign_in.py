"""Sign a disposable server's dashboard in through its one-time link.

A page load no longer starts a session. The operator token asks for
``POST /api/sign_in_link`` and the returned path is opened once. That response
sets the session cookie. The cookie is SameSite=Strict, so a later navigation
sends it only when it starts from a document already on this server.
"""
from __future__ import annotations

import json
import urllib.request
from urllib.parse import urlsplit


def sign_in_link(base_url: str, token: str, *, timeout: float = 10) -> str:
    """Return the one-time ``/login?code=…`` path. The code is single-use."""
    if not token:
        raise AssertionError("operator token is missing")
    request = urllib.request.Request(
        base_url.rstrip("/") + "/api/sign_in_link",
        data=b"",
        method="POST",
        headers={"Authorization": f"Bearer {token}"},
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        payload = json.load(response)
    path = payload.get("path") if isinstance(payload, dict) else None
    if not isinstance(path, str) or not path.startswith("/login?code="):
        raise AssertionError("sign-in link response has no one-time path")
    return path


def _on_dashboard(url: str) -> bool:
    parts = urlsplit(url)
    return parts.path == "/" and parts.query == "" and parts.fragment == ""


def sign_in_playwright(page, base_url: str, token: str) -> None:
    """Open the one-time link in ``page`` and wait until that page is on ``/``.

    Call this on the same page the test will navigate, before its first
    ``page.goto``. A new page's first navigation does not send this cookie.
    """
    path = sign_in_link(base_url, token)
    try:
        page.goto(base_url.rstrip("/") + path, wait_until="domcontentloaded", timeout=15000)
    except Exception as exc:
        message = str(exc)
        if "ERR_ABORTED" not in message and "interrupted" not in message.lower():
            raise
    page.wait_for_url(_on_dashboard, timeout=15000)


def signed_in_opener(base_url: str, token: str, *, timeout: float = 10) -> urllib.request.OpenerDirector:
    """A urllib opener that has opened the one-time link and kept the session cookie."""
    path = sign_in_link(base_url, token, timeout=timeout)
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor())
    opener.open(base_url.rstrip("/") + path, timeout=timeout).close()
    return opener
