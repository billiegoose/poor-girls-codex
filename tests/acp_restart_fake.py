"""Browser stand-in installed by sitecustomize for the real exec/stdio test."""
import json
import os

import acp_server as acp
import chatgpt_web as web


def record(event):
    with open(os.environ['PGC_TEST_RESTART_TRACE'], 'a') as stream:
        stream.write(json.dumps({'event': event, 'pid': os.getpid()}) + '\n')


class Page:
    url = 'https://chatgpt.com/c/restart-test'

    def is_closed(self):
        return False

    def close(self):
        record('tab closed')


class Browser:
    def __init__(self, _url):
        self.page = Page()

    def connect(self):
        record('connected')

    def close(self):
        record('detached')

    def pages(self):
        return [self.page]

    def create_root_conversation(self, _prompt, **_kwargs):
        record('prompt submitted')
        return web.WebSession('restart-test', 'Restart test', self.page)

    def open_conversation(self, _conversation_id):
        raise AssertionError('restart should reuse the existing tab')

    def instrument_conversations_responses(self, _page):
        pass

    def raise_for_page_error(self, _page):
        pass

    def emulate_active_page(self, _page):
        return None

    def latest_user_message(self, _session):
        return 'ack-user', 'RESTART-ACK'

    def observed_assistant_changes(self, _session):
        return []

    def latest_assistant_snapshot(self, _session):
        return None

    def is_generating(self, _session):
        return False

    def submit(self, *_args, **_kwargs):
        raise AssertionError('restart must not resubmit a prompt or a tool result')


class Watcher(web.WebSessionWatcher):
    def step(self):
        root = next(iter(self.sessions.values()))
        if 'restart-executed' not in root.seen_fingerprints:
            root.seen_fingerprints.add('restart-executed')
            result = self.execute_orchestration_tool(
                root, self.root_session_id, {'id': 'restart', 'tool': 'restart'}, 0,
            )
            assert result['ok']
            record('restart executed')
            self.restart_acknowledgement = web.TerminalExpectation('RESTART-ACK', 'prompt-user')
            root.terminal_expectation = self.restart_acknowledgement
        else:
            record('task continued')
            self.on_root_terminal(root, 'Continued after restart')
        return True


def install():
    record('code loaded')
    original = acp.AcpServer.__init__

    def initialize(self, **kwargs):
        original(self, interface_factory=Browser, **kwargs)

    acp.AcpServer.__init__ = initialize
    acp.WebSessionWatcher = Watcher
