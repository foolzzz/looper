"""``looper dashboard``: sign a browser on this machine in with a one-time link from the running server."""

from __future__ import annotations

import html
import json
import sys
import urllib.error
import urllib.request
import webbrowser
from collections.abc import Callable
from pathlib import Path

from . import operator_auth, server_address
from .request_guard import is_loopback

# The page the browser opens, so the link's code is never on a command line.
PAGE_FILE = "dashboard-sign-in.html"
_TIMEOUT_SECONDS = 10


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def _request_link(base: str, token: str) -> str:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())
    request = urllib.request.Request(base + operator_auth.SIGN_IN_LINK_PATH, data=b"", method="POST",
                                     headers={"Authorization": f"Bearer {token}"})
    with opener.open(request, timeout=_TIMEOUT_SECONDS) as response:
        answer = json.load(response)
    path = answer.get("path") if isinstance(answer, dict) else None
    if not isinstance(path, str) or not path.startswith("/login?code="):
        raise ValueError("the server did not answer with a sign-in link")
    return base + path


def run(runtime_root: Path, *, show: bool = False, open_browser: Callable[[str], bool] = webbrowser.open) -> int:
    try:
        # Only a server holding this runtime root's address is sent the token.
        host, port = server_address.read(runtime_root)
        host = {"0.0.0.0": "127.0.0.1", "::": "::1"}.get(host, host)
        if not is_loopback(host):
            raise ValueError(f"the server listens on {host} only, not on this machine's own address; open the "
                             "dashboard there and sign in with the password (looper auth set-password)")
        base = f"http://[{host}]:{port}" if ":" in host else f"http://{host}:{port}"
        url = _request_link(base, operator_auth.load_token(runtime_root))
        if show:
            print(url)
            return 0
        target = html.escape(url)
        page = operator_auth.write_private_file(runtime_root, PAGE_FILE, (
            "<!doctype html><meta charset=\"utf-8\"><meta name=\"referrer\" content=\"no-referrer\">"
            f"<meta http-equiv=\"refresh\" content=\"0;url={target}\"><title>Looper</title>"
            f"<p><a href=\"{target}\">Sign in to Looper</a></p>\n").encode())
    except urllib.error.HTTPError as exc:
        print(f"error: the server refused to make a sign-in link (HTTP {exc.code}); check that it runs this "
              "version and this runtime root", file=sys.stderr)
        return 1
    except (OSError, ValueError, operator_auth.OperatorTokenError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    if not open_browser(page.as_uri()):
        print("error: no browser could be opened; run looper dashboard --print and open the link it prints within "
              f"{operator_auth.SIGN_IN_CODE_TTL_SECONDS} seconds", file=sys.stderr)
        return 1
    print(f"opened {base} in the browser; the sign-in link works once, for "
          f"{operator_auth.SIGN_IN_CODE_TTL_SECONDS} seconds. If no signed-in dashboard appears, run "
          "looper dashboard --print and open the link it prints.")
    return 0
