"""Record approval state locally. No approval decision is returned to Codex."""

import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import NamedTemporaryFile
from uuid import UUID

APPROVALS = Path(os.environ.get("LOCALAPPDATA") or Path.home()) / "CodexWorkstationMonitor" / "approvals"


def install():
    target = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex") / "hooks.json"
    if target.exists():
        config = json.loads(target.read_text(encoding="utf-8-sig"))
    else:
        config = {}
    hooks = config.setdefault("hooks", {})
    command = subprocess.list2cmdline([sys.executable, "-B", str(Path(__file__).resolve())])
    for event in ("PermissionRequest", "PreModelRequest", "PostToolUse"):
        groups = hooks.setdefault(event, [])
        if not any(hook.get("command") == command for group in groups for hook in group.get("hooks", [])):
            groups.append({"hooks": [{"type": "command", "command": command, "timeout": 3}]})
    save(target, config)
    print("Approval hooks installed. Review and trust them in Codex Settings > Hooks.")


def save(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as handle:
        json.dump(data, handle, ensure_ascii=False, indent=2)
    temp = Path(handle.name)
    try:
        temp.replace(path)
    finally:
        temp.unlink(missing_ok=True)


def record(event):
    session = str(UUID(event["session_id"]))
    turn = event.get("turn_id")
    if not isinstance(turn, str):
        return
    kind = event["hook_event_name"]
    path = APPROVALS / (session + ".json")
    if kind == "PermissionRequest":
        save(path, {"turn": turn, "pending": True, "tool": event.get("tool_name")})
    elif path.exists():
        signal = json.loads(path.read_bytes())
        if signal["turn"] == turn and (
            kind == "PreModelRequest" or signal.get("tool") == event.get("tool_name")
        ):
            save(path, {"turn": turn, "pending": False})


if __name__ == "__main__":
    if sys.argv[1:] == ["--install"]:
        install()
    else:
        try:
            record(json.load(sys.stdin))
        except (OSError, ValueError, KeyError, TypeError):
            pass
