"""Ephemeral synthetic PKI only, using the already installed Git OpenSSL CLI.

No bundled key material, default OpenSSL config, OS trust store or network use.
All generated keys/certs stay inside one checked .work temporary directory.
"""
from datetime import datetime,timedelta,timezone
import hashlib
import os
from pathlib import Path
import ssl
import subprocess
import tempfile

ROOT=Path(__file__).resolve().parents[1]
OPENSSL=Path('C:/Program Files/Git/usr/bin/openssl.exe')


class SyntheticPKI:
    def __init__(self):
        if not OPENSSL.is_file():raise RuntimeError('Installed certificate tool unavailable')
        work=(ROOT/'.work').resolve();work.mkdir(exist_ok=True)
        self._temporary=tempfile.TemporaryDirectory(prefix='livecue-tls-',dir=work)
        self.directory=Path(self._temporary.name).resolve()
        self._work=work
        self._check_owned_path()
        self.calls=0
        self.config=self.directory/'synthetic.cnf'
        self.config.write_text('[req]\nprompt=no\ndistinguished_name=dn\n[dn]\nCN=unused.synthetic.invalid\n',encoding='ascii')
        self.env={'SystemRoot':os.environ.get('SystemRoot','C:\\Windows'),'PATH':str(OPENSSL.parent),
            'OPENSSL_CONF':str(self.config),'OPENSSL_CONF_INCLUDE':str(self.directory),
            'RANDFILE':str(self.directory/'synthetic-entropy.rnd')}
        try:
            self.cli_version=self._run(['version']).decode('ascii').strip()
            self.cli_sha256=hashlib.sha256(OPENSSL.read_bytes()).hexdigest()
            self._certificate('ca',1,ca=True)
            self._certificate('other-ca',2,ca=True)
            self._certificate('server',3)
            self._certificate('rotated',4)
            self._certificate('expired',5,validity='expired')
            self._certificate('future',6,validity='future')
            self._certificate('client-only',7,eku='clientAuth')
            self._certificate('no-san',8,san=False)
        except Exception:
            self.close();raise

    def _check_owned_path(self):
        if (not self.directory.is_relative_to(self._work) or
                not self.directory.name.startswith('livecue-tls-') or self.directory.parent!=self._work):
            raise RuntimeError('Synthetic temporary path outside intended workspace')

    def _run(self,args):
        child=subprocess.run([str(OPENSSL),*args],executable=str(OPENSSL),cwd=self.directory,env=self.env,
            stdin=subprocess.DEVNULL,stdout=subprocess.PIPE,stderr=subprocess.PIPE,timeout=10)
        self.calls+=1
        if child.returncode!=0:raise RuntimeError('Synthetic certificate command failed')
        return child.stdout

    def _certificate(self,name,serial,*,ca=False,validity='valid',eku='serverAuth',san=True):
        now=datetime.now(timezone.utc)
        before=now-timedelta(days=1);after=now+timedelta(days=7)
        if validity=='expired':before=now-timedelta(days=3);after=now-timedelta(days=2)
        if validity=='future':before=now+timedelta(days=2);after=now+timedelta(days=3)
        format_time=lambda value:value.strftime('%Y%m%d%H%M%SZ')
        args=['req','-new','-x509','-newkey','ec','-pkeyopt','ec_paramgen_curve:P-256','-noenc','-sha256',
            '-batch','-config',str(self.config),'-keyout',name+'.key','-out',name+'.pem',
            '-subj','/CN=LiveCue Synthetic Root' if ca else '/CN=livecue.synthetic.invalid',
            '-set_serial',str(serial),'-not_before',format_time(before),'-not_after',format_time(after),
            '-addext','subjectKeyIdentifier=hash']
        if ca:
            args+=['-addext','basicConstraints=critical,CA:TRUE,pathlen:0',
                '-addext','keyUsage=critical,keyCertSign,cRLSign']
        else:
            args+=['-CA','ca.pem','-CAkey','ca.key','-addext','basicConstraints=critical,CA:FALSE',
                '-addext','authorityKeyIdentifier=keyid:always','-addext','keyUsage=critical,digitalSignature',
                '-addext','extendedKeyUsage='+eku]
            if san:args+=['-addext','subjectAltName=DNS:livecue.synthetic.invalid,IP:127.0.0.1,IP:::1']
        self._run(args)

    def pem(self,name):return (self.directory/(name+'.pem')).read_text(encoding='ascii')
    def fingerprint(self,name):return hashlib.sha256(ssl.PEM_cert_to_DER_cert(self.pem(name))).hexdigest()

    def server_context(self,name='server',*,version=None):
        context=ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.minimum_version=ssl.TLSVersion.TLSv1_2
        context.maximum_version=ssl.TLSVersion.TLSv1_3
        context.keylog_filename=None
        if version is not None:context.minimum_version=version;context.maximum_version=version
        context.load_cert_chain(self.directory/(name+'.pem'),self.directory/(name+'.key'))
        return context

    def close(self):
        self._check_owned_path()
        self._temporary.cleanup()
