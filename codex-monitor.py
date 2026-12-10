"""Serve a read-only Codex status page from this Windows workstation."""

import argparse
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
from threading import Lock
import time


END_EVENTS = {
    "task_complete": "已完成",
    "turn_aborted": "已中断",
    "task_failed": "执行失败",
}
SESSION_ID = r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}"
UUID = re.compile(rf"({SESSION_ID})\.jsonl$", re.I)
PERMISSION_TOOL_CALL = re.compile(r"\btools\s*\.\s*(request_permissions|exec_command)\s*\(")
APPROVALS = Path(os.environ.get("LOCALAPPDATA") or Path.home()) / "CodexWorkstationMonitor" / "approvals"
READ_LIMIT = 4 * 1024 * 1024


def read_events(path):
    with path.open("rb") as log:
        size = os.fstat(log.fileno()).st_size
        log.seek(max(0, size - READ_LIMIT))
        tail = log.read(READ_LIMIT)
    if size > READ_LIMIT:
        tail = tail.partition(b"\n")[2]
    if not tail.endswith(b"\n"):
        tail = tail.rpartition(b"\n")[0]
    for line in tail.splitlines():
        try:
            record = json.loads(line)
        except (ValueError, UnicodeError):
            continue
        if isinstance(record, dict) and record.get("type") in ("event_msg", "response_item"):
            payload = record.get("payload")
            if isinstance(payload, dict):
                try:
                    timestamp = datetime.fromisoformat(record["timestamp"].replace("Z", "+00:00"))
                    yield timestamp.timestamp(), payload
                except (KeyError, AttributeError, ValueError, OverflowError):
                    continue


def usage_snapshot(limits, timestamp):
    if not isinstance(limits, dict):
        return None
    windows = []
    for field in ("primary", "secondary"):
        window = limits.get(field)
        if not isinstance(window, dict):
            continue
        used = window.get("used_percent")
        if type(used) not in (int, float) or not 0 <= used <= 1000:
            continue
        windows.append({
            "remaining": round(max(0, 100 - used), 1),
            "minutes": window.get("window_minutes"),
            "reset": window.get("resets_at"),
        })
    credits = limits.get("credits")
    balance = None
    if isinstance(credits, dict):
        if credits.get("unlimited") is True:
            balance = "不限量"
        else:
            raw = credits.get("balance")
            if (type(raw) in (int, float) or isinstance(raw, str)) and re.fullmatch(
                r"-?\d+(?:\.\d+)?", str(raw)
            ):
                balance = str(raw)
    if not windows and balance is None:
        return None
    return {"windows": windows, "balance": balance, "sampled": timestamp}


def requests_permissions(event):
    name = str(event.get("name", "")).rsplit("__", 1)[-1]
    if name == "request_permissions":
        return True
    if name != "exec":
        return False
    code = event.get("input") or event.get("arguments")
    if not isinstance(code, str):
        return False
    for match in PERMISSION_TOOL_CALL.finditer(code):
        if match[1] == "request_permissions":
            return True
        if re.search(r"""\bsandbox_permissions\s*:\s*['"]require_escalated['"]""", code[match.end():]):
            return True
    return False


class Monitor:
    def __init__(self, sessions, approvals=APPROVALS):
        self.sessions = sessions
        self.index = sessions.parent / "session_index.jsonl"
        self.approvals = approvals
        self.cache = {}
        self.data = None
        self.checked = 0
        self.lock = Lock()

    def read_titles(self):
        titles = {}
        try:
            with self.index.open(encoding="utf-8-sig") as index:
                for line in index:
                    try:
                        item = json.loads(line)
                    except ValueError:
                        continue
                    if not isinstance(item, dict):
                        continue
                    session, title = item.get("id"), item.get("thread_name")
                    if isinstance(session, str) and isinstance(title, str):
                        clean = " ".join(title.split())
                        if clean:
                            titles[session] = clean if len(clean) <= 120 else clean[:119] + "…"
        except (OSError, UnicodeError):
            pass
        return titles

    def read_session(self, path):
        state, usage = None, None
        pending_inputs = {}
        pending_approvals = set()
        session = UUID.search(path.name)[1]
        for timestamp, event in read_events(path):
            kind = event.get("type")
            if kind == "token_count":
                sample = usage_snapshot(event.get("rate_limits"), timestamp)
                if sample is not None and event["rate_limits"].get("limit_id") in (None, "codex"):
                    usage = sample
            if kind == "task_started":
                pending_inputs.clear()
                pending_approvals.clear()
                state = {
                    "id": session[:8],
                    "session": session,
                    "turn": event.get("turn_id"),
                    "status": "执行中",
                    "started": timestamp,
                    "updated": timestamp,
                    "steps": 0,
                }
            elif state and state["status"] == "执行中":
                name = str(event.get("name", "")).rsplit("__", 1)[-1]
                call_id = event.get("call_id")
                if kind in ("function_call", "custom_tool_call") and call_id:
                    if name in ("request_user_input", "request_user_input_async"):
                        pending_inputs[call_id] = name
                    elif requests_permissions(event):
                        pending_approvals.add(call_id)
                elif kind in ("function_call_output", "custom_tool_call_output") and call_id:
                    pending_approvals.discard(call_id)
                    if pending_inputs.get(call_id) == "request_user_input":
                        pending_inputs.pop(call_id)
                if kind in END_EVENTS:
                    state["status"] = END_EVENTS[kind]
                elif kind == "item_completed":
                    state["steps"] += 1
                state["updated"] = timestamp
        if state:
            if pending_approvals and state["status"] == "执行中":
                state["status"] = "等待批准"
            elif pending_inputs and state["status"] in ("执行中", "已完成"):
                state["status"] = "等待回复"
        return state, usage

    def display_status(self, state, now):
        status = state["status"]
        if status in ("执行中", "等待回复"):
            try:
                signal = json.loads((self.approvals / (state["session"] + ".json")).read_bytes())
                if signal["turn"] == state["turn"] and signal["pending"] is True:
                    return "等待批准"
            except (OSError, ValueError, KeyError, TypeError):
                pass
        if status == "执行中" and now - state["updated"] > 900:
            return "暂时无新事件"
        return status

    def snapshot(self):
        with self.lock:
            now = time.time()
            if self.data is not None and now - self.checked < 4:
                return self.data
            files = []
            for path in self.sessions.rglob("rollout-*.jsonl"):
                if UUID.search(path.name):
                    try:
                        stat = path.stat()
                    except OSError:
                        continue
                    files.append((stat.st_mtime_ns, stat.st_size, path))
            tasks, samples, current = [], [], {}
            titles = self.read_titles()
            for modified, size, path in sorted(files, reverse=True)[:16]:
                key = (modified, size, path)
                try:
                    state, usage = self.cache[key] if key in self.cache else self.read_session(path)
                except OSError:
                    continue
                current[key] = (state, usage)
                if state:
                    row = {key: state[key] for key in ("id", "started", "updated", "steps")}
                    tasks.append(dict(
                        row,
                        title=titles.get(state["session"]),
                        status=self.display_status(state, now),
                    ))
                if usage:
                    samples.append(usage)
            self.cache = current
            priority = {"等待批准": 3, "等待回复": 3, "执行中": 2}
            tasks.sort(key=lambda task: (priority.get(task["status"], 1), task["updated"]), reverse=True)
            self.data = {
                "observed": now,
                "tasks": tasks[:10],
                "usage": max(samples, key=lambda sample: sample["sampled"], default=None),
            }
            self.checked = now
            return self.data


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.client_address[0] not in self.server.allowed:
            self.send_error(403)
            return
        if self.path == "/":
            body = self.server.page.read_bytes()
            kind = "text/html; charset=utf-8"
        elif self.path == "/api/status":
            body = json.dumps(self.server.monitor.snapshot(), ensure_ascii=False).encode()
            kind = "application/json; charset=utf-8"
        else:
            self.send_error(404)
            return
        self.send_response(200)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy", "default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; connect-src 'self'; frame-ancestors 'none'")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bind", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--allow", nargs="+", default=[])
    parser.add_argument("--codex-dir", type=Path, default=Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex"))
    args = parser.parse_args()
    page = Path(__file__).with_name("codex-monitor.html")
    with ThreadingHTTPServer((args.bind, args.port), Handler) as server:
        server.allowed = {args.bind, *args.allow}
        server.page = page
        server.monitor = Monitor(args.codex_dir / "sessions")
        print(f"Codex monitor: http://{args.bind}:{args.port}/", flush=True)
        server.serve_forever()


if __name__ == "__main__":
    main()
