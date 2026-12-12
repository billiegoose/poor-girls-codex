"""Subprocess capture parity and live-output regressions."""
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

import toolcall_lib as tools


class MonitoredProcessTests(unittest.TestCase):
    def test_large_output_then_silence_does_not_recopy_or_republish_capture(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            release = root / 'release'
            ready = root / 'ready'
            size = 4 * 1024 * 1024
            program = '''import os, pathlib, sys, time
size = int(sys.argv[1])
sys.stdout.buffer.write(b'A' * size + b'out-tail')
sys.stdout.flush()
sys.stderr.buffer.write(b'B' * size + b'err-tail')
sys.stderr.flush()
pathlib.Path('ready').touch()
while not pathlib.Path('release').exists():
    time.sleep(0.02)
sys.stdout.write('done')
'''
            result, errors = [], []
            def run():
                try:
                    result.append(tools.run_process([sys.executable, '-c', program, str(size)],
                                                    cwd=directory, timeout=15))
                except BaseException as exc:
                    errors.append(exc)

            with mock.patch.object(tools, 'PROCESS_TELEMETRY_DIR', root), \
                    mock.patch.object(tools.subprocess.Popen, 'communicate',
                                      side_effect=AssertionError('monitor must not use communicate')):
                worker = threading.Thread(target=run)
                worker.start()
                try:
                    deadline = time.monotonic() + 7
                    while time.monotonic() < deadline:
                        if ready.exists() and all((root / name).exists() for name in ('stdout', 'stderr')):
                            if (root / 'stdout').read_bytes().endswith(b'out-tail') and (root / 'stderr').read_bytes().endswith(b'err-tail'):
                                break
                        if errors:
                            raise errors[0]
                        time.sleep(0.02)
                    else:
                        self.fail('live tails not published')
                    before = {name: ((root / name).stat().st_mtime_ns, (root / name).read_bytes())
                              for name in ('stdout', 'stderr')}
                    self.assertEqual(before['stdout'][1], b'A' * (1024 - 8) + b'out-tail')
                    self.assertEqual(before['stderr'][1], b'B' * (1024 - 8) + b'err-tail')
                    time.sleep(1.2)
                    self.assertTrue(worker.is_alive())
                    self.assertEqual(before, {name: ((root / name).stat().st_mtime_ns, (root / name).read_bytes())
                                              for name in ('stdout', 'stderr')})
                finally:
                    release.touch()
                    worker.join(17)
            self.assertFalse(worker.is_alive())
            self.assertFalse(errors, errors)
            self.assertEqual(result[0]['exit_code'], 0)
            self.assertEqual(result[0]['stdout'], 'A' * size + 'out-taildone')
            self.assertEqual(result[0]['stderr'], 'B' * size + 'err-tail')
            self.assertTrue((root / 'stdout').read_bytes().endswith(b'out-taildone'))

    def test_stdin_and_text_output_match_unmonitored_capture(self):
        argv = [sys.executable, '-c', 'import sys; data = sys.stdin.buffer.read(); sys.stdout.buffer.write(data); sys.stderr.buffer.write(b"one\\r\\ntwo\\rthree"); sys.exit(7)']
        payload = 'héllo\r\n' * 40000
        expected = tools.run_process(argv, stdin=payload)
        with tempfile.TemporaryDirectory() as directory, mock.patch.object(tools, 'PROCESS_TELEMETRY_DIR', Path(directory)):
            self.assertEqual(tools.run_process(argv, stdin=payload), expected)
            self.assertEqual(tools.run_process(argv, stdin=''), {'exit_code': 7, 'stdout': '', 'stderr': 'one\ntwo\nthree'})
            self.assertEqual(tools.run_process([sys.executable, '-c', 'pass'], stdin=payload)['exit_code'], 0)


if __name__ == '__main__':
    unittest.main()
