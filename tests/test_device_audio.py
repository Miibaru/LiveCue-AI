from dataclasses import FrozenInstanceError,replace
import struct
import time
import unittest
from unittest.mock import patch

from backend.livecue.security.device_audio import (DeviceAudioFrame,DeviceAudioError,DecodedDeviceAudio,
    encode_device_audio,decode_device_audio,HEADER_BYTES,WIRE_BYTES,PCM_BYTES,MAX_END_SAMPLE,SAMPLE_COUNT,_HEADER)
from backend.livecue.security.device_messages import OfflineMessageGate,DeviceMessageKind,DeviceMessageDenied
from backend.livecue.security.pairing import PairingRegistry,DeviceScope
from backend.livecue.providers.contracts import Cancellation


class DeviceAudioTests(unittest.TestCase):
    def frame(self,**changes):
        return replace(DeviceAudioFrame('a'*32,'synthetic-session','synthetic-frame','synthetic-stream',1,0,1,1,1,b'\0'*PCM_BYTES),**changes)
    def changed_header(self,wire,index,value):
        fields=list(_HEADER.unpack_from(wire));fields[index]=value
        return _HEADER.pack(*fields)+wire[HEADER_BYTES:]
    def assert_invalid(self,wire):
        with self.assertRaises(DeviceAudioError) as caught:decode_device_audio(wire)
        self.assertEqual(str(caught.exception),'invalid_device_audio')

    def test_exact_size_and_roundtrip(self):
        frame=self.frame();wire=encode_device_audio(frame);decoded=decode_device_audio(wire)
        self.assertEqual((HEADER_BYTES,WIRE_BYTES),(264,3464));self.assertEqual(len(wire),WIRE_BYTES)
        self.assertEqual(decoded.frame,frame);self.assertEqual(encode_device_audio(decoded.frame),wire)
        self.assertEqual(decoded.message.kind,DeviceMessageKind.AUDIO);self.assertEqual(decoded.message.payload,wire)

    def test_network_header_and_little_endian_pcm_preserved(self):
        pcm=struct.pack('<hh',-32768,32767)*(SAMPLE_COUNT//2)
        wire=encode_device_audio(self.frame(sequence=258,start_sample=1600,pcm16=pcm))
        self.assertEqual(wire[16:24],(258).to_bytes(8,'big'));self.assertEqual(wire[HEADER_BYTES:],pcm)
        self.assertEqual(decode_device_audio(wire).frame.pcm16[:4],b'\0\x80\xff\x7f')

    def test_exact_bytes_only_and_no_trailing_or_short_frames(self):
        wire=encode_device_audio(self.frame())
        for bad in (bytearray(wire),memoryview(wire),'text',None,wire[:-1],wire+b'\0',b'',b'x'*100000):self.assert_invalid(bad)

    def test_magic_version_flags_and_header_length(self):
        wire=encode_device_audio(self.frame())
        for index,value in ((0,b'WRNG'),(1,0),(1,2),(2,1),(3,0),(3,HEADER_BYTES-1),(3,65535)):
            self.assert_invalid(self.changed_header(wire,index,value))

    def test_sample_format_is_fixed_and_declared_size_cannot_allocate(self):
        wire=encode_device_audio(self.frame())
        for index,value in ((4,48000),(4,0xffffffff),(5,2),(6,4),(7,0),(7,1599),(7,65535)):
            self.assert_invalid(self.changed_header(wire,index,value))

    def test_sequence_and_revisions_are_positive_int64(self):
        wire=encode_device_audio(self.frame())
        for index in (8,10,11,12):
            for value in (0,2**63,2**64-1):self.assert_invalid(self.changed_header(wire,index,value))
        valid=self.frame(sequence=2**63-1,config_revision=2**63-1,context_revision=2**63-1,epoch=2**63-1)
        self.assertEqual(decode_device_audio(encode_device_audio(valid)).frame,valid)

    def test_sample_range_alignment_and_exact_end_boundary(self):
        valid=self.frame(start_sample=MAX_END_SAMPLE-SAMPLE_COUNT)
        self.assertEqual(valid.end_sample,MAX_END_SAMPLE)
        self.assertEqual(decode_device_audio(encode_device_audio(valid)).frame,valid)
        wire=encode_device_audio(self.frame())
        for value in (1,1599,MAX_END_SAMPLE,2**64-1):self.assert_invalid(self.changed_header(wire,9,value))

    def test_identifiers_require_canonical_ascii_padding(self):
        wire=encode_device_audio(self.frame())
        for index in (14,15,16):
            for value in (b'\0'*64,b'bad/path'.ljust(64,b'\0'),b'a\0b'.ljust(64,b'\0'),b'\xff'*64,b' a'.ljust(64,b'\0')):
                self.assert_invalid(self.changed_header(wire,index,value))
        maximum=self.frame(session_id='s'*64,request_id='r'*64,stream_id='t'*64)
        self.assertEqual(decode_device_audio(encode_device_audio(maximum)).frame,maximum)

    def test_local_frame_rejects_wrong_types_and_ranges(self):
        for changes in ({'sequence':True},{'config_revision':False},{'start_sample':-1},{'start_sample':True},
                        {'start_sample':1601},{'pcm16':bytearray(PCM_BYTES)},{'pcm16':b'\0'*(PCM_BYTES-2)},
                        {'connection_id':'A'*32},{'connection_id':'z'*32},{'session_id':'가'},
                        {'request_id':'x'*65},{'stream_id':'../stream'}):
            with self.assertRaises(DeviceAudioError):self.frame(**changes)

    def test_encode_requires_exact_typed_frame_and_revalidates(self):
        for value in (None,{},b'pcm',decode_device_audio(encode_device_audio(self.frame()))):
            with self.assertRaises(DeviceAudioError):encode_device_audio(value)
        frame=self.frame();object.__setattr__(frame,'sequence',True)
        with self.assertRaises(DeviceAudioError):encode_device_audio(frame)

    def test_repr_and_errors_do_not_copy_pcm_or_identifiers(self):
        frame=self.frame(pcm16=(b'SYNTHETIC-PRIVATE'*(PCM_BYTES//17+1))[:PCM_BYTES])
        decoded=decode_device_audio(encode_device_audio(frame))
        for value in (frame,decoded,decoded.message):
            self.assertNotIn('PRIVATE',repr(value));self.assertNotIn('synthetic',repr(value));self.assertNotIn('a'*32,repr(value))
        with self.assertRaises(FrozenInstanceError):frame.sequence=2

    def test_json_envelope_and_json_audio_are_not_binary(self):
        for data in (b'{"type":"audio.frame"}',b'RIFF'+b'\0'*(WIRE_BYTES-4)):self.assert_invalid(data)


class DeviceAudioGateTests(unittest.TestCase):
    def setUp(self):
        self.clock=[100.0];self.network=[];self.fingerprint='a'*64
        def deny(*args,**kwargs):self.network.append(True);raise AssertionError('Network forbidden')
        for name in ('socket.socket','socket.create_connection','socket.getaddrinfo'):
            mocked=patch(name,side_effect=deny);mocked.start();self.addCleanup(mocked.stop)
        self.registry=PairingRegistry(clock=lambda:self.clock[0]);self.addCleanup(self.registry.close)
        self.registry.set_lan_permission(True,user_confirmed=True);self.gate=None
    def tearDown(self):self.assertEqual(self.network,[])
    def connect(self,scopes=frozenset({DeviceScope.AUDIO})):
        offer=self.registry.open_window(self.fingerprint,scopes,user_confirmed=True)
        pending=self.registry.request_pairing(offer.offer_id,offer.challenge,'synthetic-device',scopes,self.fingerprint)
        self.credential=self.registry.approve(pending,user_confirmed=True,token_ttl=10)
        self.connection=self.registry.open_connection(self.credential.token_id,self.credential.token,self.credential.device_id,self.fingerprint)
        self.gate=OfflineMessageGate(self.registry,self.connection,'synthetic-session');self.addCleanup(self.gate.close)
    def token(self):return Cancellation(time.monotonic()+20,time.monotonic)
    def message(self,**changes):
        frame=replace(DeviceAudioFrame(self.connection.connection_id,'synthetic-session','frame-1','stream-1',1,0,1,1,1,b'\0'*PCM_BYTES),**changes)
        return decode_device_audio(encode_device_audio(frame)).message

    def test_audio_scope_records_only_metadata_and_same_retry_once(self):
        self.connect();message=self.message();ack=self.gate.record(message,self.token())
        self.assertEqual(ack.disposition,'recorded_only');self.assertEqual(ack.scope,DeviceScope.AUDIO)
        self.assertIs(self.gate.record(message,self.token()),ack);self.assertEqual(self.gate.metadata()['recorded_count'],1)
        self.assertNotIn(message.payload,repr(self.gate._state).encode());self.assertFalse(hasattr(ack,'pcm16'))

    def test_control_only_credential_cannot_record_audio(self):
        self.connect(frozenset({DeviceScope.CONTROL}))
        with self.assertRaises(DeviceMessageDenied):self.gate.record(self.message(),self.token())
        self.assertEqual(self.gate.metadata()['recorded_count'],0)

    def test_other_connection_or_session_valid_syntax_is_not_authorization(self):
        self.connect()
        for changes in ({'connection_id':'0'*32},{'session_id':'other-session'}):
            with self.assertRaises(DeviceMessageDenied):self.gate.record(self.message(**changes),self.token())
        self.assertEqual(self.gate.metadata()['recorded_count'],0)

    def test_payload_change_sequence_gap_and_duplicate_request_denied(self):
        self.connect();self.gate.record(self.message(),self.token())
        for changes in ({'pcm16':b'\1'*PCM_BYTES},{'sequence':3,'request_id':'frame-3'},
                        {'sequence':2,'start_sample':1600}):
            with self.assertRaises(DeviceMessageDenied):self.gate.record(self.message(**changes),self.token())
        self.assertEqual(self.gate.metadata()['last_sequence'],1)

    def test_expiry_and_revocation_block_even_cached_metadata(self):
        self.connect();message=self.message();self.gate.record(message,self.token());self.clock[0]=110
        with self.assertRaises(DeviceMessageDenied):self.gate.record(message,self.token())
        self.registry.revoke_device(self.credential.device_id,user_confirmed=True)
        with self.assertRaises(DeviceMessageDenied):self.gate.record(message,self.token())

    def test_cancelled_audio_is_not_recorded(self):
        self.connect();token=self.token();token.cancel()
        with self.assertRaises(DeviceMessageDenied):self.gate.record(self.message(),token)
        self.assertEqual(self.gate.metadata()['recorded_count'],0)

    def test_decode_does_not_check_live_capture_or_sample_continuity(self):
        self.connect();self.gate.record(self.message(),self.token())
        message=self.message(sequence=2,request_id='frame-2',start_sample=4800)
        self.gate.record(message,self.token())
        # This stage proves format/permission only, never a gap-free audio stream.
        self.assertEqual(self.gate.metadata()['recorded_count'],2)


if __name__=='__main__':unittest.main()
