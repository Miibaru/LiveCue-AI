from dataclasses import replace
import json
import unittest
from unittest.mock import patch

from backend.livecue.security.device_json import decode_device_json,encode_device_json,DeviceJSONError,ResultTopic,MAX_WIRE_BYTES
from backend.livecue.security.device_messages import DeviceMessageKind,DeviceMessageDenied
from backend.livecue.application.engine_session import SessionControl
from backend.livecue.domain.engines import STTSettings,LLMSettings,LLMEngine
import test_device_messages as fixtures


class DeviceJSONTests(unittest.TestCase):
    def body(self):
        return dict(protocol_version=1,type='control.command',connection_id='a'*32,session_id='synthetic-session',request_id='request-1',sequence=1,
            payload=dict(action='session.resume',expected=dict(config_revision=1,context_revision=2,epoch=3)))
    def wire(self,body=None):return json.dumps(body or self.body(),ensure_ascii=True).encode()
    def frame(self,body=None):return decode_device_json(self.wire(body))

    def test_resume_pause_stop_roundtrip_is_inert_typed_data(self):
        for name,action in [('session.resume',SessionControl.RESUME),('session.pause',SessionControl.PAUSE),('session.stop',SessionControl.STOP)]:
            body=self.body();body['payload']['action']=name;frame=self.frame(body)
            self.assertIs(frame.control.action,action);self.assertEqual(frame.control.expected.context_revision,2)
            self.assertEqual(decode_device_json(encode_device_json(frame)),frame);self.assertIsNone(frame.subscription)

    def test_stt_setting_roundtrip_uses_only_independent_stt_type(self):
        body=self.body();body['payload'].update(action='stt.set',settings=dict(provider='openvino_whisper',model='whisper-base',revision='fixed',device='CPU'))
        frame=self.frame(body);self.assertIs(type(frame.control.settings),STTSettings)
        self.assertEqual(decode_device_json(encode_device_json(frame)),frame)

    def test_cloud_llm_configuration_is_data_without_cost_authorization(self):
        body=self.body();body['payload'].update(action='llm.set',settings=dict(provider='gemini',model='synthetic-model',revision='fixed',device='cloud'))
        frame=self.frame(body);self.assertIs(type(frame.control.settings),LLMSettings);self.assertIs(frame.control.settings.provider,LLMEngine.GEMINI)
        self.assertFalse(hasattr(frame.control,'authorization'));self.assertEqual(decode_device_json(encode_device_json(frame)),frame)

    def test_subscription_topics_are_sorted_canonical_set(self):
        body=self.body();body.update(type='results.subscribe',payload=dict(events=['session.state','interview.suggestion','question.result']))
        frame=self.frame(body);self.assertIsNone(frame.control)
        self.assertEqual(frame.subscription.topics,(ResultTopic.INTERVIEW,ResultTopic.QUESTION,ResultTopic.SESSION))
        body['payload']['events'].reverse();self.assertEqual(self.frame(body),frame)
        self.assertEqual(decode_device_json(encode_device_json(frame)),frame)

    def test_field_order_and_whitespace_have_same_canonical_payload(self):
        body=self.body();alternate=dict(reversed(list(body.items())))
        self.assertEqual(decode_device_json(json.dumps(alternate,indent=4).encode()),self.frame())
        self.assertEqual(encode_device_json(self.frame()),encode_device_json(decode_device_json(json.dumps(alternate).encode())))

    def test_unknown_envelope_fields_cannot_supply_permissions_or_secrets(self):
        for name in ('scope','authorization','user_confirmed','api_key','token','callback'):
            body=self.body();body[name]='synthetic'
            with self.assertRaises(DeviceJSONError):self.frame(body)

    def test_exact_payload_and_expected_fields_are_required(self):
        for level,name in [('payload','user_confirmed'),('expected','session_id')]:
            body=self.body();target=body['payload'] if level=='payload' else body['payload']['expected'];target[name]=True
            with self.assertRaises(DeviceJSONError):self.frame(body)
        for name in ('action','expected'):
            body=self.body();del body['payload'][name]
            with self.assertRaises(DeviceJSONError):self.frame(body)

    def test_unknown_actions_cannot_reach_mic_files_or_paid_api(self):
        for action in ('mic.start','session.start','file.read','paid.approve','__import__("os")'):
            body=self.body();body['payload']['action']=action
            with self.assertRaises(DeviceJSONError):self.frame(body)

    def test_audio_is_not_accepted_in_json_codec(self):
        body=self.body();body['type']='audio.frame'
        with self.assertRaises(DeviceJSONError):self.frame(body)

    def test_wrong_versions_types_and_boolean_numbers_are_rejected(self):
        for value in (True,0,2,'1',1.0):
            body=self.body();body['protocol_version']=value
            with self.assertRaises(DeviceJSONError):self.frame(body)
        for value in (True,0,-1,1.0,2**63):
            body=self.body();body['sequence']=value
            with self.assertRaises(DeviceJSONError):self.frame(body)
            body=self.body();body['payload']['expected']['epoch']=value
            with self.assertRaises(DeviceJSONError):self.frame(body)

    def test_positive_int64_boundaries_roundtrip(self):
        body=self.body();body['sequence']=2**63-1;body['payload']['expected']['epoch']=2**63-1
        self.assertEqual(decode_device_json(encode_device_json(self.frame(body))),self.frame(body))

    def test_duplicate_top_nested_and_escaped_keys_rejected(self):
        wire=self.wire()
        for invalid in (wire.replace(b'"protocol_version": 1',b'"protocol_version": 1,"protocol_version": 1'),
                        wire.replace(b'"action": "session.resume"',b'"action":"session.resume","action":"session.stop"'),
                        wire.replace(b'"action": "session.resume"',b'"action":"session.resume","act\\u0069on":"session.resume"')):
            with self.assertRaises(DeviceJSONError):decode_device_json(invalid)

    def test_nan_infinity_float_and_huge_integer_are_rejected(self):
        for value in (b'NaN',b'Infinity',b'-Infinity',b'1e9999',b'1.0',b'9'*5000):
            with self.assertRaises(DeviceJSONError):decode_device_json(self.wire().replace(b'"sequence": 1',b'"sequence": '+value))

    def test_utf8_bom_surrogates_and_trailing_documents_are_rejected(self):
        for invalid in (b'\xff',b'\xef\xbb\xbf'+self.wire(),self.wire()+b'{}',self.wire()+b'extra',self.wire().replace(b'synthetic-session',b'\\ud800')):
            with self.assertRaises(DeviceJSONError):decode_device_json(invalid)

    def test_too_deep_input_rejected_before_json_parser(self):
        with patch('backend.livecue.security.device_json.json.loads') as parser:
            with self.assertRaises(DeviceJSONError):decode_device_json(b'['*7+b'0'+b']'*7)
        parser.assert_not_called()

    def test_wire_size_and_input_buffer_types_are_bounded(self):
        for invalid in (b' '*MAX_WIRE_BYTES+self.wire(),b'',self.wire().decode(),bytearray(self.wire())):
            with self.assertRaises(DeviceJSONError):decode_device_json(invalid)

    def test_node_and_string_resource_limits_rejected(self):
        body=self.body();body['extra']=['x']*129
        with self.assertRaises(DeviceJSONError):self.frame(body)
        body=self.body();body['request_id']='a'*257
        with self.assertRaises(DeviceJSONError):self.frame(body)

    def test_identifiers_and_connection_id_are_strict(self):
        for name,value in [('connection_id','A'*32),('connection_id','a'*31),('session_id','../path'),('request_id','x'*65)]:
            body=self.body();body[name]=value
            with self.assertRaises(DeviceJSONError):self.frame(body)

    def test_settings_keys_provider_and_device_must_match_action(self):
        row=dict(provider='openvino_whisper',model='whisper-base',revision='fixed',device='CPU')
        for change in ({'api_key':'synthetic'},{'provider':'gemini','device':'CPU'},{'device':'NPU'},{'model':'file:///secret'}):
            body=self.body();body['payload'].update(action='stt.set',settings={**row,**change})
            with self.assertRaises(DeviceJSONError):self.frame(body)

    def test_settings_not_allowed_on_resume_and_required_on_set(self):
        body=self.body();body['payload']['settings']={}
        with self.assertRaises(DeviceJSONError):self.frame(body)
        body=self.body();body['payload']['action']='llm.set'
        with self.assertRaises(DeviceJSONError):self.frame(body)

    def test_subscription_topic_bounds_duplicates_and_privileged_categories_rejected(self):
        for events in ([],['session.state']*2,['transcript.final'],['experience.raw'],['*'],['session.state',True]):
            body=self.body();body.update(type='results.subscribe',payload=dict(events=events))
            with self.assertRaises(DeviceJSONError):self.frame(body)

    def test_encoder_rejects_divergent_payload_and_typed_fields(self):
        frame=self.frame()
        with self.assertRaises(DeviceJSONError):encode_device_json(replace(frame,message=replace(frame.message,payload=b'{}')))
        with self.assertRaises(DeviceJSONError):encode_device_json(replace(frame,control=replace(frame.control,action=SessionControl.STOP)))
        with self.assertRaises(DeviceJSONError):encode_device_json(replace(frame,control=None))

    def test_diagnostics_and_repr_do_not_copy_input_identifiers_or_body(self):
        frame=self.frame();self.assertNotIn('synthetic-session',repr(frame));self.assertNotIn('request-1',repr(frame))
        body=self.body();body['payload']['private']='synthetic private marker'
        with self.assertRaises(DeviceJSONError) as caught:self.frame(body)
        self.assertEqual(str(caught.exception),'invalid_device_json')


class DeviceJSONGateIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.fixture=fixtures.DeviceMessageTests('test_owned_connection_records_inert_metadata_without_raw_token')
        self.addCleanup(self.fixture.doCleanups);self.fixture.setUp();self.addCleanup(self.fixture.tearDown)
    def wire(self):
        return dict(protocol_version=1,type='control.command',connection_id=self.fixture.connection.connection_id,session_id='synthetic-session',request_id='request-1',sequence=1,
            payload=dict(action='session.pause',expected=dict(config_revision=1,context_revision=1,epoch=1)))
    def test_decoded_frames_canonical_retry_record_once_without_execution(self):
        body=self.wire();first=decode_device_json(json.dumps(body).encode())
        ack=self.fixture.record(first.message);reordered=decode_device_json(json.dumps(dict(reversed(list(body.items()))),indent=2).encode())
        self.assertIs(self.fixture.record(reordered.message),ack);self.assertEqual(self.fixture.gate.metadata()['recorded_count'],1)
        self.assertEqual(ack.disposition,'recorded_only')
    def test_invalid_wire_does_not_consume_gate_sequence(self):
        body=self.wire();body['payload']['user_confirmed']=True
        with self.assertRaises(DeviceJSONError):decode_device_json(json.dumps(body).encode())
        self.assertEqual(self.fixture.gate.metadata()['last_sequence'],0)
    def test_valid_syntax_is_not_connection_authentication(self):
        body=self.wire();body['connection_id']='0'*32;frame=decode_device_json(json.dumps(body).encode())
        with self.assertRaises(DeviceMessageDenied):self.fixture.record(frame.message)
        self.assertEqual(self.fixture.gate.metadata()['recorded_count'],0)


if __name__=='__main__':unittest.main()
