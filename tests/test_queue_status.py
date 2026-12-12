from __future__ import annotations

import io
import json
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

import acp_server as acp
import poor_girls_codex as pgc
from acp_session_store import AcpSessionStore
from chatgpt_web import ChatGPTWeb, WebSession, MessageTooLongError, ChatGPTPageError
from queue_status import QueueStatus, HISTORY_LIMIT


class QueueStatusTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.output = io.StringIO()
        self.server = acp.AcpServer(writer=self.output, session_store=AcpSessionStore(Path(directory.name) / 'sessions'))
        self.addCleanup(self.server.tool_executor.shutdown, wait=True)
        self.server.worker = threading.current_thread()
        self.server.initialized = True
        self.session = acp.AcpSession(self.server, 'test-session', directory.name)
        self.server.sessions[self.session.session_id] = self.session
        self.session.turn = acp.Turn(1, 'Work')
        self.root = WebSession('chat', 'root', mock.Mock())
        self.session.web = self.root
        self.interface = mock.Mock(spec=ChatGPTWeb)
        self.interface.is_generating.return_value = False
        self.interface.composer_text.return_value = ''
        self.interface.latest_message_is_assistant.return_value = True
        self.interface.latest_user_message.return_value = ('old-user', 'Work')
        self.interface.latest_too_long_error_id.return_value = None
        self.session.ensure_watcher(self.interface)
        self.watcher = self.session.watcher
        self.watcher.sessions[self.root.conversation_id] = self.root
        self.watcher.bind_routing_session(self.root, self.session.routing_id)

    def dispatch(self, *calls):
        request = {'session': self.session.routing_id, 'calls': list(calls)}
        self.session.validate(request)
        self.assertTrue(self.session.defer_tool_request(self.interface, self.root, None, request, [], {}))

    def snapshot(self):
        self.server.handle({'jsonrpc': '2.0', 'id': 9, 'method': '_pgc/queue_status',
                            'params': {'sessionId': self.session.session_id}})
        return json.loads(self.output.getvalue().splitlines()[-1])['result']

    def rows(self):
        return {row['id']: row for row in self.snapshot()['calls']}

    def wait_until(self, predicate, timeout=5):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if predicate():
                return
            time.sleep(0.05)
        self.fail('condition did not become true')

    def test_status_bypasses_blocked_real_executor_and_tracks_delivery(self):
        release = Path(self.session.cwd) / 'release'
        self.addCleanup(release.touch)
        self.dispatch({'tool': 'run', 'id': 'build', 'timeout_seconds': 15,
                       'script': 'printf live-out; printf live-err >&2; while ! test -e release; do sleep 0.1; done; printf done'},
                      {'tool': 'run', 'id': 'later', 'script': 'exit 7'})
        self.dispatch({'tool': 'status', 'id': 'other-batch'})
        self.wait_until(lambda: self.rows()['build'].get('recent_stdout') == 'live-out')
        rows = self.rows()
        self.assertEqual(rows['build']['state'], 'running')
        self.assertEqual(rows['build']['timeout_seconds'], 15)
        self.assertEqual(rows['build']['recent_stderr'], 'live-err')
        self.assertGreater(rows['build']['elapsed_seconds'], 0)
        self.assertTrue(any(p['role'] == 'command' for p in rows['build']['active_subprocesses']))
        self.assertEqual(rows['later']['state'], 'queued')
        self.assertEqual(rows['other-batch']['state'], 'queued')
        with mock.patch.object(self.server.tool_executor, 'submit', side_effect=AssertionError('status queued')):
            self.dispatch({'tool': 'queue_status', 'id': 'peek'})
        self.assertFalse(release.exists())
        self.assertEqual(len(self.session.async_batches), 2)
        result = json.loads(self.root.pending_responses[0].result.strip().strip('`').strip())[0]
        self.assertEqual(result['counts']['running'], 1)
        self.assertEqual(result['counts']['queued'], 2)
        self.assertNotIn('peek', self.rows())
        self.assertTrue(self.watcher.deliver_session(self.root, time.monotonic()))
        self.assertFalse(release.exists())
        release.touch()
        for batch in self.session.async_batches:
            batch[-1].result(timeout=5)
        self.session.drain_tool_results()
        rows = self.rows()
        self.assertEqual(rows['build']['state'], 'completed')
        self.assertEqual(rows['build']['recent_stdout'], 'live-outdone')
        self.assertEqual(rows['build']['active_subprocesses'], [])
        self.assertEqual(rows['later']['state'], 'failed')
        self.assertEqual(rows['later']['exit_code'], 7)
        self.assertEqual(rows['build']['delivery_state'], 'pending')
        self.root.terminal_expectation = None
        self.interface.submit.side_effect = RuntimeError('send blocked')
        self.assertFalse(self.watcher.deliver_session(self.root, time.monotonic()))
        self.assertEqual(self.rows()['build']['delivery_state'], 'retrying')
        self.interface.submit.side_effect = None
        self.assertTrue(self.watcher.deliver_session(self.root, time.monotonic() + 10))
        submitted = self.interface.submit.call_args.args[1]
        self.assertEqual(self.rows()['build']['delivery_state'], 'submitted')
        self.assertFalse(self.rows()['build']['delivered_to_chatgpt'])
        self.interface.latest_user_message.return_value = ('human', 'unrelated')
        self.watcher.acknowledge_queue_delivery(self.root)
        self.assertFalse(self.rows()['build']['delivered_to_chatgpt'])
        self.interface.latest_user_message.return_value = ('new-user', submitted.splitlines()[0])
        self.watcher.acknowledge_queue_delivery(self.root)
        self.assertTrue(self.rows()['build']['delivered_to_chatgpt'])
        self.assertEqual(self.rows()['later']['delivery_id'], ChatGPTWeb.delivery_id(submitted))

    def test_replacement_prompt_recovers_original_queue_delivery_after_uncertain_send(self):
        self.dispatch({'tool': 'run', 'id': 'finished', 'script': 'printf done'})
        self.session.async_batches[0][-1].result(timeout=5)
        self.session.drain_tool_results()
        self.assertEqual(self.rows()['finished']['delivery_state'], 'pending')
        turn = acp.Turn(2, 'Replacement instruction')
        self.session.turn = turn
        self.interface.raise_for_page_error.return_value = None
        error = ChatGPTPageError('A temporary limit is preventing this chat from loading.')
        error.submission_uncertain = True
        self.interface.submit.side_effect = error
        with self.assertRaises(ChatGPTPageError):
            self.session.start(self.interface)
        submitted = self.interface.submit.call_args.args[1]
        delivery_id = ChatGPTWeb.delivery_id(submitted)
        self.assertIsNotNone(delivery_id)
        self.assertEqual(turn.uncertain_start_submission, submitted)
        self.assertEqual(self.rows()['finished']['delivery_state'], 'pending')
        self.interface.submit.side_effect = None
        self.interface.latest_user_message.return_value = ('new-user', submitted)
        self.interface.latest_user_matches_submission.return_value = True
        self.session.start(self.interface)
        self.interface.submit.assert_called_once()
        self.interface.latest_user_matches_submission.assert_called_once_with(self.root, submitted)
        self.assertIsNone(turn.uncertain_start_submission)
        self.assertEqual(self.root.pending_responses, [])
        self.assertEqual(self.rows()['finished']['delivery_id'], delivery_id)
        self.watcher.acknowledge_queue_delivery(self.root)
        self.assertTrue(self.rows()['finished']['delivered_to_chatgpt'])

    def test_steer_between_real_queued_calls_preserves_execution_order(self):
        release = Path(self.session.cwd) / 'release-first'
        release_second = Path(self.session.cwd) / 'release-second'
        self.addCleanup(release.touch)
        self.addCleanup(release_second.touch)
        self.session.stream_blocks('before-steer', [{'html': '<p>Starting build</p>'}], final=True)
        self.dispatch({'tool': 'run', 'id': 'first', 'timeout_seconds': 15,
                       'script': 'printf first; while ! test -e release-first; do sleep 0.1; done'},
                      {'tool': 'run', 'id': 'second', 'timeout_seconds': 15,
                       'script': 'printf second; while ! test -e release-second; do sleep 0.1; done'})

        def updates():
            return [event['params']['update'] for event in
                    map(json.loads, self.output.getvalue().splitlines())
                    if event.get('method') == 'session/update']

        self.wait_until(lambda: self.rows()['first'].get('recent_stdout') == 'first')
        self.assertEqual(self.rows()['second']['state'], 'queued')
        self.assertEqual([u['sessionUpdate'] for u in updates()],
                         ['agent_message_chunk', 'tool_call'])
        first_id = updates()[-1]['toolCallId']
        self.session.steering_submitted(self.root)
        self.session.stream_blocks('after-steer', [{'html': '<p>Continuing</p>'}], final=True)
        release.touch()
        self.wait_until(lambda: self.rows()['second'].get('recent_stdout') == 'second')
        events = updates()
        self.assertEqual([u['sessionUpdate'] for u in events],
                         ['agent_message_chunk', 'tool_call', 'agent_message_chunk',
                          'tool_call_update', 'tool_call'])
        self.assertEqual(events[2]['messageId'], 'after-steer')
        self.assertEqual(events[3]['toolCallId'], first_id)
        self.assertEqual(events[3]['status'], 'completed')
        self.assertNotEqual(events[4]['toolCallId'], first_id)
        self.assertEqual(events[4]['status'], 'in_progress')
        self.assertEqual(self.rows()['first']['state'], 'completed')
        release_second.touch()
        self.session.async_batches[0][-1].result(timeout=5)
        self.session.drain_tool_results()
        self.assertEqual(updates()[-1]['toolCallId'], events[4]['toolCallId'])
        self.assertEqual(updates()[-1]['status'], 'completed')

    def test_timeout_skip_summary_and_restart(self):
        self.dispatch({'tool': 'run', 'id': 'timeout', 'timeout_seconds': 1,
                       'script': 'printf before-timeout; sleep 10', 'stop_on_error': True},
                      {'tool': 'run', 'id': 'skip', 'script': 'touch should-not-exist'})
        self.session.async_batches[0][-1].result(timeout=5)
        self.session.drain_tool_results()
        rows = self.rows()
        self.assertEqual(rows['timeout']['state'], 'failed')
        self.assertIn('timed out', rows['timeout']['error'])
        self.assertEqual(rows['timeout']['recent_stdout'], 'before-timeout')
        self.assertTrue(rows['skip']['skipped'])
        self.assertFalse(Path(self.session.cwd, 'should-not-exist').exists())
        self.interface.submit.side_effect = [MessageTooLongError('large'), None]
        self.assertTrue(self.watcher.deliver_session(self.root, time.monotonic()))
        self.assertEqual(self.rows()['timeout']['delivery_format'], 'summary')
        self.interface.latest_too_long_error_id.return_value = 'rejected'
        self.assertTrue(self.watcher.recover_rejected_submission(self.root))
        self.assertEqual(self.rows()['timeout']['delivery_state'], 'pending')
        self.interface.submit.side_effect = None
        self.assertTrue(self.watcher.deliver_session(self.root, time.monotonic()))
        submitted = self.interface.submit.call_args.args[1]
        self.interface.latest_user_message.return_value = ('new-user', submitted)
        self.watcher.acknowledge_queue_delivery(self.root)
        self.assertTrue(self.rows()['timeout']['delivered_to_chatgpt'])
        expected = self.snapshot()
        self.server.restore_snapshot(self.server.restart_snapshot())
        self.assertEqual(expected, self.snapshot())

    def test_closed_output_streams_keep_tails_until_timeout(self):
        self.dispatch({'tool': 'run', 'id': 'closed', 'timeout_seconds': 3,
                       'script': 'printf closed-out; printf closed-err >&2; exec 1>&- 2>&-; exec sleep 20'})
        self.wait_until(lambda: self.rows()['closed'].get('recent_stdout') == 'closed-out')
        time.sleep(1.1)  # More than two former communicate polling intervals.
        row = self.rows()['closed']
        self.assertEqual(row['state'], 'running')
        self.assertEqual(row['recent_stdout'], 'closed-out')
        self.assertEqual(row['recent_stderr'], 'closed-err')
        self.session.async_batches[0][-1].result(timeout=5)
        self.session.drain_tool_results()
        row = self.rows()['closed']
        self.assertEqual(row['state'], 'failed')
        self.assertIn('timed out', row['error'])
        self.assertEqual(row['recent_stdout'], 'closed-out')
        self.assertEqual(row['recent_stderr'], 'closed-err')
        self.assertEqual(row['active_subprocesses'], [])

    def test_reader_path_does_not_require_browser_or_executor(self):
        registry = self.server.queue_status
        registry.admit(self.session.routing_id + '::child', [{'tool': 'run', 'id': 'child'}])
        registry.admit('foreign', [{'tool': 'run', 'id': 'private'}])
        with mock.patch.object(self.server.tool_executor, 'submit', side_effect=AssertionError('queued')), \
                mock.patch.object(self.interface, 'latest_user_message', side_effect=AssertionError('browser')):
            self.assertEqual(set(self.rows()), {'child'})
        self.server.handle({'jsonrpc': '2.0', 'id': 10, 'method': '_pgc/queue_status',
                            'params': {'sessionId': 'foreign'}})
        self.assertIn('error', json.loads(self.output.getvalue().splitlines()[-1]))

    def test_bounded_history_and_standalone_validation(self):
        registry = QueueStatus()
        for i in range(HISTORY_LIMIT + 5):
            keys = registry.admit('root', [{'id': i, 'tool': 'read'}])
            registry.start(keys[0])
            registry.finish(keys[0], {'ok': True})
            registry.delivery(keys, 'acknowledged')
        self.assertEqual(len(registry.snapshot('root')['calls']), HISTORY_LIMIT)
        with self.assertRaisesRegex(ValueError, 'standalone'):
            pgc.validate_web_session_request({'session': 'root', 'calls': [
                {'tool': 'queue_status'}, {'tool': 'status'}]}, 'root')
        self.assertIn('queue_status {}', self.session.bootstrap('Work'))


if __name__ == '__main__':
    unittest.main()
