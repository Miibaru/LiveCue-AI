from dataclasses import asdict, replace
import hashlib
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Barrier, Thread
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT));sys.path.insert(0, str(ROOT / 'scripts'))

from backend.livecue.application.engine_session import EngineSession, SimulationRegistry
from backend.livecue.domain.engines import EngineSettings, LLMEngine
from backend.livecue.providers.contracts import Cancellation, Identity
from backend.livecue.providers.fakes import FakeLLMProvider
from backend.livecue.security.policy import ALL_TEXT, CallIntent, Consent, PolicyDenied, PolicyGate, Purpose, Scope
from backend.livecue.storage.policy_codec import decode
from backend.livecue.storage.sqlite_policy import APPLICATION_ID, SQLitePolicyStore, StorageUnavailable
from check_engine_contracts import cloud_llm
from policy_synthetic_support import synthetic_records


class SQLitePolicyTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory(prefix='livecue-4c1-')
        self.directory = Path(self.temp.name).resolve()
        self.addCleanup(self.temp.cleanup)
        self.path = self.directory / 'synthetic-policy.db'
        self.network = []
        def deny(*a, **k):
            self.network.append('blocked');raise AssertionError('Network forbidden')
        for target in ['socket.create_connection', 'socket.socket.connect', 'socket.socket.connect_ex', 'socket.getaddrinfo']:
            p = patch(target, side_effect=deny);p.start();self.addCleanup(p.stop)
        self.scope = Scope(Purpose.LLM, 'gemini', 'synthetic-project', 'unconfigured', 'unconfigured', 'synthetic-session', 1)
        self.now = [1000.]

    def tearDown(self):self.assertEqual(self.network, [])

    def open_gate(self):
        store = SQLitePolicyStore(self.path)
        gate = PolicyGate(store=store, clock=lambda: self.now[0])
        self.addCleanup(gate.close)
        return gate, store

    def fixture(self, *, paid=True):
        gate, store = self.open_gate()
        auth, records = synthetic_records(self.scope, paid=paid, now=1000, limit=4, max_calls=1)
        for record in records:gate.install(record)
        return gate, store, auth

    def intent(self, auth, request_id='request-1'):
        return CallIntent(self.scope, Identity(self.scope.session_id, 1, 1, 1, request_id), ALL_TEXT, auth)

    def token(self):return Cancellation(time.monotonic() + 30, time.monotonic)

    def mutate(self, transform):
        conn = sqlite3.connect(self.path, autocommit=True)
        try:
            raw = conn.execute('SELECT payload FROM policy_state').fetchone()[0]
            data = json.loads(raw);transform(data)
            raw = json.dumps(data, sort_keys=True, separators=(',', ':'))
            conn.execute('UPDATE policy_state SET payload=?,checksum=?', (raw, hashlib.sha256(raw.encode()).hexdigest()))
        finally:conn.close()

    def test_empty_migration_settings_and_metadata_only_schema(self):
        gate, store, auth = self.fixture()
        self.assertEqual(store._conn.execute('PRAGMA application_id').fetchone()[0], APPLICATION_ID)
        self.assertEqual(store._conn.execute('PRAGMA user_version').fetchone()[0], 1)
        self.assertEqual(store._conn.execute('PRAGMA journal_mode').fetchone()[0], 'delete')
        self.assertEqual(store._conn.execute('PRAGMA synchronous').fetchone()[0], 3)
        self.assertTrue(store._conn.autocommit)
        self.assertEqual(store._conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall(), [('policy_state',)])

    def test_reserved_recovery_releases_hold_but_keeps_request_tombstone(self):
        gate, _, auth = self.fixture()
        old = gate.reserve(self.intent(auth), self.token());gate.close()
        gate, store = self.open_gate()
        self.assertEqual(store.recovery['reserved_cancelled'], 1)
        self.assertEqual(asdict(gate.usage(auth.cost_id)), {'committed_units':0,'held_units':0,'committed_calls':0,'held_calls':0})
        with self.assertRaises(PolicyDenied):gate.reserve(self.intent(auth), self.token())
        with self.assertRaises(PolicyDenied):gate.begin(old, lambda:self.fail('Old permit replayed'))
        new = gate.reserve(self.intent(auth, 'fresh'), self.token())
        gate.begin(new, lambda:None);self.assertTrue(gate.finish(new))

    def test_admitted_recovery_preserves_paid_bound_and_free_call_quota(self):
        for paid in [True, False]:
            # Each iteration uses a distinct dedicated database.
            self.path = self.directory / f'policy-{paid}.db'
            gate, _, auth = self.fixture(paid=paid)
            permit = gate.reserve(self.intent(auth), self.token());gate.begin(permit, lambda:None);gate.close()
            gate, store = self.open_gate()
            self.assertEqual(store.recovery['started_uncertain'], 1)
            self.assertEqual((gate.usage(auth.cost_id).committed_units,gate.usage(auth.cost_id).committed_calls), (4 if paid else 0,1))
            self.assertEqual(store.recovery['replayed_provider_calls'], 0)
            with self.assertRaises(PolicyDenied):gate.reserve(self.intent(auth,'new'),self.token())
            gate.close()

    def test_finished_and_revoked_records_survive_reopen(self):
        gate, _, auth = self.fixture()
        permit = gate.reserve(self.intent(auth),self.token());gate.begin(permit,lambda:None);gate.finish(permit)
        gate.revoke(Consent, auth.consent_id);gate.close()
        gate, _ = self.open_gate()
        self.assertEqual(gate.usage(auth.cost_id).committed_units,4)
        with self.assertRaises(PolicyDenied) as caught:gate.reserve(self.intent(auth,'new'),self.token())
        self.assertEqual(caught.exception.code,'revoked_consent')

    def test_denied_expiration_persists_clock_floor(self):
        gate, _, auth = self.fixture();self.now[0] = 2000.
        with self.assertRaises(PolicyDenied):gate.reserve(self.intent(auth),self.token())
        gate.close();self.now[0] = 1500.;gate, _ = self.open_gate()
        with self.assertRaises(PolicyDenied) as caught:gate.reserve(self.intent(auth),self.token())
        self.assertEqual(caught.exception.code,'invalid_or_rollback_clock')

    def test_second_owner_and_second_gate_attach_rejected(self):
        gate, store, auth = self.fixture()
        with self.assertRaises(StorageUnavailable):SQLitePolicyStore(self.path)
        with self.assertRaises(PolicyDenied):PolicyGate(store=store)
        # Failed attach did not close/replace the original owner's history.
        permit = gate.reserve(self.intent(auth),self.token());gate.abort(permit);gate.close()
        other, _ = self.open_gate()
        with self.assertRaises(PolicyDenied):other.reserve(self.intent(auth),self.token())

    def test_owner_lease_rejects_a_second_process(self):
        gate, _, _ = self.fixture()
        code = '''import sys
from backend.livecue.storage.sqlite_policy import SQLitePolicyStore, StorageUnavailable
try:
    store=SQLitePolicyStore(sys.argv[1])
except StorageUnavailable:
    print('owner-denied')
else:
    store.close()
    print('unexpected-owner')
'''
        proc=subprocess.run([sys.executable,'-c',code,str(self.path)],cwd=ROOT,capture_output=True,text=True,
            timeout=10,creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
        self.assertEqual(proc.returncode,0,proc.stderr)
        self.assertEqual(proc.stdout.strip(),'owner-denied')

    def test_foreign_database_is_never_reset(self):
        conn=sqlite3.connect(self.path);conn.execute('CREATE TABLE foreign_content(value TEXT)');conn.commit();conn.close()
        before=hashlib.sha256(self.path.read_bytes()).hexdigest()
        with self.assertRaises(StorageUnavailable):SQLitePolicyStore(self.path)
        self.assertEqual(hashlib.sha256(self.path.read_bytes()).hexdigest(),before)

    def test_future_version_is_never_downgraded(self):
        gate, _, _ = self.fixture();gate.close()
        conn=sqlite3.connect(self.path,autocommit=True);conn.execute('PRAGMA user_version=2');conn.close()
        before=hashlib.sha256(self.path.read_bytes()).hexdigest()
        with self.assertRaises(StorageUnavailable):SQLitePolicyStore(self.path)
        self.assertEqual(hashlib.sha256(self.path.read_bytes()).hexdigest(),before)

    def test_migration_commit_failure_rolls_back_schema_and_markers(self):
        with patch.object(SQLitePolicyStore,'_commit',side_effect=sqlite3.OperationalError('synthetic I/O')):
            with self.assertRaises(StorageUnavailable):SQLitePolicyStore(self.path)
        conn=sqlite3.connect(self.path)
        try:
            self.assertEqual(conn.execute('PRAGMA user_version').fetchone()[0],0)
            self.assertEqual(conn.execute('PRAGMA application_id').fetchone()[0],0)
            self.assertEqual(conn.execute('SELECT name FROM sqlite_master').fetchall(),[])
        finally:conn.close()
        gate, _ = self.open_gate();gate.close()

    def test_database_busy_denies_without_retry_and_latches_gate(self):
        gate, _, auth = self.fixture()
        blocker=sqlite3.connect(self.path,autocommit=True);blocker.execute('BEGIN IMMEDIATE')
        try:
            start=time.monotonic()
            with self.assertRaises(PolicyDenied) as caught:gate.reserve(self.intent(auth),self.token())
            self.assertEqual(caught.exception.code,'policy_storage_unavailable')
            self.assertLess(time.monotonic()-start,2)
        finally:blocker.execute('ROLLBACK');blocker.close()
        with self.assertRaises(PolicyDenied):gate.reserve(self.intent(auth,'new'),self.token())
        gate.close();gate, _ = self.open_gate()
        self.assertEqual(gate.usage(auth.cost_id).committed_units,0)

    def test_before_commit_failure_has_zero_callback_and_restores_reserved_history(self):
        gate, store, auth = self.fixture();permit=gate.reserve(self.intent(auth),self.token());calls=[]
        with patch.object(store,'_commit',side_effect=sqlite3.OperationalError('synthetic I/O')):
            with self.assertRaises(PolicyDenied):gate.begin(permit,lambda:calls.append(1))
        self.assertEqual(calls,[]);gate.close();gate, store=self.open_gate()
        self.assertEqual(store.recovery['reserved_cancelled'],1)
        self.assertEqual(gate.usage(auth.cost_id).committed_units,0)

    def test_commit_ack_failure_preserves_bound_even_without_callback(self):
        gate, store, auth=self.fixture();permit=gate.reserve(self.intent(auth),self.token());calls=[]
        original=store._commit
        def lost_ack():original();raise sqlite3.OperationalError('synthetic lost acknowledgement')
        with patch.object(store,'_commit',side_effect=lost_ack):
            with self.assertRaises(PolicyDenied):gate.begin(permit,lambda:calls.append(1))
        self.assertEqual(calls,[]);gate.close();gate, store=self.open_gate()
        self.assertEqual(store.recovery['started_uncertain'],1)
        self.assertEqual(gate.usage(auth.cost_id).committed_units,4)
        with self.assertRaises(PolicyDenied):gate.reserve(self.intent(auth,'new'),self.token())

    def test_finish_storage_failure_discards_provider_output(self):
        gate, store, auth=self.fixture();provider=FakeLLMProvider(LLMEngine.GEMINI,raw_json='{"synthetic_private_payload":true}')
        session=EngineSession(self.scope.session_id,SimulationRegistry(llm=(provider,)),EngineSettings(llm=cloud_llm()),policy=gate)
        session.resume();self.addCleanup(session.stop)
        def break_store(token):store._commit=lambda:(_ for _ in ()).throw(sqlite3.OperationalError('synthetic I/O'))
        provider.before_return=break_store
        result=session.generate('cloud','{"synthetic":true}',snapshot=session.snapshot(),authorization=auth)
        self.assertEqual((result.status,result.code),('denied','policy_storage_unavailable'))
        self.assertIsNone(result.output);self.assertEqual(provider.calls,1)
        gate.close();gate, _=self.open_gate();self.assertEqual(gate.usage(auth.cost_id).committed_units,4)
        self.assertNotIn(b'synthetic_private_payload',self.path.read_bytes())

    def test_corrupt_header_and_checksum_do_not_reset_history(self):
        self.path.write_bytes(b'synthetic non-database')
        with self.assertRaises(StorageUnavailable):SQLitePolicyStore(self.path)
        self.assertEqual(self.path.read_bytes(),b'synthetic non-database')
        self.path=self.directory/'checksum.db';gate, _, _=self.fixture();gate.close()
        conn=sqlite3.connect(self.path,autocommit=True);conn.execute('UPDATE policy_state SET checksum=?',('0'*64,));conn.close()
        with self.assertRaises(StorageUnavailable):SQLitePolicyStore(self.path)

    def test_missing_history_row_is_not_reinitialized(self):
        gate, _, _=self.fixture();gate.close()
        conn=sqlite3.connect(self.path,autocommit=True);conn.execute('DELETE FROM policy_state');conn.close()
        with self.assertRaises(StorageUnavailable):SQLitePolicyStore(self.path)

    def test_semantic_corruption_unknown_fields_and_duplicate_ids_fail_closed(self):
        mutations=[lambda data:data.update(secret='synthetic-not-allowed'),
                   lambda data:data['records'].append(data['records'][0]),
                   lambda data:data['requests'][0].update(state='unrecognized'),
                   lambda data:data['requests'][0]['intent']['authorization'].update(estimated_units=99)]
        for index,mutate in enumerate(mutations):
            self.path=self.directory/f'corrupt-{index}.db';gate, _, auth=self.fixture()
            gate.reserve(self.intent(auth),self.token());gate.close();self.mutate(mutate)
            with self.assertRaises(StorageUnavailable):SQLitePolicyStore(self.path)
        with self.assertRaises(ValueError):decode('{"format":1,"format":1}')

    def test_external_writer_change_cannot_overwrite_live_gate_history(self):
        gate, _, auth=self.fixture()
        conn=sqlite3.connect(self.path,autocommit=True);conn.execute('UPDATE policy_state SET generation=generation+1');conn.close()
        with self.assertRaises(PolicyDenied):gate.reserve(self.intent(auth),self.token())

    def test_concurrent_sqlite_reservations_respect_budget(self):
        gate, _, auth=self.fixture();barrier=Barrier(3);results=[]
        def reserve(name):
            barrier.wait(timeout=2)
            try:results.append(gate.reserve(self.intent(auth,name),self.token()))
            except PolicyDenied as error:results.append(error.code)
        threads=[Thread(target=reserve,args=(name,)) for name in ('one','two')]
        for thread in threads:thread.start()
        barrier.wait(timeout=2)
        for thread in threads:thread.join(3);self.assertFalse(thread.is_alive())
        self.assertEqual(sum(type(result) is not str for result in results),1)
        self.assertIn('budget_exceeded',results)

    def test_abrupt_child_exit_recovers_without_replaying_work(self):
        for stage in ['reserved','before-starter','admitted','before-commit']:
            with TemporaryDirectory(prefix='livecue-4c1-') as folder:
                self.path=Path(folder)/'synthetic-policy.db'
                proc=subprocess.run([sys.executable,'-X','utf8',str(ROOT/'scripts/policy_crash_fixture.py'),
                    '--simulate-crash','--db',str(self.path),'--stage',stage],capture_output=True,text=True,timeout=15,
                    creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
                self.assertEqual(proc.returncode,0,proc.stderr)
                result=json.loads(proc.stdout);self.assertEqual(result['network_attempts'],0)
                self.assertEqual(result['fake_admissions'],int(stage=='admitted'))
                gate, store=self.open_gate()
                usage=gate.usage('synthetic-cost')
                self.assertEqual(usage.committed_units,0 if stage in {'reserved','before-commit'} else 4)
                self.assertEqual(store.recovery['replayed_provider_calls'],0)
                gate.close()


if __name__=='__main__':unittest.main()
