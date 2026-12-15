from __future__ import annotations

import base64
import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

import acp_server as acp
from acp_session_store import AcpSessionStore
from acp_protocol_log import AcpProtocolLog
from chatgpt_web import (
    AssistantSnapshot, ChatGPTWeb, ImageAttachment, PendingResponse, TerminalExpectation, WebSession,
    WebSessionWatcher,
)


class AcpServerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.output = io.StringIO()
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.session_store = AcpSessionStore(Path(self.directory.name) / 'session-store')
        self.server = acp.AcpServer(writer=self.output, session_store=self.session_store)

    def messages(self):
        return [json.loads(line) for line in self.output.getvalue().splitlines()]

    def initialize(self):
        self.server.handle({
            'jsonrpc': '2.0', 'id': 0, 'method': 'initialize',
            'params': {'protocolVersion': 2, 'capabilities': {}, 'info': {
                'name': 't3-code', 'version': '1.0.0',
            }},
        })

    def new_session(self):
        self.initialize()
        self.server.handle({
            'jsonrpc': '2.0', 'id': 1, 'method': 'session/new',
            'params': {'cwd': self.directory.name, 'mcpServers': []},
        })
        return self.messages()[-1]['result']['sessionId']

    def test_stdio_protocol_log_records_metadata_without_payloads(self):
        log_path = Path(self.directory.name) / 'protocol.jsonl'
        env = dict(os.environ, PGC_ACP_LOG_PATH=str(log_path),
                   PGC_ACP_SESSION_DIR=str(Path(self.directory.name) / 'isolated-sessions'))
        env.pop('PGC_ACP_RESTART_FD', None)
        request = {'jsonrpc': '2.0', 'id': 7, 'method': 'initialize',
                   'params': {'protocolVersion': 1, 'clientInfo': {'name': 'PRIVATE-CLIENT-CONTENT'}}}
        proc = subprocess.run([sys.executable, str(Path(acp.__file__))],
                              input=json.dumps(request) + '\n', text=True,
                              capture_output=True, env=env, timeout=15, check=True)
        self.assertEqual(json.loads(proc.stdout)['result']['protocolVersion'], 1)
        contents = log_path.read_text()
        events = [json.loads(line) for line in contents.splitlines()]
        self.assertEqual([e['direction'] for e in events], ['inbound', 'outbound'])
        self.assertEqual(events[0]['method'], 'initialize')
        self.assertEqual(events[1]['protocolVersion'], 1)
        self.assertNotIn('PRIVATE-CLIENT-CONTENT', contents)
        self.assertEqual(log_path.stat().st_mode & 0o777, 0o600)
        logger = AcpProtocolLog(log_path)
        self.addCleanup(logger.close)
        self.server.protocol_log = logger
        self.server.update('session-1', {'sessionUpdate': 'agent_message_chunk',
                           'content': {'type': 'text', 'text': 'PRIVATE-ASSISTANT-CONTENT'}})
        self.server.respond(9, {'stopReason': 'end_turn'})
        contents = log_path.read_text()
        events = [json.loads(line) for line in contents.splitlines()]
        self.assertEqual(events[-2]['sessionUpdate'], 'agent_message_chunk')
        self.assertEqual(events[-1]['stopReason'], 'end_turn')
        self.assertNotIn('PRIVATE-ASSISTANT-CONTENT', contents)

    def test_negotiates_v1_from_v2_and_allocates_without_browser(self):
        session_id = self.new_session()
        messages = self.messages()
        self.assertEqual(messages[0]['result']['protocolVersion'], 1)
        self.assertEqual(messages[0]['result']['agentCapabilities'], {
            'sessionCapabilities': {'close': {}, 'resume': {}},
            'promptCapabilities': {'image': True},
        })
        self.assertEqual(messages[1]['result']['sessionId'], session_id)
        self.assertEqual(self.server.sessions[session_id].cwd, str(Path(self.directory.name).resolve()))
        self.assertIsNone(self.server.worker)

    def test_grok_compat_model_discovery_and_effort(self):
        self.server.grok_compat = 'full-access'
        session_id = self.new_session()
        initial, created = self.messages()[:2]
        models = initial['result']['_meta']['modelState']
        self.assertEqual(models, created['result']['models'])
        self.assertEqual(models['currentModelId'], 'pgc-chatgpt')
        model = models['availableModels'][0]
        self.assertEqual([item['value'] for item in model['_meta']['reasoningEfforts']], ['none', 'instant', 'medium', 'high'])
        self.assertEqual(initial['result']['agentInfo']['name'], 'poor-girls-codex')
        self.assertEqual(initial['result']['authMethods'], [])
        self.server.handle({'jsonrpc': '2.0', 'id': 2, 'method': 'session/unstable_set_model', 'params': {
            'sessionId': session_id, 'modelId': 'pgc-chatgpt', '_meta': {'reasoningEffort': 'medium'},
        }})
        self.assertEqual(self.messages()[-1]['result'], {})
        self.assertEqual(self.server.sessions[session_id].thinking_effort, 'medium')
        self.server.handle({'jsonrpc': '2.0', 'id': 3, 'method': 'session/set_model', 'params': {
            'sessionId': session_id, 'modelId': 'grok-fake',
        }})
        self.assertIn('error', self.messages()[-1])
        self.assertIsNone(self.server.worker)

    def test_grok_interjection_acknowledgment_stops_t3_retry_loop(self):
        session = self.server.sessions[self.new_session()]
        turn = acp.Turn(2, 'Original')
        session.turn = turn
        # Model the installed T3 Grok adapter: unwrap the JSON-RPC envelope,
        # check result.result.status, and retry with a fresh ID on failure.
        # The old acknowledgment would enqueue five copies of this message.
        def send_logical_message(first_id):
            for request_id in range(first_id, first_id + 5):
                self.server.handle({'jsonrpc': '2.0', 'id': request_id,
                                    'method': '_x.ai/interject', 'params': {
                                        'sessionId': session.session_id, 'text': 'hi',
                                    }})
                response = self.messages()[-1]
                self.assertEqual(response['id'], request_id)
                self.assertNotIn('error', response)
                if response['result'].get('result', {}).get('status') == 'queued':
                    return request_id - first_id + 1
            return 5
        self.assertEqual(send_logical_message(3), 1)
        self.assertEqual(turn.steering, [('hi', ())])
        # A genuinely new message with identical content is still valid.
        self.assertEqual(send_logical_message(8), 1)
        self.assertEqual(turn.steering, [('hi', ()), ('hi', ())])
        self.assertFalse(turn.cancelled)

    def test_grok_interjection_rejects_invalid_and_idle_requests(self):
        session_id = self.new_session()
        for i, params in enumerate([
            {'text': 'hello'}, {'text': 3}, {'text': 'hello', 'content': {}}, {'text': ''},
        ], 2):
            self.server.handle({'jsonrpc': '2.0', 'id': i, 'method': '_x.ai/interject', 'params': {
                'sessionId': session_id, **params,
            }})
            self.assertIn('error', self.messages()[-1])
        self.assertIsNone(self.server.worker)

    def test_advertises_thinking_effort_as_t3_reasoning_control(self):
        self.new_session()
        self.assertEqual(self.messages()[-1]['result']['configOptions'], [{
            'id': 'thinking_effort', 'name': 'Thinking Effort',
            'category': 'thought_level', 'type': 'select',
            'description': 'ChatGPT thinking effort. Changes apply to the next browser submission.',
            'currentValue': 'high',
            'options': [
                {'value': 'none', 'name': 'None'},
                {'value': 'instant', 'name': 'Instant'},
                {'value': 'medium', 'name': 'Medium'},
                {'value': 'high', 'name': 'High'},
            ],
        }])

    def test_config_changes_are_session_local_and_work_during_a_turn(self):
        session_id = self.new_session()
        other_id = self.new_session()
        session = self.server.sessions[session_id]
        session.turn = acp.Turn(10, 'Working')
        for effort in ('instant', 'high', 'medium', 'none'):
            with self.subTest(effort=effort):
                self.server.handle({
                    'jsonrpc': '2.0', 'id': 2, 'method': 'session/set_config_option',
                    'params': {'sessionId': session_id, 'configId': 'thinking_effort', 'value': effort},
                })
                self.assertEqual(self.messages()[-1]['result']['configOptions'], session.config_options())
                self.assertEqual(session.thinking_effort, effort)
                self.assertEqual(self.server.sessions[other_id].thinking_effort, 'high')
        self.assertIsNone(self.server.worker)
        self.assertTrue(self.server.jobs.empty())

    def test_invalid_config_does_not_change_effort(self):
        session_id = self.new_session()
        for overrides in (
            {'sessionId': 'unknown'}, {'configId': 'unknown'},
            {'value': 'low'}, {'value': True}, {'value': []}, {'value': None},
        ):
            with self.subTest(overrides=overrides):
                self.server.handle({
                    'jsonrpc': '2.0', 'id': 2, 'method': 'session/set_config_option',
                    'params': {'sessionId': session_id, 'configId': 'thinking_effort',
                               'value': 'high', **overrides},
                })
                self.assertEqual(self.messages()[-1]['error']['code'], -32602)
                self.assertEqual(self.server.sessions[session_id].thinking_effort, 'high')

    def test_closing_session_rejects_effort_changes(self):
        session_id = self.new_session()
        session = self.server.sessions[session_id]
        session.closing = True
        self.server.handle({
            'jsonrpc': '2.0', 'id': 2, 'method': 'session/set_config_option',
            'params': {'sessionId': session_id, 'configId': 'thinking_effort', 'value': 'high'},
        })
        self.assertEqual(self.messages()[-1]['error']['code'], -32000)
        self.assertEqual(session.thinking_effort, 'high')

    def test_sync_effort_updates_owned_tabs_and_followup_submission(self):
        session_id = self.new_session()
        session = self.server.sessions[session_id]
        root, child = self.fake_web('root'), self.fake_web('child')
        session.web = root
        session.watcher = mock.Mock()
        session.watcher.sessions = {'root': root, 'child': child}
        session.thinking_effort = 'instant'
        session.turn = acp.Turn(10, 'Follow up')
        interface = mock.Mock()
        interface.is_generating.return_value = False
        interface.latest_user_message.return_value = None
        session.start(interface)
        self.assertEqual(root.thinking_effort, 'instant')
        self.assertEqual(child.thinking_effort, 'instant')
        interface.submit.assert_called_once_with(root, 'Follow up')

        session.thinking_effort = 'none'
        session.sync_thinking_effort()
        self.assertIsNone(root.thinking_effort)
        self.assertIsNone(child.thinking_effort)

    def test_strip_pull_request_linking_preserves_unrelated_text(self):
        prompt = (
            'Please change the literal `<pull_request_linking>` label.\n'
            '<runtime_info>Keep this metadata.</runtime_info>\n'
            '<pull_request_linking>\n'
            'T3-only instruction text\n'
            '</pull_request_linking>\n'
            'Continue with the actual task.\n'
            '\\<pull_request_linking>\r\n'
            'More T3-only instructions\r\n'
            '\\</pull_request_linking>\r\n'
            'End.\n'
        )
        self.assertEqual(acp.strip_pull_request_linking(prompt), (
            'Please change the literal `<pull_request_linking>` label.\n'
            '<runtime_info>Keep this metadata.</runtime_info>\n'
            'Continue with the actual task.\n'
            'End.\n'
        ))
        unclosed = 'Before\n<pull_request_linking>\nNever closed\nAfter'
        self.assertEqual(acp.strip_pull_request_linking(unclosed), unclosed)
        inline = 'An inline <pull_request_linking> tag is not a block.'
        self.assertEqual(acp.strip_pull_request_linking(inline), inline)
        nested_unclosed = (
            'A\n<pull_request_linking>\nUnclosed\n'
            '<pull_request_linking>\nComplete\n</pull_request_linking>\nB\n'
        )
        self.assertEqual(acp.strip_pull_request_linking(nested_unclosed), (
            'A\n<pull_request_linking>\nUnclosed\nB\n'
        ))

    def test_strips_t3_instructions_on_first_and_followup_submissions(self):
        session_id = self.new_session()
        session = self.server.sessions[session_id]
        prompt = 'Implement feature.\n<pull_request_linking>\nT3 wiring\n</pull_request_linking>\nDone.'
        filtered = 'Implement feature.\nDone.'
        session.turn = acp.Turn(9, prompt)
        interface = mock.Mock()
        interface.create_root_conversation.return_value = WebSession('root', 'Root', mock.Mock())
        with mock.patch.object(acp, 'WebSessionWatcher'):
            session.start(interface)
        self.assertEqual(
            interface.create_root_conversation.call_args.args[0], session.bootstrap(filtered),
        )
        self.assertEqual(session.turn.prompt, prompt)
        session.turn = acp.Turn(10, prompt)
        interface.is_generating.return_value = False
        interface.latest_user_message.return_value = None
        session.start(interface)
        interface.submit.assert_called_once_with(session.web, filtered)
        self.assertEqual(session.turn.prompt, prompt)

    def test_initialize_required_and_invalid_cwd_rejected(self):
        self.server.handle({'jsonrpc': '2.0', 'id': 1, 'method': 'session/new', 'params': {}})
        self.assertEqual(self.messages()[-1]['error']['code'], -32600)
        self.initialize()
        self.server.handle({'jsonrpc': '2.0', 'id': 2, 'method': 'session/new',
                            'params': {'cwd': 'relative/path', 'mcpServers': []}})
        self.assertEqual(self.messages()[-1]['error']['code'], -32602)

    def test_prompt_is_long_running_and_final_text_precedes_response(self):
        session_id = self.new_session()
        with mock.patch.object(self.server, 'ensure_worker'):
            self.server.handle({
                'jsonrpc': '2.0', 'id': 2, 'method': 'session/prompt',
                'params': {'sessionId': session_id, 'prompt': [{'type': 'text', 'text': 'Hello'}]},
            })
        session = self.server.sessions[session_id]
        self.assertEqual(session.turn.prompt, 'Hello')
        self.assertEqual(self.server.jobs.get_nowait(), ('prompt', session_id))
        self.assertEqual(len(self.messages()), 2)
        session.complete('Hello from ChatGPT')
        self.assertEqual(self.messages()[-2]['params']['update']['content']['text'], 'Hello from ChatGPT')
        self.assertEqual(self.messages()[-1], {
            'jsonrpc': '2.0', 'id': 2, 'result': {'stopReason': 'end_turn'},
        })
        self.assertIsNone(session.turn)

    def test_rejects_unsupported_prompt_content_without_starting_turn(self):
        session_id = self.new_session()
        png = base64.b64encode(bytes.fromhex('89504e470d0a1a0a')).decode()
        for prompt in (
            None, [], {}, [None],
            [{'type': 'audio', 'data': 'abc', 'mimeType': 'audio/wav'}],
            [{'type': 'resource', 'resource': {'text': 'hello'}}],
            [{'type': 'resource_link', 'uri': 'file:///tmp/picture.png'}],
            [{'type': 'text', 'text': 1}],
            [{'type': 'image', 'data': png}],
            [{'type': 'image', 'data': png, 'mimeType': []}],
            [{'type': 'image', 'data': png, 'mimeType': 'image/svg+xml'}],
            [{'type': 'image', 'data': None, 'mimeType': 'image/png'}],
            [{'type': 'image', 'data': '', 'mimeType': 'image/png'}],
            [{'type': 'image', 'data': '%%%%', 'mimeType': 'image/png'}],
            [{'type': 'image', 'data': '☃', 'mimeType': 'image/png'}],
            [{'type': 'image', 'data': png, 'mimeType': 'image/jpeg'}],
            [{'type': 'text', 'text': 'Valid prefix'}, {'type': 'audio'}],
        ):
            with self.subTest(prompt=prompt):
                self.server.handle({
                    'jsonrpc': '2.0', 'id': 2, 'method': 'session/prompt',
                    'params': {'sessionId': session_id, 'prompt': prompt},
                })
                self.assertEqual(self.messages()[-1]['error']['code'], -32602)
                self.assertIsNone(self.server.sessions[session_id].turn)
                self.assertIsNone(self.server.worker)
                self.assertTrue(self.server.jobs.empty())

    def test_image_prompts_reach_first_turn_and_image_only_followup(self):
        session_id = self.new_session()
        session = self.server.sessions[session_id]
        png = base64.b64decode(
            'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+aL1sAAAAASUVORK5CYII='
        )
        encoded = base64.b64encode(png).decode()
        images = tuple(ImageAttachment(f'acp-image-{i}.png', 'image/png', png) for i in (1, 2))
        image_block = {'type': 'image', 'mimeType': 'image/png', 'data': encoded}
        browser = mock.Mock()
        browser.create_root_conversation.return_value = WebSession('root-chat', 'Root', mock.Mock())
        browser.is_generating.return_value = False
        browser.latest_user_message.return_value = ('previous-user', 'Earlier question')
        for request_id, blocks, text, expected_images in (
            (2, [{'type': 'text', 'text': 'Compare'}, image_block,
                 {'type': 'text', 'text': 'these images'}, image_block], 'Compare\nthese images', images),
            (3, [image_block], '', images[:1]),
        ):
            with self.subTest(request_id=request_id), mock.patch.object(self.server, 'ensure_worker'):
                self.server.handle({
                    'jsonrpc': '2.0', 'id': request_id, 'method': 'session/prompt',
                    'params': {'sessionId': session_id, 'prompt': blocks},
                })
                self.assertEqual(self.server.jobs.get_nowait(), ('prompt', session_id))
                self.assertEqual(session.turn.prompt, text)
                self.assertEqual(session.turn.images, expected_images)
                with mock.patch.object(acp, 'WebSessionWatcher'):
                    session.start(browser)
                if request_id == 2:
                    call = browser.create_root_conversation.call_args
                    self.assertEqual(call.args, (session.bootstrap(text),))
                    self.assertEqual(call.kwargs['images'], expected_images)
                else:
                    browser.submit.assert_called_once_with(session.web, text, images=expected_images)
                    self.assertEqual(session.turn.previous_user_id, 'previous-user')
                self.assertNotIn(encoded, json.dumps(self.session_store.load(session_id)))
                session.complete('Done')

    def test_accepts_supported_image_formats(self):
        for mime_type, extension, data in (
            ('image/png', '.png', bytes.fromhex('89504e470d0a1a0a')),
            ('image/jpeg', '.jpg', bytes.fromhex('ffd8ff')),
            ('image/gif', '.gif', b'GIF89a'),
            ('image/webp', '.webp', b'RIFF0000WEBP'),
        ):
            with self.subTest(mime_type=mime_type):
                text, images = self.server.prompt_content([{
                    'type': 'image', 'mimeType': mime_type, 'data': base64.b64encode(data).decode(),
                }])
                self.assertEqual(text, '')
                self.assertEqual(images, (ImageAttachment('acp-image-1' + extension, mime_type, data),))

    def test_rejects_image_and_batch_size_limits_before_starting_turn(self):
        session_id = self.new_session()
        # Tiny limits exercise both the encoded preflight and decoded-byte limit.
        with (mock.patch.object(acp, 'MAX_IMAGE_BYTES', 8),
              mock.patch('chatgpt_web.MAX_IMAGE_BYTES', 8),
              mock.patch.object(acp, 'MAX_IMAGE_BATCH_BYTES', 15)):
            for data, count in ((b'GIF89a1234567', 1), (b'GIF89a123', 1), (b'GIF89a12', 2)):
                with self.subTest(size=len(data), count=count):
                    block = {'type': 'image', 'mimeType': 'image/gif',
                             'data': base64.b64encode(data).decode()}
                    self.server.handle({
                        'jsonrpc': '2.0', 'id': 2, 'method': 'session/prompt',
                        'params': {'sessionId': session_id, 'prompt': [block] * count},
                    })
                    self.assertEqual(self.messages()[-1]['error']['code'], -32602)
                    self.assertIsNone(self.server.sessions[session_id].turn)
                    self.assertIsNone(self.server.worker)
                    self.assertTrue(self.server.jobs.empty())

    def test_chatgpt_startup_error_is_forwarded_to_client(self):
        session_id = self.new_session()
        interface = mock.Mock(spec=ChatGPTWeb)
        message = 'Unable to load conversation abc'
        interface.create_root_conversation.side_effect = acp.ChatGPTPageError(message)
        self.server.interface_factory = mock.Mock(return_value=interface)
        self.send_prompt(session_id, 42, 'Start')
        try:
            deadline = time.monotonic() + 5
            while not any(m.get('id') == 42 for m in self.messages()) and time.monotonic() < deadline:
                time.sleep(0.01)
            replies = [m for m in self.messages() if m.get('id') == 42]
            self.assertEqual(replies, [{'jsonrpc': '2.0', 'id': 42, 'error': {
                'code': -32000, 'message': message,
            }}])
            self.assertIsNone(self.server.sessions[session_id].turn)
        finally:
            self.server.stopping.set()
            self.server.worker.join(timeout=5)

    def test_chatgpt_active_turn_page_error_is_forwarded_to_client(self):
        session_id = self.new_session()
        interface = mock.Mock(spec=ChatGPTWeb)
        root = self.fake_web('blocked-chat')
        interface.create_root_conversation.return_value = root
        message = 'Unable to load conversation abc'
        interface.raise_for_page_error.side_effect = acp.ChatGPTPageError(message)
        self.server.interface_factory = mock.Mock(return_value=interface)
        self.send_prompt(session_id, 43, 'Start')
        try:
            deadline = time.monotonic() + 5
            while not any(m.get('id') == 43 for m in self.messages()) and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertEqual([m for m in self.messages() if m.get('id') == 43], [
                {'jsonrpc': '2.0', 'id': 43, 'error': {'code': -32000, 'message': message}},
            ])
            self.assertIsNone(self.server.sessions[session_id].turn)
            interface.raise_for_page_error.assert_called_with(root.page)
            interface.submit.assert_not_called()
        finally:
            self.server.stopping.set()
            self.server.worker.join(timeout=5)

    def test_temporary_limit_keeps_active_turn_and_reloads_until_recovery(self):
        log_path = Path(self.directory.name) / 'recovery.jsonl'
        logger = AcpProtocolLog(log_path)
        self.addCleanup(logger.close)
        self.server.protocol_log = logger
        session = self.server.sessions[self.new_session()]
        interface = mock.Mock(spec=ChatGPTWeb)
        root = self.fake_web('limited-chat')
        session.web = root
        session.turn = acp.Turn(43, 'PRIVATE-PROMPT')
        pending = PendingResponse('PRIVATE-TOOL-RESULT', 'summary')
        root.pending_responses.append(pending)
        root.seen_fingerprints.add('claimed-tool')
        root.delivery_failure_started_at = 90.0
        expectation = TerminalExpectation('previous result', 'old-user')
        root.terminal_expectation = expectation
        session.turn.steering.append(('More instructions', ()))
        error = acp.ChatGPTPageError('A temporary limit is preventing this chat from loading. Try again later.')
        interface.rate_limit_remaining.return_value = 0.0
        interface.raise_for_page_error.side_effect = error
        now = 100.0
        with (mock.patch.object(acp.time, 'monotonic', side_effect=lambda: now),
              mock.patch.object(acp.random, 'uniform', return_value=300.0),
              mock.patch.object(acp.sys, 'stderr', new_callable=io.StringIO) as diagnostic):
            session.defer_temporary_limit(error)
            self.assertEqual(session.turn.temporary_limit_retry_at, 400.0)
            now = 399.0
            self.assertFalse(session.temporary_limit_ready(interface))
            interface.reload_session.assert_not_called()
            now = 400.0
            self.assertFalse(session.temporary_limit_ready(interface))
            self.assertEqual(session.turn.temporary_limit_retry_at, 700.0)
            now = 700.0
            interface.reload_session.side_effect = RuntimeError('PRIVATE-RELOAD-ERROR')
            self.assertFalse(session.temporary_limit_ready(interface))
            now = 4600.0
            interface.reload_session.side_effect = None
            self.assertFalse(session.temporary_limit_ready(interface))
            self.assertEqual(session.turn.temporary_limit_retry_at, 4900.0)
            self.assertEqual(session.turn.request_id, 43)
            self.assertEqual(root.pending_responses, [pending])
            self.assertEqual(root.seen_fingerprints, {'claimed-tool'})
            self.assertIs(root.terminal_expectation, expectation)
            self.assertEqual(session.turn.steering, [('More instructions', ())])
            self.assertFalse(any(m.get('id') == 43 for m in self.messages()))
            interface.raise_for_page_error.side_effect = None
            now = 4900.0
            self.assertTrue(session.temporary_limit_ready(interface))
            session.clear_temporary_limit()
            self.assertEqual(root.delivery_failure_started_at, 4890.0)
            self.assertIsNone(session.turn.temporary_limit_retry_at)
            self.assertIn('Keeping ACP turn open', diagnostic.getvalue())
            self.assertIn('resuming ACP turn', diagnostic.getvalue())
        self.assertEqual(interface.reload_session.call_args_list, [mock.call(root)] * 4)
        interface.submit.assert_not_called()
        session.turn.steering.clear()
        root.pending_responses.clear()
        session.complete('Recovered')
        self.assertEqual(self.messages()[-1], {'jsonrpc': '2.0', 'id': 43,
                                                'result': {'stopReason': 'end_turn'}})
        contents = log_path.read_text()
        records = [json.loads(line) for line in contents.splitlines()]
        events = [r for r in records if r['direction'] == 'internal']
        self.assertEqual([r['event'] for r in events], [
            'temporary_limit.detected', 'temporary_limit.retry_scheduled',
            *(['temporary_limit.retry_scheduled', 'temporary_limit.reload_attempt',
               'temporary_limit.retry_result'] * 4), 'temporary_limit.recovered',
        ])
        self.assertTrue(all(r['sessionId'] == session.session_id and r['id'] == 43
                            and r['pid'] == os.getpid() and r['phase'] == 'active'
                            for r in events))
        self.assertEqual([r['attempt'] for r in events if r['event'].endswith('.reload_attempt')],
                         [1, 2, 3, 4])
        results = [r for r in events if r['event'].endswith('.retry_result')]
        self.assertEqual([r['outcome'] for r in results],
                         ['still_blocked', 'reload_error', 'still_blocked', 'page_clear'])
        self.assertEqual(results[1]['errorType'], 'RuntimeError')
        self.assertEqual(events[-1]['elapsedSeconds'], 4800.0)
        self.assertEqual(events[-1]['attempt'], 4)
        self.assertEqual(records[-1]['stopReason'], 'end_turn')
        self.assertEqual(records[-1]['id'], events[-1]['id'])
        self.assertNotIn('PRIVATE-', contents)
        self.assertNotIn('A temporary limit is preventing', contents)

    def test_temporary_limit_logs_provider_cooldown_and_abandoned_episode(self):
        log_path = Path(self.directory.name) / 'recovery.jsonl'
        logger = AcpProtocolLog(log_path)
        self.addCleanup(logger.close)
        self.server.protocol_log = logger
        session = self.server.sessions[self.new_session()]
        session.web = self.fake_web('limited-chat')
        session.turn = acp.Turn('request-1', 'PRIVATE-PROMPT')
        interface = mock.Mock(spec=ChatGPTWeb)
        interface.rate_limit_remaining.return_value = 600.0
        error = acp.ChatGPTPageError('A temporary limit is preventing this chat from loading.')
        now = 100.0
        with (mock.patch.object(acp.time, 'monotonic', side_effect=lambda: now),
              mock.patch.object(acp.random, 'uniform', return_value=300.0)):
            session.defer_temporary_limit(error, startup=True)
            now = 400.0
            self.assertFalse(session.temporary_limit_ready(interface))
            self.assertEqual(session.turn.temporary_limit_retry_at, 1000.0)
            interface.reload_session.assert_not_called()
            now = 450.0
            session.acknowledge_cancel()
            session.cancel(interface)
        records = [json.loads(line) for line in log_path.read_text().splitlines()]
        events = [r for r in records if r['direction'] == 'internal']
        self.assertEqual([r['event'] for r in events], [
            'temporary_limit.detected', 'temporary_limit.retry_scheduled',
            'temporary_limit.retry_deferred', 'temporary_limit.ended'])
        self.assertEqual(events[2]['retryDelaySeconds'], 600.0)
        self.assertEqual(events[2]['outcome'], 'provider_cooldown')
        self.assertEqual(events[3]['outcome'], 'cancelled')
        self.assertEqual(events[3]['elapsedSeconds'], 350.0)
        self.assertTrue(all(r['attempt'] == 0 and r['phase'] == 'startup'
                            and r['id'] == 'request-1' for r in events))
        self.assertEqual(records[-1]['stopReason'], 'cancelled')

    def test_temporary_limit_logging_failure_does_not_abort_turn(self):
        log_path = Path(self.directory.name) / 'recovery.jsonl'
        session = self.server.sessions[self.new_session()]
        logger = AcpProtocolLog(log_path)
        logger.close()
        self.server.protocol_log = logger
        session.turn = acp.Turn(43, 'Start')
        session.web = self.fake_web('limited-chat')
        error = acp.ChatGPTPageError('A temporary limit is preventing this chat from loading.')
        with mock.patch.object(acp.random, 'uniform', return_value=300.0):
            session.defer_temporary_limit(error)
        self.assertIsNotNone(session.turn.temporary_limit_retry_at)
        self.assertFalse(any(m.get('id') == 43 for m in self.messages()))


    def test_temporary_limit_worker_recovers_without_resubmitting_and_keeps_other_sessions_live(self):
        session = self.server.sessions[self.new_session()]
        other = self.server.sessions[self.new_session()]
        interface = mock.Mock(spec=ChatGPTWeb)
        root = self.fake_web('limited-chat')
        healthy = self.fake_web('healthy-chat')
        interface.create_root_conversation.side_effect = [root, healthy]
        interface.rate_limit_remaining.return_value = 0.0
        blocked = threading.Event()
        lifted = threading.Event()
        error = acp.ChatGPTPageError('A temporary limit is preventing this chat from loading.')
        def check(page):
            if page is root.page and not lifted.is_set():
                blocked.set()
                raise error
        interface.raise_for_page_error.side_effect = check
        self.server.interface_factory = mock.Mock(return_value=interface)
        session.ensure_watcher(interface)
        other.ensure_watcher(interface)
        def wait_reply(request_id):
            deadline = time.monotonic() + 4
            while time.monotonic() < deadline:
                reply = next((m for m in self.messages() if m.get('id') == request_id), None)
                if reply is not None:
                    return reply
                time.sleep(0.01)
            self.fail('missing ACP reply')
        try:
            with (mock.patch.object(acp.random, 'uniform', return_value=300.0),
                  mock.patch.object(session.watcher, 'step', side_effect=lambda: session.complete('Recovered')),
                  mock.patch.object(other.watcher, 'step', side_effect=lambda: other.complete('Healthy')),
                  mock.patch.object(session, 'observe_stream'), mock.patch.object(other, 'observe_stream')):
                self.send_prompt(session.session_id, 42, 'Start')
                self.assertTrue(blocked.wait(3))
                self.send_prompt(other.session_id, 43, 'Other task')
                self.assertEqual(wait_reply(43)['result'], {'stopReason': 'end_turn'})
                self.assertFalse(any(m.get('id') == 42 for m in self.messages()))
                interface.reload_session.assert_not_called()
                lifted.set()
                session.turn.temporary_limit_retry_at = 0.0
                self.assertEqual(wait_reply(42)['result'], {'stopReason': 'end_turn'})
                interface.reload_session.assert_called_once_with(root)
                self.assertEqual(interface.create_root_conversation.call_count, 2)
                interface.submit.assert_not_called()
        finally:
            self.server.stopping.set()
            self.server.worker.join(5)

    def test_temporary_limit_startup_is_retried_and_can_be_cancelled(self):
        for cancel in (False, True):
            with self.subTest(cancel=cancel):
                session = self.server.sessions[self.new_session()]
                interface = mock.Mock(spec=ChatGPTWeb)
                root = self.fake_web('startup-chat')
                error = acp.ChatGPTPageError('A temporary limit is preventing this chat from loading.')
                error.startup = acp.ConversationStartup(root.page, submitted=True)
                interface.create_root_conversation.side_effect = [error, root]
                interface.rate_limit_remaining.return_value = 0.0
                session.turn = acp.Turn(42, 'Start')
                with mock.patch.object(acp.random, 'uniform', return_value=300.0):
                    self.server.start_session_turn(session, interface, session.turn)
                    self.assertTrue(session.turn.startup_pending)
                    self.assertIs(session.startup_page, error.startup)
                    self.assertFalse(any(m.get('id') == 42 for m in self.messages()))
                    if cancel:
                        session.acknowledge_cancel()
                        session.cancel(interface)
                        root.page.close.assert_called_once()
                        interface.create_root_conversation.assert_called_once()
                        self.assertEqual(self.messages()[-1]['result'], {'stopReason': 'cancelled'})
                    else:
                        session.turn.temporary_limit_retry_at = 0.0
                        self.assertTrue(session.temporary_limit_ready(interface))
                        self.server.start_session_turn(session, interface, session.turn)
                        self.assertIs(interface.create_root_conversation.call_args.kwargs['resume_startup'], error.startup)
                        self.assertFalse(session.turn.startup_pending)
                        self.assertIsNone(session.startup_page)
                        self.assertIs(session.web, root)

    def test_first_turn_startup_observes_cancel_close_and_shutdown(self):
        session_id = self.new_session()
        session = self.server.sessions[session_id]
        session.turn = acp.Turn(2, 'Start')
        interface = mock.Mock()
        interface.create_root_conversation.return_value = WebSession('root-chat', 'Root', mock.Mock())
        with mock.patch.object(acp, 'WebSessionWatcher'):
            session.start(interface)
        options = interface.create_root_conversation.call_args.kwargs
        self.assertEqual(options['thinking_effort'], 'high')
        options['on_login_required']('Sign in to ChatGPT in the browser.')
        self.assertEqual(self.messages()[-1]['params'], {
            'sessionId': session_id,
            'update': {
                'sessionUpdate': 'agent_message_chunk',
                'content': {'type': 'text', 'text': 'Sign in to ChatGPT in the browser.\n\n'},
            },
        })
        callback = options['should_abort']
        self.assertFalse(callback())
        session.turn.cancelled = True
        self.assertTrue(callback())
        session.turn.cancelled = False
        session.closing = True
        self.assertTrue(callback())
        session.closing = False
        self.server.stopping.set()
        self.assertTrue(callback())

    def test_cancellation_reports_cancelled_and_does_not_report_late_completion(self):
        session_id = self.new_session()
        with mock.patch.object(self.server, 'ensure_worker'):
            self.server.handle({'jsonrpc': '2.0', 'id': 2, 'method': 'session/prompt',
                                'params': {'sessionId': session_id, 'prompt': [{'type': 'text', 'text': 'Wait'}]}})
        self.server.handle({'jsonrpc': '2.0', 'method': 'session/cancel',
                            'params': {'sessionId': session_id}})
        session = self.server.sessions[session_id]
        session.cancel(None)
        session.complete('Late response')
        self.assertEqual(self.messages()[-1]['result'], {'stopReason': 'cancelled'})
        self.assertFalse(any(m.get('method') == 'session/update' for m in self.messages()))

    def send_prompt(self, session_id, request_id, text):
        self.server.handle({'jsonrpc': '2.0', 'id': request_id, 'method': 'session/prompt',
                            'params': {'sessionId': session_id, 'prompt': [{'type': 'text', 'text': text}]}})

    def send_cancel(self, session_id):
        self.server.handle({'jsonrpc': '2.0', 'method': 'session/cancel',
                            'params': {'sessionId': session_id}})

    def test_steering_acknowledges_while_worker_is_blocked_then_preserves_results(self):
        session_id = self.new_session()
        session = self.server.sessions[session_id]
        interface = mock.Mock()
        interface.is_generating.return_value = False
        interface.latest_user_message.return_value = ('original-user', 'Original')
        interface.observed_assistant_changes.return_value = []
        interface.latest_assistant_snapshot.return_value = None
        interface.stop_button.return_value.count.return_value = 0
        root = self.fake_web('steer-chat')
        interface.create_root_conversation.return_value = root
        self.server.interface_factory = mock.Mock(return_value=interface)
        entered = threading.Event()
        release = threading.Event()
        replacement_submitted = threading.Event()
        calls = []
        request = {'session': session.routing_id, 'calls': [
            {'tool': 'status', 'id': 'running'}, {'tool': 'status', 'id': 'must-not-run'},
        ]}

        def execute(call, index):
            calls.append(call['id'])
            entered.set()
            if not release.wait(5):
                raise RuntimeError('test worker was not released')
            return {'id': call['id'], 'tool': call['tool'], 'ok': True, 'status': 'completed result'}

        def submit(web, text, **kwargs):
            self.assertIs(web, root)
            self.assertIn('completed result', text)
            self.assertIn('skipped because ACP turn was cancelled', text)
            self.assertIn('New instruction', text)
            interface.latest_user_message.return_value = ('replacement-user', text)
            replacement_submitted.set()

        class BlockingWatcher(WebSessionWatcher):
            def step(watcher):
                if session.turn.request_id == 2:
                    result = session.tool_request(request, tool_executor=execute)
                    root.pending_responses.append(PendingResponse(json.dumps(result), 'summary'))
                elif replacement_submitted.is_set():
                    session.complete('Replacement completed')
                return True

        interface.submit.side_effect = submit
        try:
            with mock.patch.object(acp, 'WebSessionWatcher', BlockingWatcher):
                self.send_prompt(session_id, 2, 'Original')
                self.assertTrue(entered.wait(3), 'tool never entered')
                self.send_cancel(session_id)
                self.assertEqual(self.messages()[-1], {
                    'jsonrpc': '2.0', 'id': 2, 'result': {'stopReason': 'cancelled'},
                })
                # The worker is still blocked. No browser or tool calls run on the reader.
                self.send_cancel(session_id)
                self.send_prompt(session_id, 3, 'New instruction')
                self.assertEqual(session.next_turn.request_id, 3)
                self.assertFalse(replacement_submitted.is_set())
                self.assertTrue(self.server.worker.is_alive())
                release.set()
                self.assertTrue(replacement_submitted.wait(3))
                deadline = time.monotonic() + 3
                while not any(m.get('id') == 3 for m in self.messages()) and time.monotonic() < deadline:
                    time.sleep(0.01)
                messages = self.messages()
                self.assertEqual([m['id'] for m in messages if m.get('id') in (2, 3)], [2, 3])
                self.assertEqual(messages[-1]['result'], {'stopReason': 'end_turn'})
                cancelled_at = next(i for i,m in enumerate(messages) if m.get('id') == 2)
                updates = [m['params']['update'] for m in messages[cancelled_at+1:] if m.get('method') == 'session/update']
                self.assertEqual([u['sessionUpdate'] for u in updates], ['agent_message_chunk'])
                self.assertEqual(updates[0]['content']['text'], 'Replacement completed')
                self.assertEqual(calls, ['running'])
                self.assertEqual(root.pending_responses, [])
                self.assertEqual(interface.create_root_conversation.call_count, 1)
                self.assertEqual(interface.submit.call_count, 1)
        finally:
            release.set()
            self.server.stopping.set()
            if self.server.worker is not None:
                self.server.worker.join(5)

    def test_additive_steering_keeps_original_turn_and_all_tool_calls(self):
        session_id = self.new_session()
        session = self.server.sessions[session_id]
        root = self.fake_web('steer-chat')
        session.web = root
        turn = acp.Turn(2, 'Original', user_id='original-user')
        session.turn = turn
        interface = mock.Mock(spec=ChatGPTWeb)
        interface.is_generating.return_value = False
        interface.latest_user_message.return_value = ('original-user', 'Original')
        session.ensure_watcher(interface)
        session.watcher.bind_routing_session(root, session.routing_id)
        entered, release = threading.Event(), threading.Event()
        results, calls = [], []
        request = {'session': session.routing_id, 'calls': [
            {'tool': 'status', 'id': 'first'}, {'tool': 'status', 'id': 'second'},
        ]}

        def execute(call, index):
            calls.append(call['id'])
            if index == 0:
                entered.set()
                if not release.wait(5):
                    raise RuntimeError('test timed out')
            return {'tool': call['tool'], 'id': call['id'], 'ok': True}

        worker = threading.Thread(target=lambda: results.append(session.tool_request(request, tool_executor=execute)))
        worker.start()
        try:
            self.assertTrue(entered.wait(3))
            for request_id, text in [(3, 'Also test timing'), (4, 'And preserve the old design')]:
                self.server.handle({'jsonrpc': '2.0', 'id': request_id, 'method': '_pgc/steer',
                                    'params': {'sessionId': session_id, 'prompt': [{'type': 'text', 'text': text}]}})
                self.assertEqual(self.messages()[-1]['result'], {'status': 'queued'})
            self.assertIs(session.turn, turn)
            self.assertFalse(turn.cancelled)
            self.assertEqual(len(turn.steering), 2)
            self.assertEqual(calls, ['first'])
            session.finish_turn(turn)
            self.assertIs(session.turn, turn)
        finally:
            release.set()
            worker.join(5)
        self.assertEqual(calls, ['first', 'second'])
        self.assertEqual(len(results), 1)
        root.pending_responses.append(PendingResponse(json.dumps(results[0]), 'summary'))
        self.assertTrue(session.watcher.deliver_session(root, time.monotonic()))
        submitted = interface.submit.call_args.args[1]
        self.assertIn('first', submitted)
        self.assertIn('second', submitted)
        self.assertLess(submitted.index('second'), submitted.index('Also test timing'))
        self.assertLess(submitted.index('Also test timing'), submitted.index('And preserve the old design'))
        self.assertEqual(turn.steering, [])
        self.assertIs(session.turn, turn)
        interface.stop_button.assert_not_called()
        self.assertFalse(any(m.get('id') == 2 for m in self.messages()))
        updates = [m['params']['update'] for m in self.messages() if m.get('method') == 'session/update']
        self.assertEqual([u['status'] for u in updates], ['in_progress', 'completed', 'in_progress', 'completed'])

    def test_additive_steer_waits_for_assistant_and_settling_tool(self):
        session_id = self.new_session()
        session = self.server.sessions[session_id]
        session.web = self.fake_web('chat')
        session.turn = acp.Turn(2, 'Original')
        interface = mock.Mock(spec=ChatGPTWeb)
        session.ensure_watcher(interface)
        root = session.web
        session.watcher.bind_routing_session(root, session.routing_id)
        self.assertTrue(session.queue_steering('Extra instruction', ()))
        interface.is_generating.return_value = True
        self.assertFalse(session.watcher.deliver_session(root, 1))
        interface.is_generating.return_value = False
        root.settling_fingerprint = 'unclaimed-tool'
        self.assertFalse(session.watcher.deliver_session(root, 2))
        interface.submit.assert_not_called()
        self.assertEqual(len(session.turn.steering), 1)
        root.settling_fingerprint = None
        interface.latest_user_message.return_value = ('original', 'Original')
        interface.latest_message_is_assistant.return_value = True
        interface.latest_assistant_snapshot.return_value = AssistantSnapshot('answer', ('First answer',))
        interface.valid_request_from_snapshot.return_value = None
        interface.terminal_response_from_snapshot.return_value = ('First answer', 'answer')
        self.assertTrue(session.watcher.deliver_session(root, 3))
        self.assertIn('Extra instruction', interface.submit.call_args.args[1])
        self.assertFalse(session.turn.cancelled)

    def test_async_steering_reaches_chatgpt_before_original_tool_finishes(self):
        self.check_async_steering_reaches_chatgpt_before_original_tool_finishes('_pgc/steer', {'status': 'queued'})

    def test_shared_steering_reaches_chatgpt_before_original_tool_finishes(self):
        self.check_async_steering_reaches_chatgpt_before_original_tool_finishes('_session/steering', {'outcome': 'injected'})

    def check_async_steering_reaches_chatgpt_before_original_tool_finishes(self, method, acknowledgment):
        session_id = self.new_session()
        session = self.server.sessions[session_id]
        self.server.worker = threading.current_thread()
        self.addCleanup(self.server.tool_executor.shutdown, wait=True)
        root = self.fake_web('async-chat')
        session.web = root
        turn = acp.Turn(2, 'Original', user_id='original-user')
        session.turn = turn
        interface = mock.Mock(spec=ChatGPTWeb)
        interface.is_generating.return_value = False
        interface.latest_user_message.return_value = ('original-user', 'Original')
        interface.latest_message_is_assistant.return_value = True
        interface.final_assistant_blocks.return_value = None
        session.ensure_watcher(interface)
        watcher = session.watcher
        watcher.sessions[root.conversation_id] = root
        watcher.bind_routing_session(root, session.routing_id)
        entered, release = threading.Event(), threading.Event()
        calls = []
        def local(cwd, call, index):
            self.assertEqual(cwd, session.cwd)
            calls.append(call['id'])
            if call['id'] == 'first':
                entered.set()
                if not release.wait(5):
                    raise RuntimeError('test timed out')
            return {'ok': True, 'tool': call['tool'], 'id': call['id']}
        def request(key):
            return {'session': session.routing_id, 'tool': 'status', 'id': key}
        def show_request(key):
            value = request(key)
            snapshot = AssistantSnapshot(key + '-answer', (json.dumps(value),))
            interface.latest_assistant_snapshot.return_value = snapshot
            interface.valid_request_from_snapshot.return_value = (json.dumps(value), value, key + '-fingerprint')
            return snapshot
        with mock.patch.object(self.server, 'execute_local', side_effect=local):
            try:
                show_request('first')
                self.assertFalse(watcher.scan_session(root, 1.0))
                self.assertTrue(watcher.scan_session(root, 2.0))
                self.assertTrue(entered.wait(2))
                self.assertTrue(session.has_outstanding_tools())
                self.server.handle({'jsonrpc': '2.0', 'id': 3, 'method': method,
                                    'params': {'sessionId': session_id, 'prompt': [{'type': 'text', 'text': 'Please also check timing'}]}})
                self.assertEqual(self.messages()[-1]['result'], acknowledgment)
                self.assertTrue(watcher.deliver_session(root, 3.0))
                self.assertIn('Please also check timing', interface.submit.call_args.args[1])
                self.assertEqual(calls, ['first'])
                self.assertFalse(release.is_set())
                self.assertTrue(turn.awaiting_assistant)
                # The stale tool request must not execute twice.
                self.assertFalse(watcher.scan_session(root, 4.0))
                interface.latest_user_message.return_value = ('steer-user', 'Please also check timing')
                show_request('second')
                self.assertFalse(watcher.scan_session(root, 5.0))
                self.assertTrue(watcher.scan_session(root, 6.0))
                self.assertEqual(len(session.async_batches), 2)
                self.assertEqual(calls, ['first'])  # serialized workspace work
                session.finish_turn(turn)
                self.assertIs(session.turn, turn)
                self.assertFalse(any(m.get('id') == 2 for m in self.messages()))
                self.assertFalse(self.server.restart_ready())
                release.set()
                for batch in list(session.async_batches):
                    batch[-1].result(timeout=3)
                interface.is_generating.return_value = True
                session.drain_tool_results()
                self.assertEqual(calls, ['first', 'second'])
                self.assertFalse(session.has_outstanding_tools())
                self.assertEqual(len(root.pending_responses), 2)
                self.assertFalse(watcher.deliver_session(root, 7.0))
                self.assertEqual(interface.submit.call_count, 1)
                interface.is_generating.return_value = False
                self.assertTrue(watcher.deliver_session(root, 8.0))
                submitted = interface.submit.call_args.args[1]
                self.assertIn('first', submitted)
                self.assertIn('second', submitted)
                self.assertIs(session.turn, turn)
                interface.stop_button.assert_not_called()
            finally:
                release.set()

    def test_grok_steering_is_sent_as_distinct_messages_without_repeating_results(self):
        session = self.server.sessions[self.new_session()]
        self.server.worker = threading.current_thread()
        root = self.fake_web('distinct-steering')
        session.web = root
        turn = acp.Turn(2, 'Original', user_id='u0')
        session.turn = turn
        interface = mock.Mock(spec=ChatGPTWeb)
        interface.is_generating.return_value = False
        interface.latest_message_is_assistant.return_value = True
        interface.latest_user_message.return_value = ('u0', 'Original')
        interface.composer_text.return_value = ''
        interface.final_assistant_blocks.return_value = None
        session.ensure_watcher(interface)
        watcher = session.watcher
        watcher.bind_routing_session(root, session.routing_id)
        root.pending_responses.append(PendingResponse('TOOL RESULT', 'SUMMARY'))
        for request_id, text in [(3, 'First instruction'), (3, 'First instruction'), (4, 'Second instruction')]:
            self.server.handle({'jsonrpc': '2.0', 'id': request_id, 'method': '_x.ai/interject',
                                'params': {'sessionId': session.session_id, 'text': text}})
            self.assertEqual(self.messages()[-1]['result'], {'result': {'status': 'queued'}})
        self.assertEqual(len(turn.steering), 2)
        self.assertTrue(watcher.deliver_session(root, 1))
        self.assertEqual(interface.submit.call_args.args[1], 'First instruction')
        self.assertEqual(len(root.pending_responses), 2)
        self.assertFalse(watcher.deliver_session(root, 2))  # stale DOM
        interface.latest_user_message.return_value = ('u1', 'First instruction')
        interface.is_generating.return_value = True
        self.assertFalse(watcher.deliver_session(root, 3))
        interface.is_generating.return_value = False
        self.assertTrue(watcher.deliver_session(root, 4))
        self.assertEqual(interface.submit.call_args.args[1], 'Second instruction')
        self.assertEqual(len(root.pending_responses), 1)
        interface.latest_user_message.return_value = ('u2', 'Second instruction')
        self.assertTrue(watcher.deliver_session(root, 5))
        self.assertEqual(interface.submit.call_args.args[1], 'TOOL RESULT\n')
        self.assertFalse(watcher.deliver_session(root, 6))
        self.assertEqual(interface.submit.call_count, 3)
        self.assertFalse(turn.cancelled)
        self.assertIs(session.turn, turn)

    def test_grok_interjection_reaches_chatgpt_before_original_tool_finishes(self):
        session_id = self.new_session()
        session = self.server.sessions[session_id]
        self.server.worker = threading.current_thread()
        self.addCleanup(self.server.tool_executor.shutdown, wait=True)
        root = self.fake_web('async-chat')
        session.web = root
        turn = acp.Turn(2, 'Original', user_id='original-user')
        session.turn = turn
        interface = mock.Mock(spec=ChatGPTWeb)
        interface.is_generating.return_value = False
        interface.latest_user_message.return_value = ('original-user', 'Original')
        interface.latest_message_is_assistant.return_value = True
        interface.final_assistant_blocks.return_value = None
        session.ensure_watcher(interface)
        watcher = session.watcher
        watcher.sessions[root.conversation_id] = root
        watcher.bind_routing_session(root, session.routing_id)
        entered, release = threading.Event(), threading.Event()
        calls = []
        def local(cwd, call, index):
            self.assertEqual(cwd, session.cwd)
            calls.append(call['id'])
            if call['id'] == 'first':
                entered.set()
                if not release.wait(5):
                    raise RuntimeError('test timed out')
            return {'ok': True, 'tool': call['tool'], 'id': call['id']}
        def request(key):
            return {'session': session.routing_id, 'tool': 'status', 'id': key}
        def show_request(key):
            value = request(key)
            snapshot = AssistantSnapshot(key + '-answer', (json.dumps(value),))
            interface.latest_assistant_snapshot.return_value = snapshot
            interface.valid_request_from_snapshot.return_value = (json.dumps(value), value, key + '-fingerprint')
            return snapshot
        with mock.patch.object(self.server, 'execute_local', side_effect=local):
            try:
                show_request('first')
                self.assertFalse(watcher.scan_session(root, 1.0))
                self.assertTrue(watcher.scan_session(root, 2.0))
                self.assertTrue(entered.wait(2))
                self.assertTrue(session.has_outstanding_tools())
                self.server.handle({'jsonrpc': '2.0', 'id': 3, 'method': '_x.ai/interject',
                                    'params': {'sessionId': session_id, 'text': 'Please also check timing'}})
                self.assertEqual(self.messages()[-1]['result'], {'result': {'status': 'queued'}})
                self.assertTrue(watcher.deliver_session(root, 3.0))
                self.assertIn('Please also check timing', interface.submit.call_args.args[1])
                self.assertEqual(calls, ['first'])
                self.assertFalse(release.is_set())
                self.assertTrue(turn.awaiting_assistant)
                # The stale tool request must not execute twice.
                self.assertFalse(watcher.scan_session(root, 4.0))
                interface.latest_user_message.return_value = ('steer-user', 'Please also check timing')
                show_request('second')
                self.assertFalse(watcher.scan_session(root, 5.0))
                self.assertTrue(watcher.scan_session(root, 6.0))
                self.assertEqual(len(session.async_batches), 2)
                self.assertEqual(calls, ['first'])  # serialized workspace work
                session.finish_turn(turn)
                self.assertIs(session.turn, turn)
                self.assertFalse(any(m.get('id') == 2 for m in self.messages()))
                self.assertFalse(self.server.restart_ready())
                release.set()
                for batch in list(session.async_batches):
                    batch[-1].result(timeout=3)
                interface.is_generating.return_value = True
                session.drain_tool_results()
                self.assertEqual(calls, ['first', 'second'])
                self.assertFalse(session.has_outstanding_tools())
                self.assertEqual(len(root.pending_responses), 2)
                self.assertFalse(watcher.deliver_session(root, 7.0))
                self.assertEqual(interface.submit.call_count, 1)
                interface.is_generating.return_value = False
                self.assertTrue(watcher.deliver_session(root, 8.0))
                submitted = interface.submit.call_args.args[1]
                self.assertIn('first', submitted)
                self.assertIn('second', submitted)
                self.assertIs(session.turn, turn)
                interface.stop_button.assert_not_called()
            finally:
                release.set()

    def test_manual_browser_steering_while_tool_is_running(self):
        session = self.server.sessions[self.new_session()]
        self.server.worker = threading.current_thread()
        self.addCleanup(self.server.tool_executor.shutdown, wait=True)
        root = self.fake_web('manual-chat')
        session.web = root
        turn = acp.Turn(2, 'Original', user_id='original-user')
        session.turn = turn
        interface = mock.Mock(spec=ChatGPTWeb)
        interface.latest_user_message.return_value = ('original-user', 'Original')
        interface.latest_message_is_assistant.return_value = True
        interface.latest_user_matches_submission.return_value = False
        interface.is_generating.return_value = False
        interface.composer_text.return_value = ''
        interface.final_assistant_blocks.return_value = None
        session.ensure_watcher(interface)
        watcher = session.watcher
        watcher.sessions[root.conversation_id] = root
        watcher.bind_routing_session(root, session.routing_id)
        entered, release = threading.Event(), threading.Event()
        request = {'session': session.routing_id, 'tool': 'status', 'id': 'original-tool'}
        def local(cwd, call, index):
            entered.set()
            if not release.wait(5):
                raise RuntimeError('test timed out')
            return {'ok': True, 'tool': call['tool'], 'id': call['id']}
        with mock.patch.object(self.server, 'execute_local', side_effect=local):
            try:
                self.assertTrue(session.defer_tool_request(interface, root, None, request, [], {}))
                self.assertTrue(entered.wait(2))
                interface.latest_user_message.return_value = ('human-user', 'One more idea')
                interface.is_generating.return_value = True
                interface.observed_assistant_changes.return_value = [
                    {'id': 'steer-answer', 'userId': 'human-user', 'blocks': [
                        {'html': '<p>I can check that.</p>'}, {'html': '<p>Next steps.</p>'},
                    ]},
                ]
                session.observe_stream(interface)
                self.assertEqual(turn.user_id, 'human-user')
                self.assertIn('I can check that.', turn.streamed_markdown)
                self.assertFalse(release.is_set())
                session.finish_turn(turn)
                self.assertIs(session.turn, turn)
                release.set()
                session.async_batches[0][-1].result(timeout=3)
                session.drain_tool_results()
                self.assertFalse(watcher.deliver_session(root, 1))
                interface.is_generating.return_value = False
                interface.composer_text.return_value = 'I am typing another message'
                self.assertFalse(watcher.deliver_session(root, 2))
                interface.submit.assert_not_called()
                interface.composer_text.return_value = ''
                self.assertTrue(watcher.deliver_session(root, 3))
                self.assertIn('original-tool', interface.submit.call_args.args[1])
                self.assertIs(session.turn, turn)
            finally:
                release.set()

    def test_async_local_tools_keep_separate_working_directories(self):
        original = os.getcwd()
        with tempfile.TemporaryDirectory() as first, tempfile.TemporaryDirectory() as second:
            Path(first, 'marker.txt').write_text('one')
            Path(second, 'marker.txt').write_text('two')
            for cwd, expected in [(first, 'one'), (second, 'two')]:
                result = self.server.execute_local(cwd, {'tool': 'read', 'path': 'marker.txt', 'numbered': False}, 0)
                self.assertTrue(result['ok'], result)
                self.assertIn(expected, result['content'])
                self.assertEqual(os.getcwd(), original)

    def shared_steer(self, session_id, request_id, prompt=None, **overrides):
        self.server.handle({'jsonrpc': '2.0', 'id': request_id, 'method': '_session/steering',
                            'params': {'sessionId': session_id,
                                       'prompt': [{'type': 'text', 'text': 'Extra'}] if prompt is None else prompt,
                                       '_meta': {'steering': {'idleBehavior': 'promptRequired'}},
                                       **overrides}})
        return self.messages()[-1]

    def test_shared_steering_capability_and_idle_fallback(self):
        session_id = self.new_session()
        self.assertEqual(self.messages()[0]['result']['_meta']['steering'], {'supported': True})
        session = self.server.sessions[session_id]
        self.assertEqual(self.shared_steer(session_id, 2)['result'],
                         {'outcome': 'promptRequired', 'reason': 'noRunningTurn'})
        for i, meta in enumerate((None, {}, {'steering': {}}), 3):
            self.assertEqual(self.shared_steer(session_id, i, _meta=meta)['error']['code'], -32000)
        self.assertIsNone(session.turn)
        self.assertIsNone(self.server.worker)
        self.assertTrue(self.server.jobs.empty())
        with mock.patch.object(self.server, 'ensure_worker'):
            self.send_prompt(session_id, 6, 'Extra')
        self.assertEqual(session.turn.prompt, 'Extra')
        self.assertEqual(session.turn.steering, [])

    def test_shared_steering_validates_before_consuming_input(self):
        session_id = self.new_session()
        turn = self.server.sessions[session_id].turn = acp.Turn(2, 'Original')
        invalid = [
            {'_meta': []}, {'_meta': {'steering': None}},
            {'_meta': {'steering': {'idleBehavior': None}}},
            {'_meta': {'steering': {'idleBehavior': 'start'}}},
            {'prompt': []}, {'prompt': [{'type': 'text', 'text': 1}]},
            {'prompt': [{'type': 'image', 'mimeType': 'image/png', 'data': '!!!!'}]},
            {'prompt': [{'type': 'resource', 'uri': 'file:///tmp/x'}]},
        ]
        for i, params in enumerate(invalid, 3):
            with self.subTest(params=params):
                self.assertEqual(self.shared_steer(session_id, i, **params)['error']['code'], -32602)
        self.assertEqual(self.shared_steer('missing', 99)['error']['code'], -32602)
        self.assertEqual(turn.steering, [])
        self.assertEqual(turn.steering_request_ids, set())

    def test_shared_steering_preserves_images_order_and_request_ids(self):
        session_id = self.new_session()
        session = self.server.sessions[session_id]
        turn = session.turn = acp.Turn(2, 'Original')
        png = bytes.fromhex('89504e470d0a1a0a')
        image = {'type': 'image', 'mimeType': 'image/png', 'data': base64.b64encode(png).decode()}
        blocks = [{'type': 'text', 'text': 'First'}, image]
        for request_id, prompt in [(3, blocks), (3, blocks), (4, [image]), (5, blocks)]:
            self.assertEqual(self.shared_steer(session_id, request_id, prompt)['result'],
                             {'outcome': 'injected'})
        self.assertEqual([text for text, _ in turn.steering], ['First', '', 'First'])
        self.assertEqual([images[0].data for _, images in turn.steering], [png] * 3)
        root = session.web = self.fake_web('shared-steering')
        self.assertTrue(session.collect_steering(root))
        self.assertEqual(len(root.pending_responses), 3)
        self.assertTrue(all(r.is_steering for r in root.pending_responses))
        self.assertEqual(self.shared_steer(session_id, 3, blocks)['result'], {'outcome': 'injected'})
        self.assertEqual(turn.steering, [])

    def test_shared_steering_completion_and_stop_boundaries(self):
        session_id = self.new_session()
        session = self.server.sessions[session_id]
        turn = session.turn = acp.Turn(2, 'Original')
        self.assertEqual(self.shared_steer(session_id, 3)['result'], {'outcome': 'injected'})
        session.finish_turn(turn)
        self.assertIs(session.turn, turn)
        self.send_cancel(session_id)
        self.assertTrue(turn.cancelled)
        self.assertEqual(turn.steering, [])
        self.assertEqual(self.shared_steer(session_id, 4)['result'],
                         {'outcome': 'promptRequired', 'reason': 'noRunningTurn'})
        session.cancel(None)
        self.assertIsNone(session.turn)
        replacement = session.turn = acp.Turn(5, 'Replacement')
        session.finish_turn(replacement)
        self.assertEqual(self.shared_steer(session_id, 6)['result'],
                         {'outcome': 'promptRequired', 'reason': 'noRunningTurn'})
        self.assertEqual([m['result']['stopReason'] for m in self.messages() if m.get('id') in (2, 5)],
                         ['cancelled', 'end_turn'])
        self.assertIsNone(session.turn)

    def test_steer_without_active_turn_is_rejected(self):
        session_id = self.new_session()
        self.server.handle({'jsonrpc': '2.0', 'id': 3, 'method': '_pgc/steer',
                            'params': {'sessionId': session_id, 'prompt': [{'type': 'text', 'text': 'Extra'}]}})
        self.assertEqual(self.messages()[-1]['error']['code'], -32000)

    def test_repeated_steering_cancels_queued_replacement_without_duplicate_response(self):
        session_id = self.new_session()
        session = self.server.sessions[session_id]
        with mock.patch.object(self.server, 'ensure_worker'):
            self.send_prompt(session_id, 2, 'Original')
            self.send_cancel(session_id)
            self.send_prompt(session_id, 3, 'First steer')
            self.send_cancel(session_id)
            self.send_prompt(session_id, 4, 'Second steer')
            self.send_prompt(session_id, 5, 'Uncancelled concurrent prompt')
        self.assertEqual(session.turn.request_id, 2)
        self.assertEqual(session.next_turn.request_id, 4)
        session.cancel(None)
        session.cancel(None)
        replies = {m['id']: m for m in self.messages() if m.get('id') in (2, 3, 4, 5)}
        self.assertEqual(replies[2]['result'], {'stopReason': 'cancelled'})
        self.assertEqual(replies[3]['result'], {'stopReason': 'cancelled'})
        self.assertNotIn(4, replies)
        self.assertEqual(replies[5]['error']['code'], -32000)
        self.assertEqual(sum(m.get('id') == 2 for m in self.messages()), 1)
        self.assertEqual(sum(m.get('id') == 3 for m in self.messages()), 1)

    def test_replacement_does_not_scan_old_assistant_while_new_turn_is_mounting(self):
        session_id = self.new_session()
        session = self.server.sessions[session_id]
        session.web = self.fake_web('chat')
        interface = mock.Mock(spec=ChatGPTWeb)
        session.ensure_watcher(interface)
        session.watcher.bind_routing_session(session.web, session.routing_id)
        session.turn = acp.Turn(3, 'Steer', previous_user_id='old-user', awaiting_assistant=True)
        interface.latest_user_message.return_value = ('old-user', 'Original')
        interface.latest_message_is_assistant.return_value = True
        self.assertFalse(session.watcher.scan_session(session.web, 1.0))
        interface.latest_assistant_snapshot.assert_not_called()
        interface.latest_user_message.return_value = ('new-user', 'Steer')
        interface.latest_message_is_assistant.return_value = False
        self.assertFalse(session.watcher.scan_session(session.web, 2.0))
        interface.latest_assistant_snapshot.assert_not_called()
        interface.latest_message_is_assistant.return_value = True
        self.assertTrue(session.root_scan_allowed(interface, session.web))
        self.assertFalse(session.turn.awaiting_assistant)

    def test_cancellation_wins_race_with_terminal_response(self):
        session_id = self.new_session()
        session = self.server.sessions[session_id]
        turn = acp.Turn(2, 'Original')
        session.turn = turn
        self.send_cancel(session_id)
        session.finish_turn(turn)
        session.turn_update(turn, {'sessionUpdate': 'agent_message_chunk', 'content': {'type': 'text', 'text': 'Late'}})
        session.cancel(None)
        self.assertEqual([m for m in self.messages() if m.get('id') == 2], [
            {'jsonrpc': '2.0', 'id': 2, 'result': {'stopReason': 'cancelled'}},
        ])
        self.assertFalse(any(m.get('method') == 'session/update' for m in self.messages()))

    def test_tool_activity_emits_matching_call_and_completion(self):
        session_id = self.new_session()
        session = self.server.sessions[session_id]
        request = {'session': session.routing_id, 'id': 'inspect', 'tool': 'status'}
        with mock.patch.object(acp.pgc.toolcall_lib, 'execute', return_value={
            'id': 'inspect', 'tool': 'status', 'ok': True,
        }) as executor:
            result = session.tool_request(request, announce=True)
        self.assertTrue(result['ok'])
        executor.assert_called_once()
        events = [m['params']['update'] for m in self.messages() if m.get('method') == 'session/update']
        self.assertEqual([e['sessionUpdate'] for e in events], ['tool_call', 'tool_call_update'])
        self.assertEqual(events[0]['toolCallId'], events[1]['toolCallId'])
        self.assertEqual(events[1]['status'], 'completed')

    def test_browser_completion_detects_followup_without_tool_call(self):
        session_id = self.new_session()
        session = self.server.sessions[session_id]
        session.turn = acp.Turn(9, 'Next question', previous_user_id='old-user')
        session.web = WebSession('chat-1', 'Project', mock.Mock())
        interface = mock.Mock()
        interface.latest_user_message.return_value = ('new-user', 'Next question')
        interface.is_generating.return_value = False
        interface.latest_assistant_snapshot.return_value = AssistantSnapshot('answer-1', (), text='Done')
        interface.valid_request_from_snapshot.return_value = None
        interface.terminal_response_from_snapshot.return_value = ('Done', 'fingerprint')
        with mock.patch.object(acp.time, 'monotonic', side_effect=[100.0, 100.1, 100.4]):
            session.check_completion(interface)
            self.assertIsNotNone(session.turn)
            session.check_completion(interface)
            self.assertIsNotNone(session.turn)
            session.check_completion(interface)
        self.assertEqual(self.messages()[-2]['params']['update']['content']['text'], 'Done')
        self.assertEqual(self.messages()[-1]['result']['stopReason'], 'end_turn')

    def test_settled_steering_prose_is_emitted_while_tool_is_running(self):
        session = self.server.sessions[self.new_session()]
        turn = acp.Turn(9, 'Original', user_id='steer-user')
        session.turn = turn
        session.web = WebSession('chat-1', 'Project', mock.Mock())
        interface = mock.Mock()
        interface.latest_user_message.return_value = ('steer-user', 'Steering')
        interface.is_generating.return_value = False
        interface.latest_assistant_snapshot.return_value = AssistantSnapshot('ack-answer', (), text='Acknowledged')
        interface.valid_request_from_snapshot.return_value = None
        interface.terminal_response_from_snapshot.return_value = ('Acknowledged', 'ack-fingerprint')
        interface.final_assistant_blocks.return_value = None
        with mock.patch.object(session, 'has_outstanding_tools', return_value=True), \
             mock.patch.object(acp.time, 'monotonic', side_effect=[10.0, 10.4, 10.8]):
            session.check_completion(interface)
            session.check_completion(interface)
            session.check_completion(interface)
            self.assertIs(session.turn, turn)
        chunks = [m['params']['update']['content']['text'] for m in self.messages()
                  if m.get('method') == 'session/update' and m['params']['update']['sessionUpdate'] == 'agent_message_chunk']
        self.assertEqual(chunks, ['Acknowledged'])
        self.assertFalse(any(m.get('id') == 9 for m in self.messages()))
        self.assertIn('ack-answer', turn.finished_stream_message_ids)

    def test_acp_completion_tracks_confirmed_tool_result_user_turn(self):
        session_id = self.new_session()
        session = self.server.sessions[session_id]
        session.turn = acp.Turn(9, 'Question', previous_user_id='older', user_id='prompt-user')
        session.web = WebSession('chat-1', 'Project', mock.Mock())
        # The browser confirmed a later batch after ACP missed the preceding one.
        session.web.terminal_expectation = TerminalExpectation('```\nRESULT\n```', 'missed-result-user')
        interface = mock.Mock()
        interface.latest_user_message.return_value = ('result-user', 'RESULT\n…\nShow more')
        interface.latest_user_matches_submission.return_value = True
        interface.is_generating.side_effect = [True, False, False]
        interface.latest_assistant_snapshot.return_value = AssistantSnapshot('answer-1', (), 'Done')
        interface.valid_request_from_snapshot.return_value = None
        interface.terminal_response_from_snapshot.return_value = ('Done', 'terminal-fingerprint')

        session.check_completion(interface)
        self.assertEqual(session.turn.user_id, 'result-user')
        self.assertIsNone(session.turn.completion_candidate)
        with mock.patch.object(acp.time, 'monotonic', side_effect=[10.0, 10.4]):
            session.check_completion(interface)
            self.assertIsNotNone(session.turn)
            session.check_completion(interface)
        self.assertIsNone(session.turn)
        self.assertEqual(self.messages()[-2]['params']['update']['content']['text'], 'Done')
        self.assertEqual(self.messages()[-1]['result'], {'stopReason': 'end_turn'})
        interface.terminal_response_from_snapshot.assert_called_with(
            session.web, interface.latest_assistant_snapshot.return_value, 'result-user',
        )

    def test_acp_does_not_trust_unmatched_new_user_turn(self):
        session_id = self.new_session()
        session = self.server.sessions[session_id]
        session.turn = acp.Turn(9, 'Question', previous_user_id='older', user_id='prompt-user')
        session.web = WebSession('chat-1', 'Project', mock.Mock())
        session.web.terminal_expectation = TerminalExpectation('```\nRESULT\n```', 'prompt-user')
        interface = mock.Mock()
        interface.latest_user_message.return_value = ('foreign-user', 'Unrelated human message')
        interface.latest_user_matches_submission.return_value = False
        interface.is_generating.return_value = False
        interface.latest_assistant_snapshot.return_value = AssistantSnapshot('answer-1', (), 'Not our response')
        interface.valid_request_from_snapshot.return_value = None
        interface.terminal_response_from_snapshot.return_value = None
        session.check_completion(interface)
        self.assertEqual(session.turn.user_id, 'prompt-user')
        self.assertIsNone(session.turn.completion_candidate)
        self.assertFalse(any(message.get('result', {}).get('stopReason') == 'end_turn'
                             for message in self.messages()))

    def test_recovers_finished_acp_turn_from_persisted_tool_result(self):
        session_id = self.new_session()
        session = self.server.sessions[session_id]
        session.turn = acp.Turn(9, 'Question', user_id='stale-prompt')
        session.web = WebSession('chat-1', 'Project', mock.Mock(), stall_started_at=10.0)
        clean_result = acp.pgc.fenced_result([{'id': 'docs', 'tool': 'run', 'ok': True,
                                               'stdout': json.dumps({'nested': 'value'})}])
        marker = 'PGC delivery ID: ' + 'c' * 32 + '\n\n'
        result = marker + clean_result
        damaged_result = marker + clean_result.replace(chr(92) + chr(34), chr(92) * 2 + chr(34))
        session.web.terminal_expectation = TerminalExpectation(result, 'previous-result')
        request = {'session': session.routing_id, 'calls': [{
            'id': 'docs', 'tool': 'run', 'script': "cat > README.md <<'EOF'\n```sh\nmake\n```\nEOF",
        }]}
        answer = '# Complete\n\nThe experiment passed.'

        def message(message_id, role, text, **fields):
            return {'id': message_id, 'author': {'role': role},
                    'content': {'content_type': 'text', 'parts': [text]}, **fields}

        records = [
            message('previous-result', 'user', 'Previous tool result'),
            message('tool-request', 'assistant', 'Updating the docs.\n\n```json\n'
                    + json.dumps(request, indent=2) + '\n```'),
            message('latest-result', 'user', damaged_result),
            message('final', 'assistant', answer, status='finished_successfully', end_turn=True),
        ]
        payload = {'current_node': 'final', 'messages': records}
        browser = ChatGPTWeb()
        with (mock.patch.object(browser, 'fetch_conversation_payload', return_value=payload) as fetch,
              mock.patch.object(browser, 'final_assistant_blocks') as dom_blocks,
              mock.patch.object(acp.time, 'monotonic') as clock):
            clock.return_value = 24.0
            self.assertFalse(session.recover_completion(browser))
            fetch.assert_not_called()
            clock.return_value = 25.0
            records[-1]['end_turn'] = False
            self.assertFalse(session.recover_completion(browser))
            clock.return_value = 39.0
            records[-1]['end_turn'] = True
            self.assertFalse(session.recover_completion(browser))
            fetch.assert_called_once_with('chat-1', timeout_ms=5_000)
            clock.return_value = 40.0
            records.insert(-1, message('unrelated', 'user', 'My own follow-up'))
            self.assertFalse(session.recover_completion(browser))
            records.pop(-2)
            clock.return_value = 55.0
            records[-1]['content'] = records[1]['content']
            self.assertFalse(session.recover_completion(browser))
            records[-1] = message('final', 'assistant', answer, status='finished_successfully', end_turn=True)
            session.stream_blocks('final', [{'html': '<h1>Complete</h1>'}, {'html': '<p>Partial</p>'}])
            clock.return_value = 70.0
            self.assertTrue(session.recover_completion(browser))
            self.assertFalse(session.recover_completion(browser))
            dom_blocks.assert_not_called()

        self.assertIsNone(session.turn)
        self.assertEqual(''.join(message['params']['update']['content']['text']
                                 for message in self.messages()[-3:-1]), answer)
        self.assertEqual(self.messages()[-1], {'jsonrpc': '2.0', 'id': 9,
                                               'result': {'stopReason': 'end_turn'}})

    def test_complete_never_acknowledges_empty_response(self):
        session_id = self.new_session()
        session = self.server.sessions[session_id]
        session.turn = acp.Turn(9, 'Question')
        for text in ('', '  \n  ', '\t'):
            session.complete(text)
        self.assertEqual(len(self.messages()), 2)
        self.assertIsNotNone(session.turn)
        session.complete('Actual answer')
        self.assertEqual(self.messages()[-2]['params']['update']['content']['text'], 'Actual answer')
        self.assertEqual(self.messages()[-1]['result'], {'stopReason': 'end_turn'})

    def test_followup_waits_for_nonempty_stable_response(self):
        session_id = self.new_session()
        session = self.server.sessions[session_id]
        session.turn = acp.Turn(9, 'Question', previous_user_id='old-user')
        session.web = WebSession('chat-1', 'Project', mock.Mock())
        interface = mock.Mock()
        interface.latest_user_message.return_value = ('new-user', 'Question')
        interface.is_generating.return_value = False
        interface.valid_request_from_snapshot.return_value = None
        interface.latest_assistant_snapshot.side_effect = [
            AssistantSnapshot('answer-1', (), text=''),
            AssistantSnapshot('answer-1', (), text='A partial'),
            AssistantSnapshot('answer-1', (), text='A complete answer'),
            AssistantSnapshot('answer-1', (), text='A complete answer'),
            AssistantSnapshot('answer-1', (), text='A complete answer'),
        ]
        interface.terminal_response_from_snapshot.side_effect = [
            None, ('A partial', 'partial-fp'), ('A complete answer', 'complete-fp'),
            ('A complete answer', 'complete-fp'), ('A complete answer', 'complete-fp'),
        ]
        with mock.patch.object(acp.time, 'monotonic', side_effect=[1.0, 1.1, 1.2, 1.5]):
            for _ in range(4):
                session.check_completion(interface)
                self.assertIsNotNone(session.turn)
            session.check_completion(interface)
        self.assertIsNone(session.turn)
        self.assertEqual(self.messages()[-2]['params']['update']['content']['text'], 'A complete answer')
        self.assertEqual(self.messages()[-1]['result'], {'stopReason': 'end_turn'})

    def test_workspace_is_restored_even_on_error(self):
        session_id = self.new_session()
        session = self.server.sessions[session_id]
        original = os.getcwd()
        def fail():
            self.assertEqual(os.getcwd(), session.cwd)
            raise ValueError('expected')
        with self.assertRaisesRegex(ValueError, 'expected'):
            self.server.in_workspace(session, fail)
        self.assertEqual(os.getcwd(), original)

    def test_managed_watcher_ignores_other_browser_tabs(self):
        interface = mock.Mock()
        own = mock.Mock(url='https://chatgpt.com/c/ours')
        other = mock.Mock(url='https://chatgpt.com/c/theirs')
        interface.pages.return_value = [own, other]
        watcher = WebSessionWatcher(interface, validate_request=mock.Mock(),
                                    execute_request=mock.Mock(), fenced_result=mock.Mock(),
                                    too_long_fallback=mock.Mock(), managed_only=True)
        watcher.sessions['ours'] = WebSession('ours', 'Our chat', own)
        watcher.refresh_sessions()
        self.assertEqual(list(watcher.sessions), ['ours'])
        self.assertNotIn('theirs', watcher.sessions)
        interface.instrument_conversations_responses.assert_called_once_with(own)

    @staticmethod
    def fake_web(conversation_id):
        page = mock.Mock()
        page.url = f'https://chatgpt.com/c/{conversation_id}'
        page.is_closed.return_value = False
        return WebSession(conversation_id, conversation_id, page)

    def test_closed_tab_followup_reopens_original_conversation_without_replay(self):
        session_id = self.new_session()
        session = self.server.sessions[session_id]
        root = self.fake_web('saved-chat')
        old_page = root.page
        old_page.is_closed.return_value = True
        root.seen_fingerprints.add('already-executed')
        pending = PendingResponse('completed result', 'summary')
        root.pending_responses.append(pending)
        interface = mock.Mock(spec=ChatGPTWeb)
        interface.is_connected.return_value = True
        interface.is_generating.return_value = False
        interface.latest_user_message.return_value = ('old-user', 'Old prompt')
        reopened = self.fake_web('saved-chat')
        interface.open_conversation.return_value = reopened
        session.conversation_id = root.conversation_id
        session.web = root
        session.ensure_watcher(interface)
        session.watcher.sessions[root.conversation_id] = root
        session.watcher.bind_routing_session(root, session.routing_id)
        self.server.interface_factory = mock.Mock(return_value=interface)
        submitted = threading.Event()

        def submit(web, text):
            self.assertIs(web, root)
            self.assertIs(web.page, reopened.page)
            self.assertIn('completed result', text)
            self.assertTrue(text.endswith('Resume'))
            submitted.set()

        interface.submit.side_effect = submit
        with mock.patch.object(session.watcher, 'step', return_value=False):
            self.send_prompt(session_id, 50, 'Resume')
            try:
                self.assertTrue(submitted.wait(5))
                self.assertEqual(interface.open_conversation.call_args.args, ('saved-chat',))
                interface.open_conversation.assert_called_once()
                interface.submit.assert_called_once()
                interface.create_root_conversation.assert_not_called()
                self.assertEqual(root.seen_fingerprints, {'already-executed'})
                self.assertIs(session.watcher.sessions_by_routing_id[session.routing_id], root)
                old_page.close.assert_not_called()
            finally:
                self.server.stopping.set()
                self.server.worker.join(timeout=5)

    def test_active_turn_recovers_closed_tab_without_submitting_again(self):
        session_id = self.new_session()
        session = self.server.sessions[session_id]
        interface = mock.Mock(spec=ChatGPTWeb)
        interface.is_connected.return_value = True
        root = self.fake_web('active-recovery')
        old_page = root.page
        reopened = self.fake_web(root.conversation_id)
        interface.create_root_conversation.return_value = root
        interface.open_conversation.return_value = reopened
        self.server.interface_factory = mock.Mock(return_value=interface)
        session.ensure_watcher(interface)
        expectation = TerminalExpectation('tool result', 'previous-user')
        scans = []

        def step():
            scans.append(root.page)
            if len(scans) == 1:
                root.seen_fingerprints.add('claimed-tool')
                root.terminal_expectation = expectation
                old_page.is_closed.return_value = True
            else:
                self.assertIs(root.page, reopened.page)
                self.assertIs(root.terminal_expectation, expectation)
                self.assertEqual(root.seen_fingerprints, {'claimed-tool'})
                session.complete('Recovered response')
            return True

        with (mock.patch.object(session.watcher, 'step', side_effect=step),
              mock.patch.object(session, 'observe_stream'),
              mock.patch.object(session, 'check_completion')):
            self.send_prompt(session_id, 53, 'Start once')
            try:
                deadline = time.monotonic() + 5
                while not any(m.get('id') == 53 for m in self.messages()) and time.monotonic() < deadline:
                    time.sleep(0.01)
                self.assertEqual([m for m in self.messages() if m.get('id') == 53], [
                    {'jsonrpc': '2.0', 'id': 53, 'result': {'stopReason': 'end_turn'}},
                ])
                self.assertEqual(scans, [old_page, reopened.page])
                interface.create_root_conversation.assert_called_once()
                interface.open_conversation.assert_called_once()
                interface.submit.assert_not_called()
            finally:
                self.server.stopping.set()
                self.server.worker.join(timeout=5)

    def test_disconnect_invalidates_all_owned_handles_and_preserves_state(self):
        first = self.server.sessions[self.new_session()]
        second = self.server.sessions[self.new_session()]
        interface = mock.Mock(spec=ChatGPTWeb)
        interface.is_connected.return_value = False
        for session, name in ((first, 'first-chat'), (second, 'second-chat')):
            root = self.fake_web(name)
            root.seen_fingerprints.add(name)
            root.pending_responses.append(PendingResponse(name, name))
            root.terminal_expectation = TerminalExpectation(name, 'previous')
            session.web = root
            session.conversation_id = name
            session.ensure_watcher(interface)
            session.watcher.sessions[name] = root
            session.watcher.bind_routing_session(root, session.routing_id)
        child = self.fake_web('child-chat')
        first.watcher.sessions[child.conversation_id] = child
        first.watcher.bind_routing_session(child, first.routing_id + '::child')
        original = [(web, web.page, web.terminal_expectation) for session in (first, second)
                    for web in session.owned_webs()]
        self.server.ensure_browser_connection(interface)
        interface.close.assert_called_once()
        interface.connect.assert_called_once()
        interface.open_conversation.assert_not_called()
        for web, _, _ in original:
            self.assertIsNone(web.page)
            self.assertIsNone(web.cdp_session)
        interface.open_conversation.side_effect = lambda cid, **kwargs: self.fake_web(cid)
        first.recover_browser_pages(interface)
        second.recover_browser_pages(interface)
        self.assertEqual([call.args[0] for call in interface.open_conversation.call_args_list],
                         ['first-chat', 'child-chat', 'second-chat'])
        for web, old_page, expectation in original:
            self.assertIsNot(web.page, old_page)
            self.assertIs(web.terminal_expectation, expectation)
            old_page.close.assert_not_called()
        self.assertEqual(first.web.seen_fingerprints, {'first-chat'})
        self.assertEqual(second.web.pending_responses[0].result, 'second-chat')
        self.assertIs(first.watcher.sessions_by_routing_id[first.routing_id + '::child'], child)
        interface.submit.assert_not_called()
        interface.create_root_conversation.assert_not_called()

    def test_managed_watcher_retains_missing_tab_and_ignores_duplicate(self):
        session = self.server.sessions[self.new_session()]
        root = self.fake_web('original')
        duplicate = self.fake_web('original')
        root.seen_fingerprints.add('claimed')
        root.pending_responses.append(PendingResponse('result', 'summary'))
        interface = mock.Mock(spec=ChatGPTWeb)
        session.web = root
        session.ensure_watcher(interface)
        session.watcher.sessions[root.conversation_id] = root
        session.watcher.bind_routing_session(root, session.routing_id)
        root.page.is_closed.return_value = True
        for pages in ([], [duplicate.page]):
            interface.pages.return_value = pages
            session.watcher.refresh_sessions()
            self.assertIs(session.watcher.sessions['original'], root)
            self.assertIs(session.watcher.sessions_by_routing_id[session.routing_id], root)
            self.assertIsNot(root.page, duplicate.page)
            self.assertEqual(root.seen_fingerprints, {'claimed'})
            self.assertEqual(root.pending_responses[0].result, 'result')
        interface.instrument_conversations_responses.assert_not_called()

    def test_race_during_submit_is_not_automatically_replayed(self):
        session_id = self.new_session()
        session = self.server.sessions[session_id]
        root = self.fake_web('race-chat')
        session.web = root
        session.conversation_id = root.conversation_id
        interface = mock.Mock(spec=ChatGPTWeb)
        interface.is_connected.return_value = True
        interface.is_generating.return_value = False
        interface.latest_user_message.return_value = ('old-user', 'Old')
        interface.submit.side_effect = RuntimeError(
            'Locator.count: Target page, context or browser has been closed')
        session.ensure_watcher(interface)
        session.watcher.sessions[root.conversation_id] = root
        session.watcher.bind_routing_session(root, session.routing_id)
        self.server.interface_factory = mock.Mock(return_value=interface)
        self.send_prompt(session_id, 51, 'Possibly submitted')
        try:
            deadline = time.monotonic() + 5
            while not any(m.get('id') == 51 for m in self.messages()) and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertEqual(len([m for m in self.messages() if m.get('id') == 51]), 1)
            self.assertIn('Target page', next(m for m in self.messages() if m.get('id') == 51)['error']['message'])
            interface.submit.assert_called_once_with(root, 'Possibly submitted')
            interface.open_conversation.assert_not_called()
            self.assertIsNone(root.page)
            self.assertIsNone(session.turn)
            interface.open_conversation.return_value = self.fake_web('race-chat')
            interface.submit.side_effect = None
            with mock.patch.object(session.watcher, 'step', return_value=False):
                self.send_prompt(session_id, 52, 'Resume explicitly')
                deadline = time.monotonic() + 5
                while interface.submit.call_count < 2 and time.monotonic() < deadline:
                    time.sleep(0.01)
                self.assertEqual(interface.submit.call_count, 2)
                self.assertEqual(interface.submit.call_args.args, (root, 'Resume explicitly'))
                interface.open_conversation.assert_called_once()
                interface.create_root_conversation.assert_not_called()
        finally:
            self.server.stopping.set()
            self.server.worker.join(timeout=5)

    # The Grok adapter is a protocol compatibility mode of the same server.
    # Exercise the identical recovery regressions with that mode enabled.
    def test_grok_closed_tab_followup_reopens_original_conversation_without_replay(self):
        self.server.grok_compat = 'full-access'
        self.test_closed_tab_followup_reopens_original_conversation_without_replay()

    def test_grok_active_turn_recovers_closed_tab_without_submitting_again(self):
        self.server.grok_compat = 'full-access'
        self.test_active_turn_recovers_closed_tab_without_submitting_again()

    def test_grok_disconnect_invalidates_all_owned_handles_and_preserves_state(self):
        self.server.grok_compat = 'full-access'
        self.test_disconnect_invalidates_all_owned_handles_and_preserves_state()

    def test_grok_managed_watcher_retains_missing_tab_and_ignores_duplicate(self):
        self.server.grok_compat = 'full-access'
        self.test_managed_watcher_retains_missing_tab_and_ignores_duplicate()

    def test_grok_race_during_submit_is_not_automatically_replayed(self):
        self.server.grok_compat = 'full-access'
        self.test_race_during_submit_is_not_automatically_replayed()

    def test_close_before_first_prompt_needs_no_browser_and_is_idempotent(self):
        session_id = self.new_session()
        for request_id in (2, 3):
            self.server.handle({'jsonrpc': '2.0', 'id': request_id, 'method': 'session/close',
                                'params': {'sessionId': session_id}})
            self.assertEqual(self.messages()[-1]['result'], {})
        self.assertNotIn(session_id, self.server.sessions)
        self.assertIsNone(self.server.worker)

    def test_cleanup_closes_only_owned_conversation_pages_and_subagents(self):
        session_id = self.new_session()
        session = self.server.sessions[session_id]
        root = self.fake_web('root-chat')
        child = self.fake_web('child-chat')
        repurposed = self.fake_web('old-chat')
        repurposed.page.url = 'https://example.com/a-user-page'
        unrelated = self.fake_web('unrelated-chat')
        cdp = mock.Mock()
        root.cdp_session = cdp
        session.web = root
        session.watcher = mock.Mock()
        session.watcher.sessions = {
            'root-chat': root, 'child-chat': child, 'old-chat': repurposed,
        }
        session.watcher.sessions_by_routing_id = {'root': root}
        session.close_owned_tabs()
        root.page.close.assert_called_once_with()
        cdp.detach.assert_called_once_with()
        child.page.close.assert_called_once_with()
        repurposed.page.close.assert_not_called()
        unrelated.page.close.assert_not_called()
        self.assertEqual(session.watcher, None)
        self.assertIsNone(session.web)

    def test_failed_tab_close_keeps_ownership_for_retry(self):
        session_id = self.new_session()
        session = self.server.sessions[session_id]
        root = self.fake_web('retry-chat')
        root.page.close.side_effect = RuntimeError('temporary CDP error')
        session.web = root
        with self.assertRaisesRegex(RuntimeError, 'temporary CDP error'):
            session.close_owned_tabs()
        self.assertIs(session.web, root)
        root.page.close.side_effect = None
        session.close_owned_tabs()
        self.assertEqual(root.page.close.call_count, 2)
        self.assertIsNone(session.web)

    def test_close_active_turn_cancels_then_closes_and_rejects_new_prompt(self):
        session_id = self.new_session()
        session = self.server.sessions[session_id]
        root = self.fake_web('active-chat')
        session.web = root
        session.turn = acp.Turn(30, 'Still working')
        with mock.patch.object(self.server, 'ensure_worker'):
            self.server.handle({'jsonrpc': '2.0', 'id': 31, 'method': 'session/close',
                                'params': {'sessionId': session_id}})
            self.server.handle({'jsonrpc': '2.0', 'id': 32, 'method': 'session/close',
                                'params': {'sessionId': session_id}})
        self.assertEqual(self.server.jobs.get_nowait(), ('close', session_id))
        self.assertTrue(session.closing)
        self.assertTrue(session.turn.cancelled)
        self.server.handle({'jsonrpc': '2.0', 'id': 33, 'method': 'session/prompt',
                            'params': {'sessionId': session_id, 'prompt': [{'type': 'text', 'text': 'No'}]}})
        self.assertEqual(self.messages()[-1]['error']['code'], -32000)
        self.server.finish_close(session, None)
        root.page.close.assert_called_once_with()
        self.assertNotIn(session_id, self.server.sessions)
        by_id = {m['id']: m for m in self.messages() if 'id' in m}
        self.assertEqual(by_id[30]['result'], {'stopReason': 'cancelled'})
        self.assertEqual(by_id[31]['result'], {})
        self.assertEqual(by_id[32]['result'], {})

    def test_real_entrypoint_emits_only_jsonrpc_on_stdout(self):
        script = Path(acp.__file__).with_name('poor_girls_codex.py')
        lines = [
            {'jsonrpc': '2.0', 'id': 10, 'method': 'initialize',
             'params': {'protocolVersion': 2, 'clientCapabilities': {}}},
            {'jsonrpc': '2.0', 'id': 11, 'method': 'session/new',
             'params': {'cwd': str(Path(self.directory.name).resolve()), 'mcpServers': []}},
        ]
        proc = subprocess.run([sys.executable, str(script), 'acp'],
                              input='\n'.join(map(json.dumps, lines)) + '\n',
                              text=True, capture_output=True, timeout=15, check=True,
                                env={**os.environ, 'PGC_ACP_SESSION_DIR': str(Path(self.directory.name) / 'stdio-sessions')})
        result = [json.loads(line) for line in proc.stdout.splitlines()]
        self.assertEqual(len(result), 2)
        self.assertEqual([m['id'] for m in result], [10, 11])
        self.assertEqual(result[0]['result']['protocolVersion'], 1)
        self.assertIn('sessionId', result[1]['result'])
        self.assertEqual(result[1]['result']['configOptions'][0]['category'], 'thought_level')


if __name__ == '__main__':
    unittest.main()
