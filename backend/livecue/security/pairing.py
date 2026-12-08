"""Bounded in-memory pairing policy, not a WSS/authentication transport.

Local control methods require trusted composition/user confirmation. Device IDs
and fingerprint strings are logical bindings, not hardware/TLS proof. Reusable
bearer tokens must travel only through a future authenticated secure transport.
"""
from dataclasses import dataclass,field
from enum import StrEnum
import hashlib
import hmac
import math
import re
import secrets
from threading import RLock
import time

from ..domain.engines import identifier


class PairingDenied(ValueError):
    def __init__(self):super().__init__('pairing_or_access_denied')


class DeviceScope(StrEnum):
    CONTROL='control'
    AUDIO='audio'
    RESULTS='results'


def _scopes(value):
    return type(value) is frozenset and 1<=len(value)<=3 and all(type(s) is DeviceScope for s in value)


def _hex(value,size):return type(value) is str and len(value)==size and re.fullmatch('[0-9a-f]+',value) is not None
def _secret(value):return type(value) is str and len(value)==43 and re.fullmatch('[A-Za-z0-9_-]+',value) is not None
def _digest(value):return hashlib.sha256(value.encode('ascii')).digest()


@dataclass(frozen=True)
class PairingOffer:
    offer_id:str=field(repr=False)
    challenge:str=field(repr=False)
    server_fingerprint:str=field(repr=False)
    scopes:frozenset[DeviceScope]
    expires_at:float


@dataclass(frozen=True)
class PendingPairing:
    request_id:str=field(repr=False)
    device_id:str=field(repr=False)
    server_fingerprint:str=field(repr=False)
    scopes:frozenset[DeviceScope]
    expires_at:float


@dataclass(frozen=True)
class DeviceCredential:
    token_id:str=field(repr=False)
    token:str=field(repr=False)
    device_id:str=field(repr=False)
    server_fingerprint:str=field(repr=False)
    scopes:frozenset[DeviceScope]
    expires_at:float


@dataclass(frozen=True)
class AccessDecision:
    """Informational policy check at one instant; no durable execution permit."""
    device_id:str=field(repr=False)
    scope:DeviceScope
    permission_revision:int
    expires_at:float


@dataclass(frozen=True)
class ConnectionLease:
    """Owned in-process handle; serialization does not restore authority."""
    connection_id:str=field(repr=False)
    device_id:str=field(repr=False)
    scopes:frozenset[DeviceScope]
    expires_at:float


@dataclass(frozen=True)
class _Window:
    offer_id:str=field(repr=False)
    challenge_digest:bytes=field(repr=False)
    fingerprint:str=field(repr=False)
    scopes:frozenset[DeviceScope]
    expires_at:float


@dataclass(frozen=True)
class _Grant:
    token_id:str=field(repr=False)
    token_digest:bytes=field(repr=False)
    device_id:str=field(repr=False)
    fingerprint:str=field(repr=False)
    scopes:frozenset[DeviceScope]
    expires_at:float
    permission_revision:int


class PairingRegistry:
    MAX_CLAIM_ATTEMPTS=8

    def bind_server_identity(self,fingerprint):
        """Trusted listener provisioning: a different leaf invalidates old grants."""
        if not _hex(fingerprint,64):raise PairingDenied()
        with self._lock:
            self._ready()
            rows=(self._window,self._pending,self._grant)
            if any(row is not None and getattr(row,'fingerprint',getattr(row,'server_fingerprint',None))!=fingerprint for row in rows):
                self._clear();self._revision+=1

    def __init__(self,*,clock=time.monotonic):
        if not callable(clock):raise PairingDenied()
        self._clock=clock;self._lock=RLock();self._last_time=0.0;self._failed=False;self._closed=False
        self._lan=False;self._revision=0;self._window=None;self._pending=None;self._grant=None;self._attempts=0
        self._connection=None;self._connection_grant=None;self._connection_consumer=None
        self._last_connection=None;self._access_listeners=set()

    def subscribe_access_changes(self,callback):
        with self._lock:
            self._access_listeners.add(callback)
        def remove():
            with self._lock:self._access_listeners.discard(callback)
        return remove

    def _notify_access_changes(self):
        for callback in tuple(getattr(self,"_access_listeners",())):callback()

    def _clear(self):
        self._window=None;self._pending=None;self._grant=None;self._attempts=0
        self._connection=None;self._connection_grant=None;self._connection_consumer=None
        self._last_connection=None

    def _ready(self):
        if self._closed or self._failed:raise PairingDenied()

    def _now(self):
        try:
            now=self._clock()
            if type(now) not in (int,float) or not math.isfinite(now) or not self._last_time<=now<=10**12:raise ValueError()
            self._last_time=float(now);return self._last_time
        except Exception:
            self._failed=True;self._lan=False;self._clear();raise PairingDenied() from None

    @property
    def lan_permission(self):
        with self._lock:return self._lan and not self._closed and not self._failed

    def set_lan_permission(self,enabled,*,user_confirmed=False):
        if type(enabled) is not bool or user_confirmed is not True:raise PairingDenied()
        with self._lock:
            if not enabled:
                self._lan=False;self._revision+=1;self._clear();self._notify_access_changes();return self._revision
            self._ready();self._now()
            if not self._lan:self._revision+=1;self._clear();self._lan=True
            return self._revision

    def open_window(self,server_fingerprint,scopes,*,ttl=60,user_confirmed=False):
        if (user_confirmed is not True or not _hex(server_fingerprint,64) or not _scopes(scopes)
                or type(ttl) is not int or not 1<=ttl<=120):raise PairingDenied()
        with self._lock:
            self._ready();now=self._now()
            if not self._lan or self._grant is not None and now<self._grant.expires_at:raise PairingDenied()
            # New local intent invalidates all older registration requests.
            self._window=None;self._pending=None;self._attempts=0
            try:
                challenge=secrets.token_urlsafe(32);offer_id=secrets.token_hex(16)
                if not _secret(challenge) or not _hex(offer_id,32):raise ValueError()
                self._window=_Window(offer_id,_digest(challenge),server_fingerprint,scopes,now+ttl)
                return PairingOffer(offer_id,challenge,server_fingerprint,scopes,now+ttl)
            except Exception:raise PairingDenied() from None

    def request_pairing(self,offer_id,challenge,device_id,scopes,server_fingerprint,*,pending_ttl=None):
        if (pending_ttl not in (None,120) or not _hex(offer_id,32) or not _secret(challenge) or not identifier(device_id,64)
                or not _scopes(scopes) or not _hex(server_fingerprint,64)):raise PairingDenied()
        with self._lock:
            self._ready();now=self._now();window=self._window
            if not self._lan or window is None:raise PairingDenied()
            if now>=window.expires_at:self._window=None;raise PairingDenied()
            if not hmac.compare_digest(window.offer_id,offer_id):raise PairingDenied()
            self._attempts+=1
            valid=(self._attempts<=self.MAX_CLAIM_ATTEMPTS and hmac.compare_digest(window.challenge_digest,_digest(challenge))
                and hmac.compare_digest(window.fingerprint,server_fingerprint) and scopes<=window.scopes)
            if self._attempts>=self.MAX_CLAIM_ATTEMPTS or valid:self._window=None
            if not valid:raise PairingDenied()
            try:
                request_id=secrets.token_hex(16)
                if not _hex(request_id,32):raise ValueError()
                pending=PendingPairing(request_id,device_id,window.fingerprint,scopes,now+120 if pending_ttl==120 else window.expires_at)
                self._pending=pending;return pending
            except Exception:raise PairingDenied() from None

    def approve(self,pending,*,token_ttl=900,user_confirmed=False):
        if user_confirmed is not True or type(pending) is not PendingPairing or type(token_ttl) is not int or not 1<=token_ttl<=3600:
            raise PairingDenied()
        with self._lock:
            self._ready();now=self._now()
            if self._pending is not pending:raise PairingDenied()
            self._pending=None
            if (not self._lan or now>=pending.expires_at or self._grant is not None and now<self._grant.expires_at):raise PairingDenied()
            try:
                token=secrets.token_urlsafe(32);token_id=secrets.token_hex(16)
                if not _secret(token) or not _hex(token_id,32):raise ValueError()
                self._connection=None;self._connection_grant=None;self._connection_consumer=None
                self._last_connection=None
                self._grant=_Grant(token_id,_digest(token),pending.device_id,pending.server_fingerprint,pending.scopes,now+token_ttl,self._revision)
                return DeviceCredential(token_id,token,pending.device_id,pending.server_fingerprint,pending.scopes,now+token_ttl)
            except Exception:raise PairingDenied() from None

    def cancel_pairing(self,*,user_confirmed=False):
        if user_confirmed is not True:raise PairingDenied()
        with self._lock:self._window=None;self._pending=None;self._attempts=0

    def revoke_device(self,device_id,*,user_confirmed=False):
        if user_confirmed is not True or not identifier(device_id,64):raise PairingDenied()
        with self._lock:
            if self._pending is not None and self._pending.device_id==device_id:self._pending=None
            if self._grant is not None and self._grant.device_id==device_id:
                self._grant=None;self._connection=None;self._connection_grant=None;self._connection_consumer=None
                self._last_connection=None
            self._notify_access_changes()

    def check_access(self,token_id,token,device_id,scope,server_fingerprint):
        if (not _hex(token_id,32) or not _secret(token) or not identifier(device_id,64)
                or type(scope) is not DeviceScope or not _hex(server_fingerprint,64)):raise PairingDenied()
        with self._lock:
            self._ready();now=self._now();grant=self._grant
            if grant is not None and now>=grant.expires_at:self._grant=None;grant=None
            if (not self._lan or grant is None or grant.permission_revision!=self._revision
                    or not hmac.compare_digest(grant.token_id,token_id) or not hmac.compare_digest(grant.token_digest,_digest(token))
                    or grant.device_id!=device_id or scope not in grant.scopes
                    or not hmac.compare_digest(grant.fingerprint,server_fingerprint)):raise PairingDenied()
            return AccessDecision(device_id,scope,self._revision,grant.expires_at)

    def open_connection(self,token_id,token,device_id,server_fingerprint,*,replace_same_device=False):
        """Logical handshake only; future WSS adapter must prove its transport."""
        with self._lock:
            scope=next(iter(self._grant.scopes)) if self._grant is not None else DeviceScope.CONTROL
            self.check_access(token_id,token,device_id,scope,server_fingerprint)
            if self._connection is not None:
                if replace_same_device is not True or self._connection.device_id!=device_id:raise PairingDenied()
                # Invalidate the old lease atomically, before issuing the new one.
                self._connection=None;self._connection_grant=None;self._connection_consumer=None
            try:
                connection_id=secrets.token_hex(16)
                if not _hex(connection_id,32):raise ValueError()
                grant=self._grant
                lease=ConnectionLease(connection_id,grant.device_id,grant.scopes,grant.expires_at)
                self._last_connection=lease
                self._connection=lease;self._connection_grant=grant;self._connection_consumer=None;return lease
            except Exception:raise PairingDenied() from None

    def _connection_valid(self,lease,scope):
        self._ready();now=self._now();grant=self._grant
        return (type(lease) is ConnectionLease and type(scope) is DeviceScope and self._connection is lease
            and grant is not None and self._connection_grant is grant and self._lan
            and grant.permission_revision==self._revision and now<grant.expires_at and scope in grant.scopes)

    def bind_connection_consumer(self,lease,consumer_key):
        with self._lock:
            scope=next(iter(lease.scopes),DeviceScope.CONTROL) if type(lease) is ConnectionLease else DeviceScope.CONTROL
            if type(consumer_key) is not object or not self._connection_valid(lease,scope) or self._connection_consumer is not None:raise PairingDenied()
            self._connection_consumer=consumer_key

    def with_connection_access(self,lease,scope,consumer,*,consumer_key=None):
        """Registry lock -> trusted bounded memory admission, never IO/model.

        Consumer must use guard immediately before its final state swap. A prior
        AccessDecision alone is not an execution permit; no automatic retry.
        """
        if type(lease) is not ConnectionLease or type(scope) is not DeviceScope or not callable(consumer):raise PairingDenied()
        with self._lock:
            if self._connection_consumer is not None and self._connection_consumer is not consumer_key:raise PairingDenied()
            def guard():return self._connection_valid(lease,scope)
            if not guard():raise PairingDenied()
            grant=self._grant;decision=AccessDecision(grant.device_id,scope,self._revision,grant.expires_at)
            return consumer(decision,guard)

    def close_connection(self,lease,*,consumer_key=None):
        with self._lock:
            if (type(lease) is not ConnectionLease or self._connection is not lease
                    or self._connection_consumer is not None and self._connection_consumer is not consumer_key):raise PairingDenied()
            self._connection=None;self._connection_grant=None;self._connection_consumer=None

    def connection_result_current(self,lease,scope):
        """Permission-only fence for final receipts, including after normal STOP.

        Closing a gate releases execution rights, but its terminal receipt may
        still be sent. Revocation, expiry or replacement invalidates that receipt.
        This method never grants command execution or restores a closed gate.
        """
        with self._lock:
            self._ready();now=self._now();grant=self._grant
            return (type(lease) is ConnectionLease and self._last_connection is lease
                and type(scope) is DeviceScope and self._lan and grant is not None
                and grant.permission_revision==self._revision and now<grant.expires_at
                and lease.device_id==grant.device_id and scope in grant.scopes)

    def close(self):
        with self._lock:self._closed=True;self._lan=False;self._revision+=1;self._clear();self._notify_access_changes()
