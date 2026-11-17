"""Contract tests: real shim HTTP serialization, mocked HTTP/WS transports only."""
import asyncio
import contextlib
import io
import json
import os
import runpy
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import patch


def openapi(properties=None):
    return {
        'paths': {'/api/sessions': {'post': {'requestBody': {'content': {
            'application/json': {'schema': {'$ref': '#/components/schemas/CreateSessionRequest'}}
        }}}}},
        'components': {'schemas': {'CreateSessionRequest': {'type': 'object', 'properties':
            properties if properties is not None else {'skill_paths': {'type': 'array', 'items': {'type': 'string'}}}}}}
    }


class ContractTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name).resolve()
        self.main = runpy.run_path(str(Path(__file__).with_name('ginno-pi')))['main']
        self.ns = self.main.__globals__
        self.ns['PI_HOME'] = self.home
        self.calls = []
        self.invokes = []
        self.schema = openapi()
        self.folder_response = {'ok': True, 'folder': {'id': 'folder-42', 'path': os.getcwd()}}
        self.drop_paths = False
        self.stderr = io.StringIO()
        owner = self

        class WS:
            async def send(self, text):
                owner.invokes.append(json.loads(text))
            def __aiter__(self):
                return self
            async def __anext__(self):
                return json.dumps({'event': 'message.end'})
            async def close(self):
                pass

        async def connect(url, **kwargs):
            self.assertEqual(url, self.ns['WS_BASE'] + '/api/ws/sessions/session-42')
            return WS()
        self.ws_module = types.SimpleNamespace(connect=connect)

    def skill(self, name='demo', root=None):
        path = (root or self.home / 'skills') / name
        path.mkdir(parents=True)
        (path / 'SKILL.md').write_text('---\nname: demo\ndescription: demo\n---\nOriginal body')
        (path / 'assets').mkdir()
        (path / 'assets' / 'data.txt').write_text('preserved')
        return path

    def urlopen(self, request, **kwargs):
        if isinstance(request, str):
            url, method, body = request, 'GET', None
        else:
            url, method = request.full_url, request.get_method()
            body = json.loads(request.data)
        path = url.removeprefix(self.ns['BASE'])
        self.calls.append((method, path, body))
        if path == '/openapi.json':
            result = self.schema
        elif path == '/api/folders':
            result = self.folder_response
        elif path == '/api/sessions':
            result = {'ok': True, 'id': 'session-42', 'context_folders': body['context_folders'],
                      'primary_folder': body['primary_folder']}
            if not self.drop_paths:
                result['skill_dirs'] = body.get('skill_paths', [])
        else:
            raise AssertionError(f'unexpected HTTP request: {method} {path}')
        return io.BytesIO(json.dumps(result).encode())

    def invoke(self, argv, text='', rpc=False):
        async def connect_read_pipe(loop, factory, pipe):
            protocol = factory()
            protocol.data_received(text.encode())
            protocol.eof_received()
            return None, protocol
        with patch('urllib.request.urlopen', self.urlopen), patch.dict(sys.modules, {'websockets': self.ws_module}), \
             patch('sys.argv', ['ginno-pi', *argv]), patch('sys.stdin', io.StringIO(text)), \
             patch.object(asyncio.BaseEventLoop, 'connect_read_pipe', connect_read_pipe), \
             contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(self.stderr):
            return self.main()

    def test_json_real_http_shape_raw_prompt_and_folder_id(self):
        sk = self.skill()
        prompt = '  原始任务\n保留空白  \n'
        self.assertEqual(self.invoke(['--skill', str(sk / 'SKILL.md')], prompt), 0)
        self.assertEqual([x[:2] for x in self.calls], [('GET', '/openapi.json'), ('POST', '/api/folders'), ('POST', '/api/sessions')])
        body = self.calls[-1][2]
        self.assertEqual(body['skill_paths'], [str(sk.parent)])
        self.assertEqual(body['context_folders'], ['folder-42'])
        self.assertEqual(body['primary_folder'], 'folder-42')
        self.assertEqual(self.invokes[0]['message'], prompt)
        self.assertEqual((sk / 'assets' / 'data.txt').read_text(), 'preserved')

    def test_rpc_passes_same_paths_and_folder_id_to_each_turn(self):
        sk = self.skill()
        prompts = ['  first\n任务 ', 'second']
        text = ''.join(json.dumps({'type': 'prompt', 'message': p}) + '\n' for p in prompts)
        self.assertEqual(self.invoke(['--mode', 'rpc', '--skill', str(sk)], text), 0)
        sessions = [body for method, path, body in self.calls if path == '/api/sessions']
        self.assertEqual(len(sessions), 2)
        for body in sessions:
            self.assertEqual(body['skill_paths'], [str(sk.parent)])
            self.assertEqual(body['context_folders'], ['folder-42'])
            self.assertEqual(body['primary_folder'], 'folder-42')
        self.assertEqual([x['message'] for x in self.invokes], prompts)

    def test_missing_explicit_path_fails_without_http(self):
        self.assertEqual(self.invoke(['--skill', str(self.home / 'absent')], 'task'), 2)
        self.assertIn('--skill path missing', self.stderr.getvalue())
        self.assertEqual(self.calls, [])

    def test_empty_explicit_directory_fails(self):
        self.assertEqual(self.invoke(['--skill', str(self.home)], 'task'), 2)
        self.assertEqual(self.calls, [])

    def test_directory_file_relative_and_symlink_deduplicate(self):
        sk = self.skill()
        alias = self.home / 'alias'
        alias.symlink_to(sk, target_is_directory=True)
        paths = [str(sk), str(sk / 'SKILL.md'), str(alias), os.path.relpath(sk)]
        self.assertEqual(self.ns['collect_skill_dirs'](paths), [str(sk.parent)])

    def test_multiple_roots_and_limit(self):
        self.skill()
        extras = [self.skill('s', self.home / f'extra{i}') for i in range(20)]
        with self.assertRaisesRegex(ValueError, '20'):
            self.ns['collect_skill_dirs']([str(p) for p in extras])
        self.assertEqual(len(self.ns['collect_skill_dirs']([str(p) for p in extras[:19]])), 20)

    def test_missing_native_directory_optional(self):
        self.assertEqual(self.ns['collect_skill_dirs']([]), [])

    def test_folder_failure_stops_json_and_rpc(self):
        for mode in ('json', 'rpc'):
            for result in ({'ok': False, 'error': 'denied'}, {'ok': True, 'folder': {}}):
                self.calls.clear()
                self.folder_response = result
                self.assertEqual(self.invoke(['--mode', mode], 'task'), 2)
                self.assertEqual([x[1] for x in self.calls], ['/api/folders'])
                self.assertEqual(self.invokes, [])

    def test_probes_no_http_no_session_file_even_with_extensions(self):
        self.skill()
        (self.home / 'mcp.json').write_text('{}')
        session = self.home / 'events.jsonl'
        for probe in ('--version', '--list-models'):
            self.assertEqual(self.invoke([probe, '--session', str(session), '--extension', 'missing.js']), 0)
        self.assertEqual(self.calls, [])
        self.assertFalse(session.exists())

    def test_old_runtime_schema_rejected_before_mount(self):
        self.skill()
        self.schema = openapi({})
        self.assertEqual(self.invoke([], 'task'), 2)
        self.assertIn('does not advertise session skill_paths', self.stderr.getvalue())
        self.assertEqual([x[:2] for x in self.calls], [('GET', '/openapi.json')])
        self.assertEqual(self.invokes, [])

    def test_bad_schema_or_unavailable_schema_fails_closed(self):
        self.skill()
        for schema in ({}, openapi({'skill_paths': {'type': 'string'}})):
            self.schema = schema
            self.assertEqual(self.invoke([], 'task'), 2)
        self.assertTrue(all(x[:2] == ('GET', '/openapi.json') for x in self.calls))
        with patch.dict(self.ns, {'http_json': unittest.mock.Mock(side_effect=OSError('404'))}):
            with self.assertRaisesRegex(ValueError, 'compatible runtime'):
                self.ns['require_skill_paths_support']()

    def test_runtime_dropping_paths_never_invokes_model(self):
        self.skill()
        self.drop_paths = True
        self.assertEqual(self.invoke([], 'task'), 2)
        self.assertEqual(self.invokes, [])
        self.assertIn('did not retain', self.stderr.getvalue())

    def test_mcp_extension_stops_without_any_http_or_config_write(self):
        self.assertEqual(self.invoke(['--extension', 'unparsed.js'], 'task'), 2)
        config = self.home / 'mcp.json'
        original = '{"mcpServers":{"example":{"command":"example"}}}'
        config.write_text(original)
        self.assertEqual(self.invoke([], 'task'), 2)
        self.assertEqual(config.read_text(), original)
        self.assertEqual(self.calls, [])
        self.assertEqual(self.invokes, [])
        self.assertNotIn('merge_into_ginno_mcp', self.ns)


if __name__ == '__main__':
    unittest.main()


def test_workdir_pi_skills_dir_collected(tmp_path, monkeypatch):
    """SF daemon 把工作区技能写进 cwd/.pi/skills/，shim 必须接管该目录。"""
    import subprocess, sys, os
    skills = tmp_path / ".pi" / "skills" / "demo"
    skills.mkdir(parents=True)
    (skills / "SKILL.md").write_text("---\nname: demo\ndescription: d\n---\nbody\n")
    code = "import sys;sys.path.insert(0,'/Users/songchenshuan/workspace/lab/ginno-as-pi')\nimport ginno_pi_shim" 
    r = subprocess.run(
        ["/Users/songchenshuan/workspace/lab/ginno/packages/runtime/.venv/bin/python", "-c",
         "import os;os.chdir(%r);import runpy;runpy.run_path('/Users/songchenshuan/workspace/lab/ginno-as-pi/ginno-pi', run_name='not_main')" % str(tmp_path)],
        capture_output=True, text=True)
    # 直接以函数级断言：chdir 后调用 collect_skill_dirs
    import importlib.util
    spec = importlib.util.spec_from_file_location("gp", "/Users/songchenshuan/workspace/lab/ginno-as-pi/ginno-pi")
    gp = importlib.util.module_from_spec(spec); spec.loader.exec_module(gp)
    monkeypatch.chdir(tmp_path)
    assert any(x == str(skills.parent) for x in gp.collect_skill_dirs([]))
