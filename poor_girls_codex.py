#!/usr/bin/env python3

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import secrets
import select
import subprocess
import sys
import termios
import threading
import time
import tty
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from enum import Enum, auto
from typing import Any, Protocol

import toolcall_lib
from progress_ui import ResponseProgress


POLL_SECONDS = 0.5
SETTLE_SECONDS = 0.35
SEND_RETRY_INITIAL_SECONDS = 0.25
SEND_RETRY_MAX_SECONDS = 8.0
MESSAGE_TOO_LONG_TEXT = "The message you submitted was too long, please edit it and resubmit."
LOCAL_TOOLS = {"read", "find", "tree", "status", "diff", "edit", "write", "run"}
WEB_ORCHESTRATION_TOOLS = {"subagent", "handoff", "restart", "attach_image", "camera", "queue_status"}
SUPPORTED_TOOLS = LOCAL_TOOLS | WEB_ORCHESTRATION_TOOLS
SESSION_DIR = ".pgc"
SESSION_FILE = os.path.join(SESSION_DIR, "session")
NTFY_TOPIC_FILE = os.path.join(SESSION_DIR, "ntfy")
CONVERSATIONS_FILE = os.path.join(SESSION_DIR, "conversations.json")
DEFAULT_NTFY_SERVER = "https://ntfy.sh"
NTFY_TIMEOUT_SECONDS = 5.0


class WatcherPhase(Enum):
    SCANNING = auto()
    EXECUTING = auto()
    DELIVERING = auto()


class DeliveryOutcome(Enum):
    SENT = auto()
    INTERRUPTED = auto()


class ModelInterface(Protocol):
    """Boundary between the PGC protocol core and a model-facing interface."""

    name: str

    def trusted(self) -> bool: ...
    def root(self): ...
    def clipboard_write(self, text: str) -> None: ...
    def save_debug_dump(self, exc: BaseException | None = None) -> str: ...
    def ui_contains_text_outside_conversation(self, root, needle: str) -> bool: ...
    def latest_assistant_json_candidates(self, root) -> list[str]: ...
    def set_composer_text(self, root, text: str): ...
    def can_submit(self, root) -> bool: ...
    def submit_composer(self, app, root, expected_text: str) -> None: ...
    def dismiss_work_prompt(self, root) -> bool: ...


INTERFACE: ModelInterface | None = None


def current_interface() -> ModelInterface:
    if INTERFACE is None:
        raise RuntimeError("model interface has not been configured")
    return INTERFACE


@dataclass
class CompletedBatch:
    fingerprint: str
    calls: list[Any]
    results: list[Any]
    single: bool
    plain_text: str | None = None
    compact: bool = False
    response_progress: ResponseProgress | None = None

    def render(self) -> str:
        if self.plain_text is not None:
            return self.plain_text.rstrip("\n") + "\n"
        if self.compact:
            return too_long_fallback(self.calls, self.results)
        payload = self.results[0] if self.single else self.results
        return fenced_result(payload)


@dataclass
class WatcherState:
    phase: WatcherPhase = WatcherPhase.SCANNING
    seen_fingerprints: set[str] = field(default_factory=set)
    pending_batches: list[CompletedBatch] = field(default_factory=list)
    last_submitted_batches: list[CompletedBatch] = field(default_factory=list)

    def record_completed(
        self,
        fingerprint: str,
        request: Any,
        result: Any,
        *,
        response_progress: ResponseProgress | None = None,
    ) -> None:
        calls, _, single, _ = request_calls(request)
        results = [result] if single else list(result)
        self.pending_batches.append(
            CompletedBatch(
                fingerprint=fingerprint,
                calls=list(calls),
                results=results,
                single=single,
                response_progress=response_progress,
            )
        )

    def record_message(
        self,
        fingerprint: str,
        message: str,
        *,
        response_progress: ResponseProgress | None = None,
    ) -> None:
        self.pending_batches.append(
            CompletedBatch(
                fingerprint=fingerprint,
                calls=[],
                results=[],
                single=True,
                plain_text=message,
                response_progress=response_progress,
            )
        )

    def has_pending_results(self) -> bool:
        return bool(self.pending_batches)

    def render_pending(self) -> str:
        return "\n".join(batch.render().rstrip("\n") for batch in self.pending_batches) + "\n"

    def pending_response_progresses(self) -> list[ResponseProgress]:
        return [
            batch.response_progress
            for batch in self.pending_batches
            if batch.response_progress is not None
        ]

    def commit_pending_response_progress(self) -> None:
        for progress in self.pending_response_progresses():
            progress.commit()

    def resolve_pending_response_progress(self) -> None:
        for batch in self.pending_batches:
            if batch.response_progress is None:
                continue
            status = "[sent summary]" if batch.compact else "[sent]"
            batch.response_progress.set_status(status)

    def mark_submitted(self) -> None:
        self.last_submitted_batches = self.pending_batches
        self.pending_batches = []

    def acknowledge_last_submission(self) -> None:
        for batch in self.last_submitted_batches:
            if batch.response_progress is not None:
                batch.response_progress.commit()
        self.last_submitted_batches = []

    def restore_last_submission_compact(self) -> None:
        if not self.last_submitted_batches:
            return
        restored = self.last_submitted_batches
        self.last_submitted_batches = []
        for batch in restored:
            if batch.plain_text is None:
                batch.compact = True
                if batch.response_progress is not None:
                    batch.response_progress.set_status("Message too large [retry with summary]")
        self.pending_batches = restored + self.pending_batches

    def last_submission_key(self) -> str | None:
        if not self.last_submitted_batches:
            return None
        return ":".join(batch.fingerprint for batch in self.last_submitted_batches)


def color(text: str, code: str) -> str:
    if not sys.stdout.isatty():
        return text
    return f"\033[{code}m{text}\033[0m"


class TerminalHotkeys:
    """Read single-key watcher commands without blocking the frontend polling loop."""

    def __init__(self) -> None:
        self.fd: int | None = None
        self.saved: list[Any] | None = None

    def __enter__(self):
        if not sys.stdin.isatty():
            return self
        try:
            self.fd = sys.stdin.fileno()
            self.saved = termios.tcgetattr(self.fd)
            tty.setcbreak(self.fd)
        except (OSError, termios.error):
            self.fd = None
            self.saved = None
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        if self.fd is not None and self.saved is not None:
            try:
                termios.tcsetattr(self.fd, termios.TCSADRAIN, self.saved)
            except (OSError, termios.error):
                pass
        return False

    def read(self) -> str | None:
        if self.fd is None:
            return None
        try:
            readable, _, _ = select.select([self.fd], [], [], 0)
            if not readable:
                return None
            return os.read(self.fd, 1).decode("utf-8", errors="ignore")
        except OSError:
            return None


BOOTSTRAP_PROMPT = r'''You are operating as a coding agent through Poor Girl's Codex, a local tool harness.

When you need to use a local tool, make the tool request the final content of your response as one fenced ```json code block. Poor Girl's Codex will execute it and send the JSON result back automatically.

Local tools already execute from the current working directory. Omit `cwd` unless you intentionally need to operate in a different directory.

Available tools:
- read {path,start?,end?,numbered?,max_bytes?}
- find {pattern,paths?,fixed_strings?,ignore_case?,globs?,cwd? (only to change directories),timeout_seconds?,max_bytes?}
- tree {path?,depth?,cwd? (only to change directories),timeout_seconds?,max_bytes?}
- status {cwd? (only to change directories)}
- diff {paths?,staged?,cwd? (only to change directories),max_bytes?}
- edit {path,old,new,expected_sha256?,replace_all?}
- write {path,content,overwrite?,expected_sha256?,mkdirs?}
- run {script,cwd? (only to change directories),timeout_seconds?,env?,max_bytes?}
  Execute a Bash script with pipefail enabled; use script even for single commands.

A single call may be a JSON object. Multiple calls should use {"calls":[...]}. Every call should have a short descriptive "id". To stop later calls when one fails, put "stop_on_error": true on that individual call. Top-level "stop_on_error" is deprecated.

Do not ask me to manually run commands, inspect files, or paste tool results when the harness can do it. Continue using tool calls until the task is complete, then answer normally.'''


def ensure_session_ignored(cwd: str = ".") -> None:
    try:
        completed = subprocess.run(
            ["git", "rev-parse", "--git-path", "info/exclude"],
            cwd=cwd,
            text=True,
            capture_output=True,
            check=True,
        )
    except (OSError, subprocess.CalledProcessError):
        return

    exclude_path = completed.stdout.strip()
    if not exclude_path:
        return
    if not os.path.isabs(exclude_path):
        exclude_path = os.path.join(cwd, exclude_path)
    os.makedirs(os.path.dirname(exclude_path), exist_ok=True)
    try:
        with open(exclude_path, encoding="utf-8") as exclude_file:
            lines = {line.strip() for line in exclude_file}
    except FileNotFoundError:
        lines = set()
    missing = [
        path
        for path in (SESSION_FILE, NTFY_TOPIC_FILE, CONVERSATIONS_FILE)
        if path not in lines
    ]
    if not missing:
        return
    with open(exclude_path, "a", encoding="utf-8") as exclude_file:
        if os.path.exists(exclude_path) and os.path.getsize(exclude_path) > 0:
            exclude_file.write("\n")
        exclude_file.write("\n".join(missing) + "\n")


def load_or_create_session_id(cwd: str = ".") -> str:
    session_dir = os.path.join(cwd, SESSION_DIR)
    session_path = os.path.join(cwd, SESSION_FILE)
    try:
        with open(session_path, encoding="utf-8") as session_file:
            session_id = session_file.read().strip()
    except FileNotFoundError:
        os.makedirs(session_dir, exist_ok=True)
        session_id = secrets.token_hex(8)
        with open(session_path, "x", encoding="utf-8") as session_file:
            session_file.write(session_id + "\n")
    if not session_id:
        raise RuntimeError(f"empty PGC session id: {session_path}")
    ensure_session_ignored(cwd)
    return session_id


def load_conversation_history(cwd: str = ".") -> list[dict[str, Any]]:
    path = os.path.join(cwd, CONVERSATIONS_FILE)
    try:
        with open(path, encoding="utf-8") as history_file:
            payload = json.load(history_file)
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return []
    if not isinstance(payload, list):
        return []
    history: list[dict[str, Any]] = []
    for item in payload:
        if not isinstance(item, dict):
            continue
        conversation_id = item.get("conversation_id")
        title = item.get("title")
        last_seen = item.get("last_seen")
        if not isinstance(conversation_id, str) or not conversation_id:
            continue
        history.append(
            {
                "conversation_id": conversation_id,
                "title": title if isinstance(title, str) and title else f"chat-{conversation_id[:8]}",
                "last_seen": last_seen if isinstance(last_seen, (int, float)) else 0.0,
            }
        )
    history.sort(key=lambda item: float(item.get("last_seen", 0.0)), reverse=True)
    return history


def remember_conversation(
    conversation_id: str,
    title: str,
    *,
    cwd: str = ".",
    now: float | None = None,
) -> None:
    history = load_conversation_history(cwd)
    history = [item for item in history if item["conversation_id"] != conversation_id]
    history.insert(
        0,
        {
            "conversation_id": conversation_id,
            "title": title or f"chat-{conversation_id[:8]}",
            "last_seen": time.time() if now is None else now,
        },
    )
    os.makedirs(os.path.join(cwd, SESSION_DIR), exist_ok=True)
    path = os.path.join(cwd, CONVERSATIONS_FILE)
    temp_path = path + ".tmp"
    with open(temp_path, "w", encoding="utf-8") as history_file:
        json.dump(history, history_file, indent=2)
        history_file.write("\n")
    os.replace(temp_path, path)
    ensure_session_ignored(cwd)


def set_terminal_session_title(
    browser_title: str,
    *,
    cwd: str = ".",
    stream: Any | None = None,
) -> None:
    stream = sys.stdout if stream is None else stream
    if not stream.isatty():
        return
    project = os.path.basename(os.path.abspath(cwd)) or os.path.abspath(cwd)
    safe_browser_title = "".join(
        character
        for character in browser_title.strip()
        if character not in {"\x07", "\x1b", "\n", "\r"}
    )
    if not safe_browser_title:
        return
    stream.write(f"\033]0;{project} · {safe_browser_title}\007")
    stream.flush()


def note_web_session_attached(session: Any, root_session_id: str, *, cwd: str = ".") -> None:
    remember_conversation(session.conversation_id, session.label, cwd=cwd)
    if session.routing_session_id != root_session_id:
        return
    try:
        browser_title = session.page.title().strip()
    except Exception:
        browser_title = ""
    set_terminal_session_title(browser_title or session.label, cwd=cwd)


def choose_saved_conversation(history: list[dict[str, Any]]) -> str | None:
    if not history:
        return None
    print()
    print(color("Resume a previous ChatGPT conversation?", "1;35"))
    print(f"  {color('[Enter]', '1;36')} New conversation")
    for index, item in enumerate(history, start=1):
        title = str(item["title"])
        conversation_id = str(item["conversation_id"])
        print(f"  {color(f'[{index}]', '1;36')} {title} ({conversation_id[:8]})")
    while True:
        choice = input("Select conversation: ").strip()
        if not choice:
            return None
        try:
            index = int(choice)
        except ValueError:
            print("Please enter a number, or press Enter for a new conversation.")
            continue
        if 1 <= index <= len(history):
            return str(history[index - 1]["conversation_id"])
        print("Please choose one of the listed conversations.")


def load_ntfy_topic(cwd: str = ".", home: str | None = None) -> str:
    local_path = os.path.join(cwd, NTFY_TOPIC_FILE)
    home_dir = os.path.expanduser("~") if home is None else home
    global_path = os.path.join(home_dir, NTFY_TOPIC_FILE)
    for path in (local_path, global_path):
        try:
            with open(path, encoding="utf-8") as topic_file:
                return topic_file.read().strip()
        except FileNotFoundError:
            continue
    return ""


def web_bootstrap_prompt(session_id: str, *, role: str) -> str:
    if role not in {"root", "subagent"}:
        raise ValueError(f"unsupported web bootstrap role: {role!r}")

    additional_tools = (
        "Additional chatgpt-web tools:\n"
        "- attach_image {path} - attach a local PNG/JPEG/GIF/WebP file to the same user turn "
        "as its JSON tool result, without putting image bytes in JSON (Playwright backend only).\n"
        "- camera {camera} - ask the separately authorized A.P.P.L.E.P.I.E. macOS app for a still JPEG "
        "of board or monitor, attached to the same result turn (Playwright backend only).\n"
        "- subagent {name,prompt} - create a fresh ChatGPT subagent conversation; "
        "name may contain letters, digits, '-' and '_', and must start with a letter or digit."
    )
    additional_tools += (
        "\n- queue_status {} - inspect the ACP session tree's tool queue, live command output and "
        "result delivery. Use as a standalone call; available in ACP mode only."
    )
    if role == 'root':
        additional_tools += (
            "\n- restart {} - replace the running PGC process with freshly loaded code "
            "after its tool-result acknowledgement is visible. Use as a standalone call."
        )

    role_instructions = (
        "You are the root agent for this Poor Girl's Codex session. Finish normally in this conversation."
        if role == "root"
        else "You are a subagent. Continue using tools while work remains; when the assignment is complete, finish normally with a concise prose response. Poor Girl's Codex will forward that terminal response to your parent automatically."
    )

    return BOOTSTRAP_PROMPT + f'''\n\nAgent role:\n{role_instructions}\n\n{additional_tools}\n\nWeb session routing:\nEvery executable Poor Girl's Codex request MUST include the exact top-level field \"session\": \"{session_id}\". This applies to both single-call objects and {{\"calls\":[...]}} batches. This watcher accepts this session and descendant sessions beginning with \"{session_id}::\". Requests outside that session tree are inert and will be ignored. When merely discussing or showing example JSON, do not include this session value unless you intend the example to execute.'''


def subagent_web_bootstrap_prompt(session_id: str) -> str:
    return web_bootstrap_prompt(session_id, role="subagent")


def root_web_bootstrap_prompt(session_id: str, cwd: str = ".") -> str:
    working_directory = os.path.basename(os.path.abspath(cwd)) or os.path.abspath(cwd)
    return (
        f"You are working on the `{working_directory}` codebase.\n"
        f"Working directory: {working_directory}\n\n"
        f"{web_bootstrap_prompt(session_id, role='root')}"
    )


def terminal_response_summary(text: str, max_chars: int = 160) -> str:
    paragraphs = [part.strip() for part in re.split(r'\n\s*\n', text.strip()) if part.strip()]
    if not paragraphs:
        return ''

    paragraph = paragraphs[-1]
    paragraph = re.sub(r'^#+\s*', '', paragraph)
    paragraph = re.sub(r'^>\s*', '', paragraph)
    paragraph = re.sub(r'^[-*]\s*', '', paragraph)
    paragraph = re.sub(r'\s+', ' ', paragraph).strip()

    match = re.match(r'(.+?[.!?])(?:\s|$)', paragraph)
    summary = match.group(1).strip() if match else paragraph
    if len(summary) > max_chars:
        summary = summary[: max_chars - 1].rstrip() + '…'
    return summary


def publish_ntfy_completion(
    *,
    topic: str,
    title: str,
    message: str,
    server: str = DEFAULT_NTFY_SERVER,
) -> None:
    topic = topic.strip()
    if not topic:
        return
    url = server.rstrip('/') + '/' + urllib.parse.quote(topic, safe='')
    request = urllib.request.Request(
        url,
        data=message.encode('utf-8'),
        headers={
            'Title': title,
            'Tags': 'white_check_mark',
        },
        method='POST',
    )
    with urllib.request.urlopen(request, timeout=NTFY_TIMEOUT_SECONDS) as response:
        response.read()


def web_session_matches(session: Any, session_id: str) -> bool:
    return isinstance(session, str) and (
        session == session_id or session.startswith(session_id + "::")
    )


def validate_web_session_request(request: Any, session_id: str) -> None:
    if not isinstance(request, dict):
        raise ValueError("web tool request must be an object with a session id")
    if not web_session_matches(request.get("session"), session_id):
        raise ValueError("web tool request is for a different PGC session")
    validate_request(request, supported_tools=SUPPORTED_TOOLS)


def execute_web_session_request(
    request: Any,
    session_id: str,
    *,
    announce: bool = False,
    tool_executor=None,
    progress_prefix: str | None = None,
) -> Any:
    validate_web_session_request(request, session_id)
    executable = dict(request)
    executable.pop("session", None)
    return execute_request(
        executable,
        announce=announce,
        tool_executor=tool_executor,
        progress_prefix=progress_prefix,
    )


def latest_assistant_toolcall(root):
    interface = current_interface()
    candidates = []
    for source in interface.latest_assistant_json_candidates(root):
        source = source.strip()
        if not source:
            continue
        try:
            request = json.loads(source)
            validate_request(request)
        except (ValueError, json.JSONDecodeError):
            continue
        candidates.append((len(source), source, request))

    if not candidates:
        raise RuntimeError("latest ChatGPT response contains no valid toolcall JSON")

    _, source, request = min(candidates, key=lambda item: item[0])
    return source, request


def latest_invalid_json_candidate(root):
    interface = current_interface()
    sources = interface.latest_assistant_json_candidates(root)
    if not isinstance(sources, (list, tuple)):
        return None

    candidates = []
    for source in sources:
        if not isinstance(source, str):
            continue
        source = source.strip()
        looks_like_toolcall = any(marker in source for marker in ('"tool"', '"calls"', '"session"'))
        if not source or source[0] not in "[{" or not looks_like_toolcall:
            continue
        try:
            json.loads(source)
        except json.JSONDecodeError as exc:
            detail = f"{exc.msg} at line {exc.lineno}, column {exc.colno}"
            candidates.append((len(source), source, detail))
    if not candidates:
        return None
    _, source, detail = min(candidates, key=lambda item: item[0])
    fingerprint = hashlib.sha256(source.encode("utf-8")).hexdigest()
    return source, detail, fingerprint


def unwrap_json(text: str) -> Any:
    stripped = text.strip()
    if stripped.startswith("```"):
        lines = stripped.splitlines()
        if len(lines) >= 2 and lines[-1].strip() == "```":
            lines = lines[1:-1]
            stripped = "\n".join(lines)
    return json.loads(stripped)


def request_calls(request: Any):
    top_level_stop_on_error = False
    top_level_stop_present = False

    if isinstance(request, dict) and "calls" in request:
        calls = request["calls"]
        top_level_stop_present = "stop_on_error" in request
        if top_level_stop_present and not isinstance(request["stop_on_error"], bool):
            raise ValueError("top-level stop_on_error must be a boolean")
        top_level_stop_on_error = request.get("stop_on_error", False)
        single = False
    elif isinstance(request, list):
        calls = request
        single = False
    elif isinstance(request, dict):
        calls = [request]
        single = True
    else:
        raise ValueError("toolcall JSON must be an object, array, or {calls:[...]}")

    if not isinstance(calls, list):
        raise ValueError('"calls" must be an array')
    return calls, top_level_stop_on_error, single, top_level_stop_present


def validate_request(request: Any, *, supported_tools: set[str] = LOCAL_TOOLS) -> None:
    calls, _, _, _ = request_calls(request)
    if not calls:
        raise ValueError("toolcall request contains no calls")
    for index, call in enumerate(calls):
        if not isinstance(call, dict):
            raise ValueError(f"call {index} must be an object")
        tool = call.get("tool")
        if tool not in supported_tools:
            raise ValueError(f"call {index} has unsupported tool {tool!r}")
        if tool in {"restart", "queue_status"} and len(calls) != 1:
            raise ValueError(f"{tool} must be a standalone tool call")
        if tool == "attach_image":
            path = call.get("path")
            if not isinstance(path, str) or not path.strip():
                raise ValueError(f"call {index} attach_image path must be a non-empty string")
        if tool == "camera":
            if call.get("camera") not in ("board", "monitor"):
                raise ValueError(f"call {index} camera must be 'board' or 'monitor'")
        if tool == "subagent":
            name = call.get("name")
            prompt = call.get("prompt")
            if not isinstance(name, str) or re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]*", name) is None:
                raise ValueError(
                    f"call {index} subagent name must start with an alphanumeric character "
                    "and contain only alphanumerics, '-' or '_'"
                )
            if not isinstance(prompt, str) or not prompt.strip():
                raise ValueError(f"call {index} subagent prompt must be a non-empty string")
        if tool == "handoff":
            result = call.get("result")
            if not isinstance(result, str) or not result.strip():
                raise ValueError(f"call {index} handoff result must be a non-empty string")
        if "stop_on_error" in call and not isinstance(call["stop_on_error"], bool):
            raise ValueError(f"call {index} stop_on_error must be a boolean")


def tool_call_line(
    call: Any,
    index: int,
    status: str | None = None,
    *,
    prefix: str | None = None,
    timeout: int | None = None,
    elapsed: int | None = None,
) -> str:
    if isinstance(call, dict):
        tool_name = f"{str(call.get('tool', '?')):<8}"
        call_id = str(call.get('id', index))
    else:
        tool_name = f"{'?':<8}"
        call_id = str(index)

    leader = f"{prefix} " if prefix else "  "
    line = f"{leader}{color('>', '1;35')} {color(tool_name, '1;36')} {color(call_id, '1')}"
    if status is not None:
        status_code = "1;32" if status == "done" else "1;33"
        line += f" {color(f'[{status}]', status_code)}"
        if timeout is not None:
            line += f" {color(f'[limit {timeout}s]', '2')}"
        if elapsed is not None and elapsed >= 10:
            line += f" {color(f'[elapsed: {elapsed}s]', '2')}"
    return line


class ToolCallProgress:
    def __init__(self, calls: list[Any], *, prefix: str | None = None) -> None:
        self.calls = calls
        self.prefix = prefix
        self.statuses: list[str | None] = [None] * len(calls)
        self.active_index: int | None = None

    def render(self) -> None:
        for index, call in enumerate(self.calls):
            print(tool_call_line(call, index, prefix=self.prefix), flush=True)

    def set_status(
        self,
        index: int,
        status: str,
        *,
        elapsed: int | None = None,
    ) -> None:
        self.statuses[index] = status
        call = self.calls[index]
        timeout = None
        if isinstance(call, dict) and call.get("tool") in {"run", "find", "tree"}:
            timeout = toolcall_lib.timeout_seconds(call)
        elapsed_bucket = None if elapsed is None else (elapsed // 10) * 10
        line = tool_call_line(
            call,
            index,
            status,
            prefix=self.prefix,
            timeout=timeout,
            elapsed=elapsed_bucket,
        )

        if not sys.stdout.isatty():
            print(line, flush=True)
            return

        if status == "running":
            if self.active_index == index:
                sys.stdout.write(f"\r\033[2K{line}")
            else:
                if self.active_index is not None:
                    sys.stdout.write("\n")
                sys.stdout.write(line)
            sys.stdout.flush()
            self.active_index = index
            return

        if self.active_index == index:
            sys.stdout.write(f"\r\033[2K{line}\n")
            sys.stdout.flush()
            self.active_index = None
            return

        print(line, flush=True)


def skipped_result(call: Any, index: int) -> dict[str, Any]:
    if isinstance(call, dict):
        call_id = str(call.get("id", index))
        tool = call.get("tool")
    else:
        call_id = str(index)
        tool = None
    return {
        "id": call_id,
        "tool": tool,
        "ok": False,
        "skipped": True,
        "error": "skipped because an earlier call failed with stop_on_error enabled",
    }


def execute_with_progress_updates(
    executor,
    tool_input: dict[str, Any],
    index: int,
    progress: ToolCallProgress,
) -> tuple[dict[str, Any], int]:
    completed = threading.Event()
    started = time.monotonic()

    def update_progress() -> None:
        next_update = 10
        while not completed.wait(timeout=10):
            elapsed = int(time.monotonic() - started)
            elapsed_bucket = max(next_update, (elapsed // 10) * 10)
            progress.set_status(index, "running", elapsed=elapsed_bucket)
            next_update = elapsed_bucket + 10

    ticker = threading.Thread(target=update_progress, daemon=True)
    ticker.start()
    try:
        result = executor(tool_input, index)
    finally:
        completed.set()
        ticker.join()
    elapsed = int(time.monotonic() - started)
    return result, elapsed


def execute_request(
    request: Any,
    *,
    announce: bool = False,
    tool_executor=None,
    progress_prefix: str | None = None,
) -> Any:
    calls, top_level_stop_on_error, single, top_level_stop_present = request_calls(request)
    if top_level_stop_present:
        print(
            "  deprecation warning: top-level stop_on_error is deprecated; "
            "put stop_on_error on the individual call instead",
            flush=True,
        )

    progress = ToolCallProgress(calls, prefix=progress_prefix) if announce else None

    results = []
    stopped = False
    for index, call in enumerate(calls):
        if stopped:
            result = skipped_result(call, index)
            results.append(result)
            if progress is not None:
                progress.set_status(index, "skipped")
            continue

        if progress is not None:
            progress.set_status(index, "running")

        if not isinstance(call, dict):
            result = {
                "id": str(index),
                "tool": None,
                "ok": False,
                "error": "call must be an object",
            }
            call_stop_on_error = False
        else:
            call_stop_on_error = bool(call.get("stop_on_error", False))
            tool_input = dict(call)
            tool_input.pop("stop_on_error", None)
            executor = tool_executor or toolcall_lib.execute
            if progress is not None:
                result, elapsed = execute_with_progress_updates(
                    executor,
                    tool_input,
                    index,
                    progress,
                )
            else:
                result = executor(tool_input, index)
                elapsed = None

        results.append(result)
        if progress is not None:
            progress.set_status(index, "done", elapsed=elapsed)
        if not result["ok"] and (call_stop_on_error or top_level_stop_on_error):
            stopped = True

    return results[0] if single else results


def fenced_result(result: Any) -> str:
    return "```\n" + json.dumps(result, indent=2, ensure_ascii=False) + "\n```\n"


def too_long_fallback(calls: list[Any], results: list[Any]) -> str:
    summaries = []
    summary_limit = 12

    for index, call in enumerate(calls[:summary_limit]):
        if isinstance(call, dict):
            call_id = str(call.get("id", index))
            tool = str(call.get("tool", "?"))
        else:
            call_id = str(index)
            tool = "?"
        item = results[index] if index < len(results) else None
        status = "ok" if isinstance(item, dict) and item.get("ok") else "error"
        summaries.append(f"- {call_id}: {tool} ({status})")

    if len(calls) > summary_limit:
        summaries.append(f"- ... and {len(calls) - summary_limit} more tool calls")

    return (
        "Poor Girl's Codex delivery error: the full tool results were too large for ChatGPT.\n"
        "The tools already ran; do not repeat them merely because delivery failed.\n"
        "Tools run:\n"
        + "\n".join(summaries)
        + "\nRetry with smaller chunks, such as narrower reads/finds or lower max_bytes.\n"
    )


def too_long_fallback_for_request(request: Any, result: Any) -> str:
    calls, _, single, _ = request_calls(request)
    results = [result] if single else result
    if not isinstance(results, list):
        results = [results]
    return too_long_fallback(calls, results)


def paste_result_into_composer(
    app,
    root,
    text: str,
    *,
    send: bool,
    known_fingerprints: set[str] | None = None,
    response_progresses: list[ResponseProgress] | None = None,
) -> DeliveryOutcome:
    interface = current_interface()

    def set_response_status(status: str) -> None:
        for progress in response_progresses or []:
            progress.set_status(status)
    if not send:
        interface.set_composer_text(root, text)
        return DeliveryOutcome.SENT

    def interrupted(current_root) -> bool:
        if known_fingerprints is None:
            return False
        candidate = latest_valid_request(current_root)
        if candidate is None or candidate[2] in known_fingerprints:
            return False
        # The completed results remain durable in WatcherState. Clear only this
        # obsolete composer snapshot; the watcher will execute the newly visible
        # calls and rebuild a delivery containing every still-undelivered result.
        try:
            interface.set_composer_text(current_root, "")
        except RuntimeError:
            pass
        return True

    # Frontend updates may become visible asynchronously. Delivery retries are
    # interruptible: while submission is unavailable, a newly visible tool call
    # wins control immediately, but the completed results themselves are retained.
    attempt = 0
    while True:
        if interrupted(root):
            return DeliveryOutcome.INTERRUPTED

        interface.set_composer_text(root, text)
        time.sleep(0.1)

        app, root = interface.root()
        if interrupted(root):
            return DeliveryOutcome.INTERRUPTED

        if interface.can_submit(root):
            interface.submit_composer(app, root, text)
            return DeliveryOutcome.SENT

        delay = min(
            SEND_RETRY_INITIAL_SECONDS * (2**attempt),
            SEND_RETRY_MAX_SECONDS,
        )
        if response_progresses:
            set_response_status(
                f"ChatGPT send button is not available [retry in {delay:g}s]"
            )
        else:
            print(
                "  watcher warning: frontend is not ready to submit the result; "
                f"retrying in {delay:g}s",
                flush=True,
            )

        if known_fingerprints is None:
            time.sleep(delay)
        else:
            remaining = delay
            while remaining > 0:
                step = min(0.1, remaining)
                time.sleep(step)
                remaining -= step
                app, root = interface.root()
                if interrupted(root):
                    return DeliveryOutcome.INTERRUPTED

        attempt += 1
        app, root = interface.root()


def latest_valid_request(root):
    try:
        source, request = latest_assistant_toolcall(root)
    except (RuntimeError, ValueError, json.JSONDecodeError):
        return None
    fingerprint = hashlib.sha256(source.strip().encode("utf-8")).hexdigest()
    return source, request, fingerprint


def show_startup_ui(
    bootstrap_prompt: str,
    *,
    clipboard_write,
    web_managed: bool = False,
    web_backend_label: str = "connected Chrome profile",
    ntfy_topic: str | None = None,
) -> None:
    border = "+================================================================+"
    print(color(border, "1;36"))
    print(
        color("|", "36")
        + color("                     POOR GIRL'S CODEX                          ", "1;35")
        + color("|", "36")
    )
    print(color("|                the hacky ChatGPT coding harness                |", "36"))
    print(color(border, "1;36"))
    print()
    if web_managed:
        print(f"  {color('[1]', '1;35')} Keep the {web_backend_label} running.")
        print(f"  {color('[2]', '1;35')} I'll attach to this PGC session or create a new ChatGPT tab.")
        print(f"  {color('[3]', '1;35')} Leave me running; I'll handle tool calls in the background.")
    else:
        print(f"  {color('[1]', '1;35')} Open a regular ChatGPT conversation in the configured frontend.")
        print(f"  {color('[2]', '1;35')} Paste the bootstrap prompt already on your clipboard.")
        print(f"  {color('[3]', '1;35')} Leave me running; I'll handle tool calls in the background.")
    if ntfy_topic is not None:
        topic = ntfy_topic.strip()
        status = color(topic, '1;36') if topic else color('off', '2')
        print()
        print(f"  {color('notifications', '1;35')}  ntfy {color('·', '36')} {status}")
    print()
    clipboard_write(bootstrap_prompt)


def watch_loop() -> None:
    interface = current_interface()
    show_startup_ui(BOOTSTRAP_PROMPT, clipboard_write=interface.clipboard_write)

    state = WatcherState()

    # Preserve the current startup behavior for now: a request already visible
    # when PGC launches is considered pre-existing. A later recovery slice can
    # reconstruct unanswered calls from conversation history explicitly.
    _, root = interface.root()
    existing = latest_valid_request(root)
    if existing is not None:
        state.seen_fingerprints.add(existing[2])
    else:
        existing_invalid_json = latest_invalid_json_candidate(root)
        if existing_invalid_json is not None:
            state.seen_fingerprints.add(existing_invalid_json[2])

    too_long_visible = interface.ui_contains_text_outside_conversation(root, MESSAGE_TOO_LONG_TEXT)
    handled_too_long_for: str | None = None

    print(f"  {color('[ready]', '1;32')} Waiting for ChatGPT tool calls...", flush=True)
    print("  Press Ctrl-X to save the ChatGPT accessibility tree.", flush=True)
    with TerminalHotkeys() as hotkeys:
        while True:
            try:
                if hotkeys.read() == "\x18":
                    print(f"  accessibility dump: {interface.save_debug_dump()}", flush=True)

                state.phase = WatcherPhase.SCANNING
                app, root = interface.root()
                if interface.dismiss_work_prompt(root):
                    time.sleep(0.2)
                    app, root = interface.root()

                # A too-large submission was not actually delivered. Restore the
                # corresponding completed batches as compact pending deliveries;
                # any newly discovered calls will be executed before resubmission.
                current_too_long_visible = interface.ui_contains_text_outside_conversation(root, MESSAGE_TOO_LONG_TEXT)
                if current_too_long_visible and not too_long_visible:
                    submission_key = state.last_submission_key()
                    if submission_key is not None and handled_too_long_for != submission_key:
                        handled_too_long_for = submission_key
                        state.restore_last_submission_compact()
                too_long_visible = current_too_long_visible

                candidate = latest_valid_request(root)
                if candidate is not None:
                    source, request, fingerprint = candidate
                    if fingerprint not in state.seen_fingerprints:
                        # A streaming code block can briefly become parseable before
                        # the assistant is done. Require the same request after the
                        # settling delay before treating it as conversation progress.
                        time.sleep(SETTLE_SECONDS)
                        _, settled_root = interface.root()
                        settled = latest_valid_request(settled_root)
                        if settled is None or settled[2] != fingerprint:
                            continue

                        # A genuinely newer settled assistant tool-call turn means
                        # ChatGPT accepted the previous submission. It can no longer
                        # be the subject of a future delivery-error recovery.
                        state.acknowledge_last_submission()

                        # Claim before execution. Side-effecting calls are never run
                        # twice merely because delivery later fails or is interrupted.
                        state.seen_fingerprints.add(fingerprint)
                        state.phase = WatcherPhase.EXECUTING
                        state.commit_pending_response_progress()
                        ResponseProgress.commit_live()
                        print(flush=True)
                        print(color("tool calls:", "1;35"), flush=True)
                        result = execute_request(request, announce=True)
                        response_progress = ResponseProgress()
                        state.record_completed(
                            fingerprint,
                            request,
                            result,
                            response_progress=response_progress,
                        )
                        response_progress.set_status("[pending]")
                        handled_too_long_for = None

                        # Rescan before delivery. If another request appeared while
                        # tools were running, execute it first and grow the pending
                        # delivery snapshot rather than sending a partial snapshot.
                        continue

                if candidate is None:
                    invalid_json = latest_invalid_json_candidate(root)
                    if invalid_json is not None:
                        _, detail, fingerprint = invalid_json
                        if fingerprint not in state.seen_fingerprints:
                            time.sleep(SETTLE_SECONDS)
                            _, settled_root = interface.root()
                            settled_valid = latest_valid_request(settled_root)
                            if settled_valid is not None:
                                continue
                            settled_invalid_json = latest_invalid_json_candidate(settled_root)
                            if settled_invalid_json is None or settled_invalid_json[2] != fingerprint:
                                continue

                            state.acknowledge_last_submission()
                            state.seen_fingerprints.add(fingerprint)
                            response_progress = ResponseProgress()
                            message = (
                                "I couldn't execute that tool call because its JSON was invalid "
                                f"({detail}). Please resend the tool call as valid JSON in a single fenced `json` block."
                            )
                            state.record_message(
                                fingerprint,
                                message,
                                response_progress=response_progress,
                            )
                            response_progress.set_status("[pending]")
                            handled_too_long_for = None
                            continue

                if state.has_pending_results():
                    state.phase = WatcherPhase.DELIVERING
                    rendered = state.render_pending()
                    app, root = interface.root()
                    outcome = paste_result_into_composer(
                        app,
                        root,
                        rendered,
                        send=True,
                        known_fingerprints=state.seen_fingerprints,
                        response_progresses=state.pending_response_progresses(),
                    )
                    if outcome is DeliveryOutcome.INTERRUPTED:
                        for progress in state.pending_response_progresses():
                            progress.set_status("[pending]")
                        continue

                    state.resolve_pending_response_progress()
                    state.mark_submitted()
                    continue

                time.sleep(POLL_SECONDS)
            except KeyboardInterrupt:
                print("\nPoor Girl's Codex stopped.")
                return
            except Exception as exc:
                print(f"  watcher error: {exc}", flush=True)
                time.sleep(1.0)


def exec_restart(conversation_id: str) -> None:
    """Replace this process without replaying --new or losing the active root chat."""
    arguments: list[str] = []
    skip_value = False
    for argument in sys.argv[1:]:
        if skip_value:
            skip_value = False
            continue
        if argument in ('--new', '--new-conversation'):
            continue
        if argument == '--resume-conversation':
            skip_value = True
            continue
        if argument.startswith('--resume-conversation='):
            continue
        arguments.append(argument)
    argv = [sys.executable, sys.argv[0], *arguments, '--resume-conversation', conversation_id]
    print(f'  [web] restarting PGC in place (PID {os.getpid()})', flush=True)
    sys.stdout.flush()
    sys.stderr.flush()
    os.execv(sys.executable, argv)


def main() -> None:
    global INTERFACE

    parser = argparse.ArgumentParser(description="Model interface bridge for Poor Girl's Codex")
    parser.add_argument(
        "mode",
        nargs="?",
        choices=("watch", "acp", "copy", "execute", "paste", "once", "export-conversation"),
        default="watch",
        help="watch=continuous background harness; copy/execute/paste/once are debugging modes; export-conversation writes a read-only transcript",
    )
    parser.add_argument(
        "conversation_reference",
        nargs="?",
        help="ChatGPT conversation URL or id for export-conversation",
    )
    parser.add_argument(
        "--output",
        help="output path for export-conversation",
    )
    parser.add_argument(
        "--format",
        choices=("jsonl", "txt", "md"),
        default="jsonl",
        help="conversation export format (default: jsonl, one message per line)",
    )
    parser.add_argument(
        "--source-file",
        help="read toolcall JSON from a file instead of copying the latest ChatGPT code block",
    )
    parser.add_argument(
        "--interface",
        choices=("chatgpt-web", "terminal-browser"),
        default="chatgpt-web",
        help="model-facing interface to use (default: chatgpt-web)",
    )
    parser.add_argument(
        "--new", "--new-conversation",
        dest="new_conversation",
        action="store_true",
        help="start a fresh ChatGPT conversation without selecting or reattaching an existing one",
    )
    parser.add_argument('--resume-conversation', help=argparse.SUPPRESS)
    parser.add_argument(
        "--cdp-url",
        default=None,
        help="Chromium CDP endpoint for --interface chatgpt-web",
    )
    parser.add_argument(
        "--ntfy-server",
        default=os.environ.get("PGC_NTFY_SERVER", DEFAULT_NTFY_SERVER),
        help="ntfy server base URL (default: https://ntfy.sh)",
    )
    args = parser.parse_args()
    if args.new_conversation and args.mode != "watch":
        parser.error("--new is only valid in watch mode")
    if args.new_conversation and args.resume_conversation is not None:
        parser.error("--new cannot be combined with --resume-conversation")

    if args.mode == "export-conversation":
        if not args.conversation_reference:
            parser.error("export-conversation requires a conversation URL or id")
        if not args.output:
            parser.error("export-conversation requires --output")
        from chatgpt_web import DEFAULT_CDP_URL, export_conversation

        result = export_conversation(
            args.conversation_reference,
            args.output,
            cdp_url=args.cdp_url or DEFAULT_CDP_URL,
            format=args.format,
        )
        print(json.dumps(result, indent=2, ensure_ascii=False))
        return

    if args.conversation_reference is not None:
        parser.error("conversation_reference is only valid with export-conversation")

    if args.mode == "acp":
        if args.interface != "chatgpt-web":
            parser.error("ACP currently requires the chatgpt-web interface")
        from acp_server import serve_stdio
        from chatgpt_web import DEFAULT_CDP_URL
        serve_stdio(cdp_url=args.cdp_url or DEFAULT_CDP_URL)
        return

    if args.interface == "terminal-browser":
        if args.mode != "watch":
            raise SystemExit("terminal-browser currently supports watch mode only")
        from terminal_browser import focus_open_root_conversation, run_terminal_browser_watcher

        session_id = load_or_create_session_id()
        ntfy_topic = load_ntfy_topic()
        root_conversation_id = args.resume_conversation
        if root_conversation_id is None and not args.new_conversation:
            root_conversation_id = focus_open_root_conversation(
                session_id=session_id,
                validate_request=lambda request: validate_web_session_request(request, session_id),
            )
            if root_conversation_id is None:
                conversation_history = load_conversation_history()
                root_conversation_id = choose_saved_conversation(conversation_history)
        bootstrap_prompt = root_web_bootstrap_prompt(session_id)
        show_startup_ui(
            bootstrap_prompt,
            clipboard_write=lambda text: subprocess.run(
                ["pbcopy"], input=text, text=True, check=True
            ),
            web_managed=True,
            web_backend_label="terminal-browser instance",
            ntfy_topic=ntfy_topic,
        )
        restart_conversation_id = run_terminal_browser_watcher(
            session_id=session_id,
            bootstrap_prompt=bootstrap_prompt,
            validate_request=lambda request: validate_web_session_request(request, session_id),
            execute_request=lambda request, announce=False, tool_executor=None, progress_prefix=None: execute_web_session_request(
                request,
                session_id,
                announce=announce,
                tool_executor=tool_executor,
                progress_prefix=progress_prefix,
            ),
            fenced_result=fenced_result,
            too_long_fallback=too_long_fallback_for_request,
            bootstrap_prompt_for_session=subagent_web_bootstrap_prompt,
            on_root_terminal=lambda session, text: publish_ntfy_completion(
                topic=ntfy_topic,
                server=args.ntfy_server,
                title=(
                    'Task complete ('
                    + (os.path.basename(os.path.abspath('.')) or os.path.abspath('.'))
                    + ')'
                ),
                message=terminal_response_summary(text) or 'Task completed successfully.',
            ),
            root_conversation_id=root_conversation_id,
            new_root_conversation=args.new_conversation,
            on_session_attached=lambda session: note_web_session_attached(
                session,
                session_id,
            ),
        )
        if isinstance(restart_conversation_id, str) and restart_conversation_id:
            exec_restart(restart_conversation_id)
        return

    if args.interface == "chatgpt-web":
        if args.mode != "watch":
            raise SystemExit("chatgpt-web currently supports watch mode only")
        from chatgpt_web import DEFAULT_CDP_URL, focus_open_root_conversation, run_web_watcher

        session_id = load_or_create_session_id()
        ntfy_topic = load_ntfy_topic()
        cdp_url = args.cdp_url or DEFAULT_CDP_URL
        root_conversation_id = args.resume_conversation
        if root_conversation_id is None and not args.new_conversation:
            root_conversation_id = focus_open_root_conversation(
                cdp_url=cdp_url,
                session_id=session_id,
                validate_request=lambda request: validate_web_session_request(request, session_id),
            )
            if root_conversation_id is None:
                conversation_history = load_conversation_history()
                root_conversation_id = choose_saved_conversation(conversation_history)
        bootstrap_prompt = root_web_bootstrap_prompt(session_id)
        show_startup_ui(
            bootstrap_prompt,
            clipboard_write=lambda text: subprocess.run(
                ["pbcopy"], input=text, text=True, check=True
            ),
            web_managed=True,
            ntfy_topic=ntfy_topic,
        )
        restart_conversation_id = run_web_watcher(
            cdp_url=cdp_url,
            session_id=session_id,
            bootstrap_prompt=bootstrap_prompt,
            validate_request=lambda request: validate_web_session_request(request, session_id),
            execute_request=lambda request, announce=False, tool_executor=None, progress_prefix=None: execute_web_session_request(
                request,
                session_id,
                announce=announce,
                tool_executor=tool_executor,
                progress_prefix=progress_prefix,
            ),
            fenced_result=fenced_result,
            too_long_fallback=too_long_fallback_for_request,
            bootstrap_prompt_for_session=subagent_web_bootstrap_prompt,
            on_root_terminal=lambda session, text: publish_ntfy_completion(
                topic=ntfy_topic,
                server=args.ntfy_server,
                title=(
                    'Task complete ('
                    + (os.path.basename(os.path.abspath('.')) or os.path.abspath('.'))
                    + ')'
                ),
                message=terminal_response_summary(text) or 'Task completed successfully.',
            ),
            root_conversation_id=root_conversation_id,
            new_root_conversation=args.new_conversation,
            on_session_attached=lambda session: note_web_session_attached(
                session,
                session_id,
            ),
        )
        if isinstance(restart_conversation_id, str) and restart_conversation_id:
            exec_restart(restart_conversation_id)
        return


if __name__ == "__main__":
    main()
