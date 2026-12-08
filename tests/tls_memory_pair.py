"""Test-only native TLS peer driven entirely with bounded MemoryBIO steps."""
import ssl

from backend.livecue.security.tls_memory import PinnedMemoryTLSClient


class MemoryTLSPair:
    def __init__(self, pki, *, name='server', hostname='livecue.synthetic.invalid',
                 pin=None, ca='ca', version=None, clock=None):
        self.server_in, self.server_out = ssl.MemoryBIO(), ssl.MemoryBIO()
        self.server = pki.server_context(name, version=version).wrap_bio(
            self.server_in, self.server_out, server_side=True)
        kwargs = {} if clock is None else {'clock': clock}
        self.client = PinnedMemoryTLSClient(ca_pem=pki.pem(ca), hostname=hostname,
            pinned_sha256=pki.fingerprint(name) if pin is None else pin, **kwargs)
        self.server_ready = False

    def transfer(self):
        while data := self.client.drain_ciphertext():
            self.server_in.write(data)
        while data := self.server_out.read(65536):
            self.client.feed_ciphertext(data)

    def handshake(self):
        for _ in range(32):
            self.client.handshake_step()
            self.transfer()
            if not self.server_ready:
                try:
                    self.server.do_handshake()
                    self.server_ready = True
                except (ssl.SSLWantReadError, ssl.SSLWantWriteError):
                    pass
            self.transfer()
            if self.client.state == 'verified' and self.server_ready:
                return self.client.peer
        raise AssertionError('Bounded native handshake did not finish')

    def close(self):
        self.client.close()
        self.server = self.server_in = self.server_out = None
