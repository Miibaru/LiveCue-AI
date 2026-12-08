"""Chapter 96 header grammar and previously missing response boundaries."""
import json, unittest
from unittest.mock import Mock, patch
from backend.livecue.application.groq_usage import duration, GroqUsage, AudioLimits, UsageLimitReached
from backend.livecue.providers import groq_llm
from backend.livecue.providers.groq_http import HTTPReply
from scripts.common_vectors import evaluate, completion, wire
import test_groq_llm as fixture


class Chapter96Tests(unittest.TestCase):
    def test_header_number_table_applies_to_all_four_header_types(self):
        for raw, expected in [('1_0',None),(' 10 ',10.),('+10',10.),('1e3',1000.),('10.',10.),('.5',.5),('1 0',None)]:
            with self.subTest(raw=raw):
                self.assertEqual(duration(raw),expected)
                for field in ('remaining','limit','reset','retry'):
                    usage=GroqUsage({'test':AudioLimits()},clock=lambda:1000)
                    headers={'retry-after':raw} if field=='retry' else {'x-ratelimit-'+field+'-requests':raw}
                    if field=='reset':headers['x-ratelimit-remaining-requests']='0'
                    usage.observe('test',headers,429 if field=='retry' else 200)
                    if field=='retry':
                        with self.assertRaises(UsageLimitReached) as error:usage.reserve('test',1)
                        self.assertEqual(error.exception.reset_at,86400 if expected is None else 1000+expected)
                    else:
                        remote=usage._rows['test']['remote']
                        if field=='reset':self.assertEqual(remote['requests'][1],86400 if expected is None else 1000+expected)
                        elif expected is None:self.assertNotIn('requests',remote)
                        else:self.assertEqual(remote['requests'][0],expected)

    def test_non_ascii_nonfinite_and_embedded_whitespace_are_not_numbers(self):
        for value in ('１２','١٠','nan','inf','-1','1\t0','1_0s','١s','1e9999'):
            with self.subTest(value=value):self.assertIsNone(duration(value))
        self.assertEqual(duration('1h2m3.5s'),3723.5)

    def test_malformed_adapter_input_is_normalized(self):
        for area in ('usage','stt','llm','vad','questions','numbers','evidence','policy','llm_request','llm_card','llm_response'):
            with self.subTest(area=area):self.assertEqual(evaluate(area,{}),{'error':'invalid_input'})
        self.assertEqual(evaluate('stt',None),{'error':'invalid_input'})
        self.assertEqual(evaluate('os',{}),{'error':'unknown_vector_area'})

    def test_choice_count_and_refusal_contract(self):
        row=completion({});row['choices']*=2
        with self.assertRaises(ValueError):groq_llm.read_response(wire(row))
        for value in (True,'',None):
            row=completion({});row['choices'][0]['message']['refusal']=value
            with self.subTest(refusal=value):
                if value:
                    with self.assertRaises(ValueError):groq_llm.read_response(wire(row))
                else:self.assertEqual(groq_llm.read_response(wire(row)).content,{})

    def test_estimator_receives_prompt_not_total_tokens(self):
        class Memory:
            def post(self,*args):return HTTPReply(200,{},fixture.completion(fixture.QUESTION,
                usage=dict(prompt_tokens=100,completion_tokens=170,total_tokens=270)))
            def close(self):pass
        provider=groq_llm.GroqLLMProvider(transport=Memory());self.addCleanup(provider.close)
        with patch.object(provider.token_estimator,'observe',wraps=provider.token_estimator.observe) as observe:
            card,_=fixture.GroqLLMTests().call(provider)
        self.assertEqual(card['decision'],'question')
        self.assertEqual(observe.call_count,1)
        self.assertEqual(observe.call_args.args[2],100)
