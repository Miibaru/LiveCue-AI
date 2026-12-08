"""Invalid LAN identity cleanup, encrypted native TLS load, no listener."""
import os,ssl,unittest
from pathlib import Path
from unittest.mock import patch
from types import SimpleNamespace
from optional_dependency import require_dependencies
require_dependencies('websockets','fastapi')
import test_mobile_key_protection as fixtures
from backend.livecue.api import mobile_certificates as certificates


@unittest.skipUnless(os.name=='nt' and certificates.OPENSSL.is_file(),'Installed Windows OpenSSL required')
class LANIdentityCleanupTests(unittest.TestCase):
    setUp=fixtures.LANKeyProtectionTests.setUp
    make=fixtures.LANKeyProtectionTests.make

    def test_orphan_missing_invalid_header_and_corrupt_password_are_replaced(self):
        for damage in ('key-missing','password-only','invalid-header','corrupt-password','empty-folder'):
            with self.subTest(damage=damage):
                cert,key=self.make();old=cert.parent
                if damage=='key-missing':key.unlink()
                elif damage=='password-only':key.unlink();cert.unlink()
                elif damage=='invalid-header':key.write_bytes(b'synthetic invalid encrypted key')
                elif damage=='corrupt-password':(old/certificates.PASSWORD_FILE).write_bytes(b'synthetic invalid protection')
                else:
                    for path in old.iterdir():path.unlink()
                new,_=self.make();self.assertNotEqual(new.parent,old);self.assertFalse(old.exists())
                self.assertEqual(len(list(self.base.iterdir())),1)

    def test_expired_other_ip_future_and_long_lifetime_are_cleaned(self):
        real_decode=certificates.decode_loopback_certificate
        for reason in ('expired','other-ip','future','long-lifetime'):
            cert,_=self.make();old=cert.parent
            def decode(path):
                row=real_decode(path)
                if path.parent==old:
                    if reason=='expired':row['notAfter']='Jan  1 00:00:00 2020 GMT'
                    elif reason=='other-ip':row['subjectAltName']=(('IP Address','10.200.0.50'),)
                    elif reason=='future':row['notBefore']='Jan  1 00:00:00 2090 GMT'
                    else:row['notBefore']='Jan  1 00:00:00 2020 GMT'
                return row
            with self.subTest(reason=reason),patch.object(certificates,'decode_loopback_certificate',side_effect=decode):
                new,_=self.make()
            self.assertFalse(old.exists());self.assertNotEqual(new.parent,old)

    def test_pair_mismatch_is_actually_loaded_then_replaced(self):
        cert,key=self.make();old=cert.parent
        foreign=self.root/'foreign-root';foreign.mkdir()
        with patch.object(certificates,'ROOT',foreign):other_cert,other_key=self.make()
        key.write_bytes(other_key.read_bytes())
        (old/certificates.PASSWORD_FILE).write_bytes((other_cert.parent/certificates.PASSWORD_FILE).read_bytes())
        password=certificates.load_lan_key_password(cert,key)
        with self.assertRaises(ssl.SSLError):certificates._check_key_pair(cert,key,password)
        new,_=self.make();self.assertFalse(old.exists());self.assertNotEqual(new.parent,old)

    def test_valid_reuse_loads_key_pair_and_cleans_later_orphan(self):
        cert,key=self.make();orphan=self.base/'lan-zzzzzzzzzzzz';orphan.mkdir()
        (orphan/certificates.PASSWORD_FILE).write_bytes(b'synthetic orphan')
        check=certificates._check_key_pair
        with patch.object(certificates,'_check_key_pair',wraps=check) as load:
            self.assertEqual(self.make(),(cert,key));self.assertEqual(load.call_count,1)
        self.assertFalse(orphan.exists())

    def test_cleanup_refusal_stops_generation_for_each_invalid_reason(self):
        for reason in ('key-missing','invalid-header','corrupt-password','expired','other-ip'):
            cert,key=self.make();old=cert.parent;unexpected=old/'unexpected';unexpected.write_bytes(b'preserve')
            decode=certificates.decode_loopback_certificate
            def info(path):
                row=decode(path)
                if path.parent==old:
                    if reason=='expired':row['notAfter']='Jan  1 00:00:00 2020 GMT'
                    elif reason=='other-ip':row['subjectAltName']=(('IP Address','10.200.0.50'),)
                return row
            if reason=='key-missing':key.unlink()
            elif reason=='invalid-header':key.write_bytes(b'synthetic invalid header')
            elif reason=='corrupt-password':(old/certificates.PASSWORD_FILE).write_bytes(b'synthetic invalid protection')
            run=certificates.subprocess.run
            with self.subTest(reason=reason),patch.object(certificates,'decode_loopback_certificate',side_effect=info),\
                    patch.object(certificates.subprocess,'run',wraps=run) as openssl:
                with self.assertRaisesRegex(ValueError,'certificate_cleanup_contents_rejected'):self.make()
                self.assertTrue(all('req' not in call.args[0] for call in openssl.call_args_list))
            self.assertTrue(unexpected.exists());unexpected.unlink()
            certificates.cleanup_certificate_directory(old)

    def test_unlink_failure_is_redacted_and_stops_provisioning(self):
        cert,key=self.make();key.write_bytes(b'invalid');old=cert.parent
        with patch.object(Path,'unlink',side_effect=PermissionError('synthetic sensitive path')),\
                self.assertRaisesRegex(ValueError,'^certificate_cleanup_failed$'):
            self.make()
        self.assertTrue(old.exists());self.assertEqual(len(list(self.base.iterdir())),1)


class MobileKeyErrorViewTests(unittest.TestCase):
    def test_key_protection_and_cleanup_codes_survive_without_paths(self):
        import memory_asgi
        from backend.livecue.application.mobile_mode import MobileMode
        from backend.livecue.security.lan_policy import LANConfig,LANInterface
        config=LANConfig(address=fixtures.IP,interface_index=4,enabled=True,user_confirmed=True)
        interface=LANInterface(4,fixtures.IP,'synthetic','Private')
        for code in ('lan_key_protection_required','certificate_cleanup_path_rejected','certificate_cleanup_contents_rejected',
                     'certificate_cleanup_failed','certificate_directory_invalid','certificate_san_invalid',
                     'windows_protection_unavailable','protected_blob_unavailable'):
            mode=MobileMode(SimpleNamespace(),SimpleNamespace(),interfaces=lambda:(interface,))
            with self.subTest(code=code),patch.object(certificates,'provision_lan_certificate',side_effect=ValueError(code)),\
                    patch('socket.socket',side_effect=AssertionError('no_socket')):
                memory_asgi.run(mode._run(config))
            self.assertEqual(mode.view().error,code);self.assertTrue(mode.view().cleanup);self.assertIsNone(mode.server)
