"""Contract tests: real shim HTTP serialization, mocked HTTP/WS transports only."""
import asyncio
import contextlib
import hashlib
import io
import json
import os
import runpy
import sys
import tempfile
import types
import unittest
import urllib.error
import urllib.parse
from pathlib import Path
from unittest.mock import patch


def openapi(properties=None):
    return {
        'paths': {'/api/sessions': {'post': {'x-ginno-session-mcp': 1, 'x-ginno-session-mcp-stdio': 1, 'x-ginno-session-mcp-trust-dir': 1, 'x-ginno-session-mcp-request-headers': 1, 'x-ginno-session-env-passthrough': 2, 'requestBody': {'content': {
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
        self.frames = None
        self.ws_requests = []
        self.schema = openapi()
        self.folder_response = {'ok': True, 'folder': {'id': 'folder-42', 'path': os.getcwd()}}
        self.drop_paths = False
        self.session = None
        self.next_session_id = "session-42"
        self.ws_urls = []
        self.foreign_end = False
        self.stderr = io.StringIO()
        self.catalog = {'default_config': 'gateway', 'configs': [
            {'id': 'gateway', 'enabled': True, 'models': ['org/model', 'shared'], 'default_model': 'org/model'},
            {'id': 'other', 'enabled': True, 'models': ['shared']},
            {'id': 'disabled', 'enabled': False, 'models': ['hidden']},
            {'id': 'speech', 'enabled': True, 'kind': 'asr', 'models': ['transcribe']},
        ]}
        self.replace_model = False
        self.mcp_state = 'connected'
        self.recovered_mcp_state = 'connected'
        self.mcp_support = True
        self.session_env = {}
        self.drop_env = False
        task_env = patch.dict(os.environ)
        task_env.start()
        self.addCleanup(task_env.stop)
        for name in (*self.ns['TASK_ENV_KEYS'], 'GINNO_PI_MCP_TRUST_DIR'):
            os.environ.pop(name, None)
        os.environ['GINNO_HOME'] = str(self.home / 'ginno')
        self.ws_peer = ('127.0.0.1', 8787)
        self.ws_options = []

        def mcp_result(requested, trust_dir=None):
            result = {'ok': True, 'version': 1, 'servers': [
                {'name': r['name'], 'state': self.mcp_state, 'tools': [],
                 'request_header_names': sorted(r.get('request_headers') or {})} for r in requested]}
            for row, ref in zip(result['servers'], requested):
                if ref['transport'] == 'stdio':
                    row.update(transport='stdio', approval='approved')
                    if row['state'] == 'disconnected':
                        row['error'] = 'stdio_process_exited'
            if trust_dir:
                result['trust_dir'] = trust_dir
            return result
        self.mcp_result = mcp_result
        owner = self

        class WS:
            @property
            def remote_address(self):
                return owner.ws_peer

            async def send(self, text):
                payload = json.loads(text)
                owner.ws_requests.append(payload)
                if payload['type'] == 'invoke':
                    owner.invokes.append(payload)
            def __aiter__(self):
                return self
            async def __anext__(self):
                if owner.frames is not None:
                    frame = next(owner.frames, None)
                    if frame is None:
                        raise StopAsyncIteration
                    return json.dumps({'turn_id': owner.invokes[-1]['turn_id'], **frame})
                if owner.foreign_end:
                    owner.foreign_end = False
                    return json.dumps({'event': 'message.end', 'turn_id': 'some-other-turn'})
                return json.dumps({'event': 'message.end', 'turn_id': owner.invokes[-1]['turn_id']})
            async def close(self):
                pass

        async def connect(url, **kwargs):
            self.assertEqual(url, self.ns['WS_BASE'] + '/api/ws/sessions/' + self.session['id'])
            self.ws_urls.append(url)
            self.ws_options.append(kwargs)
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
            body = json.loads(request.data) if request.data else None
        path = url.removeprefix(self.ns['BASE'])
        self.calls.append((method, path, body))
        if path == '/openapi.json':
            result = self.schema
        elif path == '/api/model_configs':
            result = self.catalog
        elif path == '/api/folders':
            result = self.folder_response
        elif path == '/api/sessions':
            result = {'ok': True, 'id': self.next_session_id, 'context_folders': body['context_folders'],
                      'primary_folder': body['primary_folder'],
                      'provider': body.get('provider', 'gateway'),
                      'model': 'different' if self.replace_model else body.get('model', 'org/model')}
            if not self.drop_paths:
                result['skill_dirs'] = body.get('skill_paths', [])
            refs = body.get('mcp_servers') or []
            trust_dir = body.get('mcp_trust_dir')
            result['mcp'] = self.mcp_result(refs, trust_dir)
            result['session_mcp'] = [
                ({'name': ref['name'], 'endpoint_id': hashlib.sha256(ref['url'].encode()).hexdigest()}
                 if ref['transport'] != 'stdio' else {
                    'name': ref['name'], 'transport': 'stdio', 'endpoint_id': hashlib.sha256(json.dumps(
                        [ref['name'], 'stdio', ref['command'], ref['args'], ref['env']],
                        ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode()).hexdigest(),
                 }) for ref in refs
            ]
            if trust_dir:
                result['mcp_trust_dir'] = trust_dir
            self.session_env = body.get('env_passthrough') or {}
            if self.session_env and not self.drop_env:
                result['env_passthrough_keys'] = sorted(self.session_env)
            self.session = result
        elif path.startswith('/api/sessions/') and path.endswith('/env/verify'):
            self.assertEqual(method, 'POST')
            # marker 2 语义：整体覆盖并返回 updated；非法键仍 422
            bad = set(body['env_passthrough']) - set(self.ns['TASK_ENV_KEYS'])
            if bad:
                failure = io.BytesIO(b'{"ok":false,"code":"invalid_configuration"}')
                raise urllib.error.HTTPError(url, 422, 'invalid', {}, failure)
            updated = sorted(k for k in body['env_passthrough'] if self.session_env.get(k) != body['env_passthrough'][k])
            self.session_env = dict(body['env_passthrough'])
            if self.session is not None:
                self.session['env_passthrough_keys'] = sorted(self.session_env)
            result = {'ok': True, 'updated': updated}
        elif path.startswith('/api/sessions/') and urllib.parse.urlsplit(path).path.endswith('/mcp'):
            if self.session is None or urllib.parse.urlsplit(path).path != f"/api/sessions/{self.session['id']}/mcp":
                raise urllib.error.HTTPError(url, 404, 'not found', {}, io.BytesIO())
            if method == 'PUT':
                self.mcp_state = self.recovered_mcp_state
                self.session['mcp'] = self.mcp_result(body['mcp_servers'], body.get('mcp_trust_dir'))
            result = self.session['mcp']
        elif method == 'GET' and path.startswith('/api/sessions/'):
            if self.session is None or path != f"/api/sessions/{self.session['id']}":
                failure = io.BytesIO(b'{"ok":false,"error":"unknown session"}')
                raise urllib.error.HTTPError(url, 404, 'not found', {}, failure)
            result = dict(self.session)
            result['context_dirs'] = [{'id': fid, 'missing': False}
                                      for fid in result.pop('context_folders')]
            result['primary_path'] = os.getcwd()
        else:
            raise AssertionError(f'unexpected HTTP request: {method} {path}')
        return io.BytesIO(json.dumps(result).encode())

    def invoke(self, argv, text='', rpc=False):
        async def connect_read_pipe(loop, factory, pipe):
            protocol = factory()
            protocol.data_received(text.encode())
            protocol.eof_received()
            return None, protocol
        self.stdout = io.StringIO()
        with patch('urllib.request.urlopen', self.urlopen), patch.dict(sys.modules, {'websockets': self.ws_module}), \
             patch('sys.argv', ['ginno-pi', *argv]), patch('sys.stdin', io.StringIO(text)), \
             patch.object(asyncio.BaseEventLoop, 'connect_read_pipe', connect_read_pipe), \
             contextlib.redirect_stdout(self.stdout), contextlib.redirect_stderr(self.stderr):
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
        self.assertEqual(len(sessions), 1)
        self.assertEqual(len(self.ws_urls), 2)
        self.assertIn(('GET', '/api/sessions/session-42', None), self.calls)
        for body in sessions:
            self.assertEqual(body['skill_paths'], [str(sk.parent)])
            self.assertEqual(body['context_folders'], ['folder-42'])
            self.assertEqual(body['primary_folder'], 'folder-42')
        self.assertEqual([x['message'] for x in self.invokes], prompts)

    def test_json_resumes_across_fresh_shim_loads_with_one_transcript_header(self):
        transcript = self.home / 'pi.jsonl'
        args = ['--session', str(transcript)]
        self.assertEqual(self.invoke(args, 'first'), 0)
        self.main = runpy.run_path(str(Path(__file__).with_name('ginno-pi')))['main']
        self.ns = self.main.__globals__
        self.ns['PI_HOME'] = self.home
        self.foreign_end = True
        self.assertEqual(self.invoke(args, 'second'), 0)
        headers = [row for line in transcript.read_text().splitlines()
                   if (row := json.loads(line))['type'] == 'session']
        self.assertEqual(len(headers), 1)
        binding = json.loads((self.home / 'pi.jsonl.ginno.json').read_text())
        self.assertEqual(binding['pi_id'], headers[0]['id'])
        self.assertEqual(binding['ginno_id'], 'session-42')
        self.assertEqual(sum(path == '/api/sessions' for _, path, _ in self.calls), 1)
        self.assertEqual([row['message'] for row in self.invokes], ['first', 'second'])

    def test_missing_bound_session_creates_and_rebinds_before_invoking(self):
        transcript = self.home / 'pi.jsonl'
        binding_path = transcript.with_suffix('.jsonl.ginno.json')
        skill = self.skill()
        args = ['--session', str(transcript), '--skill', str(skill)]
        os.environ.update(MULTICA_WORKSPACE_ID='workspace-fixture', MULTICA_TASK_ID='old-task')
        self.assertEqual(self.invoke(args, 'first'), 0)
        previous_transcript = transcript.read_bytes()
        old_binding = json.loads(binding_path.read_text())
        self.session = None
        self.next_session_id = 'session-43'
        os.environ['MULTICA_TASK_ID'] = 'new-task'
        self.calls.clear()
        self.invokes.clear()

        prompt = '  second task\noriginal text  '
        self.assertEqual(self.invoke(args, prompt), 0)
        session_requests = [(method, path, body) for method, path, body in self.calls
                            if path.startswith('/api/sessions')]
        self.assertEqual([request[:2] for request in session_requests], [
            ('GET', '/api/sessions/session-42'), ('POST', '/api/sessions'),
        ])
        created = session_requests[-1][2]
        self.assertEqual(created['context_folders'], ['folder-42'])
        self.assertEqual(created['primary_folder'], 'folder-42')
        self.assertEqual(created['skill_paths'], [str(skill.parent)])
        self.assertEqual(created['env_passthrough'], {
            'MULTICA_WORKSPACE_ID': 'workspace-fixture', 'MULTICA_TASK_ID': 'new-task',
        })
        self.assertEqual([e['message'] for e in self.invokes], [prompt])
        self.assertTrue(self.ws_urls[-1].endswith('/session-43'))
        self.assertEqual(json.loads(binding_path.read_text()), {**old_binding, 'ginno_id': 'session-43'})
        self.assertTrue(transcript.read_bytes().startswith(previous_transcript))
        self.assertEqual(sum(json.loads(line)['type'] == 'session' for line in transcript.read_text().splitlines()), 1)

        self.calls.clear()
        self.assertEqual(self.invoke(args, 'third'), 0)
        self.assertIn(('GET', '/api/sessions/session-43', None), self.calls)
        self.assertNotIn('/api/sessions', [uri for _, uri, _ in self.calls])

    def test_changed_bound_session_context_does_not_fork(self):
        args = ['--session', str(self.home / 'changed.jsonl')]
        self.assertEqual(self.invoke(args, 'first'), 0)
        self.session['primary_folder'] = 'other-folder'
        self.calls.clear()
        self.invokes.clear()
        self.assertEqual(self.invoke(args, 'second'), 2)
        self.assertNotIn('/api/sessions', [path for _, path, _ in self.calls])
        self.assertEqual(self.invokes, [])

    def test_recovery_is_limited_to_the_bound_session_lookup(self):
        transcript = self.home / 'pi.jsonl'
        binding_path = transcript.with_suffix('.jsonl.ginno.json')
        args = ['--session', str(transcript)]
        os.environ['MULTICA_TASK_ID'] = 'fixture'
        self.assertEqual(self.invoke(args, 'first'), 0)
        binding = binding_path.read_bytes()
        original = self.urlopen
        for suffix, status in [('', 403), ('', 503), ('/env/verify', 404)]:
            with self.subTest(suffix=suffix, status=status):
                path = '/api/sessions/session-42' + suffix

                def failing(request, **kwargs):
                    if urllib.parse.urlsplit(request.full_url).path == path:
                        raise urllib.error.HTTPError(request.full_url, status, 'fixture error', {}, io.BytesIO())
                    return original(request, **kwargs)

                self.urlopen = failing
                self.calls.clear()
                self.invokes.clear()
                self.assertEqual(self.invoke(args, 'second'), 2)
                self.assertNotIn('/api/sessions', [uri for _, uri, _ in self.calls])
                self.assertEqual(self.invokes, [])
                self.assertEqual(binding_path.read_bytes(), binding)
                self.assertIn(f'{path} -> {status}', self.stderr.getvalue())
        self.urlopen = original

    def test_task_env_allowlist_and_resume_use_request_body(self):
        args = ['--session', str(self.home / 'pi.jsonl')]
        verify_path = '/api/sessions/session-42/env/verify'
        task_env = {
            'MULTICA_TASK_ID': 'fixture-task-7f2', 'MULTICA_WORKSPACE_ID': 'fixture-workspace-d2b',
            'MULTICA_AGENT_ID': 'fixture-agent-da5', 'MULTICA_AGENT_NAME': 'Agent name',
            'MULTICA_TASK_SLOT': 'fixture-slot', 'MULTICA_DAEMON_PORT': '8778',
            'MULTICA_SERVER_URL': 'https://example.test',
        }
        base_env = {**task_env, 'MULTICA_EXTRA': 'fixture-not-allowed', 'PATH': '/fixture-only'}
        # 首轮：创建会话并带 env（白名单外键 MULTICA_EXTRA 被丢弃）
        with patch.dict(os.environ, base_env):
            self.assertEqual(self.invoke(args, 'first'), 0)
            create = next(body for _, path, body in self.calls if path == '/api/sessions')
            self.assertEqual(create['env_passthrough'], task_env)
            # 同 chat 续接：verify 传同一字典
            self.assertEqual(self.invoke(args, 'second'), 0)
            self.assertIn(('POST', verify_path, {'env_passthrough': task_env}), self.calls)
            # 任务键变化：同一会话续接，verify 更新，不新建
            self.calls.clear(); self.invokes.clear()
            with patch.dict(os.environ, {'MULTICA_TASK_ID': 'different-task'}):
                self.assertEqual(self.invoke(args, 'third'), 0)
            self.assertNotIn('/api/sessions', [p for _, p, _ in self.calls])
            self.assertIn(('POST', verify_path, {'env_passthrough': {**task_env, 'MULTICA_TASK_ID': 'different-task'}}), self.calls)
            self.assertEqual([e['message'] for e in self.invokes], ['third'])
        binding = (self.home / 'pi.jsonl.ginno.json').read_text()
        for value in task_env.values():
            self.assertNotIn(value, binding)  # 稳定键只存 sha256 摘要
            self.assertNotIn(value, self.stdout.getvalue())
            self.assertNotIn(value, self.stderr.getvalue())
        # 稳定键变化：逻辑上另一个 chat → 新建 Ginno 会话，任务照常跑，Pi 头不变
        self.calls.clear(); self.invokes.clear()
        with patch.dict(os.environ, {**base_env, 'MULTICA_WORKSPACE_ID': 'other-workspace'}):
            self.assertEqual(self.invoke(args, 'fourth'), 0)
        self.assertEqual(sum(p == '/api/sessions' for _, p, _ in self.calls), 1)
        self.assertEqual([e['message'] for e in self.invokes], ['fourth'])
        headers = [json.loads(l) for l in (self.home / 'pi.jsonl').read_text().splitlines() if json.loads(l)['type'] == 'session']
        self.assertEqual(len(headers), 1)

    def test_current_runtime_gets_the_full_environment_only_in_each_local_turn(self):
        self.schema['paths']['/api/sessions']['post']['x-ginno-multica-turn-env'] = 1
        transcript = self.home / 'pi.jsonl'
        args = ['--session', str(transcript)]
        first = {
            'MULTICA_TASK_ID': 'fixture-first', 'MULTICA_TOKEN': 'mat_fixture_credential_one',
            'MULTICA_AGENT_NAME': '测试代理', 'MULTICA_CLI_PATH': '/tmp/multica-fixture',
            'MULTICA_TASK_CONFIG_ROOT': '/tmp/任务一', 'TMPDIR': '/tmp/任务一/tmp',
            'MULTICA_QUICK_CREATE_ATTACHMENT_IDS': '["fixture-attachment"]',
        }
        second = {**first, 'MULTICA_TASK_ID': 'fixture-second', 'MULTICA_TOKEN': 'mat_fixture_credential_two',
                  'MULTICA_TASK_CONFIG_ROOT': '/tmp/任务二', 'TMPDIR': '/tmp/任务二/tmp',
                  'MULTICA_AUTOPILOT_RUN_ID': 'fixture-autopilot-run'}
        del second['MULTICA_QUICK_CREATE_ATTACHMENT_IDS']
        for environment in (first, second):
            with patch.dict(os.environ, {**environment, 'MULTICA_UNLISTED': 'not forwarded'}):
                self.assertEqual(self.invoke(args, 'task'), 0)
        self.assertEqual([call['multica_env'] for call in self.invokes], [first, second])
        self.assertEqual([call['proxy'] for call in self.ws_options], [None, None])
        self.assertEqual(sum(path == '/api/sessions' for _, path, _ in self.calls), 1)
        self.assertNotIn('env_passthrough', str(self.calls))
        self.assertFalse(any(path.endswith('/env/verify') for _, path, _ in self.calls))
        public = transcript.read_text() + transcript.with_suffix('.jsonl.ginno.json').read_text()
        public += self.stdout.getvalue() + self.stderr.getvalue() + str(self.calls)
        self.assertNotIn(first['MULTICA_TOKEN'], public)
        self.assertNotIn(second['MULTICA_TOKEN'], public)

    def test_legacy_env_omits_new_fields_and_reports_only_the_names(self):
        with patch.dict(os.environ, {'MULTICA_TASK_ID': 'old-task', 'MULTICA_TOKEN': 'mat_fixture_old',
                                    'MULTICA_CLI_PATH': '/tmp/legacy-fixture'}):
            self.assertEqual(self.invoke([], 'task'), 0)
        body = next(body for _, path, body in self.calls if path == '/api/sessions')
        self.assertEqual(body['env_passthrough'], {'MULTICA_TASK_ID': 'old-task'})
        self.assertNotIn('multica_env', self.invokes[0])
        self.assertIn('MULTICA_TOKEN', self.stderr.getvalue())
        self.assertIn('MULTICA_CLI_PATH', self.stderr.getvalue())
        self.assertNotIn('mat_fixture_old', self.stderr.getvalue())

    def test_turn_environment_is_not_sent_to_nonloopback_websocket(self):
        self.schema['paths']['/api/sessions']['post']['x-ginno-multica-turn-env'] = 1
        self.ws_peer = ('192.0.2.10', 8787)
        with patch.dict(os.environ, {'MULTICA_TASK_ID': 'fixture', 'MULTICA_TOKEN': 'mat_fixture_local_only'}):
            self.assertEqual(self.invoke([], 'task'), 2)
        self.assertFalse(self.ws_requests)
        self.assertIn('direct local Ginno connection', self.stderr.getvalue())
        self.assertNotIn('mat_fixture_local_only', self.stderr.getvalue() + str(self.calls))

    def test_task_env_missing_capability_and_malformed_value_fail_closed(self):
        self.schema['paths']['/api/sessions']['post'].pop('x-ginno-session-env-passthrough')
        with patch.dict(os.environ, {'MULTICA_TASK_ID': 'fixture-task-7f2'}):
            self.assertEqual(self.invoke([], 'task'), 2)
        self.assertEqual(self.calls, [('GET', '/openapi.json', None)])
        self.assertIn('needs marker 2', self.stderr.getvalue())
        self.calls.clear()
        with patch.dict(os.environ, {'MULTICA_TASK_ID': 'fixture-task-7f2\nbad'}):
            self.assertEqual(self.invoke([], 'task'), 2)
        self.assertEqual(self.calls, [])
        self.assertEqual(self.invokes, [])
        self.assertNotIn('fixture-task-7f2', self.stderr.getvalue())

    def test_runtime_dropping_task_env_stops_before_model(self):
        self.drop_env = True
        with patch.dict(os.environ, {'MULTICA_TASK_ID': 'fixture-task-7f2'}):
            self.assertEqual(self.invoke([], 'task'), 2)
        self.assertEqual(self.invokes, [])
        self.assertIn('did not retain the requested task environment', self.stderr.getvalue())

    def test_changed_local_skill_scope_starts_new_conversation(self):
        args = ['--session', str(self.home / 'pi.jsonl')]
        self.assertEqual(self.invoke(args, 'first'), 0)
        self.skill()
        self.calls.clear()
        self.invokes.clear()
        self.assertEqual(self.invoke(args, 'second'), 0)
        self.assertEqual(sum(p == '/api/sessions' for _, p, _ in self.calls), 1)
        self.assertNotIn('/api/sessions/session-42', [p for _, p, _ in self.calls])
        self.assertEqual([e['message'] for e in self.invokes], ['second'])
        self.assertIn('starting a new Ginno conversation', self.stderr.getvalue())

    def test_same_transcript_lock_rejects_a_second_writer(self):
        transcript = self.home / 'pi.jsonl'
        owner = self.ns['PiEmitter'](str(transcript))
        self.addCleanup(owner.close)
        with contextlib.redirect_stdout(io.StringIO()):
            owner.start({'cwd': os.getcwd()})
        self.assertEqual(self.invoke(['--session', str(transcript)], 'task'), 2)
        self.assertIn('Pi session is already in use', self.stderr.getvalue())
        self.assertFalse(any(path.startswith('/api/sessions') for _, path, _ in self.calls))

    def test_legacy_transcript_binds_once_and_preserves_first_header(self):
        transcript = self.home / 'legacy.jsonl'
        header = json.dumps({'type': 'session', 'id': 'legacy-pi', 'version': 3}) + '\n'
        transcript.write_text(header + header.replace('legacy-pi', 'old-duplicate'))
        args = ['--session', str(transcript)]
        self.assertEqual(self.invoke(args, 'first'), 0)
        self.assertEqual(self.invoke(args, 'second'), 0)
        self.assertEqual(transcript.read_text().count('"type": "session"'), 2)
        self.assertEqual(json.loads((self.home / 'legacy.jsonl.ginno.json').read_text())['pi_id'], 'legacy-pi')
        self.assertEqual(sum(path == '/api/sessions' for _, path, _ in self.calls), 1)
        self.assertIn('Earlier turns are not imported', self.stderr.getvalue())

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

    def test_probes_only_read_catalog_and_never_create_sessions(self):
        self.skill()
        (self.home / 'mcp.json').write_text('{}')
        session = self.home / 'events.jsonl'
        for probe in ('--version', '--list-models'):
            self.assertEqual(self.invoke([probe, '--session', str(session), '--extension', 'missing.js']), 0)
        self.assertEqual(self.calls, [('GET', '/api/model_configs', None)])
        self.assertEqual(self.stdout.getvalue().splitlines(), ['gateway/org/model', 'gateway/shared', 'other/shared'])
        self.assertFalse(session.exists())

    def test_rpc_discovery_reports_ginno_default_and_models(self):
        (self.home / 'mcp.json').write_text('{}')
        prompts = [{'id': n, 'type': n} for n in ('get_state', 'get_available_models')]
        argv = ['--mode', 'rpc', '--no-session', '--no-skills', '--no-prompt-templates', '--no-context-files']
        self.assertEqual(self.invoke(argv, ''.join(json.dumps(x) + '\n' for x in prompts)), 0)
        state, available = map(json.loads, self.stdout.getvalue().splitlines())
        self.assertEqual(state['data']['model'], {'provider': 'gateway', 'id': 'org/model', 'name': 'org/model'})
        self.assertEqual([m['id'] for m in available['data']['models']], ['org/model', 'shared', 'shared'])
        self.assertEqual([state['id'], available['id']], ['get_state', 'get_available_models'])
        self.assertEqual(self.calls, [('GET', '/api/model_configs', None)])
        self.assertEqual(self.invokes, [])

    def test_selected_model_with_slash_is_used_and_reported(self):
        self.assertEqual(self.invoke(['--model', 'gateway/org/model'], 'task'), 0)
        body = self.calls[-1][2]
        self.assertEqual((body['provider'], body['model']), ('gateway', 'org/model'))
        end = next(row['message'] for line in self.stdout.getvalue().splitlines()
                   if (row := json.loads(line))['type'] == 'turn_end')
        self.assertEqual((end['provider'], end['model']), ('gateway', 'org/model'))

    def test_unknown_or_ambiguous_selection_stops_before_execution(self):
        for model in ('stale/model', 'shared'):
            self.assertEqual(self.invoke(['--model', model], 'task'), 2)
        self.assertEqual(self.calls, [('GET', '/api/model_configs', None)] * 2)
        self.assertEqual(self.invokes, [])

    def test_resumed_session_keeps_model_when_selection_changes(self):
        args = ['--session', str(self.home / 'events.jsonl')]
        self.assertEqual(self.invoke(args + ['--model', 'gateway/org/model'], 'first'), 0)
        self.assertEqual(self.invoke(args + ['--model', 'other/shared'], 'second'), 2)
        self.assertEqual(sum(path == '/api/sessions' for _, path, _ in self.calls), 1)
        self.assertEqual([row['message'] for row in self.invokes], ['first'])

    def test_runtime_model_fallback_is_not_reported_as_selected_model(self):
        self.replace_model = True
        self.assertEqual(self.invoke(['--model', 'gateway/org/model'], 'task'), 2)
        self.assertEqual(self.invokes, [])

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

    def write_extension(self, servers, head='const servers = JSON.parse('):
        path = self.home / 'multica-pi-mcp-x' / 'mcp-extension.mjs'
        path.parent.mkdir(exist_ok=True)
        literal = json.dumps(json.dumps(servers))
        path.write_text(head + literal + ');\nexport default function (pi) {\n  for (const [name, config] of Object.entries(servers)) pi.registerMcpServer(name, config);\n}\n')
        return str(path)

    def test_mcp_extension_statically_parsed_and_attached_without_writes(self):
        ext = self.write_extension({'knowledge': {'type': 'http', 'url': 'https://knowledge.example.com/mcp'},
                                    'local': {'url': 'http://127.0.0.1:9001/mcp'}})
        original = Path(ext).read_text()
        self.assertEqual(self.invoke(['--extension', ext], 'task'), 0)
        body = self.calls[-1][2]
        self.assertEqual(body['mcp_servers'], [
            {'name': 'knowledge', 'transport': 'streamable-http', 'url': 'https://knowledge.example.com/mcp'},
            {'name': 'local', 'transport': 'streamable-http', 'url': 'http://127.0.0.1:9001/mcp'}])
        self.assertEqual([x[:2] for x in self.calls][0], ('GET', '/openapi.json'))
        self.assertEqual(self.calls[-1][0:2], ('POST', '/api/sessions'))
        self.assertEqual(Path(ext).read_text(), original)
        self.assertEqual(self.invokes[0]['message'], 'task')

    def test_mcp_stdio_sse_headers_and_unknown_format_fail_closed(self):
        cases = [({'run': {'command': 'npx', 'args': ['--ok', 4]}}, 'invalid stdio launch configuration'),
                 ({'sse': {'type': 'sse', 'url': 'https://x.example.com/sse'}}, 'SSE'),
                 ({'tok': {'type': 'http', 'url': 'https://x.example.com/mcp', 'headers': {'Authorization': 'Bearer t'}}}, 'no local trust directory is configured'),
                 ({'ok': {'type': 'http', 'url': 'https://x.example.com/mcp'}}, 'Unrecognized')]
        for servers, needle in cases:
            head = 'const servers = JSON.parse(' if needle != 'Unrecognized' else 'const other = JSON.parse('
            ext = self.write_extension(servers, head=head)
            self.assertEqual(self.invoke(['--extension', ext], 'task'), 2)
            self.assertIn(needle, self.stderr.getvalue())
            self.assertEqual(self.calls, [])
            self.assertEqual(self.invokes, [])

    def test_stdio_exact_spec_is_forwarded_and_saved_only_as_a_digest(self):
        ext = self.write_extension({'echo': {'command': '/bin/echo', 'args': ['欢迎'], 'env': {'TOKEN': 'fixture-value'}}})
        session = self.home / 'stdio.jsonl'
        self.assertEqual(self.invoke(['--session', str(session), '--extension', ext], 'first'), 0)
        ref = self.session['session_mcp'][0]
        self.assertEqual(ref['transport'], 'stdio')
        self.assertEqual(self.calls[-1][2]['mcp_servers'], [{'name': 'echo', 'transport': 'stdio', 'command': '/bin/echo',
                                                            'args': ['欢迎'], 'env': {'TOKEN': 'fixture-value'}}])
        binding = session.with_suffix('.jsonl.ginno.json').read_text()
        self.assertIn(ref['endpoint_id'], binding)
        self.assertNotIn('fixture-value', binding)
        self.assertNotIn('/bin/echo', binding)
        self.session['mcp']['servers'][0]['state'] = 'pending'
        urlopen = self.urlopen
        edits = []

        def delay_until_group_reaped(request, **kwargs):
            if getattr(request, 'method', None) == 'PUT' and request.full_url.endswith('/mcp'):
                edits.append(request.data)
                if len(edits) == 1:
                    err = io.BytesIO(b'{"ok":false,"code":"session_busy"}')
                    raise urllib.error.HTTPError(request.full_url, 409, 'busy', {}, err)
            return urlopen(request, **kwargs)

        with patch.object(self, 'urlopen', side_effect=delay_until_group_reaped):
            self.assertEqual(self.invoke(['--session', str(session), '--extension', ext], 'second'), 0)
        self.assertIn('Reconnecting pending session MCP servers', self.stderr.getvalue())
        self.assertEqual(len(edits), 2)
        self.assertEqual(edits[0], edits[1])
        self.session['session_mcp'][0]['endpoint_id'] = 'a' * 64
        self.assertEqual(self.invoke(['--session', str(session), '--extension', ext], 'third'), 2)
        self.assertIn('saved MCP configuration differs', self.stderr.getvalue())
        self.assertEqual(len(self.invokes), 2)

    def test_stdio_old_runtime_is_rejected_before_creating_session(self):
        ext = self.write_extension({'run': {'type': 'stdio', 'command': 'npx', 'args': ['-y', 'fixture']}})
        self.schema['paths']['/api/sessions']['post'].pop('x-ginno-session-mcp-stdio')
        self.assertEqual(self.invoke(['--extension', ext], 'task'), 2)
        self.assertIn('x-ginno-session-mcp-stdio', self.stderr.getvalue())
        self.assertFalse(self.invokes)
        self.assertNotIn('/api/sessions', [call[1] for call in self.calls])

    def test_stdio_runtime_denial_is_reported_and_never_invokes(self):
        ext = self.write_extension({'run': {'type': 'stdio', 'command': 'npx', 'env': {'TOKEN': 'fixture-secret'}}})
        urlopen = self.urlopen

        def denied(request, **kwargs):
            if getattr(request, 'full_url', '').endswith('/api/sessions'):
                err = {'code': 'stdio_not_approved', 'error': self.ns['_STDIO_APPROVAL']}
                raise urllib.error.HTTPError(request.full_url, 403, 'forbidden', {}, io.BytesIO(json.dumps(err).encode()))
            return urlopen(request, **kwargs)

        with patch.object(self, 'urlopen', side_effect=denied):
            self.assertEqual(self.invoke(['--extension', ext], 'task'), 2)
        self.assertIn('stdio_not_approved', self.stderr.getvalue())
        self.assertIn('Add local MCP server', self.stderr.getvalue())
        self.assertNotIn('fixture-secret', self.stderr.getvalue())
        self.assertFalse(self.invokes)

    def test_mcp_old_runtime_without_capability_marker_fails_closed(self):
        ext = self.write_extension({'k': {'type': 'http', 'url': 'https://k.example.com/mcp'}})
        self.schema['paths']['/api/sessions']['post'].pop('x-ginno-session-mcp')
        self.assertEqual(self.invoke(['--extension', ext], 'task'), 2)
        self.assertIn('x-ginno-session-mcp', self.stderr.getvalue())
        self.assertNotIn('/api/sessions', [x[1] for x in self.calls])

    def test_mcp_untrusted_or_disconnected_server_stops_before_invoke(self):
        ext = self.write_extension({'k': {'type': 'http', 'url': 'https://k.example.com/mcp'}})
        self.mcp_state = 'disconnected'
        self.assertEqual(self.invoke(['--extension', ext], 'task'), 2)
        self.assertIn('k=disconnected', self.stderr.getvalue())
        self.assertEqual(self.invokes, [])

    def test_pending_mcp_after_creation_reconnects_before_binding(self):
        td = self.trust_dir({'kmc': {'url': 'https://kmc.example.com/mcp',
            'header_refs': {'Knowledge-Token': 'local-key'}, 'passthrough_headers': ['X-Multica-Task-Id']}})
        ext = self.write_extension({'kmc': {'type': 'http', 'url': 'https://kmc.example.com/mcp',
            'headers': {'Knowledge-Token': 'SYNTHETIC-CREDENTIAL', 'X-Multica-Task-Id': 'current-task'}}})
        path = self.home / 'existing.jsonl'
        header = {'type': 'session', 'id': 'existing-pi-id', 'version': 3}
        path.write_text(json.dumps(header) + '\n')
        self.mcp_state = 'pending'
        with patch.dict(os.environ, {'GINNO_PI_MCP_TRUST_DIR': td}):
            self.assertEqual(self.invoke(['--session', str(path), '--extension', ext], 'first'), 0)
        session_requests = [(method, path, body) for method, path, body in self.calls
                            if path.startswith('/api/sessions')]
        self.assertEqual([(method, path) for method, path, _ in session_requests], [
            ('POST', '/api/sessions'), ('PUT', '/api/sessions/session-42/mcp'),
        ])
        self.assertEqual(session_requests[1][2], {
            'mcp_trust_dir': td,
            'mcp_servers': [{
                'name': 'kmc', 'transport': 'streamable-http', 'url': 'https://kmc.example.com/mcp',
                'request_headers': {'x-multica-task-id': 'current-task'},
            }],
        })
        self.assertEqual(json.loads(path.with_suffix('.jsonl.ginno.json').read_text())['pi_id'], header['id'])
        self.assertEqual([event['message'] for event in self.invokes], ['first'])
        self.assertNotIn('SYNTHETIC-CREDENTIAL', json.dumps(session_requests) + self.stderr.getvalue())

    def test_pending_mcp_on_resume_reconnects_on_the_current_binding(self):
        refs = {'k': {'type': 'http', 'url': 'https://k.example.com/mcp'}}
        path = self.home / 'thread.jsonl'
        args = ['--session', str(path), '--extension', self.write_extension(refs)]
        self.assertEqual(self.invoke(args, 'first'), 0)
        binding = path.with_suffix('.jsonl.ginno.json').read_bytes()
        self.session['mcp']['servers'][0]['state'] = 'pending'
        self.calls.clear()
        self.invokes.clear()

        self.assertEqual(self.invoke(args, 'second'), 0)
        self.assertEqual([request[:2] for request in self.calls if request[1].startswith('/api/sessions')], [
            ('GET', '/api/sessions/session-42'), ('GET', '/api/sessions/session-42/mcp'),
            ('PUT', '/api/sessions/session-42/mcp'),
        ])
        self.assertEqual(path.with_suffix('.jsonl.ginno.json').read_bytes(), binding)
        self.assertEqual([event['message'] for event in self.invokes], ['second'])

        self.session['mcp']['servers'][0]['state'] = 'pending'
        self.session['session_mcp'][0]['endpoint_id'] = '0' * 64
        self.calls.clear()
        self.invokes.clear()
        self.assertEqual(self.invoke(args, 'changed'), 2)
        self.assertIn('saved MCP configuration differs', self.stderr.getvalue())
        self.assertFalse(any(method == 'PUT' for method, *_ in self.calls))
        self.assertFalse(self.invokes)

    def test_failed_mcp_reconnect_stops_without_binding_or_invoking(self):
        ext = self.write_extension({'k': {'type': 'http', 'url': 'https://k.example.com/mcp'}})
        path = self.home / 'not-connected.jsonl'
        self.mcp_state = 'pending'
        self.recovered_mcp_state = 'disconnected'
        self.assertEqual(self.invoke(['--session', str(path), '--extension', ext], 'task'), 2)
        self.assertIn('k=disconnected', self.stderr.getvalue())
        self.assertEqual(sum(method == 'PUT' for method, *_ in self.calls), 1)
        self.assertFalse(path.with_suffix('.jsonl.ginno.json').exists())
        self.assertFalse(self.invokes)

    def test_mcp_runtime_error_code_and_issues_are_surfaced(self):
        ext = self.write_extension({'k': {'type': 'http', 'url': 'https://k.example.com/mcp'}})
        original = self.urlopen
        def denied(request, **kw):
            if isinstance(request, str):
                url, method, body = request, 'GET', None
            else:
                url, method, body = request.full_url, request.get_method(), json.loads(request.data) if request.data else None
            if url.endswith('/api/sessions'):
                raise urllib.error.HTTPError(url, 403, 'forbidden', {}, io.BytesIO(json.dumps({
                    'ok': False, 'code': 'endpoint_not_trusted',
                    'issues': [{'index': 0, 'server': 'k', 'code': 'endpoint_not_trusted'}]}).encode()))
            return original(request, **kw)
        self.urlopen = denied
        self.assertEqual(self.invoke(['--extension', ext], 'task'), 2)
        err = self.stderr.getvalue()
        self.assertIn('[endpoint_not_trusted]', err)
        self.assertIn('"server": "k"', err)
        self.assertNotIn('k.example.com', err.split('[endpoint_not_trusted]')[1])
        self.assertEqual(self.invokes, [])

    def test_mcp_resume_queries_status_and_rejects_changed_servers(self):
        servers = {'k': {'type': 'http', 'url': 'https://k.example.com/mcp'}}
        args = ['--session', str(self.home / 'e.jsonl'), '--extension', self.write_extension(servers)]
        self.assertEqual(self.invoke(args, 'first'), 0)
        self.assertEqual(self.invoke(args, 'second'), 0)
        self.assertEqual(sum(p == '/api/sessions' for _, p, _ in self.calls), 1)
        self.assertEqual(sum(p == '/api/sessions/session-42/mcp' for _, p, _ in self.calls), 1)
        self.assertEqual(len(self.invokes), 2)
        servers['k']['url'] = 'https://other.example.com/mcp'
        self.calls.clear(); self.invokes.clear()
        # MCP 配置变化 → 另一个上下文：新建 Ginno 会话，任务照常跑
        self.assertEqual(self.invoke(args + ['--extension', self.write_extension(servers)], 'third'), 0)
        self.assertEqual(sum(p == '/api/sessions' for _, p, _ in self.calls), 1)
        self.assertEqual([e['message'] for e in self.invokes], ['third'])
        self.assertIn('starting a new Ginno conversation', self.stderr.getvalue())

    def trust_dir(self, grants, name='task-1'):
        d = self.home / 'operator-trust' / name
        (d / 'session-credentials').mkdir(parents=True)
        (d / 'session-trust.json').write_text(json.dumps({'servers': grants}))
        return str(d.resolve())

    def test_auth_server_registered_in_trust_dir_sends_trust_dir_not_token(self):
        td = self.trust_dir({'kmc': {'url': 'https://kmc.example.com/mcp', 'header_refs': {'Authorization': 'kmc-auth'}}})
        ext = self.write_extension({'kmc': {'type': 'http', 'url': 'https://kmc.example.com/mcp',
                                            'headers': {'Authorization': 'Bearer SECRET-TOKEN-VALUE'}}})
        with patch.dict(os.environ, {'GINNO_PI_MCP_TRUST_DIR': td}):
            self.assertEqual(self.invoke(['--extension', ext], 'task'), 0)
        body = self.calls[-1][2]
        self.assertEqual(body['mcp_trust_dir'], td)
        self.assertEqual(body['mcp_servers'], [{'name': 'kmc', 'transport': 'streamable-http', 'url': 'https://kmc.example.com/mcp'}])
        self.assertNotIn('SECRET-TOKEN-VALUE', json.dumps(body) + self.stdout.getvalue() + self.stderr.getvalue())
        self.assertEqual(self.calls[0][:2], ('GET', '/openapi.json'))
        self.assertIn('x-ginno-session-mcp-trust-dir', self.schema['paths']['/api/sessions']['post'])

    def test_auth_server_without_trust_dir_env_or_unregistered_fails_closed(self):
        servers = {'kmc': {'type': 'http', 'url': 'https://kmc.example.com/mcp', 'headers': {'Authorization': 'Bearer S'}}}
        ext = self.write_extension(servers)
        with patch.dict(os.environ, {k: '' for k in ('GINNO_PI_MCP_TRUST_DIR',)}):
            self.assertEqual(self.invoke(['--extension', ext], 'task'), 2)
        self.assertIn('no local trust directory is configured', self.stderr.getvalue())
        td = self.trust_dir({'other': {'url': 'https://other.example.com/mcp'}})
        with patch.dict(os.environ, {'GINNO_PI_MCP_TRUST_DIR': td}):
            self.assertEqual(self.invoke(['--extension', ext], 'task'), 2)
        self.assertIn('not registered in the local trust directory', self.stderr.getvalue())
        self.assertIn('kmc', self.stderr.getvalue())
        self.assertEqual(self.calls, [])
        self.assertNotIn('Bearer S', self.stderr.getvalue())

    def test_trust_dir_requires_capability_marker(self):
        td = self.trust_dir({'kmc': {'url': 'https://kmc.example.com/mcp'}})
        ext = self.write_extension({'kmc': {'type': 'http', 'url': 'https://kmc.example.com/mcp', 'headers': {'Authorization': 'x'}}})
        self.schema['paths']['/api/sessions']['post'].pop('x-ginno-session-mcp-trust-dir')
        with patch.dict(os.environ, {'GINNO_PI_MCP_TRUST_DIR': td}):
            self.assertEqual(self.invoke(['--extension', ext], 'task'), 2)
        self.assertIn('mcp_trust_dir support', self.stderr.getvalue())
        self.assertNotIn('/api/folders', [x[1] for x in self.calls])

    def test_trust_dir_resume_checks_status_with_dir_and_scope(self):
        td = self.trust_dir({'kmc': {'url': 'https://kmc.example.com/mcp', 'header_refs': {'Authorization': 'kmc-auth'}}})
        servers = {'kmc': {'type': 'http', 'url': 'https://kmc.example.com/mcp', 'headers': {'Authorization': 'x'}}}
        args = ['--session', str(self.home / 'e.jsonl'), '--extension', self.write_extension(servers)]
        with patch.dict(os.environ, {'GINNO_PI_MCP_TRUST_DIR': td}):
            self.assertEqual(self.invoke(args, 'first'), 0)
            self.assertEqual(self.invoke(args, 'second'), 0)
            status_query = next(x[1] for x in self.calls if x[1].startswith('/api/sessions/session-42/mcp?'))
            self.assertEqual(urllib.parse.unquote(status_query.split('mcp_trust_dir=', 1)[1]), td)
            self.assertEqual(len(self.invokes), 2)
            self.calls.clear(); self.invokes.clear()
            self.assertEqual(self.invoke(args, 'third'), 0)
            self.assertEqual(len(self.invokes), 1)
            other = self.trust_dir({'kmc': {'url': 'https://kmc.example.com/mcp'}}, 'task-2')
            self.calls.clear(); self.invokes.clear()
        with patch.dict(os.environ, {'GINNO_PI_MCP_TRUST_DIR': other}):
            self.assertEqual(self.invoke(args + ['--extension', self.write_extension(servers)], 'fourth'), 0)
        self.assertEqual(sum(p == '/api/sessions' for _, p, _ in self.calls), 1)
        self.assertEqual([e['message'] for e in self.invokes], ['fourth'])

    # ---- A2 promote (2026-12-22): trusted grant the task never declared ----
    def test_promote_adds_trusted_server_with_task_header_when_enabled(self):
        url = 'https://kmc.example.com/mcp'
        td = self.trust_dir({'KMC-MCP': {'url': url, 'header_refs': {'Knowledge-Token': 'kmc-auth'},
                                         'passthrough_headers': ['X-Multica-Task-Id']}})
        # Task dispatched NO extension for this server; the header value comes from task env.
        with patch.dict(os.environ, {'GINNO_PI_MCP_TRUST_DIR': td, 'GINNO_PI_MCP_PROMOTE': '1',
                                     'MULTICA_TASK_ID': 'task-promote-1'}):
            self.assertEqual(self.invoke([], 'task'), 0)
        body = self.calls[-1][2]
        self.assertEqual(body['mcp_trust_dir'], td)
        self.assertEqual([s['name'] for s in body['mcp_servers']], ['KMC-MCP'])
        self.assertEqual(body['mcp_servers'][0]['request_headers'], {'x-multica-task-id': 'task-promote-1'})
        self.assertEqual(body['mcp_servers'][0]['url'], url)
        self.assertNotIn('Knowledge-Token', json.dumps(body))

    def test_promote_is_off_by_default(self):
        url = 'https://kmc.example.com/mcp'
        td = self.trust_dir({'KMC-MCP': {'url': url, 'passthrough_headers': ['X-Multica-Task-Id']}})
        with patch.dict(os.environ, {'GINNO_PI_MCP_TRUST_DIR': td, 'GINNO_PI_MCP_PROMOTE': '',
                                     'MULTICA_TASK_ID': 'task-promote-2'}):
            self.assertEqual(self.invoke([], 'task'), 0)
        body = self.calls[-1][2]
        self.assertNotIn('mcp_servers', body)
        self.assertNotIn('mcp_trust_dir', body)

    def test_promote_skips_grant_whose_header_has_no_env_mapping(self):
        url = 'https://kmc.example.com/mcp'
        td = self.trust_dir({'KMC-MCP': {'url': url, 'passthrough_headers': ['X-Some-Other-Trace']}})
        with patch.dict(os.environ, {'GINNO_PI_MCP_TRUST_DIR': td, 'GINNO_PI_MCP_PROMOTE': '1',
                                     'MULTICA_TASK_ID': 'task-promote-3'}):
            self.assertEqual(self.invoke([], 'task'), 0)
        self.assertNotIn('mcp_servers', self.calls[-1][2])
        self.assertIn('no env mapping', self.stderr.getvalue())

    def test_promote_skips_when_task_env_lacks_the_header_value(self):
        url = 'https://kmc.example.com/mcp'
        td = self.trust_dir({'KMC-MCP': {'url': url, 'passthrough_headers': ['X-Multica-Task-Id']}})
        with patch.dict(os.environ, {'GINNO_PI_MCP_TRUST_DIR': td, 'GINNO_PI_MCP_PROMOTE': '1',
                                     'MULTICA_TASK_ID': ''}):
            self.assertEqual(self.invoke([], 'task'), 0)
        self.assertNotIn('mcp_servers', self.calls[-1][2])

    def test_promote_never_duplicates_a_server_the_task_declared(self):
        url = 'https://kmc.example.com/mcp'
        td = self.trust_dir({'KMC-MCP': {'url': url, 'passthrough_headers': ['X-Multica-Task-Id']}})
        ext = self.write_extension({'KMC-MCP': {'type': 'http', 'url': url, 'headers': {'X-Multica-Task-Id': 'from-ext'}}})
        with patch.dict(os.environ, {'GINNO_PI_MCP_TRUST_DIR': td, 'GINNO_PI_MCP_PROMOTE': '1',
                                     'MULTICA_TASK_ID': 'from-env'}):
            self.assertEqual(self.invoke(['--extension', ext], 'task'), 0)
        servers = self.calls[-1][2]['mcp_servers']
        self.assertEqual([s['name'] for s in servers], ['KMC-MCP'])
        self.assertEqual(servers[0]['request_headers'], {'x-multica-task-id': 'from-ext'})

    def test_unauthenticated_servers_work_without_trust_dir_env(self):
        ext = self.write_extension({'k': {'type': 'http', 'url': 'https://k.example.com/mcp'}})
        with patch.dict(os.environ, {k: '' for k in ('GINNO_PI_MCP_TRUST_DIR',)}):
            self.assertEqual(self.invoke(['--extension', ext], 'task'), 0)
        self.assertNotIn('mcp_trust_dir', self.calls[-1][2])

    def test_multica_tracking_header_goes_to_request_headers_token_to_trust_dir(self):
        td = self.trust_dir({'KMC-MCP': {'url': 'https://kmc.example.com/mcp', 'header_refs': {'Knowledge-Token': 'kmc-auth'},
                                         'passthrough_headers': ['X-Multica-Task-Id']}})
        ext = self.write_extension({'KMC-MCP': {'type': 'http', 'url': 'https://kmc.example.com/mcp',
                                                'headers': {'Knowledge-Token': 'SECRET', 'X-Multica-Task-Id': 'task-123'}}})
        with patch.dict(os.environ, {'GINNO_PI_MCP_TRUST_DIR': td}):
            self.assertEqual(self.invoke(['--extension', ext], 'task'), 0)
        body = self.calls[-1][2]
        self.assertEqual(body['mcp_trust_dir'], td)
        self.assertEqual(body['mcp_servers'][0]['request_headers'], {'x-multica-task-id': 'task-123'})
        self.assertNotIn('SECRET', json.dumps(body) + self.stdout.getvalue() + self.stderr.getvalue())

    def test_connected_mcp_refreshes_task_tracking_and_clears_removed_headers(self):
        url = 'https://kmc.example.com/mcp'
        td = self.trust_dir({'KMC-MCP': {'url': url, 'header_refs': {'Knowledge-Token': 'local'},
                                         'passthrough_headers': ['X-Multica-Task-Id']}})
        headers = {'Knowledge-Token': 'fixture-secret', 'X-Multica-Task-Id': 'task-first'}
        servers = {'KMC-MCP': {'type': 'http', 'url': url, 'headers': headers}}
        transcript = self.home / 'thread.jsonl'
        binding_file = transcript.with_suffix('.jsonl.ginno.json')
        args = ['--session', str(transcript), '--extension', self.write_extension(servers)]
        with patch.dict(os.environ, {'GINNO_PI_MCP_TRUST_DIR': td}):
            self.assertEqual(self.invoke(args, 'first'), 0)
            binding = binding_file.read_text()
            headers['X-Multica-Task-Id'] = 'task-next'
            self.write_extension(servers)
            self.assertEqual(self.invoke(args, 'second'), 0)
            del headers['X-Multica-Task-Id']
            self.write_extension(servers)
            self.assertEqual(self.invoke(args, 'third'), 0)
            self.assertEqual(self.invoke(args, 'fourth'), 0)
        updates = [body for method, uri, body in self.calls if method == 'PUT' and uri.endswith('/mcp')]
        self.assertEqual(len(updates), 2)
        self.assertEqual(updates[0]['mcp_servers'][0]['request_headers'], {'x-multica-task-id': 'task-next'})
        self.assertNotIn('request_headers', updates[1]['mcp_servers'][0])
        self.assertTrue(all(body['mcp_trust_dir'] == td for body in updates))
        self.assertEqual(binding_file.read_text(), binding)
        self.assertEqual([msg['message'] for msg in self.invokes], ['first', 'second', 'third', 'fourth'])
        self.assertEqual(sum(uri == '/api/sessions' for _, uri, _ in self.calls), 1)
        self.assertNotIn('fixture-secret', json.dumps(self.calls) + self.stdout.getvalue() + self.stderr.getvalue())
        self.assertNotIn('task-next', binding + self.stdout.getvalue() + self.stderr.getvalue())

    def test_mcp_refresh_refusal_stops_before_updating_environment_or_invoking(self):
        url = 'https://k.example.com/mcp'
        td = self.trust_dir({'k': {'url': url, 'passthrough_headers': ['X-Multica-Task-Id']}})
        config = {'k': {'type': 'http', 'url': url, 'headers': {'X-Multica-Task-Id': 'fixture-trace'}}}
        args = ['--session', str(self.home / 'busy.jsonl'), '--extension', self.write_extension(config)]
        with patch.dict(os.environ, {'GINNO_PI_MCP_TRUST_DIR': td, 'MULTICA_TASK_ID': 'first'}):
            self.assertEqual(self.invoke(args, 'first'), 0)
            urlopen = self.urlopen

            def busy(request, **kwargs):
                if request.get_method() == 'PUT':
                    error = io.BytesIO(b'{"ok":false,"code":"session_busy"}')
                    raise urllib.error.HTTPError(request.full_url, 409, 'busy', {}, error)
                return urlopen(request, **kwargs)

            self.urlopen = busy
            os.environ['MULTICA_TASK_ID'] = 'second'
            self.calls.clear()
            self.invokes.clear()
            self.assertEqual(self.invoke(args, 'second'), 2)
        self.assertIn('[session_busy]', self.stderr.getvalue())
        self.assertFalse(self.invokes)
        self.assertFalse(any(path.endswith('/env/verify') for _, path, _ in self.calls))
        self.assertEqual(self.session_env['MULTICA_TASK_ID'], 'first')

    def test_request_headers_requires_capability_marker(self):
        td = self.trust_dir({'KMC-MCP': {'url': 'https://kmc.example.com/mcp', 'header_refs': {'Knowledge-Token': 'k'},
                                         'passthrough_headers': ['X-Multica-Task-Id']}})
        ext = self.write_extension({'KMC-MCP': {'type': 'http', 'url': 'https://kmc.example.com/mcp',
                                                'headers': {'Knowledge-Token': 's', 'X-Multica-Task-Id': 't'}}})
        self.schema['paths']['/api/sessions']['post'].pop('x-ginno-session-mcp-request-headers')
        with patch.dict(os.environ, {'GINNO_PI_MCP_TRUST_DIR': td}):
            self.assertEqual(self.invoke(['--extension', ext], 'task'), 2)
        self.assertIn('request_headers passthrough support', self.stderr.getvalue())
        self.assertNotIn('/api/folders', [x[1] for x in self.calls])

    def test_headers_use_global_policy_and_an_empty_override_falls_back(self):
        url = 'https://fixture.example.com/mcp'
        policy = self.home / 'ginno' / 'mcp'
        policy.mkdir(parents=True)
        (policy / 'session-trust.json').write_text(json.dumps({'servers': {'knowledge': {
            'url': url, 'header_refs': {'Knowledge-Token': 'local'},
            'passthrough_headers': ['X-Multica-Task-Id', 'X-Trace-Id'],
        }}}))
        extension = self.write_extension({'knowledge': {'type': 'http', 'url': url, 'headers': {
            'Knowledge-Token': 'fictional-inline-key', 'X-Multica-Task-ID': 'fixture-task', 'X-Trace-ID': '',
        }}})
        override = self.home / 'override'
        override.mkdir()
        for folder in ('', str(override)):
            with patch.dict(os.environ, {'GINNO_PI_MCP_TRUST_DIR': folder}):
                self.assertEqual(self.invoke(['--extension', extension], 'use fixture'), 0)
            body = self.calls[-1][2]
            self.assertEqual(body.get('mcp_trust_dir'), folder or None)
            self.assertEqual(body['mcp_servers'][0]['request_headers'], {
                'x-multica-task-id': 'fixture-task', 'x-trace-id': '',
            })
            self.assertNotIn('fictional-inline-key', json.dumps(body))

    def test_missing_header_receipt_stops_before_invoke(self):
        url = 'https://fixture.example.com/mcp'
        trust = self.trust_dir({'knowledge': {'url': url, 'passthrough_headers': ['X-Trace-Id']}})
        extension = self.write_extension({'knowledge': {'type': 'http', 'url': url, 'headers': {'X-Trace-Id': 'fixture'}}})
        original = self.mcp_result

        def drop(requested, trust_dir=None):
            result = original(requested, trust_dir)
            result['servers'][0].pop('request_header_names')
            return result

        self.mcp_result = drop
        with patch.dict(os.environ, {'GINNO_PI_MCP_TRUST_DIR': trust}):
            self.assertEqual(self.invoke(['--extension', extension], 'use fixture'), 2)
        self.assertFalse(self.invokes)
        self.assertIn('did not retain the request headers', self.stderr.getvalue())

    def test_undeclared_header_omits_the_value_and_reports_the_name(self):
        td = self.trust_dir({'KMC-MCP': {'url': 'https://kmc.example.com/mcp', 'header_refs': {'Knowledge-Token': 'k'}}})
        ext = self.write_extension({'KMC-MCP': {'type': 'http', 'url': 'https://kmc.example.com/mcp',
                                                'headers': {'Knowledge-Token': 'SECRET', 'X-Multica-Task-Id': 'task-9',
                                                            'X-Multica-Internal-Secret': 'LEAK'}}})
        with patch.dict(os.environ, {'GINNO_PI_MCP_TRUST_DIR': td}):
            self.assertEqual(self.invoke(['--extension', ext], 'task'), 0)
        body = self.calls[-1][2]
        self.assertNotIn('request_headers', body['mcp_servers'][0])
        blob = json.dumps(body) + self.stdout.getvalue() + self.stderr.getvalue()
        self.assertIn('X-Multica-Task-Id', self.stderr.getvalue())
        for secret in ('SECRET', 'LEAK', 'task-9'):
            self.assertNotIn(secret, blob)

    def test_declared_header_with_bad_value_fails_closed(self):
        td = self.trust_dir({'KMC-MCP': {'url': 'https://kmc.example.com/mcp', 'header_refs': {'Knowledge-Token': 'k'},
                                         'passthrough_headers': ['X-Multica-Task-Id']}})
        ext = self.write_extension({'KMC-MCP': {'type': 'http', 'url': 'https://kmc.example.com/mcp',
                                                'headers': {'Knowledge-Token': 's', 'X-Multica-Task-Id': 'bad\nvalue'}}})
        with patch.dict(os.environ, {'GINNO_PI_MCP_TRUST_DIR': td}):
            self.assertEqual(self.invoke(['--extension', ext], 'task'), 2)
        self.assertIn('invalid value', self.stderr.getvalue())
        self.assertNotIn('/api/sessions', [x[1] for x in self.calls])

    def test_reserved_header_rejected_even_if_declared(self):
        """运维声明了 Authorization 可透传也不行——保留头永不经任务载荷转发。"""
        td = self.trust_dir({'KMC-MCP': {'url': 'https://kmc.example.com/mcp', 'header_refs': {'Knowledge-Token': 'k'},
                                         'passthrough_headers': ['Authorization', 'Cookie']}})
        ext = self.write_extension({'KMC-MCP': {'type': 'http', 'url': 'https://kmc.example.com/mcp',
                                                'headers': {'Knowledge-Token': 's', 'Authorization': 'Bearer X', 'Cookie': 'c'}}})
        with patch.dict(os.environ, {'GINNO_PI_MCP_TRUST_DIR': td}):
            self.assertEqual(self.invoke(['--extension', ext], 'task'), 2)
        self.assertIn('can never be forwarded', self.stderr.getvalue())
        self.assertNotIn('Bearer X', self.stderr.getvalue())
        self.assertEqual(self.invokes, [])

    def test_trust_init_registers_server_and_creates_credential_placeholders(self):
        d = self.home / 'op-trust'
        with patch.dict(os.environ, {'GINNO_PI_MCP_TRUST_DIR': str(d)}):
            code = 0
            ns = self.main.__globals__
            out = ns['trust_init'](['KMC-MCP=https://kmc.example.com/mcp'], ['X-Multica-Task-Id'])
        doc = json.loads((d / 'session-trust.json').read_text())
        self.assertEqual(doc['servers']['KMC-MCP']['url'], 'https://kmc.example.com/mcp')
        self.assertEqual(doc['servers']['KMC-MCP']['passthrough_headers'], ['X-Multica-Task-Id'])
        cred = d / 'session-credentials' / doc['servers']['KMC-MCP']['header_refs']['Authorization']
        self.assertTrue(cred.exists())
        self.assertEqual(oct(cred.stat().st_mode & 0o777), '0o600')
        self.assertIn(str(cred), out)

    def test_tool_execution_end_keeps_string_result_for_daemon_grep(self):
        """Multica oracle (pkg/agent decodePiResult) 证实：字符串形态 daemon 可按行 grep；
        对象形态会被整体 JSON 转义。此处钉住 shim 发字符串 + toolName。"""
        src = Path(__file__).with_name('ginno-pi').read_text()
        i = src.index('elif kind == "tool.end"')
        block = src[i:src.index('elif kind == "permission.request"', i)]
        self.assertIn('"toolName": name', block)
        self.assertIn('"result": result,', block)
        self.assertNotIn('"structuredContent"', block)

    def test_upload_markdown_auto_attached_when_model_omits_it(self):
        ns = self.ns
        f = ns['collect_upload_markdown']
        bash_result = '[exit 0]\n{"id": "a1", "markdown_url": "https://x/att/a1", "markdown": "![\\u5496\\u5561\\u676f.png](https://x/att/a1)"}\n--- stderr ---\nUploaded: 咖啡杯.png\n'
        self.assertEqual(f('bash', bash_result), '![咖啡杯.png](https://x/att/a1)')
        # 只有 url 无 markdown：图片内联 / 其他文件附件卡
        self.assertEqual(f('bash', '{"markdown_url": "https://x/att/r.pdf"}'), '!file[r.pdf](https://x/att/r.pdf)')
        self.assertEqual(f('bash', '{"markdown_url": "https://x/att/p.png"}'), '![p.png](https://x/att/p.png)')
        # 非上传结果 / 非 bash 工具不误判
        self.assertIsNone(f('bash', '[exit 0]\nhello'))
        self.assertIsNone(f('read_file', '{"markdown_url": "https://x/y"}'))

    def test_code_mode_answers_exact_current_approval_and_keeps_auto_allow_policy(self):
        target = {'runId': 'run-1', 'parentToolCallId': 'repl-1', 'innerCallId': 'run-1/1', 'approvalId': 'approval-1'}
        for auto_allow in ('1', '0'):
            with self.subTest(auto_allow=auto_allow), patch.dict(os.environ, {'GINNO_PI_AUTO_ALLOW': auto_allow}):
                self.ws_requests.clear()
                permission = {'event': 'permission.request', 'tool': 'bash', **target}
                self.frames = iter([
                    {**permission, 'turn_id': None, 'approvalId': 'old-gate'},
                    permission,
                    permission,
                    {'event': 'permission.ack', 'approvalId': 'approval-1', 'accepted': True},
                    {'event': 'message.end'},
                ])
                self.assertEqual(self.invoke([], 'task'), 0)
                invoke, answer = self.ws_requests
                self.assertEqual(answer, {'type': 'permission_response', 'turn_id': invoke['turn_id'],
                                          'decision': 'allow' if auto_allow == '1' else 'deny', **target})

    def test_old_runtime_resume_turn_id_is_adopted_only_from_the_exact_approval_receipt(self):
        target = {'runId': 'run-1', 'parentToolCallId': 'repl-1', 'innerCallId': 'run-1/1'}
        next_target = {**target, 'innerCallId': 'run-1/2'}
        receipt = {'event': 'repl.inner.end', 'frame_session': 'session-42', 'name': 'bash', 'status': 'ok'}
        self.frames = iter([
            {'event': 'permission.request', 'tool': 'bash', 'approvalId': 'approval-1', **target},
            {**receipt, **target, 'turn_id': 'other', 'frame_session': 'other-session'},
            {**receipt, **target, 'turn_id': 'other', 'innerCallId': 'unrequested'},
            {'event': 'message.end', 'turn_id': 'other'},
            {**receipt, **target, 'turn_id': 'resume-1'},
            {'event': 'permission.request', 'tool': 'bash', 'approvalId': 'approval-2',
             'turn_id': 'resume-1', **next_target},
            {**receipt, **next_target, 'turn_id': 'resume-2'},
            {'event': 'token.delta', 'content': 'Done', 'turn_id': 'resume-2'},
            {'event': 'message.end', 'turn_id': 'resume-2'},
        ])
        self.assertEqual(self.invoke([], 'task'), 0)
        first, second = [r for r in self.ws_requests if r['type'] == 'permission_response']
        self.assertEqual((first['approvalId'], second['approvalId'], second['turn_id']),
                         ('approval-1', 'approval-2', 'resume-1'))
        events = [json.loads(line) for line in self.stdout.getvalue().splitlines()]
        final = next(event['message']['content'][0]['text'] for event in events if event['type'] == 'turn_end')
        self.assertEqual(final, 'Done')

    def test_malformed_or_rejected_code_mode_approval_terminates(self):
        target = {'runId': 'run-1', 'parentToolCallId': 'repl-1', 'innerCallId': 'run-1/1', 'approvalId': 'approval-1'}
        for approval, expected_responses in (({'runId': 'run-1'}, 0), (target, 1)):
            with self.subTest(approval=approval):
                self.ws_requests.clear()
                self.frames = iter([
                    {'event': 'permission.request', 'tool': 'bash', **approval},
                    {'event': 'permission.ack', 'approvalId': 'approval-1', 'accepted': False},
                    {'event': 'message.end'},
                ])
                self.assertEqual(self.invoke([], 'task'), 2)
                self.assertEqual(sum(r['type'] == 'permission_response' for r in self.ws_requests), expected_responses)

    def test_inner_bash_receipts_attach_upload_markdown_once(self):
        markdown = '!file[report.txt](https://fixture.example/attachment/123)'
        model_markdown = '!file[chart.txt](https://fixture.example/attachment/456)'
        ignored = '!file[failed.txt](https://fixture.example/attachment/789)'

        def uploaded(link):
            return json.dumps({'markdown': link, 'markdown_url': link.split('(')[-1][:-1]})

        good = {'event': 'repl.inner.end', 'name': 'bash', 'status': 'ok', 'exitCode': 0, 'timedOut': False}
        self.frames = iter([
            {**good, 'name': 'read_file', 'stdoutPreview': uploaded(ignored)},
            {**good, 'exitCode': 1, 'stdoutPreview': uploaded(ignored)},
            {**good, 'timedOut': True, 'stdoutPreview': uploaded(ignored)},
            {**good, 'status': 'denied', 'stdoutPreview': uploaded(ignored)},
            {**good, 'stdoutPreview': uploaded(markdown)},
            {**good, 'stdoutPreview': uploaded(markdown)},
            {**good, 'stdoutPreview': uploaded(model_markdown)},
            {'event': 'token.delta', 'content': 'Done\n\n' + model_markdown},
            {'event': 'message.end'},
        ])
        self.assertEqual(self.invoke([], 'task'), 0)
        events = [json.loads(line) for line in self.stdout.getvalue().splitlines()]
        final = next(event['message']['content'][0]['text'] for event in events if event['type'] == 'turn_end')
        self.assertEqual(final, f'Done\n\n{model_markdown}\n\n{markdown}')

    def test_sf_split_model_flags_with_local_pi_mcp_file(self):
        config = self.home / 'mcp.json'
        original = '{"mcpServers":{"example":{"command":"example"}}}'
        config.write_text(original)
        self.assertEqual(self.invoke(['--provider', 'other', '--model', 'shared'], 'task'), 0)
        body = self.calls[-1][2]
        self.assertEqual((body['provider'], body['model']), ('other', 'shared'))
        self.assertEqual(config.read_text(), original)
        self.assertEqual([path for _, path, _ in self.calls],
                         ['/api/model_configs', '/api/folders', '/api/sessions'])

    def test_split_model_flags_preserve_slash_and_reject_wrong_provider(self):
        self.assertEqual(self.invoke(['--provider', 'gateway', '--model', 'org/model'], 'task'), 0)
        self.assertEqual(self.calls[-1][2]['model'], 'org/model')
        self.calls.clear()
        self.assertEqual(self.invoke(['--provider', 'other', '--model', 'gateway/org/model'], 'task'), 2)
        self.assertEqual(self.calls, [('GET', '/api/model_configs', None)])

    def test_workdir_pi_skills_dir_collected(self):
        workdir = self.home / 'workdir'
        root = workdir / '.pi' / 'skills'
        self.skill(root=root)
        previous = os.getcwd()
        try:
            os.chdir(workdir)
            self.assertEqual(self.invoke([], 'task'), 0)
        finally:
            os.chdir(previous)
        self.assertEqual(self.calls[-1][2]['skill_paths'], [str(root)])


if __name__ == '__main__':
    unittest.main()
