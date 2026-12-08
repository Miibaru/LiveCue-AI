import json
import unittest
import importlib.util
import memory_asgi as memory
from stt_origin_api_fixture import prepare

@unittest.skipUnless(importlib.util.find_spec("fastapi") is not None,"Requires authorized .venv-app FastAPI")
class ASGISTTOriginTests(unittest.TestCase):
    def test_actual_v6_body_from_owned_stt_handoff_and_stop(self):
        fx=prepare(mixed=True);self.addCleanup(fx.doCleanups);fx.allow();stop=fx.control_wire()
        async def scenario():
            app=fx.app()
            async with fx.serving(app):
                channel,_=await fx.open(app);row,_=await fx.card(channel)
                self.assertEqual(row['payload']['protocol_version'],6)
                self.assertEqual([s['origin'] for s in row['payload']['card']['transcript_evidence']],['manual_confirmed','simulated_stt'])
                await fx.stop(channel,stop)
        memory.run(scenario());self.assertTrue(fx.worker.metadata()['cleanup_confirmed'])
    def test_body_permission_remains_separate_from_origin_and_connection(self):
        fx=prepare();self.addCleanup(fx.doCleanups)
        async def scenario():
            app=fx.app()
            async with fx.serving(app):
                channel,_=await fx.open(app);await channel.put({'type':'websocket.receive','bytes':fx.wire()});frames=await fx.collect_close(channel)
                self.assertFalse(any('bytes' in f for f in frames));self.assertEqual(frames[-1]['code'],1008)
        memory.run(scenario())
