"""Deterministically yield queued sender so terminal outcome ordering is exercised."""
import asyncio
import importlib.util
import json
import unittest
from unittest.mock import patch
import memory_asgi as memory
import test_asgi_control_app as fixtures
AVAILABLE=importlib.util.find_spec('fastapi') is not None
if AVAILABLE:
    from starlette.websockets import WebSocket

@unittest.skipUnless(AVAILABLE,'Requires authorized FastAPI app environment')
class ASGIReplyOrderTests(unittest.TestCase):
    setUp=fixtures.ASGIControlAppTests.setUp
    tearDown=fixtures.ASGIControlAppTests.tearDown
    cleanup=fixtures.ASGIControlAppTests.cleanup
    app=fixtures.ASGIControlAppTests.app
    serving=fixtures.ASGIControlAppTests.serving
    open=fixtures.ASGIControlAppTests.open
    def exercise(self,action):
        original=asyncio.wait_for
        async def delayed(awaitable,timeout):
            frame=getattr(awaitable,'cr_frame',None)
            value=frame.f_locals.get('value') if frame is not None else None
            scheduled=False
            try:
                if type(value) is dict and value.get('type')=='control.queued':await asyncio.sleep(.04)
                scheduled=True;return await original(awaitable,timeout)
            finally:
                if not scheduled and hasattr(awaitable,'close'):awaitable.close()
        async def scenario():
            app=self.app()
            async with self.serving(app):
                channel,_=await self.open(app)
                await channel.put({'type':'websocket.receive','bytes':self.fx.wire(action)})
                first=await channel.get();second=await channel.get()
                self.assertEqual(first['type'],'websocket.send')
                self.assertEqual(json.loads(first['text'])['type'],'control.outcome')
                self.assertEqual(second['type'],'websocket.send','queued must arrive before terminal close')
                self.assertEqual(json.loads(second['text'])['type'],'control.queued')
                if action=='session.stop':
                    self.assertEqual((await channel.get())['code'],1000)
                else:await channel.put({'type':'websocket.disconnect','code':1000})
                await channel.finished()
        with patch.object(asyncio,'wait_for',delayed):memory.run(scenario())
    def test_delayed_resume_queued_may_follow_historical_outcome(self):self.exercise('session.resume')
    def test_delayed_stop_queued_is_delivered_before_terminal_close(self):self.exercise('session.stop')

    def test_terminal_close_times_out_failed_queued_send_without_success_close(self):
        original=asyncio.wait_for
        async def held(awaitable,timeout):
            frame=getattr(awaitable,'cr_frame',None)
            value=frame.f_locals.get('value') if frame is not None else None
            scheduled=False
            try:
                if type(value) is dict and value.get('type')=='control.queued':await asyncio.sleep(2)
                scheduled=True;return await original(awaitable,timeout)
            finally:
                if not scheduled and hasattr(awaitable,'close'):awaitable.close()
        async def scenario():
            app=self.app()
            async with self.serving(app):
                channel,_=await self.open(app)
                await channel.put({'type':'websocket.receive','bytes':self.fx.wire('session.stop')})
                first=await channel.get();self.assertEqual(json.loads(first['text'])['type'],'control.outcome')
                close=await channel.get();self.assertEqual(close['type'],'websocket.close');self.assertEqual(close['code'],1011)
                await channel.finished();self.assertTrue(self.worker.metadata()['cleanup_confirmed'])
        with patch.object(asyncio,'wait_for',held):memory.run(scenario())
