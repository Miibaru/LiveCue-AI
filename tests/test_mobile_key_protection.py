"""LAN key-at-rest checks; installed OpenSSL/DPAPI, no listener or inference."""
import os,ssl,tempfile,unittest
from pathlib import Path
from unittest.mock import patch
from types import SimpleNamespace
from optional_dependency import require_dependencies
require_dependencies('websockets','fastapi')
from backend.livecue.api import mobile_certificates as certificates
from backend.livecue.api.tls_control_transport import load_server_identity
from backend.livecue.security.windows_protection import ProtectionUnavailable
from archive_protection_fake import fake_protection_type

IP='10.200.0.49'

@unittest.skipUnless(os.name=='nt' and certificates.OPENSSL.is_file(),'Installed Windows DPAPI and Git OpenSSL are required')
class LANKeyProtectionTests(unittest.TestCase):
    def setUp(self):
        work=certificates.ROOT/'.work';work.mkdir(exist_ok=True)
        temporary=tempfile.TemporaryDirectory(prefix='lan-key-test-',dir=work)
        self.addCleanup(temporary.cleanup);self.root=Path(temporary.name).resolve()
        self.base=self.root/'.work/mobile-link';self.base.mkdir(parents=True)
        root=patch.object(certificates,'ROOT',self.root);root.start();self.addCleanup(root.stop)
        # Portable regression uses the existing memory-only protection double.
        # Native DPAPI has a separate test, which may be unavailable in a sandbox.
        self.protection=patch.object(certificates,'CurrentUserProtection',fake_protection_type())
        self.protection.start();self.addCleanup(self.protection.stop)
        network=patch('socket.socket',side_effect=AssertionError('no_socket'))
        self.network=network.start();self.addCleanup(network.stop);self.addCleanup(self.network.assert_not_called)

    def make(self):return certificates.provision_lan_certificate(IP)

    def test_encrypted_only_stdin_password_dpapi_reuse_and_native_tls_load(self):
        self.check_encryption()

    def test_current_user_dpapi_native_roundtrip(self):
        self.protection.stop()
        try:certificates.CurrentUserProtection().protect(b'synthetic-availability',purpose=certificates.PASSWORD_PURPOSE)
        except ProtectionUnavailable:self.skipTest('Current-user DPAPI unavailable to this process; no plaintext fallback')
        self.check_encryption()

    def check_encryption(self):
        run=certificates.subprocess.run
        with patch.object(certificates.subprocess,'run',wraps=run) as openssl:
            cert,key=self.make()
        self.assertTrue(key.read_bytes().startswith(certificates.ENCRYPTED_HEADER))
        password=certificates.load_lan_key_password(cert,key)
        self.assertEqual(len(password),64)
        for file in cert.parent.iterdir():
            raw=file.read_bytes()
            self.assertTrue(all(header not in raw for header in certificates.PLAINTEXT_HEADERS))
            self.assertTrue(password not in raw)
        generated=openssl.call_args
        self.assertIn('-passout',generated.args[0]);self.assertIn('stdin',generated.args[0])
        self.assertNotIn('-noenc',generated.args[0])
        self.assertTrue(all(password.decode() not in str(value) for value in generated.args[0]))
        self.assertTrue(all(password.decode() not in str(value) for value in generated.kwargs['env'].values()))
        self.assertTrue(generated.kwargs['input']==password+b'\n')
        context=ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        for rejected in (b'',b'wrong-synthetic-password'):
            with self.assertRaises(ssl.SSLError):context.load_cert_chain(cert,key,password=rejected)
        identity=load_server_identity(cert,key,password=password)
        self.assertEqual(len(identity.fingerprint),64)
        self.assertEqual(self.make(),(cert,key))
        self.assertTrue(certificates.load_lan_key_password(cert,key)==password)
        self.assertEqual(len(list(self.base.iterdir())),1)
        certificates.cleanup_certificate_directory(cert.parent)
        self.assertFalse(cert.parent.exists())

    def test_plaintext_legacy_directory_removed_before_generation(self):
        for index,header in enumerate(certificates.PLAINTEXT_HEADERS):
            folder=self.base/f'lan-old-{index}';folder.mkdir()
            # Header-only marker, not key material or a copied user credential.
            (folder/'server.key').write_bytes(header+b'\nsynthetic invalid marker')
        cert,_=self.make()
        self.assertTrue(cert.is_file())
        self.assertFalse(any(self.base.glob('lan-old-*')))

    def test_legacy_unknown_contents_block_generation_without_partial_cleanup(self):
        folder=self.base/'lan-old';folder.mkdir()
        (folder/'server.key').write_bytes(certificates.PLAINTEXT_HEADERS[0])
        (folder/'unexpected').write_bytes(b'synthetic')
        with patch.object(certificates.subprocess,'run') as run,self.assertRaisesRegex(ValueError,'contents_rejected'):
            self.make()
        run.assert_not_called();self.assertEqual(len(list(folder.iterdir())),2)

    def test_dpapi_unavailable_has_no_fallback_or_generation(self):
        with patch.object(certificates,'CurrentUserProtection',side_effect=ProtectionUnavailable('synthetic')),\
                patch.object(certificates.subprocess,'run') as run,self.assertRaises(ProtectionUnavailable):
            self.make()
        run.assert_not_called();self.assertEqual(list(self.base.iterdir()),[])

    def test_failed_openssl_output_is_cleaned(self):
        with patch.object(certificates.subprocess,'run',return_value=SimpleNamespace(returncode=1)),\
                self.assertRaisesRegex(ValueError,'certificate_generation_failed'):
            self.make()
        self.assertEqual(list(self.base.iterdir()),[])

    def test_missing_tampered_oversized_passwords_and_plaintext_key_are_denied(self):
        cert,key=self.make();protected=cert.parent/certificates.PASSWORD_FILE
        saved=protected.read_bytes()
        protected.unlink()
        with self.assertRaises(ValueError):certificates.load_lan_key_password(cert,key)
        for value in (b'synthetic-tampered',b'x'*4097):
            protected.write_bytes(value)
            with self.assertRaises((ValueError,ProtectionUnavailable)):certificates.load_lan_key_password(cert,key)
        protected.write_bytes(saved)
        key.write_bytes(certificates.PLAINTEXT_HEADERS[0])
        with self.assertRaises(ValueError):certificates.load_lan_key_password(cert,key)

    def test_cleanup_prefix_and_allowlist_guards_include_only_protected_lan_blob(self):
        folder=self.base/'probe-owned';folder.mkdir();(folder/certificates.PASSWORD_FILE).write_bytes(b'synthetic')
        with self.assertRaises(ValueError):certificates.cleanup_certificate_directory(folder,prefix='probe-')
        with self.assertRaises(ValueError):certificates.cleanup_certificate_directory(folder,prefix='other-')
        with self.assertRaises(ValueError):certificates.cleanup_certificate_directory(self.root,prefix='lan-')
        (folder/certificates.PASSWORD_FILE).unlink()
        certificates.cleanup_certificate_directory(folder,prefix='probe-');self.assertFalse(folder.exists())

    def test_symlink_key_password_and_directory_are_never_followed(self):
        cert,key=self.make();protected=cert.parent/certificates.PASSWORD_FILE
        target=self.root/'outside';target.write_bytes(b'synthetic-preserve')
        for path in (key,protected):
            original=path.read_bytes();path.unlink()
            try:path.symlink_to(target)
            except OSError:
                path.write_bytes(original);self.skipTest('Windows file symlink privilege unavailable')
            try:
                with self.assertRaises(ValueError):certificates.load_lan_key_password(cert,key)
                with self.assertRaises(ValueError):certificates.cleanup_certificate_directory(cert.parent)
                self.assertEqual(target.read_bytes(),b'synthetic-preserve')
            finally:path.unlink();path.write_bytes(original)

    def test_link_and_junction_guards_reject_before_read_or_cleanup(self):
        cert,key=self.make();protected=cert.parent/certificates.PASSWORD_FILE
        for target in (key,protected,cert.parent):
            for kind in ('is_symlink','is_junction'):
                original=getattr(Path,kind)
                with self.subTest(target=target.name,kind=kind),patch.object(Path,kind,lambda p:p==target or original(p)):
                    with self.assertRaises(ValueError):certificates.load_lan_key_password(cert,key)
                    with self.assertRaises(ValueError):certificates.cleanup_certificate_directory(cert.parent)
                self.assertTrue(key.is_file());self.assertTrue(protected.is_file())

    def test_lan_listener_requests_password_but_loopback_default_does_not(self):
        from backend.livecue.api.mobile_lan_server import MobileLANServer
        from backend.livecue.api.mobile_link_server import MobileLinkServer
        marker=object();server=SimpleNamespace(certificate=Path('synthetic.pem'),private_key=Path('synthetic.key'))
        with patch.object(certificates,'load_lan_key_password',return_value=marker) as load:
            self.assertEqual(MobileLANServer._identity_options(server),dict(password=marker))
        load.assert_called_once_with(server.certificate,server.private_key)
        self.assertEqual(MobileLinkServer._identity_options(server),{})
