"""95: isolated stages and unchanged pre-validation token settlement."""
import unittest
from unittest.mock import Mock,patch
from backend.livecue.providers import groq_llm
from backend.livecue.providers.groq_http import HTTPReply
from scripts.common_vectors import evaluate,seeds
import test_groq_llm as fixture

class LLMStageTests(unittest.TestCase):
    def setUp(self):
        for target in ('socket.socket','socket.getaddrinfo'):
            guard=patch(target,side_effect=AssertionError('isolated fake stages'));guard.start();self.addCleanup(guard.stop)
    def test_valid_usage_settles_before_bad_content_and_not_on_invalid_usage(self):
        settled=Mock()
        with self.assertRaises(ValueError):groq_llm.read_response(fixture.completion('{'),on_usage=settled)
        settled.assert_called_once_with(120);settled.reset_mock()
        with self.assertRaises(ValueError):groq_llm.read_response(fixture.completion({},usage={'prompt_tokens':True,'completion_tokens':20,'total_tokens':120}),on_usage=settled)
        settled.assert_not_called()
    def test_provider_keeps_actual_charge_when_normalization_fails(self):
        class Memory:
            def post(self,*args):return HTTPReply(200,{},fixture.completion('{'))
            def close(self):pass
        provider=groq_llm.GroqLLMProvider(transport=Memory());self.addCleanup(provider.close)
        helper=fixture.GroqLLMTests();card,reply=helper.call(provider)
        self.assertEqual(card['decision'],'hold');self.assertEqual(provider.last_code,'invalid_json_hold')
        self.assertEqual(provider.usage.snapshot(provider.settings.model)['tokens_day'],120)
    def test_response_stage_needs_no_request_or_card_stage(self):
        with (patch.object(groq_llm,'request_bytes',side_effect=AssertionError('not a request')),
              patch.object(groq_llm.GroqLLMProvider,'_normalize',side_effect=AssertionError('not a card'))):
            for name,data in seeds()['llm_response']:
                self.assertIn(evaluate('llm_response',data)['status'],('ok','hold'))
    def test_request_and_card_stages_never_generate_or_transmit(self):
        with patch.object(groq_llm.GroqLLMProvider,'generate',side_effect=AssertionError('no integrated generation')):
            for area in ('llm_request','llm_card'):
                for name,data in seeds()[area]:self.assertNotIn('error',evaluate(area,data))
