#!/usr/bin/env python3
"""Agent activity reporter: busy / waiting / idle.

GenTerminal shows a per-session activity indicator in its sidebar. This hook
script feeds it through two channels:

  * a `silent` genterm-notify OSC 9999 (notify.emit with `activity`), which
    updates the indicator of an attached tab without an inbox row or toast;
  * the tmux session options `@gt_agent_state` / `@gt_agent_ts`
    (notify.set_tmux_agent_state), which GenTerminal polls for sessions whose
    tab is not attached, so no OSC stream reaches it.

Hook mapping (hooks.json):
    UserPromptSubmit                                 -> busy
    Notification (permission_prompt / elicitation)   -> waiting
    Stop / SessionEnd                                -> idle
and report_title.py's PostToolUse run calls restore_busy() so an answered
permission prompt flips back to busy without a second process per tool call.

The last reported state lives in state/<sid>.activity; a repeat of the same
state is skipped, keeping hook overhead to a file read. Like every hook here
it is best-effort: it never raises and always exits 0. CC_ARCHIVE_NO_NOTIFY
disables it along with the other notifications.

Known gap: Claude Code fires no hook when the user interrupts a turn (Esc), so
the state stays `busy` until the next prompt or session end.
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPTS))

import notify  # noqa: E402  (sibling module; stdlib-only)

# Same directory archive.STATE_DIR resolves to; not imported from archive.py so
# this per-hook script stays a few-millisecond run.
STATE_DIR = Path.home() / ".claude" / "cc-conversation-archiver" / "state"

SOURCE = "conversation-archiver"
# Placeholder title: GenTerminal never renames a session from it.
TITLE = "Claude Code"
WAITING_NOTIFICATIONS = ("permission_prompt", "elicitation_dialog")


def _state_file(session_id: str) -> Path:
    return STATE_DIR / f"{session_id}.activity"


def _waiting_agent_file(session_id: str) -> Path:
    return STATE_DIR / f"{session_id}.activity.agent"


def _waiting_agent(session_id: str) -> str:
    try:
        return _waiting_agent_file(session_id).read_text(encoding="utf-8").strip()
    except Exception:
        return ""


def _set_waiting_agent(session_id: str, agent_id: str) -> None:
    try:
        path = _waiting_agent_file(session_id)
        if not agent_id:
            path.unlink(missing_ok=True)
            return
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".agent.tmp")
        tmp.write_text(agent_id, encoding="utf-8")
        tmp.replace(path)
    except Exception:
        pass


def last_state(session_id: str) -> str | None:
    try:
        value = _state_file(session_id).read_text(encoding="utf-8").strip()
        return value or None
    except Exception:
        return None


def _remember(session_id: str, activity: str) -> None:
    try:
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        tmp = _state_file(session_id).with_suffix(".activity.tmp")
        tmp.write_text(activity, encoding="utf-8")
        tmp.replace(_state_file(session_id))
    except Exception:
        pass


def report(session_id: str, activity: str, force: bool = False) -> bool:
    """Publish one transition on both channels. Returns True when the state
    was published (False when unchanged, disabled or invalid)."""
    if os.environ.get("CC_ARCHIVE_NO_NOTIFY"):
        return False
    if not session_id or activity not in notify.ACTIVITIES:
        return False
    if not force and last_state(session_id) == activity:
        return False
    _remember(session_id, activity)
    notify.set_tmux_agent_state(activity)
    notify.emit(
        source=SOURCE,
        source_id=f"{session_id}:activity",
        event="activity",
        title=TITLE,
        body=f"Agent {activity}",
        tmux=notify.tmux_context(),
        activity=activity,
        silent=True,
    )
    return True


def restore_busy(session_id: str, agent_id: str = "") -> bool:
    """A tool just ran, so a pending permission prompt was answered: flip a
    `waiting` state back to `busy`. When both hooks carry an `agent_id` and
    they differ, leave the other agent's prompt alone."""
    if last_state(session_id) != "waiting":
        return False
    owner = _waiting_agent(session_id)
    if owner and agent_id and owner != agent_id:
        return False
    _set_waiting_agent(session_id, "")
    return report(session_id, "busy")


def activity_for(payload: dict) -> str | None:
    event = payload.get("hook_event_name")
    if event == "UserPromptSubmit":
        return "busy"
    if event in ("Stop", "SessionEnd"):
        return "idle"
    if event == "Notification":
        kind = payload.get("notification_type")
        if kind == "idle_prompt":
            return "idle"
        if kind in WAITING_NOTIFICATIONS:
            return "waiting"
        # Older Claude Code builds omit notification_type and may not apply
        # Notification matchers either; only enter waiting from busy so an
        # idle notification after Stop can never flip idle into waiting.
        if kind is None:
            session_id = payload.get("session_id")
            if isinstance(session_id, str) and last_state(session_id) == "busy":
                return "waiting"
    return None


def main() -> None:
    raw = sys.stdin.read()
    payload = json.loads(raw) if raw.strip() else {}
    activity = activity_for(payload)
    session_id = payload.get("session_id")
    if activity and isinstance(session_id, str):
        if activity == "waiting":
            agent_id = payload.get("agent_id")
            _set_waiting_agent(session_id, agent_id if isinstance(agent_id, str) else "")
        else:
            _set_waiting_agent(session_id, "")
        # A new prompt always republishes: the previous turn may have been
        # interrupted without a Stop, leaving a stale timestamp behind.
        report(session_id, activity,
               force=payload.get("hook_event_name") == "UserPromptSubmit")


if __name__ == "__main__":
    try:
        main()
    except Exception:
        pass
    sys.exit(0)  # never disrupt the session
