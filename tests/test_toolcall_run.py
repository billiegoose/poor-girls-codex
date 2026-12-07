import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from toolcall_lib import execute


class RunToolTests(unittest.TestCase):
    def run_script(self, script, **kwargs):
        return execute({'id': 'run-test', 'tool': 'run', 'script': script, **kwargs}, 0)

    def test_single_command(self):
        result = self.run_script("printf '%s' 'hello world'")
        self.assertTrue(result['ok'])
        self.assertEqual(result['exit_code'], 0)
        self.assertEqual(result['stdout'], 'hello world')

    def test_shell_syntax(self):
        with tempfile.TemporaryDirectory() as directory:
            result = self.run_script(
                'value=hello; printf "%s\\n" "$value" > output.txt; '
                'if test -f output.txt; then cat output.txt | tr a-z A-Z; fi',
                cwd=directory,
            )
            self.assertTrue(result['ok'])
            self.assertEqual(result['exit_code'], 0)
            self.assertEqual(result['stdout'], 'HELLO\n')
            self.assertEqual(Path(directory, 'output.txt').read_text(), 'hello\n')

    def test_pipefail_and_nonzero_exit(self):
        result = self.run_script('false | true')
        self.assertTrue(result['ok'])
        self.assertEqual(result['exit_code'], 1)

    def test_environment_and_output_limit(self):
        result = self.run_script('printf "%s" "$PGC_TEST_VALUE"; printf error >&2',
                                 env={'PGC_TEST_VALUE': 'hello'}, max_bytes=3)
        self.assertTrue(result['ok'])
        self.assertEqual(result['stdout'], 'hel')
        self.assertEqual(result['stderr'], 'err')
        self.assertTrue(result['stdout_truncated'])
        self.assertTrue(result['stderr_truncated'])

    def test_command_is_rejected_without_execution(self):
        for fields in ({'command': 'true'}, {'command': ['true']},
                       {'command': 'true', 'script': 'true'},
                       {'command': None, 'script': 'true'}):
            with self.subTest(fields=fields), patch('toolcall_lib.run_process') as run:
                result = execute({'tool': 'run', **fields}, 0)
                self.assertFalse(result['ok'])
                self.assertIn('use "script"', result['error'])
                run.assert_not_called()

    def test_missing_or_nonstring_script_is_rejected(self):
        for fields in ({}, {'script': None}, {'script': ['true']}, {'script': 42}):
            with self.subTest(fields=fields), patch('toolcall_lib.run_process') as run:
                result = execute({'tool': 'run', **fields}, 0)
                self.assertFalse(result['ok'])
                self.assertIn('script', result['error'])
                run.assert_not_called()


if __name__ == '__main__':
    unittest.main()
