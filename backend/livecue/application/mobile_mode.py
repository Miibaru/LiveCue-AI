"""Windows mobile mode lifecycle. Cold construction starts no thread/socket/SDK."""
import asyncio,hashlib,ssl,threading
from dataclasses import dataclass
from ..security.lan_policy import LANConfig,network_interfaces,require_private,firewall_notice
from ..security.pairing import PairingRegistry

@dataclass(frozen=True)
class MobileModeView:
    phase:str='off'
    address:str=''
    port:int=48765
    notice:str='모바일 연결 꺼짐'
    error:str|None=None
    cleanup:bool=True

class MobileMode:
    def __init__(self,runtime,interview,*,interfaces=network_interfaces):
        self.runtime=runtime;self.interview=interview;self.interfaces=interfaces
        self._lock=threading.Lock();self._view=MobileModeView();self._thread=None;self._stop=threading.Event()
        self._loop=None;self._stop_event=None;self.server=None;self._fingerprint=None
        self.input_source='pc'
    def set_input_source(self,source):
        if source not in ('pc','phone') or self.view().phase not in ('off','error'):raise ValueError('input_change_requires_mobile_off')
        self.input_source=source
    def view(self):
        with self._lock:return self._view
    def audio_diagnostics(self):
        server=self.server
        return server.pipeline.link.source.diagnostics() if server is not None and self.view().phase=='enabled' else {}
    @property
    def pairing(self):return self.server.pairing if self.server is not None and self.view().phase=='enabled' else None
    def start(self,config):
        if type(config) is not LANConfig:raise ValueError('explicit_lan_configuration_required')
        config.__post_init__()
        with self._lock:
            # QM-01: a failed cleanup no longer blocks restarts forever. Only a thread
            # that is still alive refuses the start; once it has ended a fresh run is
            # safe because _run builds a new registry, pipeline and server.
            if self._thread is not None and self._thread.is_alive():
                raise ValueError('mobile_cleanup_unconfirmed' if not self._view.cleanup else 'mobile_mode_already_started')
            self._stop.clear();self._view=MobileModeView('preparing',config.address,config.port,'네트워크 확인 중',cleanup=False)
            self._thread=threading.Thread(target=lambda:asyncio.run(self._run(config)),name='LiveCueMobileLAN',daemon=True)
            self._thread.start()
    def stop(self):
        self._stop.set()
        if self._loop is not None and self._stop_event is not None and not self._loop.is_closed():
            self._loop.call_soon_threadsafe(self._stop_event.set)
    def wait_closed(self,timeout=5):
        if self._thread is None:return True
        self._thread.join(timeout);return not self._thread.is_alive()
    async def _run(self,config):
        from ..api.mobile_lan_server import MobileLANServer
        from ..api.mobile_certificates import provision_lan_certificate
        from .mobile_local_pipeline import MobileLocalPipeline
        registry=None;pipeline=None;certificate=None;self.server=None;error=None;clean=True
        self._loop=asyncio.get_running_loop();self._stop_event=asyncio.Event()
        try:
            require_private(config,await asyncio.to_thread(self.interfaces))
            if self._stop.is_set():return
            certificate,key=await asyncio.to_thread(provision_lan_certificate,config.address)
            self._fingerprint=hashlib.sha256(ssl.PEM_cert_to_DER_cert(certificate.read_text(encoding='ascii'))).hexdigest()
            if self._stop.is_set():return
            registry=PairingRegistry();registry.set_lan_permission(True,user_confirmed=True)
            pipeline=MobileLocalPipeline(self.runtime,self.interview,enabled=True,user_confirmed=True,input_source=self.input_source)
            pipeline.on_failed=self.stop
            self.server=MobileLANServer(registry,pipeline,config=config,certificate=certificate,private_key=key,
                interfaces=self.interfaces,still_enabled=lambda:not self._stop.is_set())
            self.server.on_session_closed=self.stop
            await self.server.start()
            notice=await asyncio.to_thread(firewall_notice,config.port)
            with self._lock:self._view=MobileModeView('enabled',config.address,config.port,notice+' · IP가 바뀌면 다시 페어링해 주세요',cleanup=False)
            waiter=asyncio.create_task(self._stop_event.wait());closed=asyncio.create_task(self.server.closed.wait())
            try:await asyncio.wait((waiter,closed),return_when=asyncio.FIRST_COMPLETED)
            finally:
                for task in (waiter,closed):task.cancel()
                await asyncio.gather(waiter,closed,return_exceptions=True)
            error=self.server.error or pipeline.error
        except Exception as exc:
            code=str(exc)
            allowed={'private_network_profile_required','network_query_failed','lan_port_unavailable','pause_pc_input_first',
                'certificate_generation_failed','lan_certificate_directory_required','loopback_certificate_san_required',
                'loopback_certificate_unreadable','network_profile_or_address_changed',
                'lan_key_protection_required','certificate_cleanup_path_rejected','certificate_cleanup_contents_rejected',
                'certificate_cleanup_failed','certificate_directory_invalid','certificate_san_invalid',
                'windows_protection_unavailable','protected_blob_unavailable'}
            error=code if code in allowed else 'mobile_link_failed'
        finally:
            try:
                if self.server is not None:await self.server.close()
            except Exception:clean=False
            try:
                if pipeline is not None:await asyncio.to_thread(pipeline.close)
            except Exception:clean=False
            if registry is not None:registry.close()
            # Keep the checked 30-day identity for this IP; grants are still revoked.
            self._fingerprint=None
            with self._lock:self._view=MobileModeView('error' if error or not clean else 'off',config.address,config.port,
                '모바일 연결 꺼짐',error if clean else 'mobile_cleanup_unconfirmed',clean)
    def open_pairing(self):
        inbox=self.pairing
        if inbox is None:raise ValueError('mobile_mode_not_enabled')
        v=self.view();return inbox.open(v.address,v.port,self._fingerprint)
