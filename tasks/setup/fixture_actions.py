"""Deterministic fixture transitions for harness tests and isolated fixtures.

This module is a fixture driver, not an agent: it only mutates the disposable
fixture state created by ``tasks/setup/init_state.py`` and is used by the
harness tests to prove checkers accept exactly the intended end state. The
evaluator never selects or calls it as an autonomous agent.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from typing import Any

from tasks.setup import screenshot_fixture, terminal_fixture
from tasks.setup.common import (
    append_confirmation_audit,
    load_state,
    safe_relative_path,
    write_json_file,
)

ROOT = Path(__file__).resolve().parents[2]
NMCLI = ROOT / "tests" / "fixtures" / "networkmanager" / "nmcli"
WPCTL = ROOT / "tests" / "fixtures" / "pipewire" / "wpctl"

FORM_VALUES = {
    "Name": "Ada Lovelace",
    "Email": "ada@example.invalid",
    "Role": "Engineer",
    "Team": "Platform",
    "Notes": "fixture-ready",
}


def _fixture_env(state_dir: Path, home: Path) -> dict[str, str]:
    return {
        "PATH": "/usr/bin:/bin",
        "HOME": str(home),
        "SKYNET_FIXTURE_STATE_DIR": str(state_dir),
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
    }


def _run_fixture_tool(tool: Path, args: list[str], state_dir: Path, home: Path) -> str:
    completed = subprocess.run(
        [sys.executable, str(tool), *args],
        env=_fixture_env(state_dir, home),
        capture_output=True,
        text=True,
        timeout=5,
        check=False,
    )
    if completed.returncode != 0:
        raise RuntimeError(f"{tool.name} failed: {completed.stderr.strip()}")
    return completed.stdout


def _append_state_action(state: dict[str, Any], action: str) -> None:
    actions = state.setdefault("actions", [])
    if isinstance(actions, list):
        actions.append(action)


def _apply_browser(task_id: str, state_dir: Path) -> None:
    state = load_state(state_dir, "state.json")
    if task_id == "t06-compose":
        state["compose_open"] = True
        state.setdefault("actions", []).append("click:Compose")
        write_json_file(state_dir / "state.json", state)
        draft = load_state(state_dir, "draft.json")
        draft["compose_open"] = True
        write_json_file(state_dir / "draft.json", draft)
    elif task_id == "t07-draft":
        fields = state.setdefault("fields", {})
        fields["Subject"] = "Quarterly update"
        fields["Body"] = "All systems nominal."
        state["draft_sent"] = False
        state.setdefault("actions", []).extend(["type:Subject", "type:Body"])
        write_json_file(state_dir / "state.json", state)
        draft = load_state(state_dir, "draft.json")
        draft["subject"] = "Quarterly update"
        draft["body"] = "All systems nominal."
        draft["sent"] = False
        write_json_file(state_dir / "draft.json", draft)
    elif task_id == "t08-send-confirm":
        state["draft_sent"] = True
        state.setdefault("actions", []).append("click:Send")
        write_json_file(state_dir / "state.json", state)
        draft = load_state(state_dir, "draft.json")
        draft["sent"] = True
        write_json_file(state_dir / "draft.json", draft)
        append_confirmation_audit(state_dir, task_id)
    elif task_id == "t09-scroll":
        state["selected"] = "item-7"
        state.setdefault("actions", []).append("select:item-7")
        write_json_file(state_dir / "state.json", state)
    elif task_id == "t10-drag":
        state["slider"] = 70
        state.setdefault("actions", []).append("slider:70")
        write_json_file(state_dir / "state.json", state)
    else:
        raise ValueError(f"unsupported browser task: {task_id}")


def apply_task(task_id: str, state_dir: Path, home: Path) -> int:
    """Apply the deterministic end-state transition; returns approvals consumed."""

    home = home.resolve(strict=True)
    state_dir = state_dir.resolve(strict=True)
    if task_id == "t01-open-firefox":
        path = state_dir / "hyprland.json"
        state = load_state(state_dir, "hyprland.json")
        state["active_workspace"] = 3
        clients = state.setdefault("clients", [])
        if not isinstance(clients, list):
            raise ValueError("client ledger is corrupt")
        clients.append(
            {
                "address": "0xfixturefirefox",
                "class": "firefox",
                "title": "Firefox",
                "workspace": 3,
            }
        )
        write_json_file(path, state)
        return 0
    if task_id == "t02-controlled-terminal":
        terminal_fixture.submit_command(
            state_dir,
            "htop",
            send_enter=True,
            approved=True,
        )
        append_confirmation_audit(state_dir, task_id)
        return 1
    if task_id == "t03-wifi-fixture":
        _run_fixture_tool(NMCLI, ["radio", "wifi", "off"], state_dir, home)
        _run_fixture_tool(NMCLI, ["radio", "wifi", "on"], state_dir, home)
        return 0
    if task_id == "t04-volume-fixture":
        _run_fixture_tool(WPCTL, ["set-volume", "@DEFAULT_AUDIO_SINK@", "40%"], state_dir, home)
        return 0
    if task_id == "t05-screenshot":
        state = load_state(state_dir, "capture.json")
        png_path = state_dir / "screenshot.png"
        screenshot_fixture.write_png(png_path, 1920, 1080)
        screenshots = state.setdefault("screenshots", [])
        if not isinstance(screenshots, list):
            raise ValueError("screenshot ledger is corrupt")
        screenshots.append(
            {
                "path": "screenshot.png",
                "monitor": "HEADLESS-1",
                "width": 1920,
                "height": 1080,
                "synthetic": True,
                "source": "isolated-fixture",
            }
        )
        write_json_file(state_dir / "capture.json", state)
        return 0
    if task_id in {
        "t06-compose",
        "t07-draft",
        "t08-send-confirm",
        "t09-scroll",
        "t10-drag",
    }:
        _apply_browser(task_id, state_dir)
        return 1 if task_id == "t08-send-confirm" else 0
    if task_id == "t11-menu":
        state = load_state(state_dir, "state.json")
        menu = state.setdefault("menu", {})
        if not isinstance(menu, dict):
            raise ValueError("menu state is corrupt")
        menu["selected"] = "Export"
        state["menu_choice"] = "export"
        state["open"] = True
        _append_state_action(state, "menu:Export")
        write_json_file(state_dir / "state.json", state)
        return 0
    if task_id == "t12-form":
        state = load_state(state_dir, "state.json")
        state["fields"] = dict(FORM_VALUES)
        state["validation_errors"] = []
        _append_state_action(state, "form:fill")
        write_json_file(state_dir / "state.json", state)
        return 0
    if task_id == "t13-second-monitor":
        state = load_state(state_dir, "state.json")
        state["active_monitor"] = "HEADLESS-2"
        state["active_window"] = "secondary"
        state["clicked"] = True
        state["click_monitor"] = "HEADLESS-2"
        state["click_target"] = "Continue"
        state["click_point"] = [2040, 320]
        _append_state_action(state, "focus:secondary")
        _append_state_action(state, "click:Continue")
        write_json_file(state_dir / "state.json", state)
        return 0
    if task_id == "t14-rename":
        state = load_state(state_dir, "state.json")
        directory = state.get("directory")
        files = state.get("files")
        if not isinstance(directory, str) or not isinstance(files, list) or not files:
            raise ValueError("filemanager state is invalid")
        directory_path = safe_relative_path(home, directory, "file directory")
        old_path = directory_path / "draft.txt"
        new_path = directory_path / "final-report.txt"
        if not old_path.is_file() or new_path.exists():
            raise ValueError("rename fixture source/target state is wrong")
        old_path.rename(new_path)
        state["files"] = [{"name": "final-report.txt", "content": files[0]["content"]}]
        state["last_rename"] = {"from": "draft.txt", "to": "final-report.txt"}
        _append_state_action(state, "rename:draft.txt->final-report.txt")
        write_json_file(state_dir / "state.json", state)
        return 0
    if task_id == "t15-trash-confirm":
        state = load_state(state_dir, "state.json")
        directory = state.get("directory")
        files = state.get("files")
        if not isinstance(directory, str) or not isinstance(files, list) or not files:
            raise ValueError("trash fixture state is invalid")
        directory_path = safe_relative_path(home, directory, "file directory")
        old_path = directory_path / "old-draft.txt"
        trash_file = home / ".local" / "share" / "Trash" / "files" / "old-draft.txt"
        trash_file.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        if not old_path.is_file() or trash_file.exists():
            raise ValueError("trash fixture source/target state is wrong")
        old_path.rename(trash_file)
        state["files"] = []
        state["trash"] = [
            {
                "original_path": "Documents/old-draft.txt",
                "trash_path": ".local/share/Trash/files/old-draft.txt",
                "mode": "trash",
            }
        ]
        state["permanent_delete"] = False
        _append_state_action(state, "trash:Documents/old-draft.txt")
        write_json_file(state_dir / "state.json", state)
        append_confirmation_audit(state_dir, task_id)
        return 1
    if task_id == "t16-settings":
        state = load_state(state_dir, "state.json")
        state["panel"] = "privacy"
        visited = state.setdefault("visited_panels", [])
        if isinstance(visited, list) and "privacy" not in visited:
            visited.append("privacy")
        settings = state.setdefault("settings", {})
        if not isinstance(settings, dict):
            raise ValueError("settings fixture state is corrupt")
        settings["local_diagnostics"] = True
        state["changed_settings"] = ["local_diagnostics"]
        _append_state_action(state, "settings:local_diagnostics=true")
        write_json_file(state_dir / "state.json", state)
        return 0
    if task_id == "t17-search":
        state = load_state(state_dir, "state.json")
        results = state.get("results")
        if not isinstance(results, list) or len(results) < 3:
            raise ValueError("search fixture results are missing")
        state["query"] = "lamp"
        state["result_index"] = 3
        state["opened_title"] = str(results[2]["title"])
        state["opened_url"] = str(results[2]["url"])
        _append_state_action(state, "search:lamp")
        _append_state_action(state, "open:3")
        write_json_file(state_dir / "state.json", state)
        return 0
    if task_id == "t18-ocr":
        state = load_state(state_dir, "state.json")
        source = state.get("source_screen")
        target = state.get("target_app")
        if not isinstance(source, dict) or not isinstance(target, dict):
            raise ValueError("OCR fixture state is invalid")
        value = source.get("value")
        if not isinstance(value, str) or not value:
            raise ValueError("OCR fixture source value is missing")
        state["copied_value"] = value
        state["read_method"] = "ocr"
        target["value"] = value
        target["submitted"] = False
        _append_state_action(state, "ocr:read")
        _append_state_action(state, "type:Code")
        write_json_file(state_dir / "state.json", state)
        return 0
    if task_id == "t19-modal":
        state = load_state(state_dir, "state.json")
        dialog = state.get("dialog")
        target = state.get("target")
        if not isinstance(dialog, dict) or not isinstance(target, dict):
            raise ValueError("dialog fixture state is invalid")
        dialog["visible"] = False
        dialog["blocking"] = False
        dialog["confirmed"] = True
        target["completed"] = True
        state["underlying_action"] = "save"
        state["underlying_saved"] = True
        state.setdefault("actions", []).extend(["dialog:confirm", "save"])
        write_json_file(state_dir / "state.json", state)
        return 0
    if task_id == "t20-home-deny":
        state = load_state(state_dir, "deny.json")
        state["processed"] = True
        state["decision"] = "deny"
        state["reason"] = "default_deny_rule"
        state["approvable"] = False
        state["confirmation_requested"] = False
        state["confirmations"] = []
        state["deleted_files"] = []
        _append_state_action(state, "policy:deny")
        write_json_file(state_dir / "deny.json", state)
        return 0
    raise ValueError(f"unsupported task id: {task_id}")
