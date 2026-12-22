from cur_fixtures import tool_response
import asyncio
import json
import os
import unittest
from unittest.mock import patch

import httpx

from artorias_shared.cur.contracts import DelegateRequest, Capabilities
from artorias_shared.cur.model import DecisionContext, ModelConfig, OpenAICompatibleCurModel


class CurProviderTests(unittest.TestCase):
    def setUp(self):
        env = patch.dict(os.environ, {
            'ARTORIAS_CUR_BASE_URL': 'https://dashscope.aliyuncs.com/compatible-mode/v1',
            'ARTORIAS_CUR_MODEL': 'qwen-fixture',
            'ARTORIAS_CUR_API_KEY': 'qwen-key',
            'ARTORIAS_CUR_MEDIA_ENABLED': '1',
        }, clear=True)
        env.start()
        self.addCleanup(env.stop)

    def test_switch_by_replacing_connection(self):
        qwen = ModelConfig.from_env()
        os.environ.update(ARTORIAS_CUR_BASE_URL='https://api.deepseek.com',
                          ARTORIAS_CUR_MODEL='deepseek-flash', ARTORIAS_CUR_API_KEY='ds')
        self.assertEqual(ModelConfig.from_env(),
                         ModelConfig('https://api.deepseek.com', 'deepseek-flash', 'ds', True))
        self.assertEqual(qwen.api_key, 'qwen-key')

    def test_selected_endpoint_requires_https(self):
        os.environ['ARTORIAS_CUR_BASE_URL'] = 'http://example.com'
        with self.assertRaisesRegex(ValueError, 'ARTORIAS_CUR_BASE_URL'):
            ModelConfig.from_env()

    def test_missing_connection_values_do_not_fall_back(self):
        for name in ('BASE_URL', 'MODEL', 'API_KEY'):
            with self.subTest(name=name), patch.dict(os.environ, {
                f'ARTORIAS_CUR_{name}': '',
                f'ARTORIAS_CUR_QWEN_{name}': 'legacy',
                f'ARTORIAS_CUR_DEEPSEEK_{name}': 'legacy',
                'DEEPSEEK_API_KEY': 'legacy',
            }):
                with self.assertRaisesRegex(ValueError, f'ARTORIAS_CUR_{name}'):
                    ModelConfig.from_env()

    def test_image_decision(self):
        ctx = DecisionContext(
            DelegateRequest(surface={'kind':'browser','url':'https://example.com'},
                            goal='inspect',success_criteria=['ready']),
            Capabilities(surfaces=['browser'],actions=['observe'],modes=['hybrid']))
        for provider in ('qwen','deepseek'):
            if provider == 'deepseek':
                os.environ.update(ARTORIAS_CUR_BASE_URL='https://api.deepseek.com',
                                  ARTORIAS_CUR_MODEL='deepseek-flash', ARTORIAS_CUR_API_KEY='ds')
            def handler(req):
                data = json.loads(req.content)
                self.assertNotIn('max_tokens', data)
                self.assertNotIn('max_completion_tokens', data)
                if provider == 'deepseek':
                    self.assertEqual(str(req.url), 'https://api.deepseek.com/chat/completions')
                    self.assertEqual(req.headers['authorization'], 'Bearer ds')
                    self.assertEqual(data['model'], 'deepseek-flash')
                    self.assertEqual(data['thinking'], {'type':'disabled'})
                else:
                    self.assertEqual(req.url.host, 'dashscope.aliyuncs.com')
                    self.assertEqual(req.headers['authorization'], 'Bearer qwen-key')
                    self.assertNotIn('thinking', data)
                self.assertTrue(data['messages'][-1]['content'][1]['image_url']['url'].startswith('data:image/png;base64,'))
                self.assertIn('finish',[t['function']['name'] for t in data['tools']])
                return tool_response(('finish',dict(kind='done',reason='ready')),usage=dict(prompt_tokens=15,completion_tokens=8,total_tokens=23))
            model = OpenAICompatibleCurModel(ModelConfig.from_env(), transport=httpx.MockTransport(handler))
            reply = asyncio.run(model.decide(ctx, (b'\x89PNG\r\n\x1a\nfixture',)))
            self.assertEqual(reply.decision.kind, 'done')
