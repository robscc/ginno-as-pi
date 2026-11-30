import contextlib
import io
import os
import runpy
import unittest
from pathlib import Path
from unittest.mock import patch


class CliInputTests(unittest.TestCase):
    def setUp(self):
        self.main = runpy.run_path(str(Path(__file__).with_name('ginno-pi')))['main']
        self.ns = self.main.__globals__
        self.turns = []      # (prompt, kwargs) per run_turn call
        self.mounted = []
        self.skill_dirs = []

    def invoke(self, argv, stdin):
        async def turn(prompt, *args, **kw):
            self.turns.append((prompt, kw))
            return 0
        with patch.dict(self.ns, {
            'run_turn': turn,
            'reject_mcp': lambda paths: None,
            'require_skill_paths_support': lambda: None,
            'model_catalog': lambda: ([], None),
            'collect_skill_dirs': lambda paths: self.skill_dirs,
            'mount_cwd_folder': lambda cwd: self.mounted.append(cwd) or 'folder-test-id',
        }), patch('sys.argv', ['ginno-pi', *argv]), patch('sys.stdin', stdin), contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            return self.main()

    def test_legacy_argv_does_not_read_open_stdin(self):
        stdin = unittest.mock.Mock()
        stdin.read.side_effect = AssertionError('must not wait for stdin EOF')
        self.assertEqual(self.invoke(['-p', '--mode', 'json', 'hello\nworld'], stdin), 0)
        self.assertEqual([p for p, _ in self.turns], ['hello\nworld'])

    def test_stdin(self):
        self.assertEqual(self.invoke(['-p', '--mode', 'json'], io.StringIO('pong')), 0)
        self.assertEqual([p for p, _ in self.turns], ['pong'])

    def test_empty(self):
        self.assertEqual(self.invoke(['-p'], io.StringIO('')), 1)
        self.assertEqual(self.turns, [])

    def test_unknown_option_value_is_not_prompt(self):
        with self.assertRaises(SystemExit) as caught:
            self.invoke(['--unknown-option', 'secret-value'], io.StringIO(''))
        self.assertEqual(caught.exception.code, 2)
        self.assertEqual(self.turns, [])

    def test_probe_does_not_run_turn(self):
        for flag in ['--version', '--list-models']:
            self.assertEqual(self.invoke([flag], io.StringIO('')), 0)
        self.assertEqual(self.turns, [])

    def test_prompt_is_raw_task_no_skill_preamble(self):
        # invoke.message 必须等于原始任务——技能全文绝不进用户消息。
        self.assertEqual(
            self.invoke(['-p', '--mode', 'json'], io.StringIO('fix the bug')), 0)
        self.assertEqual([p for p, _ in self.turns], ['fix the bug'])
        self.assertNotIn('<skill', self.turns[0][0])

    def test_task_cwd_mounted_and_skill_dirs_passed(self):
        # 有任务要跑时：cwd 注册为 context folder，skill 根目录随会话传入。
        self.skill_dirs = ['/tmp/sk']
        self.assertEqual(self.invoke(['-p', '--mode', 'json'], io.StringIO('do it')), 0)
        self.assertEqual(self.mounted, [os.getcwd()])
        self.assertEqual(self.turns[0][1].get('skill_dirs'), ['/tmp/sk'])

    def test_probe_does_not_mount_cwd(self):
        # 探测类调用不产生 HTTP 副作用（不写 Ginno folder 库）。
        for flag in ['--version', '--list-models']:
            self.assertEqual(self.invoke([flag], io.StringIO('')), 0)
        self.assertEqual(self.mounted, [])


if __name__ == '__main__':
    unittest.main()
