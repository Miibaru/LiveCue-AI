"""Frozen synthetic S4 cross-platform fixtures, no external service or device."""
import json,re,unittest
from pathlib import Path
from unittest.mock import patch
from scripts.common_vectors import evaluate,seeds,SOURCES

class CommonVectorsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.folder=Path(__file__).parent/'vectors'
        cls.vectors={p.stem:json.loads(p.read_text(encoding='utf-8')) for p in cls.folder.glob('*.json')}
    def setUp(self):
        for target in ('socket.socket','socket.getaddrinfo','subprocess.Popen'):
            guard=patch(target,side_effect=AssertionError('S4 is offline'));guard.start();self.addCleanup(guard.stop)
    def check_area(self,area):
        for row in self.vectors[area]['cases']:
            with self.subTest(vector=row['name']):
                actual=evaluate(area,row['input'])
                # Serialized comparison also catches bool/int schema drift.
                self.assertEqual(json.dumps(actual,ensure_ascii=False,sort_keys=True,allow_nan=False),
                                 json.dumps(row['expected'],ensure_ascii=False,sort_keys=True,allow_nan=False))
    def test_metadata_size_and_coverage(self):
        self.assertEqual(set(self.vectors),set(SOURCES))
        for area,vector in self.vectors.items():
            self.assertEqual(vector['version'],1);self.assertEqual(vector['area'],area)
            self.assertLessEqual((self.folder/(area+'.json')).stat().st_size,300000)
            self.assertRegex(vector['source_sha256'],r'^[0-9a-f]{64}$');self.assertRegex(vector['generator_sha256'],r'^[0-9a-f]{64}$')
            names=[r['name'] for r in vector['cases']];self.assertGreaterEqual(len(names),5);self.assertEqual(len(names),len(set(names)))
            for row in vector['cases']:
                source=SOURCES[area]+('.reserve_tokens' if row['input']['kind']=='tokens' else '._admit') if area=='usage' else SOURCES[area]
                self.assertEqual(row['source_function'],source);self.assertRegex(row['generation_commit'],r'^[0-9a-f]{40}$')
        outcomes=[r['expected'] for r in self.vectors['llm']['cases']]
        self.assertTrue(any(o.get('card',{}).get('decision')=='question' for o in outcomes))
        self.assertTrue(any(o.get('card',{}).get('decision')=='direction' for o in outcomes))
        self.assertTrue(any(r['expected'].get('segments') for r in self.vectors['vad']['cases']))
    def test_usage(self):self.check_area('usage')
    def test_seed_inputs_match_frozen_cases(self):
        for area,rows in seeds().items():
            frozen=[(case['name'],case['input']) for case in self.vectors[area]['cases']]
            self.assertEqual(json.dumps(rows,ensure_ascii=False,sort_keys=True,allow_nan=False),
                             json.dumps(frozen,ensure_ascii=False,sort_keys=True,allow_nan=False))
    def test_stt(self):self.check_area('stt')
    def test_llm(self):self.check_area('llm')
    def test_llm_response(self):self.check_area('llm_response')
    def test_llm_request(self):self.check_area('llm_request')
    def test_llm_card(self):self.check_area('llm_card')
    def test_llm_stages_agree_with_unchanged_integrated_vectors(self):
        integrated={row['name']:row['expected'] for row in self.vectors['llm']['cases']}
        for row in self.vectors['llm_card']['cases']:
            old=integrated[row['name']]
            self.assertEqual(row['expected'],{key:old[key] for key in ('card','cause','code')})
        requests={row['name']:row['expected'] for row in self.vectors['llm_request']['cases']}
        for stage,whole in [('presentation_medium','question'),('interview','fact_selection'),('reference_evidence','reference_evidence')]:
            self.assertEqual(requests[stage],integrated[whole]['requests'][0])
    def test_vad(self):self.check_area('vad')
    def test_questions(self):self.check_area('questions')
    def test_numbers(self):self.check_area('numbers')
    def test_evidence(self):self.check_area('evidence')
    def test_policy(self):self.check_area('policy')
    def test_policy_contract_anchors(self):
        cases={row['name']:row['expected'] for row in self.vectors['policy']['cases']}
        for name in ('free_usd_success','stt_audio_success'):
            result=cases[name][-1]
            self.assertEqual(result['fake_starts'],1)
            self.assertEqual(result['usage'],dict(committed_units=0,held_units=0,committed_calls=1,held_calls=0))
        self.assertEqual(cases['free_nonzero_estimate'][-1]['error'],'free_only_required')
        self.assertEqual(cases['revision_mismatch'][-1]['error'],'scope_mismatch')
        self.assertFalse(cases['expires_after_begin'][-1]['value'])
        self.assertEqual(cases['starter_failure_commits'][-1]['usage']['committed_calls'],1)
        self.assertNotIn('"nonce"',(self.folder/'policy.json').read_text(encoding='utf-8'))
