import dataclasses
import ssl
import unittest
from unittest.mock import patch

from backend.livecue.security.tls_memory import PinnedMemoryTLSClient, TLSVerificationDenied
from synthetic_tls import OPENSSL, SyntheticPKI
from tls_memory_pair import MemoryTLSPair


@unittest.skipUnless(OPENSSL.is_file(), 'Existing Git OpenSSL certificate CLI unavailable')
class NativeMemoryTLSTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.pki = SyntheticPKI()

    @classmethod
    def tearDownClass(cls):
        cls.pki.close()
        if cls.pki.directory.exists():
            raise AssertionError('Synthetic private keys not cleaned up')

    def pair(self, **kwargs):
        pair = MemoryTLSPair(self.pki, **kwargs)
        self.addCleanup(pair.close)
        return pair

    def client(self, **kwargs):
        values = dict(ca_pem=self.pki.pem('ca'), hostname='livecue.synthetic.invalid',
                      pinned_sha256=self.pki.fingerprint('server'))
        values.update(kwargs)
        client = PinnedMemoryTLSClient(**values)
        self.addCleanup(client.close)
        return client

    def denied_pair(self, **kwargs):
        pair = self.pair(**kwargs)
        with self.assertRaisesRegex(TLSVerificationDenied, '^tls_verification_denied$'):
            pair.handshake()
        self.assertEqual(pair.client.state, 'failed')
        self.assertIsNone(pair.client.peer)
        self.assertIsNone(pair.client._native)

    def test_tls13_chain_hostname_and_actual_leaf_pin(self):
        pair = self.pair(version=ssl.TLSVersion.TLSv1_3)
        peer = pair.handshake()
        self.assertEqual(peer.version, 'TLSv1.3')
        self.assertEqual(peer.certificate_sha256, self.pki.fingerprint('server'))
        self.assertEqual(peer.hostname, 'livecue.synthetic.invalid')

    def test_tls12_native_handshake(self):
        self.assertEqual(self.pair(version=ssl.TLSVersion.TLSv1_2).handshake().version, 'TLSv1.2')

    def test_ipv4_san_without_socket(self):
        self.assertEqual(self.pair(hostname='127.0.0.1').handshake().hostname, '127.0.0.1')

    def test_ipv6_san_without_socket(self):
        self.assertEqual(self.pair(hostname='::1').handshake().hostname, '::1')

    def test_wrong_hostname_even_with_matching_pin(self):
        self.denied_pair(hostname='wrong.synthetic.invalid')

    def test_wrong_root_even_with_matching_pin(self):
        self.denied_pair(ca='other-ca')

    def test_expired_certificate_even_with_matching_pin(self):
        self.denied_pair(name='expired')

    def test_not_yet_valid_certificate(self):
        self.denied_pair(name='future')

    def test_client_only_eku_rejected(self):
        self.denied_pair(name='client-only')

    def test_common_name_is_not_san_fallback(self):
        self.denied_pair(name='no-san')

    def test_rotation_requires_explicit_new_pin(self):
        self.denied_pair(name='rotated', pin=self.pki.fingerprint('server'))
        self.assertEqual(self.pair(name='rotated').handshake().certificate_sha256,
                         self.pki.fingerprint('rotated'))

    def test_unmatched_pin_rejected_after_native_handshake(self):
        self.denied_pair(pin='0'*64)

    def test_native_encrypted_roundtrip_and_no_data_read(self):
        pair = self.pair(); pair.handshake()
        self.assertIsNone(pair.client.read_plaintext())
        message = b'synthetic-control-only'
        self.assertEqual(pair.client.write_plaintext(message), len(message))
        ciphertext = pair.client.drain_ciphertext()
        self.assertNotIn(message, ciphertext)
        pair.server_in.write(ciphertext)
        self.assertEqual(pair.server.read(16384), message)
        pair.server.write(b'synthetic-reply')
        pair.transfer()
        self.assertEqual(pair.client.read_plaintext(), b'synthetic-reply')

    def test_corrupted_authenticated_record_fails_closed(self):
        pair = self.pair(); pair.handshake()
        pair.server.write(b'synthetic-only')
        data = bytearray(pair.server_out.read())
        data[-1] ^= 1
        pair.client.feed_ciphertext(bytes(data))
        with self.assertRaises(TLSVerificationDenied):
            pair.client.read_plaintext()
        self.assertIsNone(pair.client.peer)

    def test_plaintext_before_verification_is_never_returned_or_written(self):
        for method in ('read_plaintext', 'write_plaintext'):
            client = self.client()
            with self.assertRaises(TLSVerificationDenied):
                getattr(client, method)(*(() if method.startswith('read') else (b'synthetic',)))
            self.assertEqual(client.state, 'failed')

    def test_no_default_trust_store_or_environment_keylogging(self):
        with patch.object(ssl.SSLContext, 'load_default_certs', side_effect=AssertionError), \
             patch.object(ssl.SSLContext, 'set_default_verify_paths', side_effect=AssertionError), \
             patch('os.getenv', side_effect=AssertionError):
            pair = self.pair(); pair.handshake()
            self.assertIsNone(pair.client._context.keylog_filename)
            self.assertEqual(pair.client._context.cert_store_stats()['x509_ca'], 1)

    def test_invalid_configuration_is_fixed_error(self):
        values = [dict(pinned_sha256=x) for x in ('a'*63, 'A'*64, True, None)]
        values += [dict(hostname=x) for x in ('https://host', 'host:443', '*', 'a..b',
                    '::1%scope', '\nname', '', 'a'*64+'.invalid')]
        values += [dict(timeout=x) for x in (True, 0, 4, float('nan'), float('inf'))]
        values += [dict(ca_pem=x) for x in ('', 'invalid', 'PRIVATE KEY', 'x'*65537)]
        for kwargs in values:
            with self.subTest(fields=tuple(kwargs)):
                with self.assertRaisesRegex(TLSVerificationDenied, '^tls_verification_denied$'):
                    self.client(**kwargs)

    def test_deadline_and_clock_rollback_fail_closed(self):
        for new in (103.0, 99.0, float('nan'), True):
            clock = [100.0]
            client = self.client(clock=lambda: clock[0])
            clock[0] = new
            with self.assertRaises(TLSVerificationDenied):
                client.handshake_step()
            self.assertEqual(client.state, 'failed')

    def test_handshake_step_budget_has_no_automatic_retry(self):
        client = self.client(clock=lambda: 1.0)
        for _ in range(client.HANDSHAKE_STEPS):
            self.assertFalse(client.handshake_step())
        with self.assertRaises(TLSVerificationDenied):
            client.handshake_step()

    def test_native_handshake_return_after_deadline_is_rejected(self):
        clock = [1.0]
        pair = self.pair(clock=lambda: clock[0])
        native = pair.client._native
        class SlowNative:
            context = native.context
            def do_handshake(self):
                native.do_handshake()
                clock[0] = 4.0
        # All cryptography remains native. The wrapper only advances test time
        # after native success, before any peer data/pin can be published.
        pair.client._native = SlowNative()
        with self.assertRaises(TLSVerificationDenied):
            pair.handshake()
        self.assertIsNone(pair.client.peer)

    def test_ciphertext_chunk_and_pending_buffer_are_bounded(self):
        for payload in (b'', b'x'*65537, bytearray(b'x')):
            client = self.client()
            with self.assertRaises(TLSVerificationDenied):
                client.feed_ciphertext(payload)
        client = self.client()
        client.feed_ciphertext(b'x'*65536)
        client.feed_ciphertext(b'x'*65536)
        with self.assertRaises(TLSVerificationDenied):
            client.feed_ciphertext(b'x')

    def test_handshake_total_byte_budget_even_if_consumed(self):
        client = self.client()
        for _ in range(4):
            client.feed_ciphertext(b'x'*65536)
            client._incoming.read()
        with self.assertRaises(TLSVerificationDenied):
            client.feed_ciphertext(b'x')

    def test_policy_mutation_is_detected_before_plaintext(self):
        for mutate in (lambda c: setattr(c, 'check_hostname', False),
                       lambda c: setattr(c, 'hostname_checks_common_name', True),
                       lambda c: setattr(c, 'verify_flags', 0)):
            pair = self.pair(); pair.handshake()
            mutate(pair.client._context)
            with self.assertRaises(TLSVerificationDenied):
                pair.client.write_plaintext(b'synthetic')

    def test_local_cancel_discards_pending_and_denies_future_use(self):
        client = self.client(); client.handshake_step()
        self.assertGreater(client._outgoing.pending, 0)
        client.close(); client.close()
        self.assertIsNone(client._incoming)
        self.assertIsNone(client._outgoing)
        self.assertIsNone(client.peer)
        with self.assertRaises(TLSVerificationDenied):
            client.drain_ciphertext()

    def test_abrupt_eof_is_not_clean_success(self):
        pair = self.pair(); pair.handshake()
        with self.assertRaises(TLSVerificationDenied):
            pair.client.transport_eof()
        self.assertEqual(pair.client.state, 'failed')

    def test_peer_metadata_is_immutable_and_hides_identity_in_repr(self):
        pair = self.pair(); peer = pair.handshake()
        with self.assertRaises(dataclasses.FrozenInstanceError):
            peer.version = 'fake'
        self.assertNotIn(peer.hostname, repr(peer))
        self.assertNotIn(peer.certificate_sha256, repr(peer))
        pair.client.close()
        self.assertIsNone(pair.client.peer)

    def test_plaintext_size_type_and_read_limits(self):
        for value in (b'', b'x'*16385, 'synthetic'):
            pair = self.pair(); pair.handshake()
            with self.assertRaises(TLSVerificationDenied):
                pair.client.write_plaintext(value)
        for value in (True, 0, 16385):
            pair = self.pair(); pair.handshake()
            with self.assertRaises(TLSVerificationDenied):
                pair.client.read_plaintext(value)


if __name__ == '__main__':
    unittest.main()
