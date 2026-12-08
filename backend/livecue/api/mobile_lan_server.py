"""Opt-in LAN specialization. The loopback server retains its port-0 policy."""
import asyncio
from .mobile_link_server import MobileLinkServer,ROOT
from ..security.lan_policy import LANConfig,network_interfaces,require_private
from ..security.network_pairing import PairingInbox

class MobileLANServer(MobileLinkServer):
    def __init__(self,registry,pipeline,*,config,certificate,private_key,interfaces=network_interfaces,still_enabled=lambda:True):
        if type(config) is not LANConfig or not callable(interfaces):raise ValueError('explicit_lan_configuration_required')
        super().__init__(registry,pipeline,certificate=certificate,private_key=private_key,
            lifetime=config.lifetime,enabled=config.enabled,user_confirmed=config.user_confirmed)
        self.config=config;self.host=config.address;self._bind_port=config.port;self._interfaces=interfaces
        self._pairing_inbox=PairingInbox(registry);self._profile_task=None;self.error=None
        self._still_enabled=still_enabled
    @property
    def pairing(self):return self._pairing_inbox
    async def _check_start(self):
        self.config.__post_init__()
        if (self.host,self._bind_port,self.lifetime)!=(self.config.address,self.config.port,self.config.lifetime):
            raise ValueError('lan_configuration_changed')
        require_private(self.config,await asyncio.to_thread(self._interfaces))
        if self._still_enabled() is not True:raise ValueError('mobile_mode_not_enabled')
    def _validate_certificate(self):
        base=ROOT.resolve()/'.work/mobile-link'
        for path in (self.certificate,self.private_key):
            if (path.parent.parent.resolve()!=base or not path.parent.name.startswith('lan-')
                    or path.parent.is_symlink() or path.parent.is_junction() or path.parent.resolve()!=path.parent.absolute()):
                raise ValueError('lan_certificate_directory_required')
        super()._validate_certificate()
    def _identity_options(self):
        from .mobile_certificates import load_lan_key_password
        return dict(password=load_lan_key_password(self.certificate,self.private_key))
    async def start(self):
        try:await super().start()
        except OSError:raise ValueError('lan_port_unavailable') from None
        self._profile_task=asyncio.create_task(self._watch_profile());return self
    async def _recheck_profile(self):
        for attempt in range(2):
            try:await self._check_start();return True
            except Exception as error:
                if attempt==0 and str(error)=='network_query_failed':continue
                self.error='network_query_failed' if str(error)=='network_query_failed' else 'network_profile_or_address_changed'
                try:await self.close(code=4401 if str(error)=='mobile_mode_not_enabled' else 1008)
                except Exception:pass  # closed is set in close()'s finally; error reaches MobileMode
                return False
    async def _watch_profile(self):
        while not self._closed:
            await asyncio.sleep(30)
            if not await self._recheck_profile():return
    async def close(self,*,code=None):
        # QM-04: decide the reason before permission invalidation wakes peers, and run
        # the LAN-specific cleanup only once even when several callers race.
        async with self._close_lock:
            if not self._close_done:
                if self._shutdown_code is None:
                    # A mode-off call ends as a user stop; the old order disabled the
                    # permission first and therefore always resolved to 4401.
                    self._shutdown_code=4401 if code is None else code
                self.pairing.cancel()
                self.registry.set_lan_permission(False,user_confirmed=True)
                if self._profile_task is not None and self._profile_task is not asyncio.current_task():
                    self._profile_task.cancel();await asyncio.gather(self._profile_task,return_exceptions=True)
            await self._close_locked()
