import json
import os
import sys
import tempfile
import textwrap
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import core


STATS = [['龙牙', '店A', '裤', '到手价', 1, 299.0, 299.0, 299.0]]


class TestGoConfig(unittest.TestCase):
    def test_config_v2(self):
        cfg = core.opencode_config(2, 'SYS')
        self.assertEqual(cfg['permissions'], [{'action': '*', 'resource': '*', 'effect': 'deny'}])
        agent = cfg['agents'][core.GO_AGENT]
        self.assertEqual(agent['system'], 'SYS')
        self.assertEqual(agent['steps'], 1)
        self.assertEqual(agent['mode'], 'primary')
        self.assertEqual(agent['permissions'], [{'action': '*', 'resource': '*', 'effect': 'deny'}])
        self.assertEqual(cfg['default_agent'], core.GO_AGENT)

    def test_config_v1(self):
        cfg = core.opencode_config(1, 'SYS')
        self.assertEqual(cfg['permission'], {'*': 'deny'})
        self.assertEqual(cfg['agent'][core.GO_AGENT]['prompt'], 'SYS')

    def test_command_flags(self):
        v2 = core.opencode_command(2, 'opencode', 'opencode-go/test')
        self.assertIn('--standalone', v2)
        self.assertIn('--format', v2)
        self.assertIn('--agent', v2)
        self.assertIn('--model', v2)
        self.assertNotIn('--auto', v2)
        v1 = core.opencode_command(1, 'opencode', 'opencode-go/test')
        self.assertIn('--pure', v1)

    def test_env_whitelist_strips_keys_and_overrides(self):
        base = {'PATH': '/bin', 'USERPROFILE': '/home/u', 'XDG_DATA_HOME': '/home/u/data',
                'OPENAI_API_KEY': 'sk-secret', 'ANTHROPIC_API_KEY': 'sk-ant', 'DEEPSEEK_API_KEY': 'sk-d',
                'OPENCODE_API_KEY': 'sk-o', 'OPENCODE_CONFIG': '/evil', 'OPENCODE_CONFIG_DIR': '/evil',
                'OPENCODE_PERMISSION': 'allow', 'RANDOM_SECRET': 'nope'}
        cfg = core.opencode_config(2, 'SYS')
        env = core.opencode_env(base, cfg, tempfile.gettempdir())
        self.assertNotIn('OPENAI_API_KEY', env)
        self.assertNotIn('ANTHROPIC_API_KEY', env)
        self.assertNotIn('DEEPSEEK_API_KEY', env)
        self.assertNotIn('OPENCODE_API_KEY', env)
        self.assertNotIn('OPENCODE_CONFIG', env)
        self.assertNotIn('OPENCODE_PERMISSION', env)
        self.assertNotIn('RANDOM_SECRET', env)
        self.assertEqual(env['XDG_DATA_HOME'], '/home/u/data')
        self.assertEqual(env['XDG_CONFIG_HOME'], tempfile.gettempdir())
        self.assertEqual(env['OPENCODE_DISABLE_PROJECT_CONFIG'], '1')
        inner = json.loads(env['OPENCODE_CONFIG_CONTENT'])
        self.assertEqual(inner['permissions'][0]['effect'], 'deny')

    def test_probe_versions(self):
        with patch('core._run_text_cmd') as run:
            run.side_effect = [(0, '2.1.4'), (0, '--standalone --format json --agent x')]
            info = core.probe_opencode('opencode')
            self.assertEqual(info['major'], 2)
            self.assertTrue(info['standalone'])
            run.side_effect = [(0, '1.19.0'), (0, '--pure --format json --agent x')]
            info = core.probe_opencode('opencode')
            self.assertEqual(info['major'], 1)
            run.side_effect = [(0, '1.18.9')]
            with self.assertRaises(ValueError):
                core.probe_opencode('opencode')
            run.side_effect = [(0, '3.0.0')]
            with self.assertRaises(ValueError):
                core.probe_opencode('opencode')
            run.side_effect = [(0, '2.1.4'), (0, '--format json --agent x')]
            with self.assertRaises(ValueError) as cm:
                core.probe_opencode('opencode')
            self.assertIn('--standalone', str(cm.exception))

    def test_event_validation(self):
        state = {}
        core._validate_event_line('{"type":"text","part":{"text":"hi"}}', state)
        core._validate_event_line('not-json', state)
        self.assertEqual(state['texts'], ['hi'])
        self.assertEqual(state['non_json'], 1)
        with self.assertRaises(core.GoError) as cm:
            core._validate_event_line('{"type":"tool_use","part":{"tool":"shell"}}', {})
        self.assertEqual(cm.exception.kind, 'tool_denied')
        with self.assertRaises(core.GoError) as cm:
            core._validate_event_line('{"type":"mystery"}', {})
        self.assertEqual(cm.exception.kind, 'protocol')

    def test_error_classification(self):
        self.assertEqual(core.classify_go_error('429 rate limit exceeded')[0], 'quota')
        self.assertEqual(core.classify_go_error('insufficient balance')[0], 'quota')
        self.assertEqual(core.classify_go_error('401 unauthorized')[0], 'auth')
        self.assertEqual(core.classify_go_error('403 country region not supported')[0], 'model')
        self.assertEqual(core.classify_go_error('boom')[0], 'error')
        msg = core._error_text({'type': 'error', 'error': {'name': 'APIError', 'data': {'message': 'Rate limit', 'statusCode': 429}}})
        self.assertIn('Rate limit', msg)
        self.assertIn('429', msg)

    def test_interpret_results(self):
        self.assertEqual(core._interpret_result({'returncode': 0, 'texts': ['OK'], 'errors': [], 'stopped': False}), 'OK')
        with self.assertRaises(core.GoError) as cm:
            core._interpret_result({'returncode': 0, 'texts': [], 'errors': ['429 quota'], 'stopped': False})
        self.assertEqual(cm.exception.kind, 'quota')
        with self.assertRaises(core.GoError) as cm:
            core._interpret_result({'returncode': 1, 'texts': [], 'errors': [], 'stderr_tail': '401 auth'})
        self.assertEqual(cm.exception.kind, 'auth')
        with self.assertRaises(core.GoError) as cm:
            core._interpret_result({'returncode': 0, 'texts': ['  '], 'errors': [], 'stopped': True})
        self.assertEqual(cm.exception.kind, 'empty')


class TestGoAnalyze(unittest.TestCase):
    def test_no_api_or_other_provider(self):
        with patch('core.probe_opencode', side_effect=AssertionError('must not call')):
            for model, ok in [('abc/other', True), ('opencode-go/sample', False), ('opencode-go/sample#high', True)]:
                with self.assertRaises(ValueError):
                    core.analyze(STATS, model, ok)
            with self.assertRaises(ValueError):
                core.go_probe('opencode-go/sample', False)

    def test_analyze_uses_isolated_standalone_command(self):
        captured = {}

        def fake_run(cmd, prompt, env, cwd, timeout=150):
            captured.update(cmd=cmd, prompt=prompt, env=env, cwd=cwd, timeout=timeout)
            return {'returncode': 0, 'texts': ['sample'], 'errors': [], 'stopped': True, 'events': 2,
                    'non_json': 0, 'stderr_tail': ''}

        with patch.dict(os.environ, {'OPENAI_API_KEY': 'sk-should-not-pass', 'OPENCODE_CONFIG': 'x'}), \
             patch('core.probe_opencode', return_value={'major': 2, 'exe': 'opencode', 'version': '2.1.4', 'standalone': True}), \
             patch('core._run_opencode', side_effect=fake_run):
            out = core.analyze(STATS, 'opencode-go/deepseek-v4.1-flash', True, coverage=[{'discovered': 1}])
        self.assertEqual(out, 'sample')
        self.assertIn('--standalone', captured['cmd'])
        self.assertIn('opencode-go/deepseek-v4.1-flash', captured['cmd'])
        self.assertEqual(captured['prompt'].count('统计='), 1)
        self.assertNotIn('统计=', ' '.join(captured['cmd']))
        self.assertNotIn('sk-should-not-pass', json.dumps(captured['env']))
        self.assertNotIn('OPENAI_API_KEY', captured['env'])
        cfg = json.loads(captured['env']['OPENCODE_CONFIG_CONTENT'])
        self.assertEqual(cfg['agents'][core.GO_AGENT]['permissions'][0]['effect'], 'deny')
        self.assertIn('OPENCODE_DISABLE_PROJECT_CONFIG', captured['env'])

    def test_analyze_error_event(self):
        with patch('core.probe_opencode', return_value={'major': 2, 'exe': 'opencode', 'version': '2.1.4', 'standalone': True}), \
             patch('core._run_opencode', return_value={'returncode': 0, 'texts': [], 'stopped': False,
                                                       'errors': ['APIError 402 insufficient balance'], 'stderr_tail': ''}):
            with self.assertRaises(core.GoError) as cm:
                core.analyze(STATS, 'opencode-go/test', True)
        self.assertEqual(cm.exception.kind, 'quota')
        self.assertIn('未自动切换', str(cm.exception))

    def test_run_opencode_stream_kills_on_tool_use(self):
        script = textwrap.dedent('''
            import json, sys, time
            print(json.dumps({"type": "step_start"}), flush=True)
            print(json.dumps({"type": "tool_use", "part": {"tool": "shell"}}), flush=True)
            time.sleep(30)
        ''')
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder, 'fake_opencode.py')
            path.write_text(script, encoding='utf-8')
            env = core.opencode_env({}, core.opencode_config(2, 'SYS'), folder)
            started = time.monotonic()
            with self.assertRaises(core.GoError) as cm:
                core._run_opencode([sys.executable, str(path)], 'hi', env, folder, timeout=10)
            elapsed = time.monotonic() - started
        self.assertEqual(cm.exception.kind, 'tool_denied')
        self.assertLess(elapsed, 8)

    def test_run_opencode_stream_success(self):
        script = textwrap.dedent('''
            import json, sys
            for line in sys.stdin:
                prompt = line
            print(json.dumps({"type": "step_start"}), flush=True)
            print(json.dumps({"type": "text", "part": {"text": "OK:" + ("unknown" if not prompt else "got")}}), flush=True)
            print(json.dumps({"type": "step_finish", "part": {"reason": "stop"}}), flush=True)
        ''')
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder, 'fake_opencode.py')
            path.write_text(script, encoding='utf-8')
            env = core.opencode_env({}, core.opencode_config(2, 'SYS'), folder)
            res = core._run_opencode([sys.executable, str(path)], 'hello', env, folder, timeout=10)
        self.assertEqual(res['returncode'], 0)
        self.assertEqual(core._interpret_result(res), 'OK:got')


if __name__ == '__main__':
    unittest.main()
