import runpy
import unittest
from pathlib import Path


class ExitOutputTests(unittest.TestCase):
    def test_exit_output_preserves_messages_and_only_rewrites_standalone_resume(self):
        path = Path(__file__).resolve().parents[1]/'oai'
        ns = runpy.run_path(str(path if path.exists() else Path.home()/'.local/bin/oai'))
        session = '12345678-1234-1234-1234-123456789abc'
        screen = ('\nError: account/read failed: workspace routing discovery failed (code -32603)\n'
                  '  details without a recognized prefix\n\n'
                  'To continue this session, run:\n  codex resume ' + session + '\n'
                  'Or run codex resume and select 提交代码到Gitea.\n')
        expected = screen.replace('  codex resume ' + session, '  oai resume ' + session).rstrip('\n')
        self.assertEqual(ns['exit_summary'](screen, 1), expected + '\noai: exit code 1')
        self.assertEqual(ns['exit_summary'](screen, 0), expected)
        self.assertEqual(ns['exit_summary']('', 2), 'oai: exit code 2')
        for line in ('codex agents', 'codex resume --last', 'codex resume ' + session + ' extra',
                     'ERROR: codex resume ' + session):
            self.assertEqual(ns['exit_summary'](line, 0), line)


    def test_exit_output_removes_only_trailing_blank_lines(self):
        path = Path(__file__).resolve().parents[1]/'oai'
        ns = runpy.run_path(str(path if path.exists() else Path.home()/'.local/bin/oai'))
        screen = 'Token usage: total=447,466\n\nOr run codex resume and select 提交代码到Gitea.\n'
        screen += ('   \n\t\n\n' * 100)
        expected = 'Token usage: total=447,466\n\nOr run codex resume and select 提交代码到Gitea.'
        self.assertEqual(ns['exit_summary'](screen, 0), expected)
        self.assertEqual(ns['exit_summary'](screen, 1), expected + '\noai: exit code 1')



if __name__ == '__main__':
    unittest.main()
