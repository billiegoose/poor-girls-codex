from __future__ import annotations

import io
import json
import shlex
import unittest
from unittest import mock

import acp_server as acp
from acp_markdown import html_to_markdown
from acp_tool_display import display_name, display_title, display_input, display_output
from chatgpt_web import AssistantSnapshot, ChatGPTWeb, WebSession, raw_assistant_markdown


def code_widget(label, content, *, language=None):
    from html import escape
    attrs = f' data-language="{escape(language, quote=True)}"' if language else ''
    return (
        '<div data-client-defined-widget="code_block">'
        f'<div data-chatgpt-copy-code="{escape(content, quote=True)}">'
        '<div data-code-block="true" data-markdown-copy="code-block">'
        '<div data-markdown-copy="exclude"><svg></svg>'
        f'<div class="min-w-0 truncate flex-1">{escape(label)}</div>'
        '<button>Copy code</button></div><div><div>'
        f'<pre><code{attrs}><span>{escape(content)}</span></code></pre>'
        '</div></div></div></div></div>'
    )


class MarkdownTests(unittest.TestCase):
    def test_native_code_widget_preserves_custom_fence_and_exact_payload(self):
        payload = json.dumps({'summary': 'hello <world>', 'about': '**bold**\nnext'}, indent=2)
        expected = '```yardmaster-result\n' + payload + '\n```'
        self.assertEqual(html_to_markdown(code_widget('yardmaster-result', payload)), expected)
        self.assertEqual(html_to_markdown('<p>Before</p>' + code_widget('yardmaster-result', payload)
                                          + '<p>After</p>'), 'Before\n\n' + expected + '\n\nAfter')

    def test_code_widget_header_is_metadata_not_prose(self):
        self.assertEqual(html_to_markdown(code_widget('Python', 'print(42)')), '```python\nprint(42)\n```')
        self.assertEqual(html_to_markdown(code_widget('JSON', '{"a":1}')), '```json\n{"a":1}\n```')
        self.assertEqual(html_to_markdown(code_widget('Plain text', '  hello\n\n')), '```\n  hello\n\n\n```')
        self.assertEqual(html_to_markdown(code_widget('C++', 'int x;')), '```cpp\nint x;\n```')
        self.assertEqual(html_to_markdown(code_widget('Code', '```\nhi', language='Custom-Tag_v2')),
                         '````Custom-Tag_v2\n```\nhi\n````')

    def test_source_div_preserves_unsupported_language_and_multiline_code(self):
        from html import escape
        payload = '{\n  "summary": "hello <world>",\n  "about": "**bold**"\n}\n'
        for language in ('toml', 'yardmaster-result', 'CustomTag'):
            html = ('<div data-client-defined-widget="code_block">'
                    '<div data-markdown-copy="code-block">'
                    '<div data-markdown-copy="exclude"><div class="truncate">'
                    + language + '</div></div>'
                    '<div data-code-block-source="true"><code data-language="'
                    + language + '"><span>' + escape(payload) + '</span></code></div></div></div>')
            self.assertEqual(html_to_markdown(html), '```' + language + '\n' + payload + '\n```')
        self.assertEqual(html_to_markdown(code_widget('CustomTag', 'hello')), '```CustomTag\nhello\n```')

    def test_literal_fence_from_import_retry(self):
        from html import escape
        from acp_markdown_diagnostics import difference_percent
        markdown = '```yardmaster-result\n{\n  "summary": "hello",\n  "about": "**bold**"\n}\n```'
        html = '<p data-d-component="text"><span data-d-stream-run>' + escape(markdown) + '</span></p>'
        self.assertEqual(html_to_markdown(html), markdown)
        self.assertEqual(difference_percent('<escape>' + markdown + '</escape>', markdown), 0)
        self.assertGreater(difference_percent('<escape>' + markdown + '</escape>', markdown.replace('yardmaster-result', 'json')), 0)

    def test_rich_prose_headings_links_and_code(self):
        source = (
            '<h2>Result</h2><p><strong>Passed</strong> with '
            '<a href="https://example.com/docs">docs</a> and <code>make test</code>.</p>'
            '<pre><code class="language-python">print("hi")\n</code></pre>'
        )
        self.assertEqual(html_to_markdown(source), (
            '## Result\n\n**Passed** with [docs](https://example.com/docs) '
            'and `make test`.\n\n```python\nprint("hi")\n```'
        ))

    def test_lists_tables_quotes_and_ui_exclusion(self):
        source = (
            '<ul><li>First</li><li>Second<ul><li>Nested</li></ul></li></ul>'
            '<blockquote><p>Important</p></blockquote>'
            '<table><thead><tr><th>A</th><th>B</th></tr></thead>'
            '<tbody><tr><td>1</td><td>2</td></tr></tbody></table>'
            '<button>Copy</button><script>malicious()</script>'
        )
        result = html_to_markdown(source)
        self.assertIn('- First\n- Second\n  - Nested', result)
        self.assertIn('> Important', result)
        self.assertIn('| A | B |\n| --- | --- |\n| 1 | 2 |', result)
        self.assertNotIn('Copy', result)
        self.assertNotIn('malicious', result)

    def test_code_fence_grows_for_embedded_backticks(self):
        self.assertEqual(html_to_markdown('<pre><code>```\nhello\n</code></pre>'),
                         '````\n```\nhello\n````')

    def test_extract_markdown_only_from_matching_assistant_node(self):
        interface = ChatGPTWeb()
        body = mock.Mock()
        body.inner_html.return_value = '<h3>Ready</h3><p>A <em>formatted</em> reply.</p>'
        blocks = mock.Mock()
        blocks.count.return_value = 1
        blocks.nth.return_value = body
        message = mock.Mock()
        message.get_attribute.side_effect = lambda key: 'answer-7' if key == 'data-message-id' else None
        message.locator.return_value = blocks
        messages = mock.Mock()
        messages.count.return_value = 1
        messages.nth.return_value = message
        session = WebSession('conversation', 'Test', mock.Mock())
        with mock.patch.object(interface, 'message_locator', return_value=messages):
            self.assertEqual(interface.markdown_from_assistant_snapshot(
                session, AssistantSnapshot('answer-7', (), 'Ready A formatted reply.')),
                '### Ready\n\nA *formatted* reply.')
            self.assertIsNone(interface.markdown_from_assistant_snapshot(
                session, AssistantSnapshot('stale-answer', (), 'Old reply')))


class OriginalMarkdownTests(unittest.TestCase):
    @staticmethod
    def payload(*, current='final'):
        return {
            'current_node': current,
            'mapping': {
                'root': {'parent': None, 'message': None},
                'user': {'parent': 'root', 'message': {
                    'id': 'u1', 'author': {'role': 'user'},
                    'content': {'content_type': 'text', 'parts': ['Prompt']},
                }},
                'final': {'parent': 'user', 'message': {
                    'id': 'a1', 'author': {'role': 'assistant'},
                    'content': {'content_type': 'text', 'parts': [
                        '# Exact title\n\nA [link](https://example.org) and **bold**.\n\n',
                        '```python\nprint("hello")\n```\n',
                    ]},
                }},
                'regenerated': {'parent': 'user', 'message': {
                    'id': 'a2', 'author': {'role': 'assistant'},
                    'content': {'content_type': 'text', 'parts': ['Replacement']},
                }},
                'later-user': {'parent': 'final', 'message': {
                    'id': 'u2', 'author': {'role': 'user'},
                    'content': {'content_type': 'text', 'parts': ['Another prompt']},
                }},
            },
        }

    def test_original_markdown_preserves_exact_parts(self):
        original = '# Exact title\n\nA [link](https://example.org) and **bold**.\n\n```python\nprint("hello")\n```\n'
        self.assertEqual(raw_assistant_markdown(self.payload(), 'a1'), original)
        self.assertIsNone(raw_assistant_markdown(self.payload(), 'a2'))
        self.assertIsNone(raw_assistant_markdown(self.payload(current='regenerated'), 'a1'))
        self.assertIsNone(raw_assistant_markdown(self.payload(current='later-user'), 'a1'))

    def test_browser_uses_original_markdown_without_rendered_markdown_node(self):
        interface = ChatGPTWeb()
        interface._browser = mock.Mock()
        interface.fetch_conversation_payload = mock.Mock(return_value=self.payload())
        message = mock.Mock()
        message.get_attribute.side_effect = lambda key: 'a1' if key == 'data-message-id' else None
        message.locator.return_value.count.return_value = 0
        messages = mock.Mock()
        messages.count.return_value = 1
        messages.nth.return_value = message
        session = WebSession('conversation', 'Test', mock.Mock())
        snapshot = AssistantSnapshot('a1', (), 'Exact title A link and bold.')
        with mock.patch.object(interface, 'message_locator', return_value=messages):
            actual = interface.markdown_from_assistant_snapshot(session, snapshot)
        self.assertEqual(actual, raw_assistant_markdown(self.payload(), 'a1'))
        interface.fetch_conversation_payload.assert_called_once_with('conversation')
        message.locator.assert_not_called()

    def test_payload_failure_falls_back_to_html_but_not_other_message(self):
        interface = ChatGPTWeb()
        interface._browser = mock.Mock()
        interface.fetch_conversation_payload = mock.Mock(side_effect=RuntimeError('API unavailable'))
        block = mock.Mock()
        block.inner_html.return_value = '<h2>Fallback</h2>'
        blocks = mock.Mock()
        blocks.count.return_value = 1
        blocks.nth.return_value = block
        message = mock.Mock()
        message.get_attribute.side_effect = lambda key: 'a1' if key == 'data-message-id' else None
        message.locator.return_value = blocks
        messages = mock.Mock()
        messages.count.return_value = 1
        messages.nth.return_value = message
        session = WebSession('conversation', 'Test', mock.Mock())
        with mock.patch.object(interface, 'message_locator', return_value=messages):
            self.assertEqual(interface.markdown_from_assistant_snapshot(
                session, AssistantSnapshot('a1', (), 'Fallback')),
                '## Fallback')
            self.assertIsNone(interface.markdown_from_assistant_snapshot(
                session, AssistantSnapshot('different', (), 'Fallback')))
        interface.fetch_conversation_payload.assert_called_once_with('conversation')


class ToolDisplayTests(unittest.TestCase):
    def test_command_names_and_titles(self):
        cases = [
            ({'tool': 'run', 'script': 'git status --short'}, 'bash', 'bash: git status --short'),
            ({'tool': 'run', 'script': 'python -m unittest'}, 'bash', 'bash: python -m unittest'),
            ({'tool': 'run', 'script': 'echo hello\nexit 0'}, 'bash', 'bash: echo hello'),
        ]
        for call, name, title in cases:
            with self.subTest(call=call):
                self.assertEqual(display_name(call), name)
                self.assertEqual(display_title(call, 0), title)
        self.assertEqual(display_title({'tool': 'read', 'path': 'src/foo.py'}, 0), 'read: src/foo.py')
        self.assertEqual(display_title({'tool': 'status', 'id': 'check-worktree'}, 0), 'Git status')
        self.assertEqual(display_title({'tool': 'diff', 'staged': True}, 0), 'Git diff --staged')

    def test_tool_output_exposes_real_stdout_stderr_and_exit(self):
        output = display_output('run', {
            'ok': True, 'exit_code': 7, 'stdout': 'a line\n',
            'stderr': 'oops\n', 'stderr_truncated': True,
        })
        for text in ('Exit code: 7', 'stdout:\na line', 'stderr:\noops', 'Harness output truncated'):
            self.assertIn(text, output)
        self.assertIn('No stdout or stderr', display_output('run', {
            'ok': True, 'exit_code': 0, 'stdout': '', 'stderr': '',
        }))
        self.assertIn('Error: failed', display_output('run', {'ok': False, 'error': 'failed'}))
        self.assertEqual(display_output('status', {'ok': True, 'status': '## feature/acp\n'}), '## feature/acp\n')
        self.assertNotIn('SECRET', str(display_input({
            'tool': 'run', 'script': 'echo yes', 'env': {'TOKEN': 'SECRET'},
        })))


class AcpPresentationTests(unittest.TestCase):
    def setUp(self):
        self.wire = io.StringIO()
        self.server = acp.AcpServer(writer=self.wire)
        self.session = acp.AcpSession(self.server, 'session-1', '.')
        self.server.sessions[self.session.session_id] = self.session

    def events(self):
        return [json.loads(line) for line in self.wire.getvalue().splitlines()]

    def test_run_emits_command_input_and_real_output(self):
        script = "printf '%s\\n' 'hello world'\nexit 0"
        call = {'session': self.session.routing_id, 'tool': 'run',
                'id': 'test', 'script': script}
        result = {'tool': 'run', 'id': 'test', 'ok': True, 'exit_code': 0,
                  'stdout': 'hello', 'stderr': ''}
        with mock.patch.object(acp.pgc.toolcall_lib, 'execute', return_value=result):
            self.session.tool_request(call)
        start, finish = [event['params']['update'] for event in self.events()]
        self.assertEqual(start['title'], "bash: printf '%s\\n' 'hello world'")
        self.assertEqual(start['name'], 'bash')
        self.assertEqual(start['rawInput']['script'], script)
        self.assertEqual(shlex.split(start['rawInput']['command']),
                         ['bash', '-o', 'pipefail', '-c', script])
        self.assertEqual(start['status'], 'in_progress')
        self.assertEqual(finish['status'], 'completed')
        self.assertIn('hello', finish['content'][0]['content']['text'])
        self.assertEqual(finish['rawOutput']['exit_code'], 0)
        self.assertEqual(start['toolCallId'], finish['toolCallId'])

    def test_batched_tools_report_individual_lifetimes_and_do_not_announce_skips(self):
        calls = [
            {'tool': 'status', 'id': 'first'},
            {'tool': 'run', 'id': 'second', 'script': 'printf hello', 'stop_on_error': True},
            {'tool': 'read', 'id': 'not-run', 'path': 'skipped.txt'},
        ]
        request = {'session': self.session.routing_id, 'calls': calls}
        results = [
            {'tool': 'status', 'id': 'first', 'ok': True, 'status': '## feature/acp'},
            {'tool': 'run', 'id': 'second', 'ok': False, 'error': 'failed',
             'stdout': 'hello', 'stderr': ''},
        ]
        with mock.patch.object(acp.pgc.toolcall_lib, 'execute', side_effect=results) as executor:
            batch = self.session.tool_request(request)
        self.assertEqual(executor.call_count, 2)
        self.assertTrue(batch[2]['skipped'])
        events = [event['params']['update'] for event in self.events()]
        self.assertEqual([event['sessionUpdate'] for event in events],
                         ['tool_call', 'tool_call_update'] * 2)
        self.assertEqual([event['status'] for event in events],
                         ['in_progress', 'completed', 'in_progress', 'failed'])
        self.assertNotEqual(events[0]['toolCallId'], events[2]['toolCallId'])
        for started, finished in zip(events[::2], events[1::2], strict=True):
            for key in ('toolCallId', 'name', 'title', 'kind'):
                self.assertEqual(started[key], finished[key])
        self.assertEqual(events[1]['title'], 'Git status')
        self.assertIn('feature/acp', events[1]['content'][0]['content']['text'])
        self.assertIn('failed', events[3]['content'][0]['content']['text'])

    def test_nonzero_command_exit_is_failed_even_if_transport_ok(self):
        call = {'session': self.session.routing_id, 'tool': 'run',
                'id': 'failed', 'script': 'false'}
        result = {'tool': 'run', 'id': 'failed', 'ok': True, 'exit_code': 1,
                  'stdout': '', 'stderr': ''}
        with mock.patch.object(acp.pgc.toolcall_lib, 'execute', return_value=result):
            self.session.tool_request(call)
        self.assertEqual(self.events()[-1]['params']['update']['status'], 'failed')

    def test_executor_error_preserves_tool_label(self):
        call = {'session': self.session.routing_id, 'tool': 'diff', 'id': 'review'}
        with mock.patch.object(acp.pgc.toolcall_lib, 'execute', side_effect=RuntimeError('failed')):
            with self.assertRaisesRegex(RuntimeError, 'failed'):
                self.session.tool_request(call)
        start, finish = [event['params']['update'] for event in self.events()]
        self.assertEqual(finish['title'], 'Git diff')
        self.assertEqual(start['toolCallId'], finish['toolCallId'])
        self.assertEqual(finish['status'], 'failed')

    def test_watcher_callback_reconstructs_from_dom_not_original_api_markdown(self):
        web = WebSession('root', 'Root', mock.Mock())
        self.session.web = web
        self.session.turn = acp.Turn(3, 'Task')
        interface = mock.Mock()
        interface.latest_assistant_snapshot.return_value = AssistantSnapshot('m1', (), 'Title\nAnswer')
        interface.final_assistant_blocks.return_value = {
            'id': 'm1', 'html': '<h2>Title</h2><p><strong>Answer</strong></p>',
            'blocks': [{'html': '<h2>Title</h2>', 'text': 'Title'},
                       {'html': '<p><strong>Answer</strong></p>', 'text': 'Answer'}],
        }
        self.session.complete_from_watcher(interface, web, 'Title\nAnswer')
        self.assertEqual([event['params']['update']['content']['text'] for event in self.events()[:-1]],
                         ['## Title', '\n\n**Answer**'])
        self.assertEqual(self.events()[-1]['result']['stopReason'], 'end_turn')
        interface.markdown_from_assistant_snapshot.assert_not_called()
        interface.fetch_conversation_payload.assert_not_called()
        self.assertIsNone(self.session.turn)

    def test_watcher_callback_does_not_use_markdown_from_stale_node(self):
        web = WebSession('root', 'Root', mock.Mock())
        self.session.web = web
        self.session.turn = acp.Turn(3, 'Task')
        interface = mock.Mock()
        interface.latest_assistant_snapshot.return_value = AssistantSnapshot('stale', (), 'Earlier reply')
        self.session.complete_from_watcher(interface, web, 'Correct reply')
        self.assertEqual(self.events()[-2]['params']['update']['content']['text'], 'Correct reply')
        interface.markdown_from_assistant_snapshot.assert_not_called()

    def test_watcher_callback_falls_back_on_extraction_error(self):
        web = WebSession('root', 'Root', mock.Mock())
        self.session.web = web
        self.session.turn = acp.Turn(3, 'Task')
        interface = mock.Mock()
        interface.latest_assistant_snapshot.side_effect = RuntimeError('DOM changed')
        with mock.patch('sys.stderr', io.StringIO()):
            self.session.complete_from_watcher(interface, web, 'Answer')
        self.assertEqual(self.events()[-2]['params']['update']['content']['text'], 'Answer')


class AcpStreamingTests(unittest.TestCase):
    def setUp(self):
        self.output = io.StringIO()
        self.server = acp.AcpServer(writer=self.output)
        self.session = acp.AcpSession(self.server, 'stream-session', '.')
        self.server.sessions[self.session.session_id] = self.session
        self.session.turn = acp.Turn(70, 'Task', user_id='u1')
        self.web = WebSession('conversation', 'Root', mock.Mock())
        self.session.web = self.web

    def messages(self):
        return [json.loads(line) for line in self.output.getvalue().splitlines()]

    def updates(self):
        return [event['params']['update'] for event in self.messages()
                if event.get('method') == 'session/update']

    @staticmethod
    def block(html, text=''):
        return {'html': html, 'text': text}

    def test_emit_only_complete_blocks_and_final_block_at_completion(self):
        title = self.block('<h2>Result</h2>')
        paragraph = self.block('<p><strong>Passed</strong></p>')
        table = self.block('<table><tr><th>Test</th><th>Status</th></tr>'
                           '<tr><td>Unit</td><td>Passed</td></tr></table>')
        self.session.stream_blocks('a1', [title])
        self.assertEqual(self.updates(), [])
        self.session.stream_blocks('a1', [title, self.block('<p>Work in progress</p>')])
        self.assertEqual([u['content']['text'] for u in self.updates()], ['## Result'])
        self.session.stream_blocks('a1', [title, paragraph, table])
        self.assertEqual([u['content']['text'] for u in self.updates()], ['## Result', '\n\n**Passed**'])
        self.session.stream_blocks('a1', [title, paragraph, table], final=True)
        expected = '## Result\n\n**Passed**\n\n| Test | Status |\n| --- | --- |\n| Unit | Passed |'
        self.assertEqual(self.session.turn.streamed_markdown, expected)
        self.assertEqual(len(self.updates()), 3)
        self.session.stream_blocks('a1', [title, paragraph, table], final=True)
        self.assertEqual(len(self.updates()), 3)

    def test_revised_buffered_block_is_never_streamed_prematurely(self):
        a = self.block('<p>One</p>')
        changing = self.block('<table><tr><td>Incomplete</td></tr></table>')
        finished = self.block('<table><tr><td>Complete</td></tr></table>')
        self.session.stream_blocks('a1', [a, changing])
        self.assertEqual(self.session.turn.streamed_markdown, 'One')
        self.session.stream_blocks('a1', [a, finished])
        self.assertEqual(self.session.turn.streamed_markdown, 'One')
        self.session.stream_blocks('a1', [a, finished], final=True)
        self.assertIn('Complete', self.session.turn.streamed_markdown)
        self.assertNotIn('Incomplete', self.session.turn.streamed_markdown)

    def test_earlier_block_rewritten_disables_stream_instead_of_replaying(self):
        self.session.stream_blocks('a1', [self.block('<p>First</p>'), self.block('<p>Second</p>')])
        self.session.stream_blocks('a1', [self.block('<p>Revised</p>'), self.block('<p>Second</p>')])
        self.assertTrue(self.session.turn.stream_disabled)
        self.assertEqual([u['content']['text'] for u in self.updates()], ['First'])

    def test_completion_still_emits_new_blocks_after_prior_block_rewrite(self):
        first = self.block('<p>Original first</p>')
        second = self.block('<p>Second</p>')
        self.session.stream_blocks('a1', [first, second])
        self.session.stream_blocks('a1', [self.block('<p>Changed first</p>'), second])
        self.assertTrue(self.session.turn.stream_disabled)
        self.session.stream_blocks('a1', [self.block('<p>Changed first</p>'), second], final=True)
        self.assertEqual([u['content']['text'] for u in self.updates()],
                         ['Original first', '\n\nSecond'])
        self.assertEqual(self.session.turn.streamed_markdown,
                         'Original first\n\nSecond')

    def test_tool_request_is_not_streamed_and_second_message_is_allowed(self):
        interface = mock.Mock(spec=ChatGPTWeb)
        interface.latest_user_message.return_value = ('u1', 'Task')
        interface.observed_assistant_changes.return_value = [
            {'id': 'tool', 'text': 'JSON\n{', 'blocks': [self.block('<pre>{</pre>')]},
            {'id': 'a1', 'text': 'Ready\nPassed', 'blocks': [
                self.block('<h2>Ready</h2>'), self.block('<p>Passed</p>')]},
        ]
        self.session.observe_stream(interface)
        self.assertEqual([u['content']['text'] for u in self.updates()], ['## Ready'])
        interface.fetch_conversation_payload.assert_not_called()
        self.session.stream_blocks('a2', [self.block('<p>Another</p>'), self.block('<p>Final</p>')])
        self.assertFalse(self.session.turn.stream_disabled)
        self.assertEqual(self.session.turn.streamed_message_id, 'a2')
        self.assertEqual([u['content']['text'] for u in self.updates()],
                         ['## Ready', '\n\nPassed', 'Another'])

    def test_steering_starts_distinct_acp_message_without_restarting_tool(self):
        self.session.stream_blocks('before', [self.block('<p>Working</p>')], final=True)
        self.session.turn_update(self.session.turn, {'sessionUpdate': 'tool_call',
            'toolCallId': 'running', 'title': 'Build', 'status': 'in_progress'})
        self.session.steering_submitted(self.web)
        self.session.stream_blocks('after', [self.block('<p>Understood</p>'),
            self.block('<p>Continuing</p>')], final=True)
        self.session.turn_update(self.session.turn, {'sessionUpdate': 'tool_call_update',
            'toolCallId': 'running', 'status': 'completed'})
        updates = self.updates()
        self.assertEqual([(u['messageId'], u['content']['text']) for u in updates
                          if u['sessionUpdate'] == 'agent_message_chunk'],
                         [('before', 'Working'), ('after', 'Understood'),
                          ('after', '\n\nContinuing')])
        self.assertEqual([u['toolCallId'] for u in updates if 'toolCallId' in u],
                         ['running', 'running'])

    def test_multiple_assistant_messages_resume_without_dropping_or_replaying(self):
        self.session.stream_blocks('first', [self.block('<p>Plan</p>'),
            self.block('<p>Inspecting</p>')])
        self.session.stream_blocks('second', [self.block('<p>Found it</p>'),
            self.block('<p>Fixing it</p>')])
        self.session.stream_blocks('second', [self.block('<p>Found it</p>'),
            self.block('<p>Fixing it</p>')], final=True, verified_not_tool=True)
        self.assertEqual(self.session.turn.streamed_markdown,
                         'Plan\n\nInspecting\n\nFound it\n\nFixing it')
        self.assertEqual(len(self.updates()), 4)
        self.assertEqual(self.session.turn.finished_stream_message_ids, {'first'})

    def test_json_tool_request_between_prose_and_resumed_answer_is_never_emitted(self):
        request = '{"session":"acp-123","tool":"run","script":"true"}'
        code = self.block('<pre><code class="language-json">' + request + '</code></pre>')
        self.session.stream_blocks('before-tool', [
            self.block('<p>Checking now.</p>'), code])
        self.session.stream_blocks('before-tool', [
            self.block('<p>Checking now.</p>'), code], final=True)
        self.assertEqual(self.session.turn.streamed_markdown, 'Checking now.')
        self.session.stream_blocks('after-tool', [
            self.block('<p>Tool completed.</p>'), self.block('<p>Final answer.</p>')],
            final=True, verified_not_tool=True)
        self.assertEqual(self.session.turn.streamed_markdown,
                         'Checking now.\n\nTool completed.\n\nFinal answer.')
        self.assertNotIn(request, self.session.turn.streamed_markdown)

    def test_malformed_closing_fence_is_not_streamed_as_tool_prose(self):
        request = {'session': self.session.routing_id, 'tool': 'status', 'id': 'inspect'}
        source = json.dumps(request) + '\n``` PGC'
        before = self.block('<p>Checking.</p>')
        code = self.block('<pre><code class="language-json">' + source + '</code></pre>')
        after = self.block('<p>Done.</p>')
        interface = mock.Mock(spec=ChatGPTWeb)
        interface.final_assistant_blocks.return_value = {
            'id': 'tool', 'blocks': [before, code, after],
        }
        self.assertEqual(self.session.tool_prose_blocks(interface, self.session.web, 'tool', request),
                         ([before], [after]))

    def test_validated_batches_preserve_prose_when_tool_result_is_collapsed(self):
        parser = ChatGPTWeb()
        interface = mock.Mock(spec=ChatGPTWeb)
        interface.valid_request_from_snapshot.side_effect = parser.valid_request_from_snapshot
        interface.latest_user_matches_submission.return_value = False
        self.session.ensure_watcher(interface)
        watcher = self.session.watcher
        web = self.session.web
        requests = [{'session': self.session.routing_id, 'tool': 'status', 'id': key}
                    for key in ('inspect', 'verify')]
        code = [json.dumps(request) for request in requests]
        first = [self.block('<p>Checking.</p>'),
                 self.block(f'<pre><code class="language-json">{code[0]}</code></pre>')]
        second = [self.block('<div><p><strong>Found it.</strong></p>'
                             f'<pre><code class="language-json">{code[1]}</code></pre>'
                             '<p>Timing comes next.</p></div>')]
        records = {'first': first, 'second': second}
        interface.final_assistant_blocks.side_effect = (
            lambda _, message_id: {'id': message_id, 'blocks': records[message_id]}
        )
        interface.latest_user_message.return_value = ('u1', 'Resume')
        interface.observed_assistant_changes.return_value = [
            {'id': 'first', 'userId': 'u1', 'blocks': first},
        ]
        self.session.observe_stream(interface)
        with mock.patch.object(acp.pgc.toolcall_lib, 'execute', return_value={
            'ok': True, 'status': 'ready',
        }) as executor:
            interface.latest_assistant_snapshot.return_value = AssistantSnapshot('first', (code[0],))
            self.assertFalse(watcher.scan_session(web, 1.0))
            self.assertTrue(watcher.scan_session(web, 2.0))
            first.append(self.block('<p>The objective stands.</p>'))
            self.assertTrue(watcher.deliver_session(web, 2.0))

            interface.latest_user_message.return_value = ('collapsed-result', '… Show more')
            self.session.observe_stream(interface)
            self.assertEqual(self.session.turn.user_id, 'u1')
            interface.observed_assistant_changes.assert_called_once()
            interface.latest_assistant_snapshot.return_value = AssistantSnapshot('second', (code[1],))
            self.assertFalse(watcher.scan_session(web, 3.0))
            self.assertTrue(watcher.scan_session(web, 4.0))
            self.assertTrue(watcher.deliver_session(web, 4.0))
            self.assertFalse(watcher.scan_session(web, 5.0))
            self.assertEqual(executor.call_count, 2)

        updates = self.updates()
        self.assertEqual([u['sessionUpdate'] for u in updates], [
            'agent_message_chunk', 'tool_call', 'tool_call_update', 'agent_message_chunk',
            'agent_message_chunk', 'tool_call', 'tool_call_update', 'agent_message_chunk',
        ])
        self.assertEqual(self.session.turn.streamed_markdown,
                         'Checking.\n\nThe objective stands.\n\n**Found it.**\n\nTiming comes next.')
        self.assertEqual(self.session.turn.finished_stream_message_ids, {'first', 'second'})
        self.assertEqual([u['messageId'] for u in updates if u['sessionUpdate'] == 'agent_message_chunk'],
                         ['first', 'first:after-tool', 'second', 'second:after-tool'])

    def test_json_tool_request_does_not_escape_when_first_block(self):
        code = self.block('<pre><code class="language-json">' +
                          '{"session":"abc","calls":[{"tool":"run"}]}' +
                          '</code></pre>')
        self.session.stream_blocks('tool', [code, self.block('<p>Trailing text</p>')])
        self.assertEqual(self.updates(), [])
        self.session.stream_blocks('next', [self.block('<p>We are back</p>')],
                                   final=True, verified_not_tool=True)
        self.assertEqual(self.session.turn.streamed_markdown, 'We are back')

    def test_incomplete_json_fences_are_held_before_pre_markup_exists(self):
        from acp_server import AcpSession
        cases = (
            '```json\n{"session":"abc","tool":"run"}',
            '```\n{"session":"abc"}',
            '~~~json\n{"tool":"run"}',
            'JSON\n{"tool":"run"}',
            '```json',
            '```',
        )
        for text in cases:
            with self.subTest(text=text):
                self.assertTrue(AcpSession._possible_tool_block(text, '<div>' + text + '</div>'))

    def test_json_candidate_in_plain_div_cannot_leak_into_stream(self):
        self.session.stream_blocks('tool', [
            self.block('<p>Checking</p>'),
            self.block('<div>```json\n{"session":"abc","tool":"run"}</div>'),
            self.block('<p>This must not overtake the tool</p>')], final=True)
        self.assertEqual(self.session.turn.streamed_markdown, 'Checking')
        self.session.stream_blocks('result', [self.block('<p>Done</p>')],
                                   final=True, verified_not_tool=True)
        self.assertEqual(self.session.turn.streamed_markdown, 'Checking\n\nDone')

    def test_finished_non_json_code_fences_stream_without_tool_barrier(self):
        for code in ('```python\nprint(42)\n```', '```bash\necho ready\n```',
                     '```\nordinary text\n```'):
            with self.subTest(code=code):
                self.assertFalse(acp.AcpSession._possible_tool_block(code, '<div>'+code+'</div>'))
        block = self.block('<pre><code class="language-python">print(42)</code></pre>')
        self.session.stream_blocks('code', [block, self.block('<p>Explanation</p>')])
        self.assertIn('print(42)', self.session.turn.streamed_markdown)

    def test_completed_non_tool_json_example_can_be_streamed(self):
        sample = self.block('<pre><code class="language-json">{"hello":true}</code></pre>')
        self.session.stream_blocks('example', [sample, self.block('<p>Explanation</p>')])
        self.assertIn('"hello":true', self.session.turn.streamed_markdown)
        self.session.stream_blocks('example', [sample, self.block('<p>Explanation</p>')],
                                   final=True, verified_not_tool=True)
        self.assertIn('Explanation', self.session.turn.streamed_markdown)

    def test_terminal_json_example_can_be_released_after_classification(self):
        code = self.block('<pre><code class="language-json">' +
                          '{"session":"example","tool":"not-actually-a-tool"}' +
                          '</code></pre>')
        self.session.stream_blocks('example', [code])
        self.assertEqual(self.updates(), [])
        self.session.stream_blocks('example', [code], final=True, verified_not_tool=True)
        self.assertIn('not-actually-a-tool', self.session.turn.streamed_markdown)

    def test_later_tool_result_user_turn_resumes_streaming_and_filters_stale_changes(self):
        interface = mock.Mock(spec=ChatGPTWeb)
        interface.latest_user_message.return_value = ('u1', 'Prompt')
        interface.observed_assistant_changes.return_value = [
            {'id':'a1', 'userId':'u1', 'text':'First\nSecond', 'blocks': [
                self.block('<p>First</p>'), self.block('<p>Second</p>')]}]
        self.session.observe_stream(interface)
        self.assertEqual(self.session.turn.streamed_markdown, 'First')
        self.session.turn.user_id = 'u2'
        interface.latest_user_message.return_value = ('u2', 'Tool result')
        interface.observed_assistant_changes.return_value = [
            {'id':'stale', 'userId':'u1', 'text':'Old', 'blocks':[self.block('<p>Old</p>')]},
            {'id':'a2', 'userId':'u2', 'text':'Next\nDone', 'blocks':[
                self.block('<p>Next</p>'), self.block('<p>Done</p>')]}]
        self.session.observe_stream(interface)
        self.assertEqual(self.session.turn.streamed_markdown,
                         'First\n\nSecond\n\nNext')
        self.assertNotIn('Old', self.session.turn.streamed_markdown)
        self.assertEqual(interface.observed_assistant_changes.call_args.kwargs,
                         {'user_id':'u2'})
        self.session.stream_blocks('a2', [self.block('<p>Next</p>'),
                                          self.block('<p>Done</p>')],
                                   final=True, verified_not_tool=True)
        self.assertEqual(self.session.turn.streamed_markdown,
                         'First\n\nSecond\n\nNext\n\nDone')

    def test_text_fallback_releases_held_terminal_content(self):
        self.session.stream_blocks('a1', [
            self.block('<p>Prefix</p>'),
            self.block('<pre><code class="language-json">{"tool":"example"}</code></pre>')])
        self.session.turn.streamed_observed_text = 'Prefix\n{"tool":"example"}'
        self.session.complete('Prefix\n{"tool":"example"}')
        self.assertIn('"tool":"example"', ''.join(u['content']['text'] for u in self.updates()))
        self.assertEqual(self.messages()[-1]['result']['stopReason'], 'end_turn')

    def test_terminal_after_other_message_still_emits_correct_response(self):
        self.session.stream_blocks('a1', [self.block('<p>Preparing</p>'),
                                          self.block('<p>Working</p>')])
        interface = mock.Mock(spec=ChatGPTWeb)
        interface.final_assistant_blocks.return_value = {
            'id': 'a2', 'html': '<p>Actually finished</p>',
            'blocks': [self.block('<p>Actually finished</p>')]}
        self.session.finish_dom_response(interface, self.web, 'Actually finished', 'a2')
        self.assertEqual([(u['messageId'], u['content']['text']) for u in self.updates()],
                         [('a1', 'Preparing'), ('a1', '\n\nWorking'), ('a2', 'Actually finished')])

    def test_cancellation_never_streams_more(self):
        self.session.turn.cancelled = True
        self.session.stream_blocks('a1', [self.block('<p>Hi</p>')], final=True)
        self.assertEqual(self.updates(), [])

    def test_completion_uses_dom_only_when_optional_api_fails(self):
        interface = mock.Mock(spec=ChatGPTWeb)
        record = {'id': 'a1', 'html': '<h2>Heading</h2><p>Content</p>',
                  'blocks': [self.block('<h2>Heading</h2>'), self.block('<p>Content</p>')]}
        interface.final_assistant_blocks.return_value = record
        interface.fetch_conversation_payload.side_effect = RuntimeError('429')
        with mock.patch('sys.stderr', io.StringIO()):
            self.session.finish_dom_response(interface, self.web, 'Heading Content', 'a1')
        self.assertEqual([u['content']['text'] for u in self.updates()], ['## Heading', '\n\nContent'])
        self.assertEqual(self.messages()[-1]['result']['stopReason'], 'end_turn')
        self.assertFalse(any('Updated complete response' in str(u) for u in self.updates()))

    def test_difference_writes_reproducible_diagnostic_case(self):
        import tempfile
        from pathlib import Path
        from acp_markdown_diagnostics import save_markdown_regression
        source = '<h2>Heading</h2><p><strong>Bold</strong></p>'
        with tempfile.TemporaryDirectory() as tmp:
            path = save_markdown_regression('## Heading\n\n**Bold**',
                                            'Heading\n\nBold', source,
                                            base_dir=Path(tmp))
            self.assertTrue(path.is_file())
            import gzip
            with gzip.open(path.with_name(path.name.removeprefix('test_').removesuffix('.py') + '.json.gz'), 'rt') as fixture:
                data = json.load(fixture)
            self.assertEqual(data['reconstructed_markdown'], '## Heading\n\n**Bold**')
            self.assertGreater(data['difference_percent'], 0)
            self.assertEqual(path, save_markdown_regression('## Heading\n\n**Bold**',
                'Heading\n\nBold', source, base_dir=Path(tmp)))

    def test_generated_markdown_regression_is_runnable(self):
        import subprocess
        import tempfile
        from pathlib import Path
        from acp_markdown_diagnostics import save_markdown_regression
        with tempfile.TemporaryDirectory() as tmp:
            output_dir = Path(tmp) / 'markdown_regressions'
            test_file = save_markdown_regression('## Title\n\n**Bold**', '',
                '<h2>Title</h2><p><strong>Bold</strong></p>', base_dir=output_dir)
            result = subprocess.run([__import__('sys').executable, '-m', 'unittest',
                'discover', '-s', str(output_dir), '-p', test_file.name, '-q'],
                capture_output=True, text=True, timeout=10)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(output_dir.stat().st_mode & 0o777, 0o700)
            fixture = next(output_dir.glob('*.json.gz'))
            self.assertEqual(fixture.stat().st_mode & 0o777, 0o600)

    def test_custom_fence_is_delivered_intact_as_terminal_acp_message(self):
        from html import escape
        payload = json.dumps({'summary': 'Example', 'about': 'Line one\nLine two'}, indent=2)
        markdown = '```yardmaster-result\n' + payload + '\n```'
        for html, original in [(code_widget('yardmaster-result', payload), markdown),
                               ('<p><span>' + escape(markdown) + '</span></p>', '<escape>' + markdown + '</escape>')]:
            with self.subTest(original=original):
                self.setUp()
                interface = mock.Mock(spec=ChatGPTWeb)
                interface.final_assistant_blocks.return_value = {
                    'id': 'a1', 'html': html, 'blocks': [self.block(html)]}
                interface.fetch_conversation_payload.return_value = {
                    'current_node': 'a1', 'mapping': {'a1': {'message': {
                        'id': 'a1', 'author': {'role': 'assistant'},
                        'content': {'content_type': 'text', 'parts': [original]}, 'metadata': {}}}}}
                self.session.stream_blocks('a1', [self.block(html)])
                self.assertEqual(self.updates(), [])
                with mock.patch('acp_markdown_diagnostics.save_markdown_regression') as save:
                    self.session.finish_dom_response(interface, self.web, payload, 'a1')
                save.assert_not_called()
                self.assertEqual(''.join(u['content']['text'] for u in self.updates()), markdown)
                self.assertEqual(self.messages()[-1]['result']['stopReason'], 'end_turn')

    def test_api_diagnostic_diff_does_not_replace_dom_answer(self):
        import tempfile
        from pathlib import Path
        interface = mock.Mock(spec=ChatGPTWeb)
        interface.final_assistant_blocks.return_value = {
            'id': 'a1', 'html': '<p>Plain</p>', 'blocks': [self.block('<p>Plain</p>')]}
        interface.fetch_conversation_payload.return_value = {
            'current_node': 'a1', 'mapping': {
                'a1': {'message': {'id': 'a1', 'author': {'role': 'assistant'},
                    'content': {'content_type': 'text', 'parts': ['**Plain**']}, 'metadata': {}}},
            }}
        with tempfile.TemporaryDirectory() as tmp:
            from acp_markdown_diagnostics import save_markdown_regression as original
            def save(a, b, c):
                return original(a, b, c, base_dir=Path(tmp))
            with mock.patch('acp_markdown_diagnostics.save_markdown_regression', side_effect=save), \
                    mock.patch('sys.stderr', io.StringIO()) as stderr:
                self.session.finish_dom_response(interface, self.web, 'Plain', 'a1')
            outputs = [u['content']['text'] for u in self.updates()]
            self.assertEqual(outputs, ['Plain'])
            self.assertIn('% of Markdown reconstructed differently', stderr.getvalue())
            self.assertIn('regression:', stderr.getvalue())
            self.assertEqual(len(list(Path(tmp).glob('*.json.gz'))), 1)
            self.assertNotIn('Updated complete response:', ''.join(outputs))
            self.assertEqual(interface.fetch_conversation_payload.call_count, 1)



if __name__ == '__main__':
    unittest.main()
