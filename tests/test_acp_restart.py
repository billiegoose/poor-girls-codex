from __future__ import annotations

import base64
import io
import json
import os
import pickle
import queue
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

import acp_server as acp
from acp_session_store import AcpSessionStore
from chatgpt_web import ImageAttachment, PendingResponse, TerminalExpectation, WebSession


class AcpRestartTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.cwd = str(Path(self.temp.name).resolve())
        self.output = io.StringIO()
        self.server = acp.AcpServer(
            writer=self.output, session_store=AcpSessionStore(Path(self.cwd) / 'sessions'),
        )
        self.server.initialized = True

    def session(self, suffix='1'):
        session = acp.AcpSession(self.server, 'pgc-' + suffix * 24, self.cwd)
        self.server.sessions[session.session_id] = session
        browser = mock.Mock()
        session.ensure_watcher(browser)
        root = WebSession('chat-' + suffix, 'Root', mock.Mock())
        root.page.url = 'https://chatgpt.com/c/' + root.conversation_id
        session.web = root
        session.conversation_id = root.conversation_id
        session.watcher.sessions[root.conversation_id] = root
        session.watcher.bind_routing_session(root, session.routing_id)
        return session, browser, root

    def test_restart_is_advertised_and_uses_root_only_standalone_validation(self):
        session, _, root = self.session()
        self.assertIn('restart {}', session.bootstrap('Task'))
        request = {'session': session.routing_id, 'tool': 'restart'}
        session.validate(request)
        with self.assertRaisesRegex(ValueError, 'standalone'):
            session.validate({'session': session.routing_id, 'calls': [
                {'tool': 'restart'}, {'tool': 'status'},
            ]})
        denied = session.watcher.execute_orchestration_tool(
            root, session.routing_id + '::child', request, 0,
        )
        self.assertFalse(denied['ok'])
        self.assertIsNone(session.watcher.restart_session)

    def test_restart_waits_for_ack_and_delivery_in_every_acp_session(self):
        session, browser, root = self.session()
        other, _, other_root = self.session('2')
        session.watcher.execute_orchestration_tool(root, session.routing_id, {'tool': 'restart'}, 0)
        self.assertFalse(self.server.restart_ready())
        session.watcher.restart_acknowledgement = TerminalExpectation('ACK', 'before')
        browser.latest_user_message.return_value = ('before', 'ACK')
        self.assertFalse(self.server.restart_ready())
        browser.latest_user_message.return_value = ('after', 'ACK')
        other_root.pending_responses.append(PendingResponse('pending', 'fallback'))
        self.assertFalse(self.server.restart_ready())
        other_root.pending_responses.clear()
        self.assertTrue(self.server.restart_ready())

    def test_handoff_restores_active_turn_subagents_and_queued_input_without_replay(self):
        session, _, root = self.session()
        image = ImageAttachment('image.png', 'image/png', b'pixels')
        session.turn = acp.Turn(
            12, 'Task', user_id='ack', streamed_blocks=['Hello'],
            streamed_message_id='answer', streamed_markdown='Hello', images=(image,),
        )
        root.seen_fingerprints.add('already-executed')
        root.terminal_expectation = TerminalExpectation('ACK', 'prompt', 'ack')
        root.last_submitted_responses = [PendingResponse(
            'ACK', 'fallback', progress=threading.Lock(), images=(image,),
        )]
        child = WebSession('child-chat', 'Child', mock.Mock(), seen_fingerprints={'child-tool'})
        session.watcher.sessions[child.conversation_id] = child
        session.watcher.bind_routing_session(child, session.routing_id + '::worker')
        session.tool_counter = 9
        queued = acp.AcpSession(self.server, 'pgc-' + '2' * 24, self.cwd)
        queued.turn = acp.Turn('queued-request', 'Not submitted yet', images=(image,))
        self.server.sessions[queued.session_id] = queued
        self.server.jobs.put(('prompt', queued.session_id))
        self.server.input_buffer = b'{"jsonrpc":"2.0","id":'
        state = pickle.loads(pickle.dumps(self.server.restart_snapshot()))
        self.server.restore_snapshot(state)
        restored = self.server.sessions[session.session_id]
        self.assertEqual(restored.turn, session.turn)
        self.assertEqual(restored.tool_counter, 9)
        self.assertEqual(self.server.input_buffer, b'{"jsonrpc":"2.0","id":')
        self.assertEqual(self.server.jobs.get_nowait(), ('prompt', queued.session_id))
        self.assertEqual(self.server.sessions[queued.session_id].turn, queued.turn)
        pages = [mock.Mock(url='https://chatgpt.com/c/' + cid) for cid in ('chat-1', 'child-chat')]
        browser = mock.Mock()
        browser.pages.return_value = pages
        restored.restore_browser(browser)
        self.assertIs(restored.web.page, pages[0])
        self.assertEqual(restored.web.seen_fingerprints, {'already-executed'})
        self.assertEqual(restored.web.terminal_expectation, root.terminal_expectation)
        self.assertIsNone(restored.web.last_submitted_responses[0].progress)
        self.assertEqual(restored.web.last_submitted_responses[0].images, (image,))
        self.assertEqual(restored.watcher.sessions['child-chat'].seen_fingerprints, {'child-tool'})
        self.assertIsNone(restored.watcher.restart_session)
        self.assertIsNone(restored.restart_webs)
        browser.submit.assert_not_called()
        browser.create_root_conversation.assert_not_called()
        browser.open_conversation.assert_not_called()
        browser.conversation_protocol_state.assert_not_called()
        restored.complete('Hello world')
        replies = [json.loads(line) for line in self.output.getvalue().splitlines()]
        self.assertEqual(replies[-1], {'jsonrpc': '2.0', 'id': 12, 'result': {'stopReason': 'end_turn'}})

    def test_handoff_preserves_cancelled_turn_and_queued_steer(self):
        session, _, root = self.session()
        session.turn = acp.Turn(2, 'Original', cancelled=True, cancellation_reported=True)
        session.next_turn = acp.Turn(3, 'Steer', started=False)
        root.pending_responses.append(PendingResponse('completed output', 'summary'))
        self.server.jobs.put(('cancel', session.session_id))
        self.server.jobs.put(('prompt', session.session_id))
        self.server.restore_snapshot(pickle.loads(pickle.dumps(self.server.restart_snapshot())))
        restored = self.server.sessions[session.session_id]
        self.assertEqual(restored.turn, session.turn)
        self.assertEqual(restored.next_turn, session.next_turn)
        self.assertEqual(restored.restart_webs[0].pending_responses[0].result, 'completed output')
        self.assertEqual(self.server.jobs.get_nowait(), ('cancel', session.session_id))
        self.assertEqual(self.server.jobs.get_nowait(), ('prompt', session.session_id))
        restored.cancel(None)
        self.assertEqual(self.output.getvalue(), '')

    def test_exec_failure_keeps_the_connection_and_restores_worker(self):
        session, _, _ = self.session()
        session.turn = acp.Turn(8, 'Continue')
        self.server.restarting.set()
        with (mock.patch.object(acp.os, 'execve', side_effect=OSError('exec denied')) as execute,
              mock.patch.object(self.server, 'ensure_worker') as worker):
            with self.assertRaisesRegex(OSError, 'exec denied'):
                self.server.exec_restart()
        self.assertFalse(self.server.restarting.is_set())
        worker.assert_called_once()
        self.assertEqual(self.server.sessions[session.session_id].turn.request_id, 8)
        self.assertEqual(execute.call_args.args[1][-3:], ['acp', '--cdp-url', self.server.cdp_url])
        self.assertIn('PGC_ACP_RESTART_FD', execute.call_args.args[2])
        self.assertFalse(self.output.closed)

    def test_failed_reconnection_errors_the_active_prompt_without_replay(self):
        session, browser, _ = self.session()
        session.turn = acp.Turn('outstanding', 'Do not replay')
        self.server.restore_snapshot(self.server.restart_snapshot())
        browser.connect.side_effect = RuntimeError('CDP unavailable')
        self.server.interface_factory = mock.Mock(return_value=browser)
        # Exercise startup and cleanup without entering the scheduler loop.
        self.server.stopping.set()
        self.server.worker_loop()
        reply = json.loads(self.output.getvalue())
        self.assertEqual(reply['id'], 'outstanding')
        self.assertEqual(reply['error']['code'], -32000)
        self.assertIn('CDP unavailable', reply['error']['message'])
        self.assertIsNone(self.server.sessions[session.session_id].turn)
        browser.submit.assert_not_called()
        browser.create_root_conversation.assert_not_called()
        browser.close.assert_called_once()

    def test_stdio_reader_accepts_large_images_and_a_final_line_without_newline(self):
        session, _, _ = self.session()
        pixels = bytes.fromhex('89504e470d0a1a0a') + b'x' * 200000
        requests = [{
            'jsonrpc': '2.0', 'id': 2, 'method': 'session/prompt',
            'params': {'sessionId': session.session_id, 'prompt': [
                {'type': 'text', 'text': 'Inspect this ☃'},
                {'type': 'image', 'mimeType': 'image/png', 'data': base64.b64encode(pixels).decode()},
            ]},
        }, {
            'jsonrpc': '2.0', 'id': 3, 'method': 'session/set_config_option',
            'params': {'sessionId': session.session_id, 'configId': 'thinking_effort', 'value': 'instant'},
        }]
        payload = b'invalid json\n' + '\n'.join(json.dumps(r, ensure_ascii=False) for r in requests).encode()
        input_fd, output_fd = os.pipe()

        def write_input():
            with os.fdopen(output_fd, 'wb', buffering=0) as writer:
                remaining = memoryview(payload)
                while remaining:
                    remaining = remaining[writer.write(remaining):]

        writer = threading.Thread(target=write_input, daemon=True)
        writer.start()
        with os.fdopen(input_fd) as reader, mock.patch.object(self.server, 'ensure_worker'):
            self.server.serve(reader)
        writer.join(timeout=2)
        self.assertFalse(writer.is_alive())
        self.assertEqual(session.turn.prompt, 'Inspect this ☃')
        self.assertEqual(session.turn.images[0].data, pixels)
        self.assertEqual(session.thinking_effort, 'instant')
        replies = [json.loads(line) for line in self.output.getvalue().splitlines()]
        self.assertEqual(replies[0]['error']['code'], -32700)
        self.assertEqual(replies[1]['id'], 3)

    def test_real_exec_preserves_pid_stdio_and_the_outstanding_prompt(self):
        trace = Path(self.cwd) / 'trace.jsonl'
        Path(self.cwd, 'sitecustomize.py').write_text('from acp_restart_fake import install\ninstall()\n')
        repo = Path(acp.__file__).parent
        env = {
            **os.environ, 'PGC_ACP_SESSION_DIR': str(Path(self.cwd) / 'sessions'),
            'PGC_TEST_RESTART_TRACE': str(trace),
            'PYTHONPATH': os.pathsep.join((self.cwd, str(repo / 'tests'), str(repo))),
        }
        proc = subprocess.Popen(
            [sys.executable, str(repo / 'poor_girls_codex.py'), 'acp'],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, env=env,
        )
        self.addCleanup(lambda: proc.poll() is None and proc.kill())
        messages = queue.Queue()

        def read_output():
            for line in proc.stdout:
                messages.put(json.loads(line))

        reader = threading.Thread(target=read_output, daemon=True)
        reader.start()

        def send(request_id, method, params):
            proc.stdin.write(json.dumps({'jsonrpc': '2.0', 'id': request_id,
                                        'method': method, 'params': params}) + '\n')
            proc.stdin.flush()

        send(1, 'initialize', {'protocolVersion': 1})
        self.assertEqual(messages.get(timeout=10)['id'], 1)
        send(2, 'session/new', {'cwd': self.cwd})
        session_id = messages.get(timeout=10)['result']['sessionId']
        send(3, 'session/prompt', {'sessionId': session_id, 'prompt': [{'type': 'text', 'text': 'Restart'}]})
        # Leave half a JSON-RPC line in flight while the browser requests exec.
        # It may be in the reader's buffer or still in the pipe at the boundary.
        followup = json.dumps({'jsonrpc': '2.0', 'id': 4, 'method': 'session/set_config_option',
                              'params': {'sessionId': session_id, 'configId': 'thinking_effort',
                                         'value': 'instant'}}) + '\n'
        split = len(followup) // 2
        proc.stdin.write(followup[:split])
        proc.stdin.flush()
        answer, result = messages.get(timeout=10), messages.get(timeout=10)
        self.assertEqual(answer['params']['update']['content']['text'], 'Continued after restart')
        self.assertEqual(result, {'jsonrpc': '2.0', 'id': 3, 'result': {'stopReason': 'end_turn'}})
        proc.stdin.write(followup[split:])
        proc.stdin.flush()
        self.assertEqual(messages.get(timeout=10)['result']['configOptions'][0]['currentValue'], 'instant')
        proc.stdin.close()
        proc.wait(timeout=10)
        reader.join(timeout=2)
        diagnostics = proc.stderr.read()
        proc.stdout.close()
        proc.stderr.close()
        self.assertEqual(proc.returncode, 0, diagnostics)
        events = [json.loads(line) for line in trace.read_text().splitlines()]
        names = [event['event'] for event in events]
        self.assertEqual(names.count('code loaded'), 2)
        self.assertEqual({event['pid'] for event in events}, {proc.pid})
        self.assertEqual(names.count('prompt submitted'), 1)
        self.assertEqual(names.count('restart executed'), 1)
        self.assertLess(names.index('task continued'), names.index('tab closed'))
        self.assertTrue(messages.empty())


if __name__ == '__main__':
    unittest.main()
