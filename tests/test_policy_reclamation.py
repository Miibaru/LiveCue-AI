"""Bounded reclamation and existing snapshot format, without disk/network IO."""
import time,unittest
from unittest.mock import patch
from backend.livecue.security.policy import (PolicyGate,PolicyDenied,Consent,CostPermission,BillingEvidence,
    Scope,Purpose,CallIntent,ALL_TEXT,PolicySnapshot)
from backend.livecue.providers.contracts import Identity,Cancellation
from backend.livecue.storage.policy_codec import encode,decode
from scripts.policy_synthetic_support import synthetic_records


class MemoryStore:
    def __init__(self,state=PolicySnapshot()):self.state=state
    def attach(self):return decode(encode(self.state))
    def save(self,state):self.state=decode(encode(state))
    def close(self):pass


class PolicyReclamationTests(unittest.TestCase):
    def setUp(self):
        self.now=[1000.]
        self.scope=Scope(Purpose.LLM,'gemini','synthetic-project','unconfigured','unconfigured','session',1)
        self.network=patch('socket.socket',side_effect=AssertionError('no network'))
        self.network.start();self.addCleanup(self.network.stop)
    def gate(self,store=None):
        gate=PolicyGate(clock=lambda:self.now[0],store=store);self.addCleanup(gate.close);return gate
    def records(self,prefix='synthetic'):
        return synthetic_records(self.scope,prefix,paid=True,now=int(self.now[0]))
    def intent(self,auth):
        return CallIntent(self.scope,Identity('session',1,1,1,'request'),ALL_TEXT,auth)
    def token(self):return Cancellation(time.monotonic()+30,time.monotonic)
    def test_reclaimed_tombstones_roundtrip_and_cannot_reinstall(self):
        store=MemoryStore();gate=self.gate(store);auth,records=self.records()
        for record in records:gate.install(record)
        for record in records:self.assertTrue(gate.revoke(type(record),record.record_id))
        self.assertEqual(gate._records,{})
        self.assertEqual(len(store.state.revoked),3)
        reopened=self.gate(store)
        for record in records:
            with self.assertRaises(ValueError):reopened.install(record)
        with self.assertRaises(PolicyDenied):reopened.reserve(self.intent(auth),self.token())
    def test_legacy_snapshot_and_referenced_accounting_survive_restore(self):
        auth,records=self.records()
        legacy=PolicySnapshot(records,((Consent.__name__,auth.consent_id),),(),1000.)
        gate=self.gate(MemoryStore(legacy))
        with self.assertRaises(PolicyDenied) as error:gate.reserve(self.intent(auth),self.token())
        self.assertEqual(error.exception.code,'revoked_consent')
        store=MemoryStore();gate=self.gate(store)
        for record in records:gate.install(record)
        permit=gate.reserve(self.intent(auth),self.token());gate.begin(permit,lambda:None);gate.finish(permit)
        for record in records:gate.revoke(type(record),record.record_id)
        self.assertEqual(len(gate._records),3)  # Metadata needed to validate the recorded charge.
        reopened=self.gate(store)
        self.assertEqual(reopened.usage(auth.cost_id).committed_units,4)
        with self.assertRaises(PolicyDenied):reopened.reserve(self.intent(auth),self.token())
    def test_expired_records_are_collected_before_capacity_check(self):
        gate=self.gate();old,records=self.records()
        for record in records:gate.install(record)
        self.now[0]=1600.
        _,fresh=self.records('fresh')
        with patch.object(PolicyGate,'MAX_RECORDS',3):
            for record in fresh:gate.install(record)
        self.assertEqual(len(gate._records),3)
        with self.assertRaises(PolicyDenied):gate.reserve(self.intent(old),self.token())
    def test_evicted_tombstone_never_restores_old_authority(self):
        gate=self.gate();old,records=self.records('old')
        with patch.object(PolicyGate,'MAX_RECORDS',3):
            for record in records:gate.install(record)
            for record in records:gate.revoke(type(record),record.record_id)
            for n in range(10):
                _,fresh=self.records('fresh-'+str(n))
                for record in fresh:gate.install(record)
                for record in fresh:gate.revoke(type(record),record.record_id)
            self.assertLessEqual(len(gate._revoked),3)
            self.assertLessEqual(len(gate._revoked_order),3)
            self.assertEqual(gate._records,{})
            with self.assertRaises(PolicyDenied):gate.reserve(self.intent(old),self.token())
    def test_referenced_tombstones_survive_overflow_and_snapshot_restore(self):
        for kind in (Consent,CostPermission,BillingEvidence):
            with self.subTest(kind=kind.__name__),patch.object(PolicyGate,'MAX_RECORDS',4):
                store=MemoryStore();gate=self.gate(store);auth,records=self.records()
                for record in records:gate.install(record)
                permit=gate.reserve(self.intent(auth),self.token())
                gate.begin(permit,lambda:None);self.assertTrue(gate.finish(permit))
                target=next(record for record in records if type(record) is kind)
                key=(kind,target.record_id)
                self.assertTrue(gate.revoke(*key))
                for phase in ('before_restore','after_restore'):
                    # Only one spare live-record slot; enough churn to evict
                    # every unpinned tombstone, regardless of restored order.
                    for n in range(gate.MAX_RECORDS*3):
                        _,fresh=self.records(phase+str(n))
                        gate.install(fresh[0]);self.assertTrue(gate.revoke(Consent,fresh[0].record_id))
                        self.assertIn(key,gate._revoked)
                        self.assertIn(key,gate._records)
                        self.assertLessEqual(len(gate._revoked),gate.MAX_RECORDS)
                    retry=CallIntent(self.scope,Identity('session',1,1,1,phase),ALL_TEXT,auth)
                    with self.assertRaises(PolicyDenied) as error:gate.reserve(retry,self.token())
                    self.assertEqual(error.exception.code,'revoked_'+kind.__name__.lower())
                    self.assertIn((kind.__name__,target.record_id),store.state.revoked)
                    self.assertEqual(gate.usage(auth.cost_id).committed_units,4)
                    if phase=='before_restore':
                        gate.close();gate=self.gate(store)
                        self.assertIn(key,gate._revoked)
    def test_codec_rejects_malformed_or_unbounded_independent_tombstones(self):
        for revoked in ((('Unknown','id'),),(('Consent','bad id'),),(('Consent','id'),)*2,
                tuple(('Consent',str(i)) for i in range(4097))):
            with self.assertRaises(ValueError):encode(PolicySnapshot(revoked=revoked))


if __name__=='__main__':unittest.main()
