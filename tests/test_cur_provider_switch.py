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

    def test_switch_and_return(self):
        original = ModelConfig.from_env()
        os.environ.update(ARTORIAS_CUR_PROVIDER='deepseek', DEEPSEEK_API_KEY='shared')
        self.assertEqual(ModelConfig.from_env().api_key, 'shared')
        os.environ['ARTORIAS_CUR_DEEPSEEK_API_KEY'] = 'cur-only'
        deepseek = ModelConfig.from_env()
        self.assertEqual(deepseek.api_key, 'cur-only')
        os.environ['ARTORIAS_CUR_PROVIDER'] = 'qwen'
        self.assertEqual(ModelConfig.from_env(), original)
        self.assertEqual(original.api_key, 'qwen-key')

    def test_missing_key_and_unknown_provider(self):
        os.environ['ARTORIAS_CUR_PROVIDER'] = 'deepseek'
        with self.assertRaisesRegex(ValueError, 'DEEPSEEK_API_KEY'):
            ModelConfig.from_env()
        os.environ['ARTORIAS_CUR_PROVIDER'] = 'other'
        with self.assertRaisesRegex(ValueError, 'PROVIDER'):
            ModelConfig.from_env()

    def test_deepseek_without_qwen(self):
        with patch.dict(os.environ, {'ARTORIAS_CUR_PROVIDER':'deepseek','DEEPSEEK_API_KEY':'ds'}, clear=True):
            config = ModelConfig.from_env()
            self.assertFalse(config.media_enabled)
            self.assertEqual(config.model, 'deepseek-flash')

    def test_image_decision(self):
        ctx = DecisionContext(
            DelegateRequest(surface={'kind':'browser','url':'https://example.com'},
                            goal='inspect',success_criteria=['ready']),
            Capabilities(surfaces=['browser'],actions=['observe'],modes=['hybrid']))
        for provider in ('qwen','deepseek'):
            os.environ.update(ARTORIAS_CUR_PROVIDER=provider, DEEPSEEK_API_KEY='ds')
            def handler(req):
                data = json.loads(req.content)
                if provider == 'deepseek':
                    self.assertEqual(str(req.url), 'https://api.deepseek.com/chat/completions')
                    self.assertEqual(req.headers['authorization'], 'Bearer ds')
                    self.assertEqual(data['model'], 'deepseek-flash')
                    self.assertEqual(data['thinking'], {'type':'disabled'})
                else:
                    self.assertEqual(req.url.host, 'dashscope.aliyuncs.com')
                    self.assertEqual(req.headers['authorization'], 'Bearer qwen-key')
                    self.assertNotIn('thinking', data)
                self.assertTrue(data['messages'][1]['content'][1]['image_url']['url'].startswith('data:image/png;base64,'))
                self.assertEqual(data['response_format']['type'], 'json_object')
                return httpx.Response(200,json={'choices':[{'message':{'content':'{"kind":"done","reason":"ready"}'}}]})
            model = OpenAICompatibleCurModel(ModelConfig.from_env(), transport=httpx.MockTransport(handler))
            reply = asyncio.run(model.decide(ctx, (b'\x89PNG\r\n\x1a\nfixture',)))
            self.assertEqual(reply.decision.kind, 'done')
