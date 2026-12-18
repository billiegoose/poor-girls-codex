"""Exercise selector behavior against the ChatGPT layouts seen in the browser.

Run with PGC_TEST_BROWSER_CHANNEL=chrome to use an installed Chrome instead of
Playwright's bundled Chromium. These tests skip if no browser is installed.
"""
from __future__ import annotations

import html
import json
import os
import unittest

import chatgpt_web as web
import terminal_browser as tb


class ChatGPTDOMTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from playwright.sync_api import Error, sync_playwright

        cls.playwright = sync_playwright().start()
        try:
            cls.browser = cls.playwright.chromium.launch(
                headless=True, channel=os.environ.get('PGC_TEST_BROWSER_CHANNEL'),
            )
        except Error as exc:
            cls.playwright.stop()
            if "Executable doesn't exist" in str(exc):
                raise unittest.SkipTest('Install Playwright Chromium or set PGC_TEST_BROWSER_CHANNEL') from exc
            raise

    @classmethod
    def tearDownClass(cls):
        cls.browser.close()
        cls.playwright.stop()

    def setUp(self):
        self.page = self.browser.new_page()
        self.page.set_default_timeout(2000)
        self.addCleanup(self.page.close)
        self.interface = web.ChatGPTWeb()
        self.session = web.WebSession('fixture', 'DOM fixture', self.page)

    def load_composer(self, editor, *, wrapper='data-chatgpt-composer'):
        self.page.set_content(f'''
            <form {wrapper}>
                {editor}
                <button id="submit" type="submit" aria-label="Start Voice">Voice</button>
            </form>
            <script>
                (() => {{
                window.submissions = [];
                const form = document.querySelector('form');
                const editor = form.querySelector('textarea, [contenteditable]');
                const button = document.querySelector('#submit');
                const read = () => editor.tagName === 'TEXTAREA' ? editor.value :
                    [...editor.children].map(e => e.textContent).join('\\n');
                editor.addEventListener('input', () => {{
                    // Model ProseMirror's conversion of a multiline insert into
                    // one paragraph per logical line, including the empty last line.
                    if (editor.isContentEditable && [...editor.childNodes].some(e =>
                            e.nodeType !== Node.ELEMENT_NODE || e.tagName !== 'P')) {{
                        editor.replaceChildren(...[...editor.childNodes].map(node => {{
                            const p = document.createElement('p');
                            p.textContent = node.textContent;
                            return p;
                        }}));
                    }}
                    button.setAttribute('aria-label', read() ? 'Send' : 'Start Voice');
                }});
                form.addEventListener('submit', e => {{
                    e.preventDefault();
                    window.submissions.push(read());
                }});
                }})();
            </script>
        ''')

    def terminal_interface(self):
        interface = tb.TerminalBrowserChatGPT()
        interface.eval = lambda page, expression: page.evaluate(expression)

        def action(page, command, *args, **kwargs):
            if command == 'click':
                page.locator(args[0]).click()
            elif command == 'press':
                page.keyboard.press(args[0].replace('Meta+', 'ControlOrMeta+'))
            elif command == 'keyboard' and args[0] == 'inserttext':
                page.keyboard.insert_text(args[1])
            else:
                self.fail(f'Unexpected terminal-browser command: {command} {args}')

        interface.action = action
        return interface

    def test_tool_response_fills_work_composer_before_voice_becomes_send(self):
        # After the initial turn the Work composer has no data-chatgpt-composer
        # ancestor. The old selector chain therefore never reached the editor.
        payload = 'PGC delivery ID: probe\n\n```json\n{"tool":"status","ok":true}\n```\n'
        for backend in ('playwright', 'terminal-browser'):
            with self.subTest(backend=backend):
                self.load_composer(
                    '<div contenteditable="true" role="textbox" data-composer-markdown '
                    'aria-label="Ask ChatGPT" style="min-height:24px"><p><br></p></div>',
                )
                interface = self.interface if backend == 'playwright' else self.terminal_interface()
                interface.submit(self.session, 'Inspect repository.')
                self.page.locator('[contenteditable]').fill('')
                self.page.evaluate('''() => {
                    document.querySelector('form').removeAttribute('data-chatgpt-composer');
                    document.querySelector('[contenteditable]').setAttribute('aria-label', 'Work with ChatGPT');
                }''')
                self.assertFalse(interface.can_submit(self.session))
                interface.submit(self.session, payload)
                self.assertEqual(self.page.evaluate('window.submissions'), ['Inspect repository.', payload])

    def test_textarea_value_and_send_message_label(self):
        payload = 'first line\n\n```json\n{"ok":true}\n```\n'
        for backend in ('playwright', 'terminal-browser'):
            with self.subTest(backend=backend):
                self.load_composer(
                    '<textarea data-mobile-composer-prompt aria-label="Chat with ChatGPT"></textarea>',
                    wrapper='',
                )
                self.page.evaluate('''() => {
                    const editor = document.querySelector('textarea');
                    editor.addEventListener('input', () => {
                        document.querySelector('#submit').setAttribute('aria-label', 'Send message');
                    });
                }''')
                interface = self.interface if backend == 'playwright' else self.terminal_interface()
                interface.submit(self.session, payload)
                self.assertEqual(interface.composer_text(self.session), payload)
                self.assertEqual(self.page.evaluate('window.submissions'), [payload])
                self.page.locator('#submit').evaluate(
                    "e => e.setAttribute('aria-label', 'Stop generating')"
                )
                self.assertTrue(interface.is_generating(self.session))
                self.assertFalse(interface.can_submit(self.session))

    def load_picker(self, *, maximum=4, current=4, modern=True):
        label = {0: 'Instant', 1: 'Medium', 2: 'High', 3: 'Extended', 4: 'Maximum'}[current]
        effort = {0: 'none', 1: 'medium', 2: 'high', 3: 'xhigh', 4: 'max'}[current]
        selected = f'data-selected-reasoning-effort="{effort}"' if modern else ''
        menu_name = '' if modern else 'aria-label="Select ChatGPT model"'
        self.page.set_content(f'''
            <button id="picker:trigger" aria-label="Select ChatGPT model" {selected}>{label}</button>
            <div id="picker:popup" role="menu" {menu_name} hidden>
                <div role="menuitem" aria-label="Power" tabindex="0" style="height:32px">
                    <span role="slider" aria-hidden="true" aria-valuemin="0"
                        aria-valuemax="{maximum}" aria-valuenow="{current}"></span>
                </div>
            </div>
            <script>
                (() => {{
                window.keys = [];
                const button = document.querySelector('button');
                const menu = document.querySelector('[role=menu]');
                const power = document.querySelector('[role=menuitem]');
                const slider = document.querySelector('[role=slider]');
                const labels = ['Instant', 'Medium', 'High', 'Extended', 'Maximum'];
                const efforts = ['none', 'medium', 'high', 'xhigh', 'max'];
                button.onclick = () => {{
                    menu.hidden = false;
                    button.setAttribute('aria-controls', menu.id);
                    if ({str(modern).lower()}) button.textContent = 'Select model';
                }};
                power.onkeydown = event => {{
                    if (!['ArrowLeft', 'ArrowRight'].includes(event.key)) return;
                    window.keys.push(event.key);
                    const next = Number(slider.getAttribute('aria-valuenow')) +
                        (event.key === 'ArrowRight' ? 1 : -1);
                    slider.setAttribute('aria-valuenow', String(next));
                    if ({str(modern).lower()}) button.setAttribute('data-selected-reasoning-effort', efforts[next]);
                    else button.textContent = labels[next];
                }};
                button.onkeydown = event => {{
                    if (event.key === 'Escape') {{
                        menu.hidden = true;
                        button.textContent = labels[Number(slider.getAttribute('aria-valuenow'))];
                    }}
                }};
                }})();
            </script>
        ''')

    def test_five_position_picker_uses_popup_identity_and_selected_effort(self):
        for effort, target in (('instant', 0), ('medium', 1), ('high', 2)):
            with self.subTest(effort=effort):
                self.load_picker()
                self.interface.set_thinking_effort(self.session, effort)
                self.assertEqual(self.page.locator('[role=slider]').get_attribute('aria-valuenow'), str(target))
                self.assertEqual(self.page.evaluate('window.keys'), ['ArrowLeft'] * (4 - target))
                self.assertTrue(self.page.locator('[role=menu]').is_hidden())
                # Repeat submissions should not reopen an already selected picker.
                self.interface.set_thinking_effort(self.session, effort)
                self.assertEqual(self.page.evaluate('window.keys'), ['ArrowLeft'] * (4 - target))

    def test_legacy_three_position_picker(self):
        self.load_picker(maximum=2, current=0, modern=False)
        self.interface.set_thinking_effort(self.session, 'high')
        self.assertEqual(self.page.evaluate('window.keys'), ['ArrowRight', 'ArrowRight'])
        self.assertTrue(self.page.locator('[role=menu]').is_hidden())

    def test_transcript_and_stream_identity_across_layouts(self):
        toolcall = json.dumps({'id': 'probe', 'tool': 'status'})
        for layout in ('legacy', 'turn-unit', 'current'):
            with self.subTest(layout=layout):
                if layout == 'legacy':
                    user = 'data-message-author-role="user" data-message-id="u1"'
                    assistant = 'data-message-author-role="assistant" data-message-id="a1"'
                    body = 'class="markdown"'
                elif layout == 'turn-unit':
                    user = 'data-chatgpt-search-unit-key="turn:0:user" data-chatgpt-search-message-ids="u1"'
                    assistant = 'data-chatgpt-search-unit-key="turn:1:assistant" data-chatgpt-search-message-ids="a1"'
                    body = 'data-markdown-text-style="assistant-message"'
                else:
                    user = 'data-message-role="user" id="u1"'
                    assistant = 'data-message-role="assistant" id="a1"'
                    body = 'data-assistant-markdown-root'
                self.page.set_content(f'''
                    <article {user}><p data-user-message-copy>Prompt</p></article>
                    <article {assistant}><div {body}><p>{html.escape(toolcall)}</p></div>
                        <button>Copy response</button></article>
                ''')
                snapshot = self.interface.latest_assistant_snapshot(self.session)
                self.assertEqual(snapshot.message_id, 'a1')
                self.assertEqual(self.interface.latest_user_message(self.session), ('u1', 'Prompt'))
                self.assertEqual(self.interface.visible_assistant_message_ids(self.session), {'a1'})
                terminal = self.terminal_interface()
                self.assertEqual(terminal.transcript(self.session)[-1],
                                 {'role': 'assistant', 'id': 'a1', 'text': toolcall})
                blocks = self.interface.final_assistant_blocks(self.session, 'a1')
                self.assertEqual(blocks['text'], toolcall)
                self.assertEqual(self.interface.markdown_from_assistant_snapshot(self.session, snapshot), toolcall)


if __name__ == '__main__':
    unittest.main()
