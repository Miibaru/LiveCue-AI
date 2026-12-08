"""Authenticated logical-control ASGI handoff; no network/TLS bootstrap.

A trusted future transport must bind the server-owned capability into ASGI
extensions after transport/identity verification. Headers/JSON cannot supply it.
The default app is closed. Synthetic scope injection does not prove real TLS.
"""
import asyncio
from contextlib import asynccontextmanager
import time

from fastapi import FastAPI, WebSocket
from ..application.api_control_worker import APIControlWorker, APIControlDenied
from ..security.device_json import MAX_WIRE_BYTES
from ..security.pairing import DeviceScope

CAPABILITY_EXTENSION='livecue.control_capability'
SEND_TIMEOUT=1.0


def create_control_app(worker=None,*,enabled=False,user_confirmed=False):
    if (type(enabled) is not bool or type(user_confirmed) is not bool
            or enabled and (user_confirmed is not True or type(worker) is not APIControlWorker)
            or not enabled and worker is not None):
        raise APIControlDenied()

    async def close_worker():
        if worker is None:return
        worker.close()
        # Only lifecycle cleanup uses an executor wait. It has at most the one
        # lifespan and the one claimed transport; commands never allocate waiters.
        stopped=await asyncio.to_thread(worker.wait_stopped,3.0)
        if not stopped or worker.metadata()['cleanup_confirmed'] is not True:
            raise RuntimeError('api_worker_shutdown_unconfirmed')

    @asynccontextmanager
    async def lifespan(app):
        if worker is not None:worker.start()
        try:yield
        finally:await close_worker()

    app=FastAPI(lifespan=lifespan,docs_url=None,redoc_url=None,openapi_url=None,
        redirect_slashes=False,debug=False)

    @app.websocket('/v1/control')
    async def control(socket:WebSocket):
        send_lock=asyncio.Lock()
        queued_changed=asyncio.Event();last_queued_receipt=0
        async def close_socket(code):
            async def emit():
                async with send_lock:await socket.close(code=code)
            try:await asyncio.wait_for(emit(),SEND_TIMEOUT)
            except Exception:pass

        extensions=socket.scope.get('extensions',{})
        if (not enabled or worker is None or socket.scope.get('scheme')!='wss'
                or type(extensions) is not dict or extensions.get(CAPABILITY_EXTENSION) is not worker.capability
                or socket.scope.get('query_string',b'') or any(k.lower()==b'origin' for k,v in socket.scope.get('headers',()))):
            await close_socket(1008);return
        try:worker.claim_transport(extensions[CAPABILITY_EXTENSION])
        except APIControlDenied:
            await close_socket(1008);return
        tasks=[];accepted=False
        async def send(value):
            async def emit():
                async with send_lock:
                    if not worker.access_current():raise APIControlDenied()
                    await socket.send_json(value)
            await asyncio.wait_for(emit(),SEND_TIMEOUT)

        async def receive_commands():
            nonlocal last_queued_receipt
            while True:
                message=await socket.receive()
                if message['type']=='websocket.disconnect':return
                if message['type']!='websocket.receive':
                    await close_socket(1008);return
                wire=message.get('bytes')
                if wire is None:
                    text=message.get('text')
                    if type(text) is not str or len(text)>MAX_WIRE_BYTES:
                        await close_socket(1009);return
                    try:wire=text.encode('utf-8')
                    except UnicodeError:
                        await close_socket(1008);return
                if type(wire) is not bytes or len(wire)>MAX_WIRE_BYTES:
                    await close_socket(1009);return
                try:ticket=worker.submit(wire)
                except APIControlDenied:
                    await close_socket(1008);return
                await send({'type':'control.queued','receipt_sequence':ticket.sequence,'disposition':'queued_only'})
                last_queued_receipt=ticket.sequence;queued_changed.set()

        async def send_outcomes():
            while True:
                if worker.metadata()['permission_lost'] or worker.metadata()['state_failed'] or worker.metadata()['review_failed']:
                    worker.drain_results()
                    await close_socket(4401 if worker.metadata()['permission_lost'] else 1008)
                    return
                for outcome in worker.drain_results():
                    await send({'type':'control.outcome','receipt_sequence':outcome.ticket.sequence,
                        'status':outcome.status,'code':outcome.code,'historical':True})
                    if outcome.terminal:
                        # The sibling sender may publish a historical outcome first.
                        # Release send_lock and confirm its queued receipt reached the
                        # transport before closing. One event/counter, no per-job map.
                        deadline=time.monotonic()+SEND_TIMEOUT
                        while last_queued_receipt<outcome.ticket.sequence:
                            queued_changed.clear();remaining=deadline-time.monotonic()
                            if remaining<=0:raise TimeoutError()
                            await asyncio.wait_for(queued_changed.wait(),remaining)
                        await close_socket(1000)
                        return
                if worker.request_state_delivery() or worker.metadata()['state_ready']:
                    deadline=time.monotonic()+worker.TIMEOUT+.2
                    while not worker.metadata()['state_ready']:
                        state=worker.metadata()
                        if state['state_failed']:raise APIControlDenied()
                        if not state['state_pending']:break  # STOP cancelled only the state.
                        if state['exited']:raise APIControlDenied()
                        if time.monotonic()>=deadline:raise APIControlDenied()
                        await asyncio.sleep(.005)
                    if worker.metadata()['state_ready']:
                        async def emit_state():
                            async with send_lock:
                                if not worker.access_current(DeviceScope.RESULTS):raise APIControlDenied()
                                delivery=worker.take_state_delivery()
                                if delivery is None:raise APIControlDenied()
                                await socket.send_bytes(delivery.wire)
                        await asyncio.wait_for(emit_state(),SEND_TIMEOUT)
                if worker.metadata()['review_pending']:
                    async def emit_review():
                        # Acquire the shared send lock BEFORE the worker's final
                        # source/permission handoff. No body waits behind another send.
                        async with send_lock:
                            requested=worker.request_review_delivery()
                            if not requested and not worker.metadata()['review_ready']:return
                            while not worker.metadata()['review_ready']:
                                state=worker.metadata()
                                if state['review_failed']:raise APIControlDenied()
                                if not state['review_pending']:return  # STOP cancelled only the body.
                                if state['exited']:raise APIControlDenied()
                                await asyncio.sleep(.005)
                            if not worker.access_current(DeviceScope.RESULTS):raise APIControlDenied()
                            delivery=worker.take_review_delivery()
                            if delivery is None:raise APIControlDenied()
                            await socket.send_bytes(delivery.wire)
                    await asyncio.wait_for(emit_review(),SEND_TIMEOUT)
                state=worker.metadata()
                if state['exited']:
                    # An outcome may have appeared after this loop's drain.
                    if state['outcomes']:continue
                    await close_socket(1011)
                    return
                await asyncio.sleep(.01)

        try:
            ticket=worker.authorize();deadline=time.monotonic()+worker.TIMEOUT+.2
            while (outcome:=worker.take(ticket)) is None:
                if time.monotonic()>=deadline:raise APIControlDenied()
                await asyncio.sleep(.01)
            if outcome.status!='authorized':raise APIControlDenied()
            await asyncio.wait_for(socket.accept(),SEND_TIMEOUT)
            accepted=True
            tasks=[asyncio.create_task(receive_commands()),asyncio.create_task(send_outcomes())]
            done,pending=await asyncio.wait(tasks,return_when=asyncio.FIRST_COMPLETED)
            for task in done:task.result()
        except APIControlDenied:
            # Pre-upgrade denials are policy failures regardless of when the
            # worker publishes permission_lost. Only accepted peers get 4401.
            await close_socket(4401 if accepted and worker.metadata()['permission_lost'] else 1008)
        except asyncio.CancelledError:raise
        except Exception:
            # A sibling sender may still hold send_lock after this task's send
            # timed out. Release that work before attempting the terminal close;
            # otherwise the close itself only waits for the same stalled lock.
            for task in tasks:task.cancel()
            if tasks:await asyncio.gather(*tasks,return_exceptions=True)
            await close_socket(1011)
        finally:
            for task in tasks:task.cancel()
            if tasks:await asyncio.gather(*tasks,return_exceptions=True)
            await close_worker()

    return app
