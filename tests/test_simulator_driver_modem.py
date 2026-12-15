"""Unit tests for Mode M iOS Simulator AX-tree normalization, incremental delta, and CLI."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest

_DRIVER_PATH = Path(__file__).resolve().parents[1] / "mobile" / "ios" / "scripts" / "simulator-driver.py"
_SPEC = importlib.util.spec_from_file_location("looper_simulator_driver", _DRIVER_PATH)
assert _SPEC is not None and _SPEC.loader is not None
driver = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(driver)


def test_normalize_ax_tree_assigns_deterministic_refs_and_integer_frames():
    raw_tree = {
        "AXRole": "AXApplication",
        "AXLabel": "Looper\nApp",
        "AXUniqueId": "dev.looper.ios",
        "AXEnabled": True,
        "AXFocused": False,
        "AXFrame": "{{0.4, 0.2}, {393.1, 851.9}}",
        "AXChildren": [
            {
                "role": "Button",
                "title": "Needs You",
                "identifier": "tab.inbox",
                "enabled": "true",
                "focused": "false",
                "frame": {"origin": {"x": 12.6, "y": 780.2}, "size": {"width": 90.4, "height": 48.7}},
            },
            {
                "type": "TextField",
                "name": "Message Composer",
                "enabled": False,
                "isFocused": True,
                "frame": [16.2, 700.8, 300.0, 40.1],
            },
        ],
    }

    snap1 = driver.normalize_ax_tree(raw_tree)
    snap2 = driver.normalize_ax_tree(raw_tree)
    assert snap1 == snap2
    assert snap1["count"] == 3
    assert snap1["truncated"] is False
    assert snap1["max_nodes"] == 500

    n1, n2, n3 = snap1["nodes"]
    assert n1["ref"] == "@e1"
    assert n1["role"] == "AXApplication"
    assert n1["label"] == "Looper App"
    assert n1["identifier"] == "dev.looper.ios"
    assert n1["frame"] == {"x": 0, "y": 0, "w": 393, "h": 852}
    assert n1["depth"] == 0

    assert n2["ref"] == "@e2"
    assert n2["role"] == "Button"
    assert n2["label"] == "Needs You"
    assert n2["enabled"] is True
    assert n2["focused"] is False
    assert n2["frame"] == {"x": 13, "y": 780, "w": 90, "h": 49}
    assert n2["depth"] == 1

    assert n3["ref"] == "@e3"
    assert n3["role"] == "TextField"
    assert n3["label"] == "Message Composer"
    assert n3["enabled"] is False
    assert n3["focused"] is True
    assert n3["frame"] == {"x": 16, "y": 701, "w": 300, "h": 40}
    assert n3["depth"] == 1


def test_normalize_ax_tree_truncates_at_max_nodes_cap():
    raw_nodes = [
        {"role": "StaticText", "label": f"Row {idx}", "frame": {"x": 0, "y": idx * 20, "w": 300, "h": 20}}
        for idx in range(620)
    ]

    default_capped = driver.normalize_ax_tree(raw_nodes)
    assert default_capped["count"] == 500
    assert default_capped["truncated"] is True
    assert default_capped["nodes"][0]["ref"] == "@e1"
    assert default_capped["nodes"][-1]["ref"] == "@e500"

    small_capped = driver.normalize_ax_tree(raw_nodes, max_nodes=12)
    assert small_capped["count"] == 12
    assert small_capped["truncated"] is True
    assert small_capped["nodes"][-1]["ref"] == "@e12"

    with pytest.raises(ValueError, match="max_nodes"):
        driver.normalize_ax_tree(raw_nodes, max_nodes=0)


def test_diff_ax_snapshots_reports_added_removed_changed_and_unchanged():
    prev = driver.normalize_ax_tree([
        {"role": "Button", "label": "Manager", "enabled": True, "focused": False, "frame": [0, 0, 80, 44]},
        {"role": "Button", "label": "Workbench", "enabled": True, "focused": False, "frame": [80, 0, 80, 44]},
        {"role": "StaticText", "label": "Old Banner", "enabled": True, "focused": False, "frame": [0, 44, 300, 24]},
    ])
    curr = driver.normalize_ax_tree([
        {"role": "Button", "label": "Manager", "enabled": True, "focused": False, "frame": [0, 0, 80, 44]},
        {"role": "Button", "label": "Workbench", "enabled": True, "focused": True, "frame": [80, 0, 80, 44]},
    ])

    delta = driver.diff_ax_snapshots(prev, curr)
    assert delta["unchanged_count"] == 1
    assert delta["added"] == []
    assert [n["ref"] for n in delta["removed"]] == ["@e3"]
    assert len(delta["changed"]) == 1
    assert delta["changed"][0]["ref"] == "@e2"
    assert delta["changed"][0]["changes"] == {"focused": {"from": False, "to": True}}

    # Identical snapshots yield zero diff and full unchanged_count.
    noop = driver.diff_ax_snapshots(curr, curr)
    assert noop == {"added": [], "removed": [], "changed": [], "unchanged_count": 2}

    # Growing snapshot reports added entries accurately.
    expanded = driver.normalize_ax_tree([
        {"role": "Button", "label": "Manager", "enabled": True, "focused": False, "frame": [0, 0, 80, 44]},
        {"role": "Button", "label": "Workbench", "enabled": True, "focused": True, "frame": [80, 0, 80, 44]},
        {"role": "Button", "label": "Approve", "enabled": True, "focused": False, "frame": [16, 400, 200, 48]},
    ])
    grown = driver.diff_ax_snapshots(curr, expanded)
    assert grown["unchanged_count"] == 2
    assert grown["removed"] == []
    assert grown["changed"] == []
    assert [n["ref"] for n in grown["added"]] == ["@e3"]
    assert grown["added"][0]["label"] == "Approve"


def test_cli_parser_covers_all_mode_m_subcommands(tmp_path: Path, capsys: pytest.CaptureFixture[str]):
    parser = driver.build_parser()

    ax_args = parser.parse_args(["ax-tree", "--max-nodes", "250", "--delta", "--cache", str(tmp_path / "ax.json")])
    assert ax_args.command == "ax-tree"
    assert ax_args.max_nodes == 250
    assert ax_args.delta is True
    assert ax_args.cache == tmp_path / "ax.json"

    url_args = parser.parse_args(["open-url", "looper://share?text=hi"])
    assert url_args.command == "open-url" and url_args.url == "looper://share?text=hi"

    tap_args = parser.parse_args(["tap", "120", "340"])
    assert tap_args.command == "tap" and tap_args.x == 120 and tap_args.y == 340

    type_args = parser.parse_args(["type", "hello world"])
    assert type_args.command == "type" and type_args.text == "hello world"

    walk_args = parser.parse_args(["walkthrough", "--skip-build", "--max-nodes", "120"])
    assert walk_args.command == "walkthrough" and walk_args.skip_build is True and walk_args.max_nodes == 120

    # End-to-end offline ax-tree + --delta CLI check using --raw-file & --cache.
    raw1 = tmp_path / "raw1.json"
    raw2 = tmp_path / "raw2.json"
    cache = tmp_path / "cache.json"
    raw1.write_text(json.dumps([{"role": "Button", "label": "Run", "frame": [0, 0, 50, 30]}]), encoding="utf-8")
    raw2.write_text(
        json.dumps([
            {"role": "Button", "label": "Stop", "frame": [0, 0, 50, 30]},
            {"role": "StaticText", "label": "Running", "frame": [0, 32, 100, 20]},
        ]),
        encoding="utf-8",
    )

    assert driver.main(["ax-tree", "--raw-file", str(raw1), "--cache", str(cache)]) == 0
    first_out = json.loads(capsys.readouterr().out)
    assert first_out["count"] == 1 and first_out["nodes"][0]["ref"] == "@e1"

    assert driver.main(["ax-tree", "--raw-file", str(raw2), "--delta", "--cache", str(cache)]) == 0
    delta_out = json.loads(capsys.readouterr().out)
    assert delta_out["mode"] == "delta"
    assert delta_out["unchanged_count"] == 0
    assert len(delta_out["changed"]) == 1
    assert delta_out["changed"][0]["changes"]["label"] == {"from": "Run", "to": "Stop"}
    assert [n["ref"] for n in delta_out["added"]] == ["@e2"]
