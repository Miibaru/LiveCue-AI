"""Owned, bounded native TLS client; transport IO and credential bootstrap are separate.

Single worker ownership is required. Public metadata is not an authentication
capability. No socket, default trust store, secret store or key-log environment is
consulted. Closing discards references; it does not promise physical erasure.
"""
from dataclasses import dataclass, field
import hashlib
import hmac
import ipaddress
import math
import re
import ssl
import time


class TLSVerificationDenied(ValueError):
    """Fixed error with no certificate, hostname, key or native diagnostic."""

    def __init__(self):
        super().__init__('tls_verification_denied')


@dataclass(frozen=True)
class TLSPeer:
    hostname: str = field(repr=False)
    certificate_sha256: str = field(repr=False)
    version: str
    cipher: str


def _hostname(value):
    if type(value) is not str or not 1 <= len(value) <= 253 or not value.isascii():
        raise TLSVerificationDenied()
    if '%' in value:
        raise TLSVerificationDenied()
    try:
        return str(ipaddress.ip_address(value))
    except ValueError:
        if not all(re.fullmatch(r'[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?', p)
                   for p in value.split('.')):
            raise TLSVerificationDenied() from None
        return value.lower()


class PinnedMemoryTLSClient:
    """Chain + SAN hostname + validity/EKU + exact leaf DER SHA256 pin.

    The client owns context and SSLObject from before the handshake, rather than
    trusting a caller's boolean or an SSLObject whose context could be replaced.
    No resumption/session injection or automatic pin enrollment is supported.
    """

    CHUNK_LIMIT = 65536
    BUFFER_LIMIT = 131072
    HANDSHAKE_BYTES = 262144
    HANDSHAKE_STEPS = 64
    PLAINTEXT_LIMIT = 16384

    def __init__(self, *, ca_pem, hostname, pinned_sha256, timeout=3.0, clock=time.monotonic):
        self._state = 'initializing'
        self._peer = None
        self._native = self._incoming = self._outgoing = self._context = None
        self._hostname = _hostname(hostname)
        if (type(pinned_sha256) is not str or
                re.fullmatch('[0-9a-f]{64}', pinned_sha256) is None or
                type(ca_pem) is not str or not ca_pem.isascii() or
                not 1 <= len(ca_pem) <= self.CHUNK_LIMIT or
                'PRIVATE KEY' in ca_pem or
                type(timeout) not in (int, float) or not math.isfinite(timeout) or
                not 0 < timeout <= 3 or not callable(clock)):
            raise TLSVerificationDenied()
        self._pin = pinned_sha256
        self._clock = clock
        self._last_clock = self._now()
        self._deadline = self._last_clock + timeout
        self._steps = self._received = self._emitted = 0
        try:
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
            context.verify_mode = ssl.CERT_REQUIRED
            context.check_hostname = True
            context.hostname_checks_common_name = False
            context.verify_flags |= ssl.VERIFY_X509_STRICT
            context.minimum_version = ssl.TLSVersion.TLSv1_2
            context.maximum_version = ssl.TLSVersion.TLSv1_3
            context.keylog_filename = None
            context.load_verify_locations(cadata=ca_pem)
            self._context = context
            self._incoming, self._outgoing = ssl.MemoryBIO(), ssl.MemoryBIO()
            self._native = context.wrap_bio(self._incoming, self._outgoing,
                                            server_hostname=self._hostname)
            self._state = 'handshaking'
        except Exception:
            self._deny()

    @property
    def state(self):
        return self._state

    @property
    def peer(self):
        """Historical connection metadata only, never a bearer capability."""
        return self._peer

    def _now(self):
        try:
            value = self._clock()
            if type(value) not in (int, float) or not math.isfinite(value):
                raise ValueError
            if hasattr(self, '_last_clock') and value < self._last_clock:
                raise ValueError
            self._last_clock = value
            return value
        except Exception:
            self._deny()

    def _deny(self):
        self._state = 'failed'
        self._peer = None
        self._native = self._incoming = self._outgoing = self._context = None
        raise TLSVerificationDenied() from None

    def _check(self, *, verified=False):
        if self._state not in ('handshaking', 'verified'):
            self._deny()
        context = self._context
        if (context.verify_mode != ssl.CERT_REQUIRED or not context.check_hostname or
                context.hostname_checks_common_name or context.keylog_filename is not None or
                not context.verify_flags & ssl.VERIFY_X509_STRICT or
                context.minimum_version != ssl.TLSVersion.TLSv1_2 or
                context.maximum_version != ssl.TLSVersion.TLSv1_3 or
                self._native.context is not context):
            self._deny()
        if self._state == 'handshaking' and self._now() >= self._deadline:
            self._deny()
        if verified and self._state != 'verified':
            self._deny()

    def _buffer_check(self):
        if (self._incoming.pending > self.BUFFER_LIMIT or
                self._outgoing.pending > self.BUFFER_LIMIT):
            self._deny()

    def feed_ciphertext(self, data):
        self._check()
        if type(data) is not bytes or not 1 <= len(data) <= self.CHUNK_LIMIT:
            self._deny()
        if self._incoming.pending + len(data) > self.BUFFER_LIMIT:
            self._deny()
        if self._state == 'handshaking':
            self._received += len(data)
            if self._received > self.HANDSHAKE_BYTES:
                self._deny()
        try:
            self._incoming.write(data)
        except Exception:
            self._deny()

    def drain_ciphertext(self):
        self._check()
        self._buffer_check()
        data = self._outgoing.read(self.CHUNK_LIMIT)
        if self._state == 'handshaking':
            self._emitted += len(data)
            if self._emitted > self.HANDSHAKE_BYTES:
                self._deny()
        return data

    def handshake_step(self):
        self._check()
        if self._state == 'verified':
            return True
        self._steps += 1
        if self._steps > self.HANDSHAKE_STEPS:
            self._deny()
        try:
            self._native.do_handshake()
            if self._now() >= self._deadline:
                self._deny()
            der = self._native.getpeercert(binary_form=True)
            digest = hashlib.sha256(der).hexdigest() if der else ''
            version, cipher = self._native.version(), self._native.cipher()
            if (not hmac.compare_digest(digest, self._pin) or
                    version not in ('TLSv1.2', 'TLSv1.3') or cipher is None):
                self._deny()
            self._peer = TLSPeer(self._hostname, digest, version, cipher[0])
            self._state = 'verified'
        except (ssl.SSLWantReadError, ssl.SSLWantWriteError):
            self._buffer_check()
            return False
        except Exception:
            self._deny()
        self._buffer_check()
        return True

    def write_plaintext(self, data):
        self._check(verified=True)
        if type(data) is not bytes or not 1 <= len(data) <= self.PLAINTEXT_LIMIT:
            self._deny()
        # Keep space for the next TLS record before accepting any plaintext.
        if self._outgoing.pending > self.BUFFER_LIMIT - self.CHUNK_LIMIT:
            self._deny()
        try:
            count = self._native.write(data)
        except Exception:
            self._deny()
        self._buffer_check()
        return count

    def read_plaintext(self, limit=16384):
        self._check(verified=True)
        if type(limit) is not int or not 1 <= limit <= self.PLAINTEXT_LIMIT:
            self._deny()
        try:
            data = self._native.read(limit)
            self._buffer_check()
            if data == b'':
                self.close()
            return data
        except (ssl.SSLWantReadError, ssl.SSLWantWriteError):
            self._buffer_check()
            return None
        except Exception:
            self._deny()

    def transport_eof(self):
        """Abrupt transport loss is never reported as authenticated clean close."""
        self._deny()

    def close(self):
        """Local cancellation only; orderly network close_notify is not implied."""
        self._state = 'closed'
        self._peer = None
        self._native = self._incoming = self._outgoing = self._context = None
