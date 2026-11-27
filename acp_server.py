"""ACP v1 stdio adapter for the ChatGPT-browser Poor Girl's Codex harness.

ACP owns the client-facing turn; the existing browser watcher owns model-facing
execution. All Playwright operations run on one worker thread. stdout is reserved
exclusively for newline-delimited JSON-RPC; diagnostics go to stderr.
"""
from __future__ import annotations

import base64
import binascii
import json
import os
import pickle
import queue
import secrets
import select
import signal
import sys
import tempfile
import threading
import time
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Callable, TextIO

import poor_girls_codex as pgc
from acp_session_store import AcpSessionStore
from acp_tool_display import acp_content, display_input, display_name, display_output, display_title
from chatgpt_web import (
    ChatGPTWeb, DEFAULT_CDP_URL, DEFAULT_SETTLE_SECONDS, THINKING_EFFORTS,
    IMAGE_MIME_TYPES, MAX_IMAGE_BYTES, MAX_IMAGE_BATCH_BYTES, ImageAttachment,
    WebSession, WebSessionWatcher, image_attachment_from_bytes, raw_assistant_markdown,
)


_PULL_REQUEST_LINKING_OPEN = {'<pull_request_linking>', r'\<pull_request_linking>'}
_PULL_REQUEST_LINKING_CLOSE = {'</pull_request_linking>', r'\</pull_request_linking>'}
_TRANSCRIPT_CHECK_INTERVAL = 15.0
_TRANSCRIPT_REQUEST_TIMEOUT_MS = 5_000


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
    stream_disabled: bool = False
    # A single ACP turn can contain several assistant messages separated by tools.
    # These cursors are per message, never a turn-wide prohibition on streaming.
    streamed_snapshot_blocks: list[dict[str, str]] = field(default_factory=list)
    streamed_observed_text: str = ''
    streamed_user_id: str | None = None
    finished_stream_message_ids: set[str] = field(default_factory=set)
    images: tuple[ImageAttachment, ...] = ()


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
        self.web: WebSession | None = None
        self.watcher: WebSessionWatcher | None = None
        self.tool_counter = 0
        self.closing = False
        self.close_request_ids: list[int | str] = []
        self.thinking_effort = thinking_effort
        self.restart_webs: list[WebSession] | None = None

    def config_options(self) -> list[dict[str, Any]]:
        return [{
            'id': 'thinking_effort', 'name': 'Thinking Effort',
            'category': 'thought_level', 'type': 'select',
            'description': 'ChatGPT thinking effort. Changes apply to the next browser submission.',
            'currentValue': self.thinking_effort,
            'options': [{'value': value, 'name': name} for value, name in THINKING_EFFORTS.items()],
        }]

    def sync_thinking_effort(self) -> None:
        # Called on the browser worker, including before tool-result delivery.
        # In-flight generations keep their effort; the next submission uses
        # the latest selection, including in this session's subagent tabs.
        if self.web is not None:
            self.web.thinking_effort = self.thinking_effort
        if self.watcher is not None:
            for web in self.watcher.sessions.values():
                web.thinking_effort = self.thinking_effort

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
            + '- restart {} - reload PGC in place after its tool result is acknowledged; '
            + 'the ACP connection and active task continue. Use as a standalone call.\n'
            + '\nWeb session routing:\n'
            + f'Every executable Poor Girl\'s Codex request MUST include the exact top-level field "session": "{self.routing_id}". '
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

    def _emit_markdown(self, markdown: str) -> None:
        turn = self.turn
        if turn is None or not markdown:
            return
        delta = ('\n\n' if turn.streamed_markdown else '') + markdown
        self.server.update(self.session_id, {
            'sessionUpdate': 'agent_message_chunk',
            'content': {'type': 'text', 'text': delta},
        })
        turn.streamed_markdown += delta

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
            or web.pending_responses or web.retire_requested):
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

    def finish_dom_response(self, interface: ChatGPTWeb, web: WebSession,
                            text: str, message_id: str | None, *,
                            from_transcript: bool = False) -> None:
        """Finalize verified terminal prose, even after intermediate messages."""
        turn = self.turn
        if turn is None or turn.cancelled:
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
                self._emit_markdown(fallback)
            else:
                # Preserve already emitted blocks; append only the missing tail
                # when a full final Markdown reconstruction has the same prefix.
                prefix = '\n\n'.join(turn.streamed_blocks)
                if prefix and fallback.startswith(prefix):
                    suffix = fallback[len(prefix):]
                    if suffix:
                        self.server.update(self.session_id, {
                            'sessionUpdate': 'agent_message_chunk',
                            'content': {'type': 'text', 'text': suffix},
                        })
                        turn.streamed_markdown += suffix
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
                payload = interface.fetch_conversation_payload(web.conversation_id)
                original_md = raw_assistant_markdown(payload, message_id)
                if original_md is not None:
                    final_markdown = html_to_markdown(final_html)
                    discrepancy = difference_percent(original_md, final_markdown)
                    if discrepancy:
                        test_file = save_markdown_regression(original_md, final_markdown, final_html)
                        self.server.update(self.session_id, {
                            'sessionUpdate': 'agent_message_chunk',
                            'content': {'type': 'text', 'text': (
                                f'\n\n({discrepancy:g}% of Markdown reconstructed differently. '
                                f'See [unit test file]({test_file}) to investigate.)')},
                        })
            except Exception as exc:
                print(f'  [acp] optional Markdown diagnostic failed: {exc}', file=sys.stderr)
        self.server.respond(turn.request_id, {'stopReason': 'end_turn'})
        self.turn = None

    def tool_request(self, request: Any, **kwargs: Any) -> Any:
        calls, _, _, _ = pgc.request_calls(request)
        tool_metadata: list[dict[str, str]] = []
        for index, call in enumerate(calls):
            self.tool_counter += 1
            name = call.get('tool', '?') if isinstance(call, dict) else '?'
            kind = {'read': 'read', 'find': 'search', 'tree': 'search',
                    'edit': 'edit', 'write': 'edit', 'run': 'execute'}.get(name, 'other')
            details = call if isinstance(call, dict) else {'tool': str(name)}
            metadata = {
                'toolCallId': f'{self.routing_id}-{self.tool_counter}',
                'name': display_name(details), 'title': display_title(details, index), 'kind': kind,
            }
            tool_metadata.append(metadata)
            self.server.update(self.session_id, {
                'sessionUpdate': 'tool_call', **metadata, 'status': 'in_progress',
                'rawInput': display_input(details),
            })
        try:
            result = pgc.execute_web_session_request(request, self.routing_id, **kwargs)
        except Exception as exc:
            for metadata in tool_metadata:
                self.server.update(self.session_id, {
                    'sessionUpdate': 'tool_call_update', **metadata,
                    'status': 'failed', 'content': acp_content(f'Execution failed: {exc}'),
                })
            raise
        results = result if isinstance(result, list) else [result]
        for index, metadata in enumerate(tool_metadata):
            item = results[index] if index < len(results) and isinstance(results[index], dict) else {
                'ok': False, 'error': 'Skipped or missing tool result',
            }
            command_failed = calls[index].get('tool') == 'run' and item.get('exit_code', 0) != 0
            success = item.get('ok') is True and not command_failed
            name = calls[index].get('tool', '?')
            self.server.update(self.session_id, {
                'sessionUpdate': 'tool_call_update', **metadata,
                'status': 'completed' if success else 'failed',
                'content': acp_content(display_output(name, item)),
                'rawOutput': item,
            })
        return result

    def ensure_watcher(self, interface: ChatGPTWeb) -> None:
        if self.watcher is None:
            self.watcher = WebSessionWatcher(
                interface, validate_request=self.validate, execute_request=self.tool_request,
                fenced_result=pgc.fenced_result,
                too_long_fallback=pgc.too_long_fallback_for_request,
                root_session_id=self.routing_id,
                bootstrap_prompt_for_session=pgc.subagent_web_bootstrap_prompt,
                on_root_terminal=lambda web, text: self.complete_from_watcher(interface, web, text),
                managed_only=True,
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

    def notify_login_required(self, message: str) -> None:
        self.server.update(self.session_id, {
            'sessionUpdate': 'agent_message_chunk',
            'content': {'type': 'text', 'text': message + '\n\n'},
        })

    def start(self, interface: ChatGPTWeb) -> None:
        assert self.turn is not None
        self.sync_thinking_effort()
        browser_prompt = strip_pull_request_linking(self.turn.prompt)
        self.ensure_watcher(interface)

        def should_abort() -> bool:
            return (
                self.server.stopping.is_set() or self.closing
                or self.turn is None or self.turn.cancelled
            )

        if self.web is None and self.conversation_id is not None:
            # Reattach to the original conversation after the ACP subprocess
            # exits. Never replace a known conversation with an empty one.
            web = interface.open_conversation(
                self.conversation_id, should_abort=should_abort,
                on_login_required=self.notify_login_required,
            )
            if web.conversation_id != self.conversation_id:
                try:
                    web.page.close()
                finally:
                    raise RuntimeError(
                        'Reopened ChatGPT conversation does not match the persisted ACP session'
                    )
            web.thinking_effort = self.thinking_effort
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
                thinking_effort=self.thinking_effort,
                images=self.turn.images,
                should_abort=should_abort,
                on_login_required=self.notify_login_required,
            )
            self.web = web
            self.conversation_id = web.conversation_id
            self.server.persist_session(self)
            self.watcher.sessions[web.conversation_id] = web
            self.watcher.bind_routing_session(web, self.routing_id)
            self.watcher.note_forward_progress(web, time.monotonic())
        else:
            if interface.is_generating(self.web):
                raise RuntimeError('ChatGPT is still generating the previous response')
            latest = interface.latest_user_message(self.web)
            self.turn.previous_user_id = latest[0] if latest else None
            self.web.terminal_expectation = None
            if self.turn.images:
                interface.submit(self.web, browser_prompt, images=self.turn.images)
            else:
                interface.submit(self.web, browser_prompt)
            self.watcher.note_forward_progress(self.web, time.monotonic())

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
        self.server.respond(turn.request_id, {'stopReason': 'end_turn'})
        self.turn = None

    def complete_from_watcher(self, interface: ChatGPTWeb, web: WebSession, text: str) -> None:
        """Finish an already validated terminal response using only its DOM."""
        if self.turn is None or self.web is not web:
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

    def recover_completion(self, interface: ChatGPTWeb) -> bool:
        """Close stalled tool turns using ChatGPT's persisted completion state."""
        turn, web = self.turn, self.web
        if (turn is None or turn.cancelled or web is None or web.terminal_expectation is None
                or web.pending_responses or web.retire_requested or web.stall_started_at is None):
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
            return False
        text, message_id = result
        self.finish_dom_response(interface, web, text, message_id, from_transcript=True)
        web.terminal_expectation = None
        WebSessionWatcher.note_terminal_response(web)
        return True

    def check_completion(self, interface: ChatGPTWeb) -> None:
        turn, web = self.turn, self.web
        if turn is None or web is None:
            return
        self.refresh_turn_user_id(interface)
        if turn.user_id is None or interface.is_generating(web) is True:
            turn.completion_candidate = None
            return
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

    def cancel(self, interface: ChatGPTWeb | None) -> None:
        turn = self.turn
        if turn is None:
            return
        turn.cancelled = True
        if interface is not None and self.web is not None:
            try:
                button = interface.stop_button(self.web.page)
                if button.count() and button.last.is_visible():
                    button.last.evaluate('element => element.click()')
            except Exception as exc:
                print(f'  [acp] unable to stop ChatGPT generation: {exc}', file=sys.stderr)
            self.web.pending_responses.clear()
            self.web.last_submitted_responses.clear()
            self.web.terminal_expectation = None
        self.server.respond(turn.request_id, {'stopReason': 'cancelled'})
        self.turn = None

    def close_owned_tabs(self) -> None:
        """Close only pages created for this ACP session, on the Playwright thread.

        Do not close a page that the user navigated away from its original
        ChatGPT conversation. Do not touch other browser pages or contexts.
        """
        owned = list(self.watcher.sessions.values()) if self.watcher is not None else []
        if self.web is not None:
            owned.append(self.web)
        seen_pages: set[int] = set()
        failures: list[str] = []
        for web in owned:
            page = web.page
            if id(page) in seen_pages:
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
    ) -> None:
        self.writer = writer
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
        self.input_buffer = bytearray()

    def restart_ready(self) -> bool:
        """The single browser worker is between tools, with all deliveries drained."""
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
            'jobs': jobs,
        }

    def restore_snapshot(self, state: dict[str, Any]) -> None:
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
        with self.write_lock:
            self.writer.write(json.dumps({'jsonrpc': '2.0', **message}, ensure_ascii=False) + '\n')
            self.writer.flush()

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
                    'agentInfo': {'name': 'poor-girls-codex', 'title': "Poor Girl's Codex", 'version': '0.1.0'},
                    'authMethods': [],
                })
                return
            if not self.initialized:
                self.error(request_id if is_request else None, -32600, 'Initialize first')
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
                self.respond(request_id, {'sessionId': session_id, 'configOptions': session.config_options()})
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
                self.respond(request_id, {'configOptions': session.config_options()})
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
                if not isinstance(value, str) or value not in THINKING_EFFORTS:
                    raise ValueError('Thinking Effort must be instant, medium, or high')
                with self.state_lock:
                    session.thinking_effort = value
                    self.persist_session(session)
                self.respond(request_id, {'configOptions': session.config_options()})
                return
            if method == 'session/prompt':
                if not is_request:
                    return
                session = self.get_session(params)
                if session.closing:
                    self.error(request_id, -32000, 'This session is closing')
                    return
                if session.turn is not None:
                    self.error(request_id, -32000, 'A prompt is already running in this session')
                    return
                prompt, images = self.prompt_content(params.get('prompt'))
                session.turn = Turn(request_id, prompt, images=images)
                self.jobs.put(('prompt', session.session_id))
                self.ensure_worker()
                return
            if method == 'session/cancel':
                session = self.get_session(params)
                if session.turn is not None:
                    session.turn.cancelled = True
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
        for request_id in session.close_request_ids:
            self.respond(request_id, {})
        session.close_request_ids.clear()

    def ensure_worker(self) -> None:
        if self.worker is None:
            self.worker = threading.Thread(target=self.worker_loop, name='pgc-acp-browser', daemon=True)
            self.worker.start()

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
                    for session in list(self.sessions.values()):
                        if session.turn is not None:
                            self.error(session.turn.request_id, -32000, f'ACP restart reconnect: {exc}')
                            session.turn = None
                    print(f'  [acp] restart reconnect failed: {exc}', file=sys.stderr)
            while not self.stopping.is_set():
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
                        elif action == 'prompt' and session.turn is not None and not session.turn.cancelled and not session.closing:
                            first_start = session.web is None
                            try:
                                if interface is None:
                                    interface = self.interface_factory(self.cdp_url)
                                    interface.connect()
                                self.in_workspace(session, lambda: session.start(interface))
                            except Exception as exc:
                                if first_start and session.web is not None:
                                    try:
                                        session.close_owned_tabs()
                                    except Exception as cleanup_exc:
                                        print(f'  [acp] failed-start cleanup error: {cleanup_exc}', file=sys.stderr)
                                if session.turn is not None and (
                                    session.turn.cancelled or session.closing or self.stopping.is_set()
                                ):
                                    session.cancel(interface)
                                elif session.turn is not None:
                                    self.error(session.turn.request_id, -32000, f'ChatGPT browser: {exc}')
                                    session.turn = None
                if interface is None:
                    continue
                for session in list(self.sessions.values()):
                    if session.closing or session.turn is None or session.watcher is None:
                        continue
                    if session.turn.cancelled:
                        session.cancel(interface)
                        continue
                    try:
                        session.sync_thinking_effort()
                        if session.recover_completion(interface):
                            continue
                        self.in_workspace(session, lambda: (session.observe_stream(interface), session.watcher.step(), session.check_completion(interface)))
                    except Exception as exc:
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
                self.handle(message)
        finally:
            self.stopping.set()
            if self.worker is not None:
                self.worker.join(timeout=10)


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
    try:
        server = AcpServer(writer=wire, cdp_url=cdp_url)
        restart_fd = os.environ.pop('PGC_ACP_RESTART_FD', None)
        if restart_fd is not None:
            with os.fdopen(int(restart_fd), 'rb') as handoff:
                server.restore_snapshot(pickle.load(handoff))
            server.ensure_worker()
        server.serve(sys.stdin)
    finally:
        signal.signal(signal.SIGTERM, previous_sigterm)


if __name__ == '__main__':
    serve_stdio()
