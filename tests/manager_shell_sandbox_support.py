"""Control answers of a Claude Code that applied a Manager sandbox launch's ``--settings`` (synthetic).

Pure Python with no imports from Looper: the stand-in CLI of the Manager tests runs it too.
"""
from __future__ import annotations

import copy
from typing import Any


def bodies(settings: dict[str, Any]) -> dict[str, Any]:
    """What a CLI that loaded exactly ``settings`` answers, by control subtype."""
    box, permissions = settings["sandbox"], settings["permissions"]
    effective = copy.deepcopy(settings)
    rows = [("writes_allowed", ["."]), ("reads_denied", box["filesystem"]["denyRead"]),
            ("writes_denied", box["filesystem"]["denyWrite"]),
            ("hosts_allowed", box["network"]["allowedDomains"]),
            # As 2.1.333 lists them: an unbracketed IPv6 spelling is left out.
            ("hosts_denied", [entry for entry in box["network"]["deniedDomains"]
                              if entry.startswith("[") or entry.count(":") == 1])]
    return {
        "initialize": {"current_permission_mode": "acceptEdits"},
        "get_settings": {"effective": effective,
                         "sources": [{"source": "flagSettings", "settings": copy.deepcopy(settings)}]},
        "get_sandbox_dialog": {
            "supported": True, "enabled": True, "unsandboxed_fallback": False, "excluded_commands": [],
            "dependencies": {"errors": [], "warnings": []}, "restrictions": {"fs_allow_write": []},
            "lists": {"rows": [{"id": name, "entries": list(entries), "total": len(entries)}
                               for name, entries in rows if entries],
                      "files_confined": True, "all_unix_sockets": False, "other_hosts": "ask"}},
        "get_hooks_listing": {"hooks": []},
        "list_permission_rules": {"state": {"rules": [
            {"behavior": behavior, "source": "flagSettings", "rule": rule}
            for behavior in ("allow", "deny") for rule in permissions[behavior]]}},
    }
