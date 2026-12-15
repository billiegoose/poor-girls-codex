"""ACP v1 stdio adapter for the ChatGPT-browser Poor Girl's Codex harness.

ACP owns the client-facing turn; the existing browser watcher owns model-facing
execution. All Playwright operations run on one worker thread. stdout is reserved
exclusively for newline-delimited JSON-RPC; diagnostics go to stderr.
"""
from __future__ import annotations

import base64
import binascii
from concurrent.futures import Future, ThreadPoolExecutor
import json
import os
import pickle
import queue
import random
import secrets
import select
import signal
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Callable, TextIO

import poor_girls_codex as pgc
from acp_session_store import AcpSessionStore
from queue_status import QueueStatus, current_call
from acp_protocol_log import AcpProtocolLog, default_protocol_log_path
from acp_tool_display import acp_content, display_input, display_name, display_output, display_title
from chatgpt_web import (
    ChatGPTWeb, DEFAULT_CDP_URL, DEFAULT_SETTLE_SECONDS, THINKING_EFFORTS,
    IMAGE_MIME_TYPES, MARKDOWN_CODE_FENCE, MAX_IMAGE_BYTES, MAX_IMAGE_BATCH_BYTES,
    AssistantSnapshot, ChatGPTPageError, ConversationStartup, ImageAttachment,
    STALL_RELOAD_MIN_SECONDS, STALL_RELOAD_MAX_SECONDS,
    WebSession, WebSessionWatcher, image_attachment_from_bytes, raw_assistant_markdown,
)


_PULL_REQUEST_LINKING_OPEN = {'<pull_request_linking>', r'\<pull_request_linking>'}
_PULL_REQUEST_LINKING_CLOSE = {'</pull_request_linking>', r'\</pull_request_linking>'}
_TRANSCRIPT_CHECK_INTERVAL = 15.0
_TRANSCRIPT_REQUEST_TIMEOUT_MS = 5_000
_GROK_COMPAT_MODEL_ID = 'pgc-chatgpt'
ACP_THINKING_EFFORTS = {'none': 'None', **THINKING_EFFORTS}


def grok_compat_models(effort: str = 'high') -> dict[str, Any]:
    # The T3 Grok adapter discovers models from ACP v1 model state. Advertise
    # only the actual PGC backend; never suggest that we execute Grok inference.
    return {
        'currentModelId': _GROK_COMPAT_MODEL_ID,
        'availableModels': [{
            'modelId': _GROK_COMPAT_MODEL_ID,
            'name': "ChatGPT via Poor Girl's Codex",
            'description': 'Uses the existing ChatGPT browser session, not xAI.',
            '_meta': {
                'supportsReasoningEffort': True,
                'reasoningEffort': effort,
                'reasoningEfforts': [
                    {'value': value, 'label': label, 'isDefault': value == 'high'}
                    for value, label in ACP_THINKING_EFFORTS.items()
                ],
            },
        }],
    }


def strip_pull_request_linking(prompt: str) -> str:
    """Remove complete standalone T3 PR-instruction blocks before browser submission.

    Preserve inline mentions and unclosed blocks, including their original line
    endings. A subsequent opening tag also leaves a prior unclosed block intact.
    """
    output: list[str] = []
    pending: list[str] = []
    for line in prompt.splitlines(keepends=True):
        tag = line.strip()
        if tag in _PULL_REQUEST_LINKING_OPEN:
            output.extend(pending)
            pending = [line]
        elif pending:
            pending.append(line)
            if tag in _PULL_REQUEST_LINKING_CLOSE:
                pending = []
        else:
            output.append(line)
    output.extend(pending)
    return ''.join(output)


@dataclass
class Turn:
    request_id: int | str
    prompt: str
    previous_user_id: str | None = None
    user_id: str | None = None
    cancelled: bool = False
    completion_candidate: tuple[str, str] | None = None
    completion_deadline: float = 0.0
    next_transcript_check_at: float = 0.0
    streamed_blocks: list[str] = field(default_factory=list)
    streamed_message_id: str | None = None
    streamed_markdown: str = ''
    emitted_message_id: str | None = None
    stream_wire_id: str | None = None
    stream_disabled: bool = False
    # A single ACP turn can contain several assistant messages separated by tools.
    # These cursors are per message, never a turn-wide prohibition on streaming.
    streamed_snapshot_blocks: list[dict[str, str]] = field(default_factory=list)
    streamed_observed_text: str = ''
    streamed_user_id: str | None = None
    finished_stream_message_ids: set[str] = field(default_factory=set)
    pending_tool_prose: tuple[str, Any] | None = None
    images: tuple[ImageAttachment, ...] = ()
    started: bool = True
    awaiting_assistant: bool = False
    cancellation_reported: bool = False
    startup_pending: bool = False
    temporary_limit_retry_at: float | None = None
    temporary_limit_started_at: float | None = None
    temporary_limit_attempt: int = 0
    uncertain_start_submission: str | None = None
    steering: list[tuple[str, tuple[ImageAttachment, ...]]] = field(default_factory=list)
    steering_request_ids: set[int | str] = field(default_factory=set)


class AcpSession:
    def __init__(
        self, server: AcpServer, session_id: str, cwd: str, *,
        routing_id: str | None = None, conversation_id: str | None = None,
        thinking_effort: str = 'high',
    ) -> None:
        self.server = server
        self.session_id = session_id
        self.cwd = cwd
        self.routing_id = routing_id or 'acp-' + secrets.token_hex(12)
        self.conversation_id = conversation_id
        self.turn: Turn | None = None
        self.next_turn: Turn | None = None
        self.interrupted_prompt: str | None = None
        self.web: WebSession | None = None
        self.watcher: WebSessionWatcher | None = None
        self.tool_counter = 0
        self.closing = False
        self.close_request_ids: list[int | str] = []
        self.thinking_effort = thinking_effort
        self.restart_webs: list[WebSession] | None = None
        self.startup_page: ConversationStartup | None = None
        # Browser-thread-owned: queued/running batches retain their originating turn.
        self.async_batches: list[tuple[Turn, WebSession, Any, list[ImageAttachment], tuple[str, ...], Future]] = []

    def config_options(self) -> list[dict[str, Any]]:
        return [{
            'id': 'thinking_effort', 'name': 'Thinking Effort',
            'category': 'thought_level', 'type': 'select',
            'description': 'ChatGPT thinking effort. Changes apply to the next browser submission.',
            'currentValue': self.thinking_effort,
            'options': [{'value': value, 'name': name} for value, name in ACP_THINKING_EFFORTS.items()],
        }]

    def sync_thinking_effort(self) -> None:
        # Called on the browser worker, including before tool-result delivery.
        # In-flight generations keep their effort; the next submission uses
        # the latest selection, including in this session's subagent tabs.
        browser_effort = None if self.thinking_effort == 'none' else self.thinking_effort
        if self.web is not None:
            self.web.thinking_effort = browser_effort
        if self.watcher is not None:
            for web in self.watcher.sessions.values():
                web.thinking_effort = browser_effort

    def validate(self, request: Any) -> None:
        pgc.validate_web_session_request(request, self.routing_id)

    def bootstrap(self, task: str) -> str:
        # Retain the exact routing sentence recognized by the DOM recovery logic.
        # Keep ACP's lifecycle instructions with the ordinary browser tools.
        return (
            f'You are working on the `{Path(self.cwd).name}` codebase.\n'
            f'Working directory: {self.cwd}\n\n'
            + pgc.BOOTSTRAP_PROMPT
            + '\n\nAgent role:\nYou are the root coding agent. Finish each task with a normal prose response.\n'
            + '\nAdditional chatgpt-web tools:\n'
            + '- attach_image {path} - attach a local image to a tool result.\n'
            + '- camera {camera} - request an authorized board or monitor JPEG.\n'
            + '- subagent {name,prompt} - create a ChatGPT subagent.\n'
            + '- queue_status {} - inspect tool queue, live subprocesses, recent output and delivery. Bypasses the execution queue; use as a standalone call.\n'
            + '- restart {} - reload PGC in place after its tool result is acknowledged; '
            + 'the ACP connection and active task continue. Use as a standalone call.\n'
            + '\nTool requests may execute asynchronously. Additional user messages can arrive before earlier tool results. '
            + 'Continue to honor outstanding work; results identify calls by their ids. Use unique ids across requests.\n'
            + '\nWeb session routing:\n'            + f'Every executable Poor Girl\'s Codex request MUST include the exact top-level field "session": "{self.routing_id}". '
            + f'This watcher accepts this session and descendants beginning with "{self.routing_id}::". '
            + 'Requests outside this session tree are ignored.\n\n'
            + '---\n\nUser request:\n' + task
        )

    @staticmethod
    def _tool_code_candidate(text: str) -> bool:
        """An unfinished tool request must not become an ACP prose chunk.

        Code-first messages may start with a bare JSON object, a fence, or a
        language label before the renderer has constructed its final <pre>.
        Ordinary prose followed by a code block is handled block-by-block.
        """
        return text.lstrip().lower().startswith(('json\n', '```', '~~~', '{', '['))

    @staticmethod
    def _possible_tool_block(markdown: str, html: str) -> bool:
        """Hold possible tool requests, including incompletely rendered fences.

        The renderer may temporarily represent a fenced JSON request as ordinary
        paragraph/div text. Do not rely on a <pre> existing before buffering it.
        Blocks following an uncertain candidate cannot overtake the candidate.
        """
        import re
        value = markdown.strip()
        if not value:
            return False
        if value.startswith(('{', '[')) or value.lower() in ('json', '```json', '~~~json'):
            return True
        if value.lower().startswith('json\n'):
            return True
        # A closing fence is not a new candidate. Scan delimiters in order,
        # tracking the active opening fence, including its character and length.
        opening: str | None = None
        for fence in re.finditer(r'(?m)^[ \t]*(`{3,}|~{3,})([^\n]*)(?:\n|$)', value):
            delimiter = fence.group(1)
            language = fence.group(2).strip().lower()
            if opening is not None:
                if (delimiter[0] == opening[0] and len(delimiter) >= len(opening)
                        and not language):
                    opening = None
                continue
            opening = delimiter
            remainder = value[fence.end():].lstrip()
            if language and ('json'.startswith(language) or language.startswith('json')):
                return True
            if not language and (not remainder or remainder.startswith(('{', '['))):
                return True
        if re.search(r'<(?:pre|code)\b', html, re.I):
            if re.search(r'language-json\b|data-language=[\'\"]json[\'\"]', html, re.I):
                return True
        return False

    @staticmethod
    def _definitely_not_tool_block(markdown: str) -> bool:
        """Only a closed, tool-key-free JSON example is safe before termination."""
        import re
        value = markdown.strip()
        match = re.search(r'(?:`{3,}|~{3,})[^\n]*\n([\s\S]*?)\n(?:`{3,}|~{3,})\s*$', value)
        if match:
            value = match.group(1).strip()
        if value.lower().startswith('json\n'):
            value = value.split('\n', 1)[1].strip()
        if not value.startswith(('{', '[')):
            return False
        try:
            parsed = json.loads(value)
        except (ValueError, TypeError):
            return False
        if isinstance(parsed, dict):
            return not any(key in parsed for key in ('session', 'tool', 'calls'))
        if isinstance(parsed, list):
            return not any(isinstance(item, dict) and
                           any(key in item for key in ('session', 'tool', 'calls')) for item in parsed)
        return True

    def turn_update(self, turn: Turn | None, update: dict[str, Any]) -> None:
        # Serialize publication with cancellation; no old-turn events may arrive
        # after its terminal reply (T3 attributes updates to the current turn).
        with self.server.state_lock:
            if self.turn is turn and (turn is None or not turn.cancelled):
                self.server.update(self.session_id, update)

    def has_outstanding_tools(self, web: WebSession | None = None) -> bool:
        return any(web is None or origin is web for _, origin, _, _, _, _ in self.async_batches)

    def defer_tool_request(self, interface: ChatGPTWeb, web: WebSession, snapshot: AssistantSnapshot | None,
                           request: Any, images: list[ImageAttachment], kwargs: dict[str, Any]) -> bool:
        # Direct unit-test callers and the legacy watcher retain synchronous semantics.
        if threading.current_thread() is not self.server.worker:
            return False
        turn = self.turn
        if turn is None or turn.cancelled:
            return True
        if web is self.web and snapshot is not None:
            self.begin_tool_prose(interface, web, snapshot, request)
            self.finish_tool_prose(interface, web)
        calls, _, _, _ = pgc.request_calls(request)
        if len(calls) == 1 and calls[0].get('tool') == 'queue_status':
            # No submission to the local executor, even if it is stuck forever.
            def inspect(call: dict[str, Any], index: int) -> Any:
                return {'id': call.get('id', str(index)), 'tool': 'queue_status', 'ok': True,
                        **self.server.queue_status.snapshot(self.routing_id)}
            result = self.tool_request(request, owner_turn=turn, tool_executor=inspect, announce=False)
            self.watcher.publish_tool_result(web, request, result, images)
            return True
        registry = self.server.queue_status
        keys = registry.admit(request['session'], calls)
        original_executor = kwargs.get('tool_executor')
        def execute(call: dict[str, Any], index: int) -> Any:
            if turn.cancelled or self.server.stopping.is_set() or web.retire_requested:
                return {**pgc.skipped_result(call, index), 'error': 'tool no longer belongs to an active turn'}
            name = call.get('tool')
            if name in {'subagent', 'handoff', 'restart'}:
                return self.server.on_browser_thread(self, lambda: original_executor(call, index))
            if name in {'camera', 'attach_image'}:
                if name == 'attach_image':
                    call = {**call, 'path': str(Path(self.cwd) / Path(call['path']).expanduser())}
                return original_executor(call, index)
            return self.server.execute_local(self.cwd, call, index)
        def tracked_execute(call: dict[str, Any], index: int) -> Any:
            key = keys[index]
            registry.start(key)
            token = current_call.set((registry, key))
            try:
                result = execute(call, index)
            except Exception as exc:
                registry.finish(key, {'ok': False, 'error': f'{type(exc).__name__}: {exc}'})
                raise
            finally:
                current_call.reset(token)
            registry.finish(key, result)
            return result

        def run_batch() -> Any:
            try:
                result = self.tool_request(request, owner_turn=turn, tool_executor=tracked_execute, announce=False)
            except Exception as exc:
                for key in keys:
                    registry.finish(key, {'ok': False, 'error': f'tool execution failed: {exc}'})
                raise
            # Includes stop_on_error and cancellation skips that never entered the executor.
            for key, item in zip(keys, result if isinstance(result, list) else [result], strict=True):
                registry.finish(key, item)
            return result

        # ACP already emits per-call progress. Avoid sharing the terminal progress
        # renderer across threads; the browser remains the only DOM owner.
        future = self.server.tool_executor.submit(run_batch)
        self.async_batches.append((turn, web, request, images, keys, future))
        return True

    def drain_tool_results(self) -> None:
        for batch in list(self.async_batches):
            turn, web, request, images, keys, future = batch
            if not future.done():
                continue
            # Only this browser worker mutates delivery queues. Claiming occurred
            # before dispatch, so completed side effects cannot be replayed.
            try:
                result = future.result()
            except Exception as exc:
                calls, _, single, _ = pgc.request_calls(request)
                failures = [{**pgc.skipped_result(call, i), 'error': f'tool execution failed: {type(exc).__name__}: {exc}'}
                            for i, call in enumerate(calls)]
                result = failures[0] if single else failures
                for key, item in zip(keys, failures, strict=True):
                    self.server.queue_status.finish(key, item)
            published = False
            if self.watcher is not None and self.turn is turn and not self.closing:
                if web.conversation_id in self.watcher.sessions or web is self.web:
                    if not turn.cancelled or web is self.web:
                        self.watcher.publish_tool_result(web, request, result, images, queue_keys=keys)
                        published = True
            if not published:
                self.server.queue_status.delivery(keys, 'discarded')
            self.async_batches.remove(batch)
            turn.completion_candidate = None
        if not self.async_batches:
            if self.closing:
                self.server.jobs.put(('close', self.session_id))
            elif self.turn is not None and self.turn.cancelled:
                # Cleanup/promotion is serialized after old side effects unwind.
                self.server.jobs.put(('cancel', self.session_id))

    def queue_steering(self, prompt: str, images: tuple[ImageAttachment, ...]) -> bool:
        # Called with state_lock held. Acceptance does not stop any work.
        turn = self.turn
        if self.closing or turn is None or turn.cancelled:
            return False
        turn.steering.append((prompt, images))
        return True

    def collect_steering(self, web: WebSession) -> bool:
        """Worker only: move accepted messages into the normal delivery queue."""
        from chatgpt_web import PendingResponse
        with self.server.state_lock:
            turn = self.turn
            if turn is None or turn.cancelled or web is not self.web or not turn.steering:
                return False
            for prompt, images in turn.steering:
                text = prompt
                web.pending_responses.append(PendingResponse(text, text, images=images, is_steering=True))
            turn.steering.clear()
            turn.completion_candidate = None
            return True

    def prepare_steering_delivery(self, interface: ChatGPTWeb, web: WebSession) -> bool:
        turn = self.turn
        if turn is None or turn.cancelled or not turn.steering or turn.awaiting_assistant:
            return False
        # If a plain assistant response just ended, flush its withheld final
        # blocks before the new user message. finish_turn sees the queued steer
        # and leaves the original ACP request open.
        if not web.pending_responses and isinstance(interface, ChatGPTWeb):
            self.refresh_turn_user_id(interface)
            snapshot = interface.latest_assistant_snapshot(web)
            if turn.user_id is None or snapshot is None or not interface.latest_message_is_assistant(web):
                return False
            if self.validate_snapshot_request(interface, snapshot):
                # The browser has finished writing a request and the executor
                # already owns it. Send steering without waiting for its results.
                if not self.has_outstanding_tools(web):
                    return False
                self.finish_tool_prose(interface, web)
                return self.collect_steering(web)
            result = interface.terminal_response_from_snapshot(web, snapshot, turn.user_id)
            if result is None:
                return False
            if snapshot.message_id not in turn.finished_stream_message_ids:
                self.finish_dom_response(interface, web, result[0], snapshot.message_id)
                self._close_stream_message()
        return self.collect_steering(web)

    def steering_submitted(self, web: WebSession) -> None:
        turn = self.turn
        if turn is None or turn.cancelled or web is not self.web:
            return
        expectation = web.terminal_expectation
        if expectation is not None:
            turn.previous_user_id = expectation.previous_user_message_id
            turn.user_id = None
            turn.awaiting_assistant = True
        turn.completion_candidate = None
        self._close_stream_message()
        # Metadata-only delivery evidence; queue admission is not delivery.
        running = any(origin is web and not future.done()
                      for _, origin, _, _, _, future in self.async_batches)
        print(f'  [acp] steering submitted to browser; running_tools={running}',
              file=sys.stderr, flush=True)

    def finish_turn(self, turn: Turn, *, error: str | None = None) -> None:
        with self.server.state_lock:
            if self.turn is not turn or turn.cancelled:
                return
            if error is None and (turn.steering or self.has_outstanding_tools()
                                  or (self.web is not None and self.web.pending_responses)):
                return
            self.log_temporary_limit(turn, 'ended', outcome='end_turn' if error is None else 'error')
            self.turn = None
            if error is None:
                self.server.respond(turn.request_id, {'stopReason': 'end_turn'})
            else:
                self.server.error(turn.request_id, -32000, error)

    def acknowledge_cancel(self) -> bool:
        """Reader-thread operation: terminate the ACP request, not the browser."""
        with self.server.state_lock:
            turn = self.next_turn if self.next_turn is not None else self.turn
            if turn is None or turn.cancellation_reported:
                return False
            turn.cancelled = True
            self.log_temporary_limit(turn, 'ended', outcome='cancelled')
            turn.steering.clear()
            turn.cancellation_reported = True
            if self.next_turn is turn:
                self.next_turn = None
            self.server.respond(turn.request_id, {'stopReason': 'cancelled'})
            return turn is self.turn

    def watcher_aborted(self) -> bool:
        return (self.turn is None or not self.turn.started or self.turn.cancelled
                or self.closing or self.server.stopping.is_set())

    def root_scan_allowed(self, interface: ChatGPTWeb, web: WebSession) -> bool:
        # A previous assistant message can remain mounted after a replacement
        # prompt is sent. Never execute it as part of the replacement turn.
        if self.watcher_aborted():
            return False
        turn = self.turn
        if not isinstance(interface, ChatGPTWeb) or not turn.awaiting_assistant:
            return True
        self.refresh_turn_user_id(interface)
        latest = interface.latest_user_message(web)
        if not (turn.user_id and latest and latest[0] == turn.user_id
                and interface.latest_message_is_assistant(web)):
            return False
        turn.awaiting_assistant = False
        return True

    def _emit_markdown(self, markdown: str, *, message_id: str | None = None,
                       continuation: bool = False) -> None:
        turn = self.turn
        if turn is None or not markdown:
            return
        # ACP clients use messageId to distinguish text segments within one
        # prompt, including the assistant response after a native steer.
        wire_id = (turn.stream_wire_id if message_id in (None, turn.streamed_message_id) else None) or message_id or turn.streamed_message_id or ('pgc-' + secrets.token_hex(16))
        same_message = turn.emitted_message_id == wire_id
        delta = ('' if continuation or not same_message else '\n\n') + markdown
        self.turn_update(turn, {
            'sessionUpdate': 'agent_message_chunk',
            'messageId': wire_id,
            'content': {'type': 'text', 'text': delta},
        })
        # Retain the existing turn-wide Markdown diagnostic independently of
        # the per-message wire formatting.
        turn.streamed_markdown += ('' if continuation or not turn.streamed_markdown else '\n\n') + markdown
        turn.emitted_message_id = wire_id

    def _close_stream_message(self) -> None:
        """Flush its last *safe* block, then allow another assistant message.

        Closing a message is not proof it was terminal. In particular, JSON
        candidates remain withheld across a tool call / user-result transition.
        """
        turn = self.turn
        if turn is None or turn.streamed_message_id is None:
            return
        message_id = turn.streamed_message_id
        self.stream_blocks(message_id, turn.streamed_snapshot_blocks, final=True)
        turn.finished_stream_message_ids.add(message_id)
        turn.streamed_message_id = None
        turn.stream_wire_id = None
        turn.streamed_blocks = []
        turn.streamed_snapshot_blocks = []
        turn.streamed_observed_text = ''
        turn.stream_disabled = False

    def stream_blocks(self, message_id: str, blocks: list[dict[str, str]], *,
                      final: bool = False, verified_not_tool: bool = False) -> None:
        """Stream stable blocks, retaining a separate cursor for each message.

        A candidate tool-call block stalls this message until classified; a
        subsequent tool-result user turn can resume streaming a new message.
        Only verified terminal prose may unconditionally release held JSON.
        """
        from acp_markdown import html_to_markdown
        turn = self.turn
        if turn is None or turn.cancelled or message_id in turn.finished_stream_message_ids:
            return
        if turn.streamed_message_id not in (None, message_id):
            self._close_stream_message()
        if not isinstance(blocks, list) or any(
            not isinstance(block, dict) or not isinstance(block.get('html'), str)
            for block in blocks
        ):
            return
        if turn.streamed_message_id is None:
            turn.streamed_message_id = message_id
            turn.stream_wire_id = message_id
        converted = [(html_to_markdown(block['html']) or str(block.get('text') or '')).strip()
                     for block in blocks]
        turn.streamed_snapshot_blocks = [dict(block) for block in blocks]
        changed_prefix = converted[:len(turn.streamed_blocks)] != turn.streamed_blocks
        if changed_prefix and not turn.stream_disabled:
            turn.stream_disabled = True
            print('  [acp] previously streamed DOM block changed after publication', file=sys.stderr)
        if turn.stream_disabled and not final:
            return
        end = len(converted) if final else max(0, len(converted) - 1)
        for index in range(len(turn.streamed_blocks), end):
            markdown = converted[index]
            if (not verified_not_tool and
                self._possible_tool_block(markdown, blocks[index]['html']) and
                not self._definitely_not_tool_block(markdown)):
                break
            self._emit_markdown(markdown)
            turn.streamed_blocks.append(markdown)

    def observe_stream(self, interface: ChatGPTWeb) -> None:
        turn, web = self.turn, self.web
        if turn is None or turn.cancelled or web is None:
            return
        self.refresh_turn_user_id(interface)
        latest = interface.latest_user_message(web)
        if (turn.user_id is None or latest is None or latest[0] != turn.user_id
            or (web.pending_responses and self.watcher is not None and self.watcher.defer_tool_request is None)
            or web.retire_requested):
            return
        if turn.streamed_user_id not in (None, turn.user_id):
            self._close_stream_message()
        turn.streamed_user_id = turn.user_id
        try:
            changes = interface.observed_assistant_changes(web, user_id=turn.user_id)
        except Exception as exc:
            print(f'  [acp] DOM stream unavailable: {exc}', file=sys.stderr)
            return
        for change in changes:
            if not isinstance(change, dict) or not isinstance(change.get('id'), str):
                continue
            # The DOM observer may have queued an older turn just as a tool
            # result was submitted. Never attach that snapshot to this stage.
            if change.get('userId') not in (None, turn.user_id):
                continue
            if self._tool_code_candidate(str(change.get('text', ''))) and not change.get('blocks'):
                continue
            self.stream_blocks(change['id'], change.get('blocks') or [])
            if turn.streamed_message_id == change['id']:
                turn.streamed_observed_text = str(change.get('text', ''))

    def tool_prose_blocks(
        self, interface: ChatGPTWeb, web: WebSession, message_id: str, request: Any,
    ) -> tuple[list[dict[str, str]], list[dict[str, str]]] | None:
        """Locate the executed JSON so the surrounding prose can be streamed safely."""
        from acp_markdown import html_to_markdown

        def matches(source: str) -> bool:
            try:
                return json.loads(ChatGPTWeb.strip_json_closing_fence(source)) == request
            except ValueError:
                return False

        try:
            record = interface.final_assistant_blocks(web, message_id)
        except Exception as exc:
            print(f'  [acp] tool prose snapshot unavailable: {type(exc).__name__}', file=sys.stderr)
            return None
        blocks = record.get('blocks') if isinstance(record, dict) else None
        if not isinstance(blocks, list) or any(
            not isinstance(block, dict) or not isinstance(block.get('html'), str) for block in blocks
        ):
            return None
        for index, block in enumerate(blocks):
            text = str(block.get('text') or '')
            markdown = (html_to_markdown(block['html']) or text).strip()
            for fence in MARKDOWN_CODE_FENCE.finditer(markdown):
                if matches(fence['body']):
                    prefix = markdown[:fence.start()].strip()
                    suffix = markdown[fence.end():].strip()
                    before, after = blocks[:index], blocks[index + 1:]
                    if prefix:
                        before.append({'html': '', 'text': prefix})
                    if suffix:
                        after.insert(0, {'html': '', 'text': suffix})
                    return before, after
            if any(matches(value.strip().removeprefix('JSON\n')) for value in (markdown, text)):
                return blocks[:index], blocks[index + 1:]
        return None

    def begin_tool_prose(
        self, interface: ChatGPTWeb, web: WebSession, snapshot: AssistantSnapshot,
        request: Any,
    ) -> None:
        turn = self.turn
        message_id = snapshot.message_id
        if (turn is not None and not turn.cancelled and self.web is web and message_id
                and message_id not in turn.finished_stream_message_ids):
            self.finish_tool_prose(interface, web)
            turn.pending_tool_prose = (message_id, request)
            blocks = self.tool_prose_blocks(interface, web, message_id, request)
            if blocks is not None:
                self.stream_blocks(message_id, blocks[0], final=True)
    def tool_request_from_watcher(
        self, interface: ChatGPTWeb, web: WebSession, snapshot: AssistantSnapshot,
        request: Any, **kwargs: Any,
    ) -> Any:
        self.begin_tool_prose(interface, web, snapshot, request)
        try:
            return self.tool_request(request, **kwargs)
        except Exception:
            self.finish_tool_prose(interface, web)
            raise

    def finish_tool_prose(self, interface: ChatGPTWeb, web: WebSession) -> None:
        turn = self.turn
        if turn is None or turn.cancelled or self.web is not web or turn.pending_tool_prose is None:
            return
        message_id, request = turn.pending_tool_prose
        turn.pending_tool_prose = None
        blocks = self.tool_prose_blocks(interface, web, message_id, request)
        if blocks is not None:
            if turn.streamed_message_id == message_id:
                turn.stream_wire_id = message_id + ":after-tool"
            self.stream_blocks(message_id, blocks[0] + blocks[1], final=True)
        if turn.streamed_message_id == message_id:
            self._close_stream_message()

    def finish_dom_response(self, interface: ChatGPTWeb, web: WebSession,
                            text: str, message_id: str | None, *,
                            from_transcript: bool = False) -> None:
        """Finalize verified terminal prose, even after intermediate messages."""
        turn = self.turn
        if turn is None or turn.cancelled:
            return
        if message_id and message_id in turn.finished_stream_message_ids:
            self.finish_turn(turn)
            return
        final_html = ''
        completed_from_blocks = False
        if message_id and not from_transcript:
            try:
                record = interface.final_assistant_blocks(web, message_id)
                if isinstance(record, dict):
                    final_html = record.get('html', '') if isinstance(record.get('html'), str) else ''
                    blocks = record.get('blocks')
                    if isinstance(blocks, list) and blocks:
                        self.stream_blocks(message_id, blocks, final=True, verified_not_tool=True)
                        completed_from_blocks = True
            except Exception as exc:
                print(f'  [acp] final DOM block extraction failed: {exc}', file=sys.stderr)
        if not completed_from_blocks:
            from acp_markdown import html_to_markdown
            fallback = (html_to_markdown(final_html) if final_html else '') or text
            if message_id is None or turn.streamed_message_id != message_id:
                self._close_stream_message()
                self._emit_markdown(fallback, message_id=message_id)
            else:
                # Preserve already emitted blocks; append only the missing tail
                # when a full final Markdown reconstruction has the same prefix.
                prefix = '\n\n'.join(turn.streamed_blocks)
                if prefix and fallback.startswith(prefix):
                    suffix = fallback[len(prefix):]
                    if suffix:
                        self._emit_markdown(suffix, message_id=message_id, continuation=True)
                elif not prefix:
                    self._emit_markdown(fallback)
                elif fallback != prefix:
                    self._emit_markdown(fallback)
        # Diagnostic comparison concerns the terminal message only, not the
        # legitimate preceding prose and tool cycles of the same ACP turn.
        if message_id and final_html and isinstance(interface, ChatGPTWeb):
            try:
                from acp_markdown import html_to_markdown
                from acp_markdown_diagnostics import difference_percent, save_markdown_regression
                payload = interface.fetch_conversation_payload(web.conversation_id, timeout_ms=_TRANSCRIPT_REQUEST_TIMEOUT_MS)
                original_md = raw_assistant_markdown(payload, message_id)
                if original_md is not None:
                    final_markdown = html_to_markdown(final_html)
                    discrepancy = difference_percent(original_md, final_markdown)
                    if discrepancy:
                        test_file = save_markdown_regression(original_md, final_markdown, final_html)
                        # Diagnostics are not assistant content. Appending them
                        # can invalidate machine-readable terminal responses.
                        print(f'  [acp] {discrepancy:g}% of Markdown reconstructed differently; '
                              f'regression: {test_file}', file=sys.stderr)
            except Exception as exc:
                print(f'  [acp] optional Markdown diagnostic failed: {exc}', file=sys.stderr)
        if message_id:
            # The verified terminal text is authoritative. Do not flush a
            # withheld, possibly stale DOM tail after publishing that text.
            turn.finished_stream_message_ids.add(message_id)
            turn.streamed_message_id = None
            turn.stream_wire_id = None
            turn.streamed_blocks.clear()
            turn.streamed_snapshot_blocks.clear()
            turn.streamed_observed_text = ''
            turn.stream_disabled = False
        self.finish_turn(turn)

    def tool_request(self, request: Any, *, owner_turn: Turn | None = None, **kwargs: Any) -> Any:
        turn = owner_turn if owner_turn is not None else self.turn
        # Allocate and announce a tool only when its executor is entered, not
        # when the batch is admitted. Steering can occur between two calls.
        executor = kwargs.get('tool_executor') or pgc.toolcall_lib.execute

        def execute_if_current(call: dict[str, Any], index: int) -> Any:
            with self.server.state_lock:
                if turn is not None and turn.cancelled:
                    return {**pgc.skipped_result(call, index), 'error': 'skipped because ACP turn was cancelled'}
                self.tool_counter += 1
                name = call.get('tool', '?')
                kind = {'read': 'read', 'find': 'search', 'tree': 'search',
                        'edit': 'edit', 'write': 'edit', 'run': 'execute'}.get(name, 'other')
                metadata = {
                    'toolCallId': f'{self.routing_id}-{self.tool_counter}',
                    'name': display_name(call), 'title': display_title(call, index), 'kind': kind,
                }
                self.turn_update(turn, {
                    'sessionUpdate': 'tool_call', **metadata, 'status': 'in_progress',
                    'rawInput': display_input(call),
                })
            try:
                item = executor(call, index)
            except Exception as exc:
                self.turn_update(turn, {
                    'sessionUpdate': 'tool_call_update', **metadata,
                    'status': 'failed', 'content': acp_content(f'Execution failed: {exc}'),
                })
                raise
            command_failed = name == 'run' and item.get('exit_code', 0) != 0
            success = item.get('ok') is True and not command_failed
            self.turn_update(turn, {
                'sessionUpdate': 'tool_call_update', **metadata,
                'status': 'completed' if success else 'failed',
                'content': acp_content(display_output(name, item)),
                'rawOutput': item,
            })
            return item

        kwargs['tool_executor'] = execute_if_current
        # Skips remain in the batch result and queue diagnostics. They never
        # receive a misleading in-progress card in the ACP transcript.
        return pgc.execute_web_session_request(request, self.routing_id, **kwargs)

    def ensure_watcher(self, interface: ChatGPTWeb) -> None:
        if self.watcher is None:
            self.watcher = WebSessionWatcher(
                interface, validate_request=self.validate, execute_request=self.tool_request,
                fenced_result=pgc.fenced_result,
                too_long_fallback=pgc.too_long_fallback_for_request,
                root_session_id=self.routing_id,
                bootstrap_prompt_for_session=pgc.subagent_web_bootstrap_prompt,
                on_root_terminal=lambda web, text: self.complete_from_watcher(interface, web, text),
                execute_root_request=lambda web, snapshot, request, **kwargs: self.tool_request_from_watcher(
                    interface, web, snapshot, request, **kwargs,
                ),
                on_root_result_submitted=lambda web: self.finish_tool_prose(interface, web),
                managed_only=True,
                should_abort=self.watcher_aborted,
                root_scan_allowed=lambda web: self.root_scan_allowed(interface, web),
                before_root_delivery=lambda web: self.prepare_steering_delivery(interface, web),
                on_root_steering_submitted=self.steering_submitted,
                defer_tool_request=(lambda web, snapshot, request, images, kwargs:
                    self.defer_tool_request(interface, web, snapshot, request, images, kwargs))
                    if threading.current_thread() is self.server.worker else None,
                has_outstanding_tools=self.has_outstanding_tools,
                queue_status=self.server.queue_status,
            )

    def restart_snapshot(self) -> dict[str, Any]:
        """Copy runtime state without Playwright handles or progress renderers."""
        webs = []
        if self.watcher is not None:
            for web in self.watcher.sessions.values():
                webs.append(replace(
                    web, page=None, cdp_session=None,
                    pending_responses=[replace(r, progress=None) for r in web.pending_responses],
                    last_submitted_responses=[replace(r, progress=None) for r in web.last_submitted_responses],
                ))
        return {
            'session_id': self.session_id, 'cwd': self.cwd, 'routing_id': self.routing_id,
            'conversation_id': self.conversation_id, 'thinking_effort': self.thinking_effort,
            'turn': vars(self.turn).copy() if self.turn is not None else None,
            'next_turn': vars(self.next_turn).copy() if self.next_turn is not None else None,
            'interrupted_prompt': self.interrupted_prompt,
            'tool_counter': self.tool_counter, 'closing': self.closing,
            'close_request_ids': self.close_request_ids.copy(), 'webs': webs,
        }

    def restore_browser(self, interface: ChatGPTWeb) -> None:
        """Rebind the live tabs; never resubmit a prompt or reclassify old tools."""
        assert self.restart_webs is not None
        self.ensure_watcher(interface)
        pages = {
            ChatGPTWeb.conversation_id_for_url(str(page.url)): page
            for page in interface.pages()
        }
        for web in self.restart_webs:
            page = pages.get(web.conversation_id)
            if page is None:
                reopened = interface.open_conversation(
                    web.conversation_id,
                    should_abort=self.server.stopping.is_set,
                    on_login_required=self.notify_login_required,
                )
                page = reopened.page
            web.page = page
            interface.instrument_conversations_responses(page)
            self.watcher.sessions[web.conversation_id] = web
            if web.routing_session_id is not None:
                self.watcher.bind_routing_session(web, web.routing_session_id)
            if web.conversation_id == self.conversation_id:
                self.web = web
        self.restart_webs = None

    def owned_webs(self) -> list[WebSession]:
        webs = list(self.watcher.sessions.values()) if self.watcher is not None else []
        if self.web is not None and not any(web is self.web for web in webs):
            webs.append(self.web)
        return webs

    def recover_browser_pages(self, interface: ChatGPTWeb) -> None:
        """Replace dead handles, not logical sessions or their tool claims."""
        for web in self.owned_webs():
            if web.page is not None and web.page.is_closed() is not True:
                continue
            web.page = None
            web.cdp_session = None
            if self.closing or self.server.stopping.is_set() or (self.turn and self.turn.cancelled):
                return
            reopened = interface.open_conversation(
                web.conversation_id,
                should_abort=lambda: (self.closing or self.server.stopping.is_set()
                                      or bool(self.turn and self.turn.cancelled)),
                on_login_required=self.notify_login_required,
            )
            if reopened.conversation_id != web.conversation_id:
                reopened.page.close()
                raise RuntimeError('Reopened ChatGPT conversation does not match the ACP session')
            web.page = reopened.page
            web.cdp_session = interface.emulate_active_page(web.page)
            if self.watcher is not None:
                self.watcher.sessions[web.conversation_id] = web
                if web.routing_session_id is not None:
                    self.watcher.sessions_by_routing_id[web.routing_session_id] = web
            print(f'  [acp:{self.session_id}] reopened ChatGPT conversation {web.conversation_id}',
                  file=sys.stderr)

    def log_temporary_limit(
        self, turn: Turn, event: str, *, retry_delay_seconds: float | None = None,
        outcome: str | None = None, error_type: str | None = None,
    ) -> None:
        logger = self.server.protocol_log
        if logger is None or turn.temporary_limit_started_at is None:
            return
        logger.record_temporary_limit(
            event, session_id=self.session_id, request_id=turn.request_id,
            phase='startup' if turn.startup_pending else 'active',
            attempt=turn.temporary_limit_attempt,
            elapsed_seconds=max(0.0, time.monotonic() - turn.temporary_limit_started_at),
            retry_delay_seconds=retry_delay_seconds, outcome=outcome, error_type=error_type,
        )

    def defer_temporary_limit(self, exc: ChatGPTPageError, *, startup: bool = False) -> None:
        turn = self.turn
        if turn is None or turn.cancelled:
            return
        if exc.startup is not None:
            self.startup_page = exc.startup
        turn.startup_pending = startup
        turn.completion_candidate = None
        if turn.temporary_limit_started_at is None:
            turn.temporary_limit_started_at = time.monotonic()
            turn.temporary_limit_attempt = 0
            self.log_temporary_limit(turn, 'detected')
            print(f'  [acp:{self.session_id}] warning: {exc} Keeping ACP turn open.',
                  file=sys.stderr, flush=True)
        if turn.temporary_limit_retry_at is None:
            self.schedule_temporary_limit_retry(turn)

    def schedule_temporary_limit_retry(self, turn: Turn) -> None:
        delay = random.uniform(STALL_RELOAD_MIN_SECONDS, STALL_RELOAD_MAX_SECONDS)
        turn.temporary_limit_retry_at = time.monotonic() + delay
        self.log_temporary_limit(turn, 'retry_scheduled', retry_delay_seconds=delay)
        print(f'  [acp:{self.session_id}] temporary chat-load limit; retry in {delay:g}s',
              file=sys.stderr, flush=True)

    def temporary_limit_ready(self, interface: ChatGPTWeb) -> bool:
        """Worker-only, nonblocking cooldown; never replace or resend a turn."""
        turn = self.turn
        if turn is None or turn.temporary_limit_retry_at is None:
            return True
        if time.monotonic() < turn.temporary_limit_retry_at:
            return False
        remaining = interface.rate_limit_remaining()
        if isinstance(remaining, (int, float)) and remaining > 0:
            turn.temporary_limit_retry_at = time.monotonic() + remaining
            self.log_temporary_limit(turn, 'retry_deferred', retry_delay_seconds=remaining,
                                     outcome='provider_cooldown')
            return False
        # Schedule before navigation so even a failed reload is paced.
        self.schedule_temporary_limit_retry(turn)
        page = self.startup_page.page if self.startup_page is not None else (
            self.web.page if self.web is not None else None)
        if self.startup_page is not None and self.startup_page.submitted and page.is_closed() is True:
            self.log_temporary_limit(turn, 'retry_result', outcome='startup_tab_lost')
            self.discard_startup_page()
            self.finish_turn(turn, error='ChatGPT startup tab closed after Send; cannot safely replay prompt')
            return False
        try:
            if page is not None and page.is_closed() is not True:
                turn.temporary_limit_attempt += 1
                self.log_temporary_limit(turn, 'reload_attempt')
                interface.reload_session(self.web if self.web is not None and self.web.page is page
                                         else WebSession('', 'starting chat', page))
                interface.raise_for_page_error(page)
                self.log_temporary_limit(turn, 'retry_result', outcome='page_clear')
            else:
                if self.startup_page is not None:
                    self.startup_page = None
                self.log_temporary_limit(turn, 'retry_result', outcome='no_live_page')
        except ChatGPTPageError as exc:
            self.log_temporary_limit(turn, 'retry_result',
                                     outcome='still_blocked' if exc.is_temporary_limit else 'page_error')
            if not exc.is_temporary_limit:
                raise
            return False
        except Exception as exc:
            self.log_temporary_limit(turn, 'retry_result', outcome='reload_error',
                                     error_type=type(exc).__name__)
            print(f'  [acp:{self.session_id}] temporary-limit reload warning: {exc}',
                  file=sys.stderr, flush=True)
            return False
        turn.temporary_limit_retry_at = None
        return True

    def clear_temporary_limit(self) -> None:
        turn = self.turn
        if turn is None or turn.temporary_limit_started_at is None:
            return
        now = time.monotonic()
        # A provider outage is not a failed tool-result delivery. Pause its
        # one-hour deadline for the duration of the outage.
        for web in self.owned_webs():
            if web.delivery_failure_started_at is not None:
                web.delivery_failure_started_at += max(
                    0.0, now - max(turn.temporary_limit_started_at, web.delivery_failure_started_at)
                )
        if self.web is not None:
            WebSessionWatcher.note_forward_progress(self.web, now)
        self.log_temporary_limit(turn, 'recovered')
        turn.temporary_limit_retry_at = None
        turn.temporary_limit_started_at = None
        print(f'  [acp:{self.session_id}] temporary chat-load limit cleared; resuming ACP turn',
              file=sys.stderr, flush=True)

    def discard_startup_page(self) -> None:
        startup, self.startup_page = self.startup_page, None
        if startup is not None:
            try:
                startup.page.close()
            except Exception as exc:
                print(f'  [acp:{self.session_id}] startup tab cleanup warning: {exc}', file=sys.stderr)

    def notify_login_required(self, message: str) -> None:
        self.turn_update(self.turn, {
            'sessionUpdate': 'agent_message_chunk',
            'content': {'type': 'text', 'text': message + '\n\n'},
        })

    def start(self, interface: ChatGPTWeb) -> None:
        turn = self.turn
        assert turn is not None
        self.sync_thinking_effort()
        browser_prompt = strip_pull_request_linking(turn.prompt)
        if self.interrupted_prompt is not None:
            browser_prompt = ('[Context: previous request was cancelled before startup completed. '
                              'Do not execute it independently of the new instruction.]\n'
                              + self.interrupted_prompt + '\n\n[New user instruction]\n' + browser_prompt)
        images = turn.images
        self.ensure_watcher(interface)

        def should_abort() -> bool:
            return (
                self.server.stopping.is_set() or self.closing
                or self.turn is not turn or turn.cancelled
            )

        if should_abort():
            return
        if self.web is None and self.conversation_id is not None:
            # Reattach to the original conversation after the ACP subprocess
            # exits. Never replace a known conversation with an empty one.
            web = interface.open_conversation(
                self.conversation_id, should_abort=should_abort,
                on_login_required=self.notify_login_required,
                retain_temporary_limit=True, resume_startup=self.startup_page,
            )
            self.startup_page = None
            if web.conversation_id != self.conversation_id:
                try:
                    web.page.close()
                finally:
                    raise RuntimeError(
                        'Reopened ChatGPT conversation does not match the persisted ACP session'
                    )
            web.thinking_effort = None if self.thinking_effort == 'none' else self.thinking_effort
            self.watcher.sessions[web.conversation_id] = web
            try:
                self.watcher.bind_routing_session(web, self.routing_id)
                # Read the transcript before resuming: a completed call must
                # not execute twice, but a pending call must not silently vanish.
                protocol = interface.conversation_protocol_state(web, self.validate)
                if protocol.routing_session_id not in (None, self.routing_id):
                    raise RuntimeError(
                        'ChatGPT conversation belongs to a different PGC routing session'
                    )
                if protocol.request_pending:
                    raise RuntimeError(
                        'Recovered ChatGPT conversation has an unresolved tool request; '
                        'refusing to submit another prompt because replay could duplicate '
                        'side effects. Inspect the original ChatGPT conversation before '
                        'continuing or start a new T3 thread.'
                    )
                if protocol.recent_request is not None:
                    web.seen_fingerprints.add(protocol.recent_request[2])
                self.watcher.prime_recovered_terminal(web, protocol)
            except Exception:
                self.watcher.sessions.pop(web.conversation_id, None)
                web.page.close()
                raise
            self.web = web
            self.watcher.note_forward_progress(web, time.monotonic())
        if self.web is None:
            web = interface.create_root_conversation(
                self.bootstrap(browser_prompt),
                thinking_effort=None if self.thinking_effort == 'none' else self.thinking_effort,
                images=images,
                should_abort=should_abort,
                on_login_required=self.notify_login_required,
                retain_temporary_limit=True, resume_startup=self.startup_page,
            )
            self.startup_page = None
            self.web = web
            self.conversation_id = web.conversation_id
            self.server.persist_session(self)
            self.watcher.sessions[web.conversation_id] = web
            self.watcher.bind_routing_session(web, self.routing_id)
            self.watcher.note_forward_progress(web, time.monotonic())
        else:
            interface.raise_for_page_error(self.web.page)
            deadline = time.monotonic() + 30.0
            while turn.uncertain_start_submission is None and interface.is_generating(self.web):
                if should_abort():
                    return
                if time.monotonic() >= deadline:
                    raise RuntimeError('ChatGPT did not stop generating the previous response')
                self.stop_generation(interface, self.web)
                self.web.page.wait_for_timeout(100)
            if should_abort():
                return
            latest = interface.latest_user_message(self.web)
            if turn.uncertain_start_submission is None:
                turn.previous_user_id = latest[0] if latest else None
            self.web.terminal_expectation = None
            turn.awaiting_assistant = True
            pending = list(self.web.pending_responses)
            self.watcher.acknowledge_queue_delivery(self.web)
            if pending:
                browser_prompt = ('[Tool results from the interrupted ACP turn; do not repeat completed calls.]\n'
                                  + '\n'.join(response.render().rstrip('\n') for response in pending)
                                  + '\n\n[Replacement user instruction]\n' + browser_prompt)
                images = tuple(image for response in pending for image in response.images) + images
                if any(response.queue_keys for response in pending) and turn.uncertain_start_submission is None:
                    browser_prompt = 'PGC delivery ID: ' + secrets.token_hex(16) + '\n\n' + browser_prompt
            if turn.uncertain_start_submission is not None:
                # Verify and record the original submission, including its original
                # delivery ID. Never synthesize a replacement ID or replay Send.
                browser_prompt = turn.uncertain_start_submission
                if not (isinstance(latest, tuple) and latest[0] is not None
                        and latest[0] != turn.previous_user_id
                        and interface.latest_user_matches_submission(self.web, browser_prompt) is True):
                    raise RuntimeError('ChatGPT Send could not be verified after temporary limit; refusing to replay prompt')
                turn.uncertain_start_submission = None
            else:
                try:
                    if images:
                        interface.submit(self.web, browser_prompt, images=images)
                    else:
                        interface.submit(self.web, browser_prompt)
                except ChatGPTPageError as exc:
                    if exc.submission_uncertain:
                        turn.uncertain_start_submission = browser_prompt
                    raise
            self.watcher.record_queue_submission(self.web, pending, browser_prompt, turn.previous_user_id)
            for response in pending:
                response.set_status('[sent with replacement prompt]')
            self.web.pending_responses.clear()
            self.web.last_submitted_responses.clear()
            self.watcher.note_forward_progress(self.web, time.monotonic())
        self.interrupted_prompt = None
        self.clear_temporary_limit()
        turn.startup_pending = False

    def complete(self, text: str) -> None:
        """Legacy plain-text completion when no matching DOM snapshot is available."""
        turn = self.turn
        if turn is None or turn.cancelled or not text.strip():
            return
        # The watcher has validated the terminal text, but may not have been
        # able to identify the DOM message. Release withheld blocks only when
        # they are from that *same* observed text. Otherwise preserve earlier
        # prose and append the actual terminal answer.
        if (turn.streamed_message_id is not None and
            turn.streamed_observed_text.strip() == text.strip()):
            self.stream_blocks(turn.streamed_message_id, turn.streamed_snapshot_blocks,
                               final=True, verified_not_tool=True)
            if not turn.streamed_blocks:
                self._emit_markdown(text)
        else:
            self._close_stream_message()
            self._emit_markdown(text)
        self.finish_turn(turn)

    def complete_from_watcher(self, interface: ChatGPTWeb, web: WebSession, text: str) -> None:
        """Finish an already validated terminal response using only its DOM."""
        if self.watcher_aborted() or self.web is not web:
            return
        snapshot = None
        try:
            snapshot = interface.latest_assistant_snapshot(web)
        except Exception as exc:
            print(f'  [acp] final DOM snapshot unavailable: {exc}', file=sys.stderr)
        if snapshot is not None and snapshot.message_id and snapshot.text == text:
            self.finish_dom_response(interface, web, text, snapshot.message_id)
        else:
            self.complete(text)

    def refresh_turn_user_id(self, interface: ChatGPTWeb) -> None:
        turn, web = self.turn, self.web
        if turn is None or web is None:
            return
        latest = interface.latest_user_message(web)
        if (self.watcher is not None and web.queue_acknowledgement is not None
                and isinstance(latest, tuple) and len(latest) == 2
                and latest[0] is not None and latest[0] != web.queue_acknowledgement.previous_user_message_id
                and isinstance(latest[1], str)
                and ChatGPTWeb.submission_text_matches(latest[1], web.queue_acknowledgement.submitted_text)):
            self.watcher.confirm_queue_delivery(web)
        if turn.user_id is None and latest and latest[0] != turn.previous_user_id:
            turn.user_id = latest[0]
        elif turn.user_id is not None and latest and latest[0] != turn.user_id:
            expectation = web.terminal_expectation
            if (
                expectation is not None
                and latest[0] is not None
                and expectation.previous_user_message_id != latest[0]
                and interface.latest_user_matches_submission(web, expectation.submitted_text)
            ):
                # A tool-result submission creates a new ChatGPT user turn.
                # A verified submission can also catch up after a missed DOM update.
                turn.user_id = latest[0]
                expectation.user_message_id = latest[0]
            elif (threading.current_thread() is self.server.worker and latest[0] is not None
                  and (self.has_outstanding_tools(web) or web.pending_responses)):
                # A human can submit directly in the ChatGPT tab while tools run.
                # Their newer user message is part of this same logical ACP turn.
                self.finish_tool_prose(interface, web)
                self._close_stream_message()
                turn.user_id = latest[0]
                turn.completion_candidate = None
                web.terminal_expectation = None

    def recover_completion(self, interface: ChatGPTWeb) -> bool:
        """Close stalled tool turns using ChatGPT's persisted completion state."""
        turn, web = self.turn, self.web
        if (turn is None or turn.cancelled or web is None or web.terminal_expectation is None
                or self.has_outstanding_tools() or web.pending_responses or web.retire_requested or web.stall_started_at is None):
            return False
        now = time.monotonic()
        if now < max(turn.next_transcript_check_at, web.stall_started_at + _TRANSCRIPT_CHECK_INTERVAL):
            return False
        turn.next_transcript_check_at = now + _TRANSCRIPT_CHECK_INTERVAL
        try:
            payload = interface.fetch_conversation_payload(
                web.conversation_id, timeout_ms=_TRANSCRIPT_REQUEST_TIMEOUT_MS,
            )
            result = interface.terminal_response_from_payload(
                payload, web.terminal_expectation, self.routing_id, self.validate,
            )
        except Exception as exc:
            print(f'  [acp:{self.session_id}] transcript completion check failed: {type(exc).__name__}',
                  file=sys.stderr)
            return False
        if result is None or turn.cancelled:
            if result is None:
                print(f'  [acp:{self.session_id}] persisted terminal check rejected; '
                      f'marked_delivery={ChatGPTWeb.delivery_id(web.terminal_expectation.submitted_text) is not None}',
                      file=sys.stderr)
            return False
        text, message_id = result
        if (self.watcher is not None and web.queue_acknowledgement is not None
                and web.queue_acknowledgement.submitted_text == web.terminal_expectation.submitted_text):
            self.watcher.confirm_queue_delivery(web)
        self.finish_dom_response(interface, web, text, message_id, from_transcript=True)
        web.terminal_expectation = None
        WebSessionWatcher.note_terminal_response(web)
        return True

    def check_completion(self, interface: ChatGPTWeb) -> None:
        turn, web = self.turn, self.web
        if turn is None or turn.cancelled or not turn.started or web is None:
            return
        if turn.awaiting_assistant and not self.root_scan_allowed(interface, web):
            return
        self.refresh_turn_user_id(interface)
        if turn.user_id is None or interface.is_generating(web) is True:
            turn.completion_candidate = None
            return
        # A settled plain response to steering can be published while a
        # local tool still runs. finish_turn independently guards the owning
        # ACP prompt against premature completion.
        if web.pending_responses or web.retire_requested:
            turn.completion_candidate = None
            return
        snapshot = interface.latest_assistant_snapshot(web)
        if snapshot is None or self.validate_snapshot_request(interface, snapshot):
            turn.completion_candidate = None
            return
        result = interface.terminal_response_from_snapshot(web, snapshot, turn.user_id)
        if result is None or not result[0].strip():
            turn.completion_candidate = None
            return
        now = time.monotonic()
        if turn.completion_candidate != result:
            # The DOM can briefly contain partial prose after the Stop button
            # disappears. Require an unchanged message across polling cycles.
            turn.completion_candidate = result
            turn.completion_deadline = now + DEFAULT_SETTLE_SECONDS
            return
        if now >= turn.completion_deadline:
            self.finish_dom_response(interface, web, result[0], snapshot.message_id)

    def validate_snapshot_request(self, interface: ChatGPTWeb, snapshot: Any) -> bool:
        return interface.valid_request_from_snapshot(snapshot, self.validate) is not None

    @staticmethod
    def stop_generation(interface: ChatGPTWeb, web: WebSession) -> None:
        try:
            button = interface.stop_button(web.page)
            if button.count() and button.last.is_visible():
                button.last.evaluate('element => element.click()', timeout=1000)
        except Exception as exc:
            print(f'  [acp] unable to stop ChatGPT generation: {type(exc).__name__}', file=sys.stderr)

    def cancel(self, interface: ChatGPTWeb | None) -> None:
        """Worker-only cleanup, after any in-flight browser/tool operation unwinds."""
        turn = self.turn
        if turn is None or not turn.cancelled or self.has_outstanding_tools():
            return
        self.discard_startup_page()
        if self.web is None and self.conversation_id is None and not self.closing:
            original = strip_pull_request_linking(turn.prompt)
            self.interrupted_prompt = '\n\n'.join(filter(None, (self.interrupted_prompt, original)))
        if interface is not None and self.web is not None:
            self.stop_generation(interface, self.web)
            self.web.pending_responses = [r for r in self.web.pending_responses if not r.is_steering]
            self.web.last_submitted_responses.clear()
            self.web.terminal_expectation = None
            self.web.settling_fingerprint = None
            self.web.next_idle_reload_at = None
            self.web.delivery_attempt = 0
            self.web.next_delivery_at = 0.0
            self.web.delivery_failure_started_at = None
            WebSessionWatcher.note_terminal_response(self.web)
            if self.watcher is not None:
                self.watcher.restart_session = None
                self.watcher.restart_acknowledgement = None
                for child in list(self.watcher.sessions.values()):
                    if child is self.web:
                        continue
                    child.retire_requested = True
                    self.stop_generation(interface, child)
                    try:
                        self.watcher.retire_subagent(child)
                    except Exception as exc:
                        print(f'  [acp] cancelled subagent cleanup: {type(exc).__name__}', file=sys.stderr)
        with self.server.state_lock:
            if not turn.cancellation_reported:
                turn.cancellation_reported = True
                self.server.respond(turn.request_id, {'stopReason': 'cancelled'})
            if self.turn is turn:
                self.turn = None
                if self.next_turn is not None and not self.closing:
                    self.server.jobs.put(('prompt', self.session_id))

    def close_owned_tabs(self) -> None:
        """Close only pages created for this ACP session, on the Playwright thread.

        Do not close a page that the user navigated away from its original
        ChatGPT conversation. Do not touch other browser pages or contexts.
        """
        self.discard_startup_page()
        owned = self.owned_webs()
        seen_pages: set[int] = set()
        failures: list[str] = []
        for web in owned:
            page = web.page
            if page is None or id(page) in seen_pages:
                continue
            seen_pages.add(id(page))
            try:
                if page.is_closed():
                    continue
                if ChatGPTWeb.conversation_id_for_url(str(page.url)) != web.conversation_id:
                    # The tab has been repurposed; it no longer belongs to ACP.
                    continue
                if web.cdp_session is not None:
                    try:
                        web.cdp_session.detach()
                    except Exception:
                        pass
                    web.cdp_session = None
                page.close()
            except Exception as exc:
                failures.append(f'{web.conversation_id}: {exc}')
        if failures:
            # Retain ownership records for a later retry (including shutdown).
            raise RuntimeError('unable to close ACP tabs: ' + '; '.join(failures))
        if self.watcher is not None:
            self.watcher.sessions.clear()
            self.watcher.sessions_by_routing_id.clear()
        self.web = None
        self.watcher = None


class AcpServer:
    def __init__(
        self, *, writer: TextIO, cdp_url: str = DEFAULT_CDP_URL,
        interface_factory: Callable[[str], ChatGPTWeb] = ChatGPTWeb,
        session_store: AcpSessionStore | None = None,
        grok_compat: str | None = None,
        protocol_log: AcpProtocolLog | None = None,
    ) -> None:
        if grok_compat not in (None, 'probe', 'full-access'):
            raise ValueError('Unknown PGC compatibility mode')
        self.grok_compat = grok_compat
        self.writer = writer
        self.protocol_log = protocol_log
        self.cdp_url = cdp_url
        self.interface_factory = interface_factory
        self.session_store = session_store if session_store is not None else AcpSessionStore()
        self.state_lock = threading.RLock()
        self.write_lock = threading.Lock()
        self.sessions: dict[str, AcpSession] = {}
        self.jobs: queue.Queue[tuple[str, str]] = queue.Queue()
        self.initialized = False
        self.stopping = threading.Event()
        self.restarting = threading.Event()
        self.worker: threading.Thread | None = None
        self.queue_status = QueueStatus()
        self.tool_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix='pgc-local-tool')
        self.browser_calls: queue.Queue = queue.Queue()
        self.input_buffer = bytearray()

    @staticmethod
    def execute_local(cwd: str, call: dict[str, Any], index: int) -> Any:
        # A child interpreter gives the existing tool library its own cwd,
        # without changing the browser/reader process's working directory.
        module_dir = str(Path(pgc.toolcall_lib.__file__).resolve().parent)
        code = ('import json,sys; from pathlib import Path; sys.path.insert(0,sys.argv[1]); '
                'import toolcall_lib; toolcall_lib.PROCESS_TELEMETRY_DIR = Path(sys.argv[3]); '
                'json.dump(toolcall_lib.execute(json.load(sys.stdin),int(sys.argv[2])),sys.stdout)')
        tracking = current_call.get()
        with tempfile.TemporaryDirectory(prefix='pgc-tool-') as directory:
            with subprocess.Popen([sys.executable, '-c', code, module_dir, str(index), directory],
                                  stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                  text=True, cwd=cwd) as proc:
                if tracking is not None:
                    tracking[0].observe_process(tracking[1], directory, proc.pid)
                try:
                    stdout, stderr = proc.communicate(input=json.dumps(call))
                finally:
                    if tracking is not None:
                        tracking[0].end_process(tracking[1], directory)
            if proc.returncode != 0:
                return {**pgc.skipped_result(call, index), 'error': f'local tool process exited {proc.returncode}: {stderr[-2000:]}'}
            return json.loads(stdout)

    def on_browser_thread(self, session: AcpSession, operation: Callable[[], Any]) -> Any:
        future = Future()
        self.browser_calls.put((session, operation, future))
        while not self.stopping.is_set():
            try:
                return future.result(timeout=0.15)
            except TimeoutError:
                if future.done():
                    raise
        future.cancel()
        raise RuntimeError('ACP server is stopping')

    def drain_browser_calls(self) -> None:
        while True:
            try:
                session, operation, future = self.browser_calls.get_nowait()
            except queue.Empty:
                return
            if not future.set_running_or_notify_cancel():
                continue
            try:
                if session.watcher_aborted():
                    raise RuntimeError('ACP turn was cancelled')
                future.set_result(self.in_workspace(session, operation))
            except Exception as exc:
                future.set_exception(exc)

    def restart_ready(self) -> bool:
        """No live tool work can cross an exec handoff."""
        if not self.browser_calls.empty() or any(
            s.has_outstanding_tools() or s.startup_page is not None
            or (s.turn is not None and s.turn.startup_pending)
            for s in list(self.sessions.values())
        ):
            return False
        watchers = [s.watcher for s in list(self.sessions.values()) if s.watcher is not None]
        requested = [w for w in watchers if w.restart_session is not None]
        return bool(requested) and all(w.restart_ready() for w in requested) and not any(
            web.pending_responses for watcher in watchers for web in watcher.sessions.values()
        )

    def restart_snapshot(self) -> dict[str, Any]:
        # Called only after the browser worker has stopped and the reader paused.
        jobs = []
        while not self.jobs.empty():
            jobs.append(self.jobs.get_nowait())
        return {
            'initialized': self.initialized, 'input_buffer': bytes(self.input_buffer),
            'sessions': [session.restart_snapshot() for session in self.sessions.values()],
            'jobs': jobs, 'queue_status': self.queue_status.export(),
        }

    def restore_snapshot(self, state: dict[str, Any]) -> None:
        self.queue_status.restore(state.get('queue_status', {}))
        self.initialized = state['initialized']
        self.input_buffer = bytearray(state['input_buffer'])
        self.sessions.clear()
        self.jobs = queue.Queue()
        for item in state['sessions']:
            session = AcpSession(
                self, item['session_id'], item['cwd'], routing_id=item['routing_id'],
                conversation_id=item['conversation_id'], thinking_effort=item['thinking_effort'],
            )
            session.turn = Turn(**item['turn']) if item['turn'] is not None else None
            session.next_turn = Turn(**item['next_turn']) if item.get('next_turn') is not None else None
            session.interrupted_prompt = item.get('interrupted_prompt')
            session.tool_counter = item['tool_counter']
            session.closing = item['closing']
            session.close_request_ids = item['close_request_ids']
            session.restart_webs = item['webs']
            self.sessions[session.session_id] = session
        for job in state['jobs']:
            self.jobs.put(job)

    def exec_restart(self) -> None:
        state = self.restart_snapshot()
        # An anonymous, owner-only temporary file travels across exec via its fd.
        # It contains our own pickle, never client-supplied serialized objects.
        try:
            with tempfile.TemporaryFile(mode='w+b') as handoff:
                pickle.dump(state, handoff)
                handoff.flush()
                handoff.seek(0)
                os.set_inheritable(handoff.fileno(), True)
                environment = {**os.environ, 'PGC_ACP_RESTART_FD': str(handoff.fileno())}
                self.writer.flush()
                sys.stderr.flush()
                os.execve(sys.executable, [
                    sys.executable, str(Path(pgc.__file__).resolve()),
                    'acp', '--cdp-url', self.cdp_url,
                ], environment)
        except Exception:
            # Reattach with the still-loaded code if the handoff or exec failed.
            self.restore_snapshot(state)
            self.restarting.clear()
            self.worker = None
            self.ensure_worker()
            raise

    def send(self, message: dict[str, Any]) -> None:
        frame = json.dumps({'jsonrpc': '2.0', **message}, ensure_ascii=False) + '\n'
        with self.write_lock:
            try:
                self.writer.write(frame)
                self.writer.flush()
            except (OSError, ValueError) as exc:
                if self.protocol_log is not None:
                    self.protocol_log.record('outbound', message, frame_bytes=len(frame.encode('utf-8')),
                                             write_error=type(exc).__name__)
                raise
            if self.protocol_log is not None:
                self.protocol_log.record('outbound', message, frame_bytes=len(frame.encode('utf-8')))

    def respond(self, request_id: int | str, result: dict[str, Any]) -> None:
        self.send({'id': request_id, 'result': result})

    def error(self, request_id: int | str | None, code: int, message: str) -> None:
        self.send({'id': request_id, 'error': {'code': code, 'message': message}})

    def update(self, session_id: str, update: dict[str, Any]) -> None:
        self.send({'method': 'session/update', 'params': {'sessionId': session_id, 'update': update}})

    def persist_session(self, session: AcpSession) -> None:
        with self.state_lock:
            self.session_store.save(
                session.session_id, session.cwd, session.routing_id,
                session.conversation_id, session.thinking_effort,
            )

    @staticmethod
    def params_object(message: dict[str, Any]) -> dict[str, Any]:
        params = message.get('params', {})
        if not isinstance(params, dict):
            raise ValueError('params must be an object')
        return params

    @staticmethod
    def prompt_content(prompt: Any) -> tuple[str, tuple[ImageAttachment, ...]]:
        if not isinstance(prompt, list) or not prompt:
            raise ValueError('prompt must contain at least one text or image block')
        fragments = []
        images = []
        total_bytes = 0
        for block in prompt:
            if not isinstance(block, dict):
                raise ValueError('prompt blocks must be objects')
            if block.get('type') == 'text':
                if not isinstance(block.get('text'), str):
                    raise ValueError('text prompt blocks require a text string')
                fragments.append(block['text'])
            elif block.get('type') == 'image':
                mime_type, data = block.get('mimeType'), block.get('data')
                if not isinstance(mime_type, str) or mime_type not in IMAGE_MIME_TYPES.values():
                    raise ValueError('image prompt blocks require a PNG, JPEG, GIF, or WebP mimeType')
                if not isinstance(data, str):
                    raise ValueError('image prompt blocks require base64 data')
                if len(data) > 4 * ((MAX_IMAGE_BYTES + 2) // 3):
                    raise ValueError('image prompt block exceeds 20 MiB')
                try:
                    decoded = base64.b64decode(data, validate=True)
                except (ValueError, binascii.Error):
                    raise ValueError('image prompt block contains invalid base64 data') from None
                total_bytes += len(decoded)
                if total_bytes > MAX_IMAGE_BATCH_BYTES:
                    raise ValueError('total image attachment size exceeds 40 MiB')
                extension = next(ext for ext, mime in IMAGE_MIME_TYPES.items() if mime == mime_type)
                images.append(image_attachment_from_bytes(
                    f'acp-image-{len(images) + 1}{extension}', mime_type, decoded,
                ))
            else:
                raise ValueError('PGC ACP supports text and image prompt blocks only')
        return '\n'.join(fragments), tuple(images)

    def handle(self, message: Any) -> None:
        if not isinstance(message, dict) or message.get('jsonrpc') != '2.0' or not isinstance(message.get('method'), str):
            self.error(message.get('id') if isinstance(message, dict) else None, -32600, 'Invalid JSON-RPC request')
            return
        method, request_id = message['method'], message.get('id')
        is_request = 'id' in message
        if is_request and (isinstance(request_id, bool) or not isinstance(request_id, (str, int))):
            self.error(None, -32600, 'Invalid request ID')
            return
        try:
            params = self.params_object(message)
            if method == 'initialize':
                if not is_request:
                    return
                version = params.get('protocolVersion')
                if not isinstance(version, int) or isinstance(version, bool):
                    raise ValueError('protocolVersion must be an integer')
                if version < 1:
                    self.error(request_id, -32022, 'Unsupported protocol version')
                    return
                self.initialized = True
                self.respond(request_id, {
                    'protocolVersion': 1,
                    'agentCapabilities': {
                        'sessionCapabilities': {'close': {}, 'resume': {}},
                        'promptCapabilities': {'image': True},
                    },
                    'agentInfo': {'name': 'poor-girls-codex', 'title': "Poor Girl's Codex", 'version': '1.0.13' if self.grok_compat else '0.1.0'},
                    'authMethods': [],
                    '_meta': {
                        'steering': {'supported': True},
                        'pgc/steering': {'method': '_pgc/steer', 'interruptsTools': False},
                        'pgc/queue_status': {'method': '_pgc/queue_status'},
                        **({'modelState': grok_compat_models()} if self.grok_compat else {}),
                    },
                })
                return
            if not self.initialized:
                self.error(request_id if is_request else None, -32600, 'Initialize first')
                return
            if self.grok_compat == 'probe':
                # The bare agent/stdio command is for metadata discovery only.
                # Never launch tools under a mode that implies approval gates.
                if is_request:
                    self.error(request_id, -32000, 'PGC requires T3 Full access mode for sessions')
                return
            if method == 'session/new':
                if not is_request:
                    return
                cwd = params.get('cwd')
                if not isinstance(cwd, str) or not os.path.isabs(cwd) or not Path(cwd).is_dir():
                    raise ValueError('cwd must be an existing absolute directory')
                if not isinstance(params.get('mcpServers', []), list):
                    raise ValueError('mcpServers must be an array')
                session_id = 'pgc-' + secrets.token_hex(12)
                session = AcpSession(self, session_id, str(Path(cwd).resolve()))
                self.persist_session(session)
                self.sessions[session_id] = session
                self.respond(request_id, {
                    'sessionId': session_id, 'configOptions': session.config_options(),
                    **({'models': grok_compat_models(session.thinking_effort)} if self.grok_compat else {}),
                })
                return
            if method == 'session/resume':
                if not is_request:
                    return
                session_id = params.get('sessionId')
                if not isinstance(session_id, str):
                    raise ValueError('sessionId must be a string')
                cwd = params.get('cwd')
                if not isinstance(cwd, str) or not os.path.isabs(cwd) or not Path(cwd).is_dir():
                    raise ValueError('cwd must be an existing absolute directory')
                if not isinstance(params.get('mcpServers', []), list):
                    raise ValueError('mcpServers must be an array')
                resolved_cwd = str(Path(cwd).resolve())
                session = self.sessions.get(session_id)
                if session is None:
                    record = self.session_store.load(session_id)
                    if record is None:
                        raise ValueError(
                            'Cannot resume unknown ACP sessionId (sessions created before '
                            'persistent restoration was implemented cannot be reconstructed automatically)'
                        )
                    if record['cwd'] != resolved_cwd:
                        raise ValueError('ACP session workspace does not match its original cwd')
                    session = AcpSession(
                        self, session_id, resolved_cwd,
                        routing_id=record['routingId'],
                        conversation_id=record['conversationId'],
                        thinking_effort=record['thinkingEffort'],
                    )
                    self.sessions[session_id] = session
                if session.cwd != resolved_cwd or session.closing:
                    raise ValueError('ACP session workspace mismatch or session is closing')
                self.respond(request_id, {
                    'configOptions': session.config_options(),
                    **({'models': grok_compat_models(session.thinking_effort)} if self.grok_compat else {}),
                })
                return
            if method in ('session/set_model', 'session/unstable_set_model') and self.grok_compat:
                if not is_request:
                    return
                session = self.get_session(params)
                if session.closing:
                    self.error(request_id, -32000, 'This session is closing')
                    return
                if params.get('modelId') != _GROK_COMPAT_MODEL_ID:
                    raise ValueError('PGC supports only its existing ChatGPT browser backend')
                meta = params.get('_meta', {})
                if not isinstance(meta, dict):
                    raise ValueError('_meta must be an object')
                effort = meta.get('reasoningEffort')
                if effort is not None:
                    if not isinstance(effort, str) or effort not in ACP_THINKING_EFFORTS:
                        raise ValueError('Thinking Effort must be none, instant, medium, or high')
                    with self.state_lock:
                        session.thinking_effort = effort
                        self.persist_session(session)
                self.respond(request_id, {})
                return
            if method == 'session/set_config_option':
                if not is_request:
                    return
                session = self.get_session(params)
                if session.closing:
                    self.error(request_id, -32000, 'This session is closing')
                    return
                if params.get('configId') != 'thinking_effort':
                    raise ValueError('Unknown configId')
                value = params.get('value')
                if not isinstance(value, str) or value not in ACP_THINKING_EFFORTS:
                    raise ValueError('Thinking Effort must be none, instant, medium, or high')
                with self.state_lock:
                    session.thinking_effort = value
                    self.persist_session(session)
                self.respond(request_id, {'configOptions': session.config_options()})
                return
            if method == '_pgc/queue_status':
                if is_request:
                    session = self.get_session(params)
                    self.respond(request_id, self.queue_status.snapshot(session.routing_id))
                return
            if method == 'session/prompt':
                if not is_request:
                    return
                session = self.get_session(params)
                if session.closing:
                    self.error(request_id, -32000, 'This session is closing')
                    return
                prompt, images = self.prompt_content(params.get('prompt'))
                with self.state_lock:
                    if session.next_turn is not None or (session.turn is not None and not session.turn.cancelled):
                        self.error(request_id, -32000, 'A prompt is already running in this session')
                        return
                    turn = Turn(request_id, prompt, images=images, started=False)
                    if session.turn is None:
                        session.turn = turn
                    else:
                        session.next_turn = turn
                    self.jobs.put(('prompt', session.session_id))
                self.ensure_worker()
                return
            if method in ('_session/steering', '_pgc/steer', '_x.ai/interject'):
                if not is_request:
                    return
                session = self.get_session(params)
                idle_prompt_required = False
                if method == '_session/steering':
                    meta = params.get('_meta')
                    if meta is not None:
                        if not isinstance(meta, dict):
                            raise ValueError('_meta must be an object or null')
                        steering = meta.get('steering', {})
                        if not isinstance(steering, dict):
                            raise ValueError('_meta.steering must be an object')
                        if 'idleBehavior' in steering:
                            if steering['idleBehavior'] != 'promptRequired':
                                raise ValueError('idleBehavior must be promptRequired')
                            idle_prompt_required = True
                if method == '_x.ai/interject':
                    # Existing T3 Grok native steering: text plus optional ACP
                    # content blocks. Feed the same additive queue as PGC ACP.
                    text = params.get('text')
                    content = params.get('content', [])
                    if not isinstance(text, str) or not isinstance(content, list):
                        raise ValueError('interject requires text and optional content array')
                    blocks = ([{'type': 'text', 'text': text}] if text else []) + content
                else:
                    blocks = params.get('prompt')
                prompt, images = self.prompt_content(blocks)
                # T3's Grok adapter validates the decoded RPC result against
                # {result: {status: 'queued'}}. A bare status is treated as a
                # failure and retried with fresh request IDs, duplicating input.
                acknowledgment = {'status': 'queued'}
                if method == '_x.ai/interject':
                    acknowledgment = {'result': acknowledgment}
                elif method == '_session/steering':
                    acknowledgment = {'outcome': 'injected'}
                with self.state_lock:
                    turn = session.turn
                    if (not session.closing and turn is not None and not turn.cancelled
                            and request_id in turn.steering_request_ids):
                        # A retransmitted RPC is not another user instruction.
                        self.respond(request_id, acknowledgment)
                    elif not session.queue_steering(prompt, images):
                        if method == '_session/steering' and idle_prompt_required and not session.closing:
                            # Do not retain input or create a prompt. The client
                            # owns the fallback and its completion response.
                            self.respond(request_id, {'outcome': 'promptRequired', 'reason': 'noRunningTurn'})
                        elif method == '_session/steering' and not session.closing:
                            self.error(request_id, -32000, 'Autonomous idle steering is not supported; use idleBehavior promptRequired')
                        else:
                            self.error(request_id, -32000, 'No active ACP turn to steer')
                    else:
                        turn.steering_request_ids.add(request_id)
                        print(f'  [acp] accepted steering request {request_id!r} via {method}', file=sys.stderr)
                        self.respond(request_id, acknowledgment)
                return
            if method == 'session/cancel':
                session = self.get_session(params)
                if session.acknowledge_cancel():
                    self.jobs.put(('cancel', session.session_id))
                return
            if method == 'session/close':
                if not is_request:
                    return
                session_id = params.get('sessionId')
                if not isinstance(session_id, str) or not session_id:
                    raise ValueError('sessionId must be a non-empty string')
                session = self.sessions.get(session_id)
                if session is None:
                    self.respond(request_id, {})
                    return
                session.close_request_ids.append(request_id)
                if session.closing:
                    return
                session.closing = True
                with self.state_lock:
                    if session.next_turn is not None:
                        session.acknowledge_cancel()
                    if session.turn is not None:
                        session.turn.cancelled = True
                if session.web is None and session.turn is None:
                    self.finish_close(session, None)
                else:
                    self.jobs.put(('close', session_id))
                    self.ensure_worker()
                return
            if is_request:
                self.error(request_id, -32601, f'Method not found: {method}')
        except ValueError as exc:
            if is_request:
                self.error(request_id, -32602, str(exc))
        except OSError as exc:
            if is_request:
                self.error(request_id, -32000, f'ACP session persistence failed: {exc}')

    def get_session(self, params: dict[str, Any]) -> AcpSession:
        session_id = params.get('sessionId')
        if not isinstance(session_id, str) or session_id not in self.sessions:
            raise ValueError('Unknown sessionId')
        return self.sessions[session_id]

    def finish_close(self, session: AcpSession, interface: ChatGPTWeb | None) -> None:
        if session.has_outstanding_tools():
            return
        session.cancel(interface)
        try:
            session.close_owned_tabs()
        except Exception as exc:
            for request_id in session.close_request_ids:
                self.error(request_id, -32000, str(exc))
            session.close_request_ids.clear()
            session.closing = False
            return
        self.sessions.pop(session.session_id, None)
        self.queue_status.forget(session.routing_id)
        for request_id in session.close_request_ids:
            self.respond(request_id, {})
        session.close_request_ids.clear()

    def ensure_worker(self) -> None:
        if self.worker is None:
            self.worker = threading.Thread(target=self.worker_loop, name='pgc-acp-browser', daemon=True)
            self.worker.start()

    def ensure_browser_connection(self, interface: ChatGPTWeb) -> None:
        # Use the same transport object: existing watcher callbacks and async
        # tool closures capture it. A new CDP connection invalidates every old
        # Playwright page, even those belonging to other ACP sessions.
        is_connected = getattr(interface, 'is_connected', None)
        if not callable(is_connected) or is_connected() is not False:
            return
        for session in list(self.sessions.values()):
            for web in session.owned_webs():
                web.page = None
                web.cdp_session = None
        interface.close()
        interface.connect()

    @staticmethod
    def invalidate_closed_root(session: AcpSession, exc: Exception) -> None:
        # A page can close between the liveness check and a Locator operation.
        # Do not retry a prompt whose Send click may already have succeeded.
        if (session.web is not None and
                'Target page, context or browser has been closed' in str(exc)):
            session.web.page = None
            session.web.cdp_session = None

    def start_session_turn(self, session: AcpSession, interface: ChatGPTWeb, turn: Turn) -> None:
        first_start = session.web is None
        try:
            self.ensure_browser_connection(interface)
            session.recover_browser_pages(interface)
            self.in_workspace(session, lambda: session.start(interface))
        except Exception as exc:
            self.invalidate_closed_root(session, exc)
            if session.turn is not turn:
                return
            if turn.cancelled or session.closing or self.stopping.is_set():
                if isinstance(exc, ChatGPTPageError) and exc.startup is not None:
                    session.startup_page = exc.startup
                session.cancel(interface)
                session.discard_startup_page()
                return
            if isinstance(exc, ChatGPTPageError) and exc.is_temporary_limit:
                session.defer_temporary_limit(exc, startup=True)
                return
            if first_start and session.web is not None:
                try:
                    session.close_owned_tabs()
                except Exception as cleanup_exc:
                    print(f'  [acp] failed-start cleanup error: {cleanup_exc}', file=sys.stderr)
            session.discard_startup_page()
            session.finish_turn(turn, error=str(exc) if isinstance(exc, ChatGPTPageError)
                                else f'ChatGPT browser: {exc}')

    def worker_loop(self) -> None:
        interface: ChatGPTWeb | None = None
        try:
            if any(s.restart_webs is not None for s in list(self.sessions.values())):
                interface = self.interface_factory(self.cdp_url)
                try:
                    interface.connect()
                    for session in list(self.sessions.values()):
                        if session.restart_webs is not None:
                            session.restore_browser(interface)
                except Exception as exc:
                    # Fail outstanding requests explicitly instead of replaying
                    # side-effectful tools or submitting the user prompt twice.
                    with self.state_lock:
                        for session in list(self.sessions.values()):
                            for turn in (session.turn, session.next_turn):
                                if turn is not None and not turn.cancellation_reported:
                                    self.error(turn.request_id, -32000, f'ACP restart reconnect: {exc}')
                            session.turn = session.next_turn = None
                    print(f'  [acp] restart reconnect failed: {exc}', file=sys.stderr)
            while not self.stopping.is_set():
                self.drain_browser_calls()
                for session in list(self.sessions.values()):
                    if session.async_batches:
                        session.drain_tool_results()
                if self.restart_ready():
                    self.restarting.set()
                    break
                try:
                    action, session_id = self.jobs.get(timeout=0.15)
                except queue.Empty:
                    action, session_id = '', ''
                if action:
                    session = self.sessions.get(session_id)
                    if session is not None:
                        if action == 'cancel':
                            session.cancel(interface)
                        elif action == 'close':
                            self.finish_close(session, interface)
                        elif action == 'prompt' and not session.closing:
                            # Cancel jobs are FIFO, but a prompt can have been
                            # queued before cancellation reached the worker.
                            if session.turn is not None and session.turn.cancelled:
                                session.cancel(interface)
                                if session.turn is not None:
                                    continue
                            with self.state_lock:
                                if session.turn is None and session.next_turn is not None:
                                    session.turn, session.next_turn = session.next_turn, None
                                turn = session.turn
                                if turn is None or turn.cancelled or turn.started:
                                    continue
                                turn.started = True
                            try:
                                if interface is None:
                                    candidate = self.interface_factory(self.cdp_url)
                                    candidate.connect()
                                    interface = candidate
                            except Exception as exc:
                                session.finish_turn(turn, error=f'ChatGPT browser: {exc}')
                                continue
                            self.start_session_turn(session, interface, turn)
                if interface is None:
                    continue
                for session in list(self.sessions.values()):
                    if session.closing or session.turn is None:
                        continue
                    if session.turn.cancelled:
                        session.cancel(interface)
                        continue
                    if not session.turn.started:
                        continue
                    try:
                        turn = session.turn
                        if (turn.temporary_limit_retry_at is not None
                                and time.monotonic() >= turn.temporary_limit_retry_at
                                and session.startup_page is None):
                            try:
                                self.ensure_browser_connection(interface)
                            except Exception as exc:
                                session.log_temporary_limit(turn, 'retry_result', outcome='reconnect_error',
                                                            error_type=type(exc).__name__)
                                session.schedule_temporary_limit_retry(turn)
                                print(f'  [acp:{session.session_id}] temporary-limit reconnect warning: {exc}',
                                      file=sys.stderr, flush=True)
                                continue
                        if not session.temporary_limit_ready(interface):
                            continue
                        if turn.startup_pending:
                            self.start_session_turn(session, interface, turn)
                            continue
                        if session.watcher is None:
                            continue
                        try:
                            self.ensure_browser_connection(interface)
                            session.recover_browser_pages(interface)
                        except ChatGPTPageError:
                            raise
                        except Exception as exc:
                            # Preserve claims and completed tool results. A later
                            # explicit prompt can try to reattach again. Do not
                            # loop forever on a disconnected CDP transport.
                            if not session.has_outstanding_tools() and session.turn is not None:
                                if session.web is not None:
                                    session.web.pending_responses = [
                                        response for response in session.web.pending_responses
                                        if not response.is_steering
                                    ]
                                session.finish_turn(session.turn, error=f'ChatGPT browser recovery: {exc}')
                            continue
                        # A blocked page cannot safely be scanned or receive
                        # tool results. Keep the ACP request and all queues.
                        if session.web is not None:
                            interface.raise_for_page_error(session.web.page)
                        session.clear_temporary_limit()
                        session.sync_thinking_effort()
                        if session.recover_completion(interface):
                            continue
                        def step() -> None:
                            session.observe_stream(interface)
                            if not session.watcher_aborted():
                                session.watcher.step()
                            if not session.watcher_aborted():
                                session.check_completion(interface)
                        self.in_workspace(session, step)
                    except ChatGPTPageError as exc:
                        if exc.is_temporary_limit and session.turn is not None:
                            session.defer_temporary_limit(exc, startup=session.turn.startup_pending)
                            continue
                        if not session.has_outstanding_tools() and session.turn is not None:
                            if session.web is not None:
                                session.web.pending_responses = [
                                    response for response in session.web.pending_responses
                                    if not response.is_steering
                                ]
                            session.finish_turn(session.turn, error=str(exc))
                    except Exception as exc:
                        self.invalidate_closed_root(session, exc)
                        print(f'  [acp:{session.session_id}] watcher error: {exc}', file=sys.stderr)
                        # Retain the active turn: transient browser errors may recover.
        finally:
            if interface is not None:
                try:
                    if not self.restarting.is_set():
                        for session in list(self.sessions.values()):
                            try:
                                session.close_owned_tabs()
                            except Exception as exc:
                                print(f'  [acp:{session.session_id}] shutdown cleanup error: {exc}', file=sys.stderr)
                finally:
                    interface.close()

    @staticmethod
    def in_workspace(session: AcpSession, operation: Callable[[], Any]) -> Any:
        original = os.getcwd()
        try:
            os.chdir(session.cwd)
            return operation()
        finally:
            os.chdir(original)

    def serve(self, reader: TextIO) -> None:
        """Read without TextIO read-ahead so exec cannot lose queued ACP input."""
        input_fd = reader.fileno()
        search_from = 0
        try:
            while not self.stopping.is_set():
                if self.restarting.is_set():
                    self.worker.join()
                    try:
                        self.exec_restart()
                    except Exception as exc:
                        print(f'  [acp] restart failed; continuing with loaded code: {exc}', file=sys.stderr)
                    search_from = 0
                    continue
                newline = self.input_buffer.find(b'\n', search_from)
                if newline >= 0:
                    line = self.input_buffer[:newline]
                    del self.input_buffer[:newline + 1]
                    search_from = 0
                else:
                    search_from = len(self.input_buffer)
                    ready, _, _ = select.select([input_fd], [], [], 0.15)
                    if not ready:
                        continue
                    chunk = os.read(input_fd, 65536)
                    if chunk:
                        self.input_buffer.extend(chunk)
                        continue
                    if not self.input_buffer:
                        break
                    line, self.input_buffer = self.input_buffer, bytearray()
                if not line.strip():
                    continue
                try:
                    message = json.loads(line)
                except (UnicodeDecodeError, json.JSONDecodeError):
                    self.error(None, -32700, 'Parse error')
                    continue
                if self.protocol_log is not None:
                    self.protocol_log.record('inbound', message, frame_bytes=len(line) + 1)
                self.handle(message)
        finally:
            self.stopping.set()
            if self.worker is not None:
                self.worker.join(timeout=10)
            self.tool_executor.shutdown(wait=False, cancel_futures=True)


def serve_stdio(*, cdp_url: str = DEFAULT_CDP_URL) -> None:
    # The watcher and tool executor use ordinary print() for diagnostic output.
    # Keep an untouched handle for JSON-RPC and redirect all other output.
    wire = sys.stdout
    sys.stdout = sys.stderr
    previous_sigterm = signal.getsignal(signal.SIGTERM)

    def stop_on_sigterm(_signum: int, _frame: Any) -> None:
        # Raise on the main thread, unwinding serve() through its cleanup block.
        raise SystemExit(0)

    signal.signal(signal.SIGTERM, stop_on_sigterm)
    protocol_log = None
    try:
        try:
            protocol_log = AcpProtocolLog(default_protocol_log_path())
        except (OSError, ValueError) as exc:
            print(f'  [acp] protocol log unavailable: {type(exc).__name__}', file=sys.stderr)
        server = AcpServer(writer=wire, cdp_url=cdp_url,
                           grok_compat=os.environ.get('PGC_GROK_COMPAT'), protocol_log=protocol_log)
        restart_fd = os.environ.pop('PGC_ACP_RESTART_FD', None)
        if restart_fd is not None:
            with os.fdopen(int(restart_fd), 'rb') as handoff:
                server.restore_snapshot(pickle.load(handoff))
            server.ensure_worker()
        server.serve(sys.stdin)
    finally:
        if protocol_log is not None:
            protocol_log.close()
        signal.signal(signal.SIGTERM, previous_sigterm)


if __name__ == '__main__':
    serve_stdio()
