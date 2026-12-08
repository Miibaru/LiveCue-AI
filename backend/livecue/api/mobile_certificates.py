"""Ephemeral, checked local IP certificate provisioning; never changes OS trust."""
from pathlib import Path
import os,secrets,subprocess,tempfile,ssl,time
from .mobile_link_server import ROOT,decode_loopback_certificate
from ..security.lan_policy import private_ipv4
from ..security.windows_protection import CurrentUserProtection,ProtectionUnavailable

OPENSSL=Path('C:/Program Files/Git/usr/bin/openssl.exe')
ALLOWED={'openssl.cnf','server.pem','server.key','entropy.rnd'}
PASSWORD_FILE='key-password.dpapi'
PASSWORD_PURPOSE=b'LiveCueAI.mobile-link-key.v1'
ENCRYPTED_HEADER=b'-----BEGIN ENCRYPTED PRIVATE KEY-----'
PLAINTEXT_HEADERS=(b'-----BEGIN PRIVATE KEY-----',b'-----BEGIN EC PRIVATE KEY-----')

def cleanup_certificate_directory(folder,*,prefix='lan-',root=None):
    folder=Path(folder).absolute();base=Path(ROOT if root is None else root).resolve()/'.work/mobile-link'
    def link(p):return p.is_symlink() or p.is_junction()
    if (prefix not in ('lan-','probe-') or base.resolve()!=base or link(base) or link(folder)
            or folder.parent!=base or folder.resolve().parent!=base or not folder.name.startswith(prefix) or not folder.is_dir()):
        raise ValueError('certificate_cleanup_path_rejected')
    files=list(folder.iterdir())
    allowed=ALLOWED|{PASSWORD_FILE} if prefix=='lan-' else ALLOWED
    if any(p.name not in allowed or link(p) or not p.is_file() for p in files):raise ValueError('certificate_cleanup_contents_rejected')
    try:
        for path in files:path.unlink()
        folder.rmdir()
    except OSError:raise ValueError('certificate_cleanup_failed') from None

def load_lan_key_password(certificate,private_key):
    """Recover only a current-user protected password for an owned encrypted key."""
    cert,key=Path(certificate).absolute(),Path(private_key).absolute()
    base=ROOT.resolve()/'.work/mobile-link';folder=key.parent
    if (base.resolve()!=base or base.is_symlink() or base.is_junction()
            or folder.parent!=base or not folder.name.startswith('lan-')
            or folder.is_symlink() or folder.is_junction() or folder.resolve()!=folder
            or cert!=folder/'server.pem' or key!=folder/'server.key'):
        raise ValueError('lan_key_protection_required')
    protected=folder/PASSWORD_FILE
    for path,limit in ((cert,65536),(key,65536),(protected,4096)):
        if path.is_symlink() or path.is_junction() or not path.is_file() or not 0<path.stat().st_size<=limit:
            raise ValueError('lan_key_protection_required')
    if not key.read_bytes().startswith(ENCRYPTED_HEADER):raise ValueError('lan_key_protection_required')
    password=CurrentUserProtection().unprotect(protected.read_bytes(),purpose=PASSWORD_PURPOSE)
    if len(password)!=64 or any(c not in b'0123456789abcdef' for c in password):
        raise ValueError('lan_key_protection_required')
    return password


def _check_key_pair(certificate,private_key,password):
    context=ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(certificate,private_key,password=password)


def _validate_reusable_identity(cert,key,address):
    for path in (cert,key):
        if path.is_symlink() or path.is_junction() or not path.is_file() or not 0<path.stat().st_size<=65536:
            raise ValueError('lan_key_protection_required')
    if not key.read_bytes().startswith(ENCRYPTED_HEADER):raise ValueError('lan_key_protection_required')
    info=decode_loopback_certificate(cert)
    start,end=map(ssl.cert_time_to_seconds,(info['notBefore'],info['notAfter']))
    if info.get('subjectAltName')!=(('IP Address',address),) or not start<=time.time()<end or end-start>30*86400:
        raise ValueError('certificate_identity_invalid')
    public=subprocess.run([str(OPENSSL),'x509','-in',str(cert),'-noout','-text'],stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,stderr=subprocess.PIPE,timeout=10,creationflags=subprocess.CREATE_NO_WINDOW)
    if public.returncode or b'ASN1 OID: prime256v1' not in public.stdout:raise ValueError('certificate_identity_invalid')
    password=load_lan_key_password(cert,key)
    _check_key_pair(cert,key,password)


def provision_lan_certificate(address):
    private_ipv4(address)
    base=ROOT/'.work/mobile-link';base.mkdir(parents=True,exist_ok=True)
    if base.resolve()!=ROOT.resolve()/'.work/mobile-link' or base.is_symlink() or base.is_junction():raise ValueError('certificate_directory_invalid')
    # Check every owned directory, including entries sorted after a reusable one.
    reusable=None
    for existing in sorted(base.glob('lan-*')):
        if existing.is_symlink() or existing.is_junction():raise ValueError('certificate_cleanup_path_rejected')
        if not existing.is_dir():continue
        cert,key=existing/'server.pem',existing/'server.key'
        try:
            _validate_reusable_identity(cert,key,address)
        except (ValueError,OSError,KeyError,TypeError,ProtectionUnavailable,subprocess.SubprocessError):
            # Cleanup deliberately outside the validation catch: refusal/failure
            # must stop provisioning before any replacement can be generated.
            cleanup_certificate_directory(existing)
        else:
            if reusable is None:reusable=(cert,key)
    if reusable is not None:return reusable
    folder=Path(tempfile.mkdtemp(prefix='lan-',dir=base))
    try:
        config=folder/'openssl.cnf';config.write_text('[req]\nprompt=no\ndistinguished_name=dn\n[dn]\nCN=LiveCue LAN\n',encoding='ascii')
        cert,key=folder/'server.pem',folder/'server.key'
        # No plaintext key intermediate. OpenSSL receives the password on stdin.
        password=secrets.token_bytes(32).hex().encode('ascii')
        protected=CurrentUserProtection().protect(password,purpose=PASSWORD_PURPOSE)
        if not 0<len(protected)<=4096:raise ValueError('lan_key_protection_required')
        (folder/PASSWORD_FILE).write_bytes(protected)
        env={'SystemRoot':os.environ.get('SystemRoot','C:\\Windows'),'PATH':str(OPENSSL.parent),
             'OPENSSL_CONF':str(config),'OPENSSL_CONF_INCLUDE':str(folder),'RANDFILE':str(folder/'entropy.rnd')}
        args=[str(OPENSSL),'req','-new','-x509','-newkey','ec','-pkeyopt','ec_paramgen_curve:P-256','-passout','stdin','-sha256',
            '-batch','-config',str(config),'-days','30','-keyout',str(key),'-out',str(cert),'-subj','/CN=LiveCue LAN',
            '-addext','subjectAltName=IP:'+address,'-addext','basicConstraints=critical,CA:FALSE',
            '-addext','keyUsage=critical,digitalSignature','-addext','extendedKeyUsage=serverAuth',
            '-addext','subjectKeyIdentifier=hash','-addext','authorityKeyIdentifier=keyid:always']
        result=subprocess.run(args,cwd=folder,env=env,input=password+b'\n',stdout=subprocess.PIPE,stderr=subprocess.PIPE,
            timeout=15,creationflags=subprocess.CREATE_NO_WINDOW)
        if result.returncode:raise ValueError('certificate_generation_failed')
        if not key.read_bytes().startswith(ENCRYPTED_HEADER):raise ValueError('lan_key_protection_required')
        if decode_loopback_certificate(cert).get('subjectAltName')!=(('IP Address',address),):raise ValueError('certificate_san_invalid')
        return cert,key
    except BaseException:
        cleanup_certificate_directory(folder);raise
