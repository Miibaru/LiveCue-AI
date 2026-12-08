"""Synthetic PCM and inert text only; never import or call an STT SDK."""
from dataclasses import replace
import hashlib
import json
import struct
import unittest

from backend.livecue.domain.engines import STTSettings, STTEngine
from backend.livecue.providers.contracts import AudioSegment, Identity
from backend.livecue.workers.stt_protocol import (
    STTProcessRequest, STTProcessOutcome, STTProtocolDenied, MAX_PCM, MAX_HEADER,
    MAX_REQUEST, MAX_RESPONSE, MAGIC, encode_request, decode_request,
    encode_response, decode_response)


def request(**changes):
    original = STTProcessRequest(Identity('session.one', 1, 2, 3, 'request:one'),
        AudioSegment('segment-1', 32000, b'\x00\x00' * 1600), STTSettings(), 'a' * 32, 1, 3000)
    return replace(original, **changes)


def packet(header, pcm):
    raw = json.dumps(header, separators=(',', ':')).encode('utf-8') if type(header) is dict else header
    return MAGIC + struct.pack('!H', len(raw)) + raw + pcm


def header_of(raw):
    size = struct.unpack('!H', raw[4:6])[0]
    return json.loads(raw[6:6+size])


class STTProcessProtocolTests(unittest.TestCase):
    def test_roundtrip_preserves_original_pcm_sample_bounds_and_identity(self):
        r = request(segment=AudioSegment('unicode-id', 12345, bytes(range(256)) * 2))
        parsed = decode_request(encode_request(r))
        self.assertEqual(parsed, r)
        self.assertEqual(parsed.segment.end_sample, 12601)
        self.assertEqual(parsed.settings.device, 'GPU.0')

    def test_maximum_twelve_seconds_roundtrip_without_base64(self):
        r = request(segment=AudioSegment('max', 16000 * 3600, b'\x01\x00' * (MAX_PCM // 2)))
        raw = encode_request(r)
        self.assertLessEqual(len(raw), MAX_REQUEST)
        self.assertLess(len(raw) - len(r.segment.pcm16), MAX_HEADER + 6)
        self.assertEqual(decode_request(raw), r)

    def test_segment_overlimit_odd_empty_and_start_boolean_denied(self):
        for pcm in (b'', b'x', b'x' * (MAX_PCM + 2)):
            with self.subTest(size=len(pcm)), self.assertRaises(ValueError):
                request(segment=AudioSegment('bad', 0, pcm))
        with self.assertRaises(ValueError): AudioSegment('bad', True, b'xx')

    def test_identity_and_budgets_are_exact_bounded_integers(self):
        for name in ('sequence', 'budget_ms'):
            for value in (True, 0, -1, 1.5, '1', None, 2**63):
                with self.subTest(name=name, value=value), self.assertRaises(STTProtocolDenied):
                    request(**{name: value})
        for value in (True, 0, 2**31):
            with self.assertRaises(STTProtocolDenied):
                request(identity=Identity('s', value, 1, 1, 'r'))
        with self.assertRaises(STTProtocolDenied): request(budget_ms=10001)
        self.assertEqual(request(budget_ms=10000).budget_ms, 10000)

    def test_fixed_model_provider_revision_and_device_only(self):
        for settings in (STTSettings(model='other'), STTSettings(revision='other'),
                         STTSettings(STTEngine.GEMINI_LIVE, 'cloud', 'r1', 'cloud')):
            with self.assertRaises(STTProtocolDenied): request(settings=settings)
        for nonce in ('A' * 32, 'a' * 31, 'a' * 33, '../model', None):
            with self.assertRaises(STTProtocolDenied): request(instance=nonce)
        self.assertEqual(decode_request(encode_request(request(settings=STTSettings(device='CPU')))).settings.device, 'CPU')

    def test_request_extra_path_key_url_or_format_denied(self):
        r = request();h = header_of(encode_request(r))
        for key, value in (('model_path', 'C:/private/model'), ('api_key', 'synthetic-secret'),
                           ('url', 'https://synthetic.invalid'), ('sample_rate', 48000),
                           ('channels', 2), ('encoding', 'float32'), ('task', 'translate'),
                           ('language', 'en'), ('v', True), ('pcm_bytes', True)):
            with self.subTest(key=key), self.assertRaises(STTProtocolDenied):
                decode_request(packet({**h, key: value}, r.segment.pcm16))

    def test_truncated_trailing_corrupt_digest_and_wrong_magic_denied(self):
        r = request();raw = encode_request(r)
        for bad in (raw[:5], raw[:-1], raw+b'x', b'BAD!'+raw[4:], raw[:-1]+b'x', b'x' * (MAX_REQUEST+1)):
            with self.subTest(size=len(bad)), self.assertRaises(STTProtocolDenied): decode_request(bad)
        h = header_of(raw)
        for change in ({'pcm_sha256': '0'*64}, {'pcm_bytes': MAX_PCM + 2}, {'pcm_bytes': -1}):
            with self.assertRaises(STTProtocolDenied):decode_request(packet({**h, **change}, r.segment.pcm16))

    def test_strict_json_duplicates_nesting_floats_constants_and_utf8(self):
        for bad in (b'{"v":1,"v":1}', b'{"x":[[[]]]}', b'{"v":1.0}',
                    b'{"v":NaN}', b'{"v":'+b'9'*100+b'}', b'\xff', b'[]'):
            with self.subTest(raw=bad[:30]), self.assertRaises(STTProtocolDenied):decode_request(packet(bad, b'xx'))
        with self.assertRaises(STTProtocolDenied):decode_request(MAGIC+struct.pack('!H', MAX_HEADER+1)+b'x'*(MAX_HEADER+1))

    def test_forged_frozen_audio_and_request_objects_revalidated(self):
        r = request();object.__setattr__(r.segment, 'pcm16', bytearray(b'xx'))
        with self.assertRaises(STTProtocolDenied):encode_request(r)
        r = request();object.__setattr__(r, 'budget_ms', True)
        with self.assertRaises(STTProtocolDenied):encode_request(r)

    def test_final_text_roundtrip_unicode_and_inert_content(self):
        r = request();text = '한글 😀 <script>synthetic</script> https://synthetic.invalid/upload'
        reply = STTProcessOutcome('completed', text, True, 'simulated')
        raw = encode_response(r, reply)
        self.assertEqual(decode_response(raw, r, expected_simulated=True), reply)
        self.assertNotIn('confidence', json.loads(raw))
        self.assertNotIn('timestamps', json.loads(raw))

    def test_no_speech_is_empty_outcome_not_invented_final_event(self):
        r = request();out = STTProcessOutcome('no_speech', '', True, 'simulated')
        self.assertEqual(decode_response(encode_response(r, out), r, expected_simulated=True), out)
        with self.assertRaises(STTProtocolDenied):STTProcessOutcome('completed', '', True, 'simulated')
        with self.assertRaises(STTProtocolDenied):STTProcessOutcome('no_speech', 'invented', True, 'simulated')

    def test_response_cannot_cross_identity_epoch_audio_instance_sequence_or_budget(self):
        r = request();raw = encode_response(r, STTProcessOutcome('completed', 'synthetic', True, 'simulated'))
        variants = [replace(r, identity=replace(r.identity, **{name: value})) for name, value in
                    [('session_id','other'),('request_id','other'),('epoch',4),('context_revision',3),('config_revision',2)]]
        variants += [replace(r, instance='b'*32), replace(r, sequence=2), replace(r,budget_ms=2000),
                     replace(r, segment=replace(r.segment, pcm16=b'\x01\x00'*1600)),
                     replace(r, segment=replace(r.segment, start_sample=32001)),
                     replace(r, settings=STTSettings(device='CPU'))]
        for other in variants:
            with self.assertRaises(STTProtocolDenied):decode_response(raw, other, expected_simulated=True)

    def test_real_and_synthetic_claims_require_explicit_matching_expectation(self):
        r = request();fake = STTProcessOutcome('completed', 'synthetic', True, 'simulated')
        raw = encode_response(r, fake)
        with self.assertRaises(STTProtocolDenied):decode_response(raw,r,expected_simulated=False)
        for value in (1, None, 'true'):
            with self.assertRaises(STTProtocolDenied):decode_response(raw,r,expected_simulated=value)
        # Inert JSON claim only, no SDK/device verification or inference.
        claim = STTProcessOutcome('completed', 'synthetic claim', False, 'GPU.0')
        wire = encode_response(r, claim)
        self.assertFalse(decode_response(wire,r,expected_simulated=False).simulated)
        with self.assertRaises(STTProtocolDenied):decode_response(wire,r,expected_simulated=True)
        with self.assertRaises(STTProtocolDenied):encode_response(r,replace(claim,reported_device='CPU'))
        with self.assertRaises(STTProtocolDenied):replace(fake,reported_device='GPU.0')

    def test_errors_are_fixed_codes_without_private_text_or_device_claim(self):
        r = request()
        for status in ('cancelled','expired','runtime_unavailable','inference_failed'):
            out = STTProcessOutcome(status, '', True, 'unverified')
            self.assertEqual(decode_response(encode_response(r,out),r,expected_simulated=True),out)
            with self.assertRaises(STTProtocolDenied):replace(out,text='C:/private/error')
            with self.assertRaises(STTProtocolDenied):replace(out,reported_device='GPU.0')
        with self.assertRaises(STTProtocolDenied):STTProcessOutcome('raw_exception','',True,'unverified')

    def test_response_text_limits_controls_surrogates_and_schema_denied(self):
        r = request();out = STTProcessOutcome('completed','😀'*2000,True,'simulated')
        self.assertLessEqual(len(encode_response(r,out)),MAX_RESPONSE)
        self.assertEqual(decode_response(encode_response(r,out),r,expected_simulated=True),out)
        for text in ('x'*2001, '\x00', '\ud800', '   '):
            with self.assertRaises(STTProtocolDenied):replace(out,text=text)
        h = json.loads(encode_response(r, replace(out,text='safe')))
        for bad in ({**h,'confidence':1},{**h,'v':True},{**h,'simulated':1},{**h,'text':[]},
                    {**h,'request_sha256':'0'*64}):
            with self.assertRaises(STTProtocolDenied):decode_response(json.dumps(bad).encode(),r,expected_simulated=True)
        with self.assertRaises(STTProtocolDenied):decode_response(b'x'*(MAX_RESPONSE+1),r,expected_simulated=True)

    def test_reprs_and_denials_hide_pcm_transcript_and_private_identity(self):
        r = request();out = STTProcessOutcome('completed','private synthetic transcript',True,'simulated')
        self.assertNotIn(r.identity.session_id,repr(r))
        self.assertNotIn('private synthetic transcript',repr(out))
        with self.assertRaises(STTProtocolDenied) as captured:decode_response(b'private invalid',r,expected_simulated=True)
        self.assertEqual(str(captured.exception),'invalid_local_stt_process_message')


if __name__ == '__main__':unittest.main()
