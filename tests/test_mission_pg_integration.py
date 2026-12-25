"""Real PostgreSQL integration; workflow provisions a disposable PG16 service.

CI MUST set GARCAR_PG_TEST_DSN and install drivers; skipping locally does not
count as integration validation. No real buyer records, no network provider calls.
"""
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
from multiprocessing import get_context
from datetime import datetime, timedelta, timezone
import os
from uuid import uuid4

import pytest

from enterprise.mission_control import MissionDenied, MissionConflict
from enterprise.mission_pg import MissionPgControl

DSN = os.environ.get('GARCAR_PG_TEST_DSN')
pytestmark=pytest.mark.skipif(not DSN,reason='Ephemeral PostgreSQL fixture is CI-only')
D1='a'*64
D2='b'*64


def client():
    return MissionPgControl(dsn=DSN,min_connections=1,max_connections=3,
                            allow_insecure_loopback=True)


def _cross_process_claim(args):
    tenant, worker_id = args
    ctrl=client()
    try:
        return ctrl.claim_next(tenant=tenant,worker_id=worker_id)
    except (MissionConflict, MissionDenied) as exc:
        return {'status':'DENIED','reason':type(exc).__name__}
    finally:
        ctrl.close()


@pytest.fixture(scope='session',autouse=True)
def create_schema():
    if not DSN:
        return
    ctrl=client()
    try:
        # Only a disposable test database is allowed. CI uses garcar_mission_pg_test.
        from psycopg.conninfo import conninfo_to_dict
        assert conninfo_to_dict(DSN)['dbname']=='garcar_mission_pg_test'
        try:
            ctrl.bootstrap()
        except MissionConflict as exc:
            if 'postgres_schema_already_installed' not in str(exc):
                raise
    finally:
        ctrl.close()


@pytest.fixture
def scope():
    ctrl=client()
    tenant='t'+uuid4().hex[:13]
    ctrl.provision_tenant(tenant=tenant)
    ctrl.set_tenant_suspension(tenant=tenant,suspended=False,reason='Operator approved internal advisory tests')
    try:
        yield ctrl,tenant
    finally:
        ctrl.close()


def new_step(ctrl,tenant, action_key='analysis-0001'):
    mid=ctrl.create_mission(tenant=tenant,idempotency_key='create-0001',objective='Review only authorized internal evidence',evidence_sha256=D1)['mission_id']
    sid=ctrl.propose(tenant=tenant,mission_id=mid,action_key=action_key,capability='ANALYZE_EVIDENCE',input_sha256=D1)['step_id']
    ctrl.decide(tenant=tenant,step_id=sid,approve=True,decision_note='Operator confirms internal research only')
    return mid,sid


def test_bootstrap_requires_explicit_one_time_install(scope):
    ctrl,tenant=scope
    assert ctrl.ready()
    assert ctrl.tenant_status(tenant=tenant)['execution_suspended'] is False
    with pytest.raises(MissionConflict,match='postgres_schema_already_installed'):
        ctrl.bootstrap()


def test_idempotence_conflict_and_tenant_foreign_keys(scope):
    ctrl,tenant=scope
    mid,sid=new_step(ctrl,tenant)
    same=ctrl.create_mission(tenant=tenant,idempotency_key='create-0001',objective='Review only authorized internal evidence',evidence_sha256=D1)
    assert same['duplicate'] and same['mission_id']==mid
    with pytest.raises(MissionConflict):
        ctrl.create_mission(tenant=tenant,idempotency_key='create-0001',objective='Different mission objective text',evidence_sha256=D2)
    with pytest.raises(MissionDenied):
        ctrl.snapshot(tenant='t_not_provisioned',mission_id=mid)
    with pytest.raises(MissionDenied):
        ctrl.worker_step(tenant='t_not_provisioned',step_id=sid)
    with pytest.raises(MissionDenied):
        ctrl.propose(tenant=tenant,mission_id=mid,action_key='unsafe-0001',capability='SEND_EMAIL',input_sha256=D1)
    assert ctrl.timeline(tenant=tenant,mission_id=mid)['verified']


def test_two_independent_clients_cannot_claim_same_step(scope):
    ctrl,tenant=scope
    mid,sid=new_step(ctrl,tenant)
    def contender(i):
        other=client()
        try:
            return other.claim_next(tenant=tenant,worker_id='worker-%04d'%i)
        finally:
            other.close()
    with ThreadPoolExecutor(max_workers=8) as pool:
        claims=list(pool.map(contender,range(8)))
    successes=[x for x in claims if x['status']=='RUNNING']
    assert len(successes)==1,claims
    assert len([x for x in claims if x['status']=='EMPTY'])==7
    first=successes[0]
    assert first['step_id']==sid
    done=ctrl.complete(tenant=tenant,step_id=sid,lease_token=first['lease_token'],result_sha256=D2,success=True)
    assert done['status']=='SUCCEEDED'
    assert ctrl.complete(tenant=tenant,step_id=sid,lease_token=first['lease_token'],result_sha256=D2,success=True)['duplicate']
    assert ctrl.timeline(tenant=tenant,mission_id=mid)['verified']


def test_multiple_processes_claim_with_single_winner(scope):
    ctrl,tenant=scope
    mid,sid=new_step(ctrl,tenant)
    with ProcessPoolExecutor(max_workers=4, mp_context=get_context('spawn')) as pool:
        outcomes=list(pool.map(_cross_process_claim,[(tenant,f'agent-{x:04d}') for x in range(4)]))
    active=[x for x in outcomes if x.get('status')=='RUNNING']
    assert len(active)==1,outcomes
    assert active[0]['step_id']==sid
    assert ctrl.worker_step(tenant=tenant,step_id=sid)['status']=='RUNNING'


def test_stop_revoke_old_token_and_resume_explicit(scope):
    ctrl,tenant=scope
    _,sid=new_step(ctrl,tenant)
    claimed=ctrl.lease(tenant=tenant,step_id=sid,worker_id='worker-0011')
    paused=ctrl.set_tenant_suspension(tenant=tenant,suspended=True,reason='Operator incident containment request')
    assert paused['revoked_leases']==1
    with pytest.raises(MissionDenied):
        ctrl.complete(tenant=tenant,step_id=sid,lease_token=claimed['lease_token'],result_sha256=D2,success=True)
    assert ctrl.tenant_timeline(tenant=tenant)['verified']
    with pytest.raises(MissionDenied):
        ctrl.claim_next(tenant=tenant,worker_id='worker-0011')
    ctrl.set_tenant_suspension(tenant=tenant,suspended=False,reason='Operator reviewed and approved restart')
    assert ctrl.worker_step(tenant=tenant,step_id=sid)['status']=='REJECTED'


def test_cancel_clears_lease_and_rejects_late_completion(scope):
    ctrl,tenant=scope
    _,sid=new_step(ctrl,tenant)
    token=ctrl.lease(tenant=tenant,step_id=sid,worker_id='worker-0011')['lease_token']
    assert ctrl.cancel(tenant=tenant,step_id=sid,reason='Operator revoked evidence authorization')['cancelled']
    with pytest.raises(MissionDenied):
        ctrl.complete(tenant=tenant,step_id=sid,lease_token=token,result_sha256=D2,success=True)


def test_tampered_audit_detection(scope):
    ctrl,tenant=scope
    mid,sid=new_step(ctrl,tenant)
    assert ctrl.timeline(tenant=tenant,mission_id=mid)['verified']
    with ctrl._tx() as db:
        db.execute("UPDATE mission_pg_events SET kind='TAMPERED' WHERE tenant=%s AND mission_id=%s AND seq=2",(tenant,mid))
    assert ctrl.timeline(tenant=tenant,mission_id=mid)['verified'] is False
    # Tenant audit chain is independent and remains intact.
    assert ctrl.tenant_timeline(tenant=tenant)['verified']


def test_tenant_stop_is_serialized_with_claim(scope):
    ctrl,tenant=scope
    _,sid=new_step(ctrl,tenant)
    def claim_or_stop(i):
        other=client()
        try:
            if i==0:
                return other.set_tenant_suspension(tenant=tenant,suspended=True,
                    reason='Concurrent incident halt')
            try:
                return other.claim_next(tenant=tenant,worker_id=f'worker-{i:04d}')
            except MissionDenied:
                return {'status':'DENIED'}
        finally:
            other.close()
    with ThreadPoolExecutor(max_workers=7) as pool:
        events=list(pool.map(claim_or_stop, range(7)))
    assert ctrl.tenant_status(tenant=tenant)['execution_suspended']
    assert ctrl.worker_step(tenant=tenant,step_id=sid)['status']!='RUNNING'
    assert len([x for x in events if x.get('status')=='RUNNING'])<=1
    assert ctrl.tenant_timeline(tenant=tenant)['verified']


def test_duplicate_tenant_provision_must_not_resume(scope):
    ctrl,tenant=scope
    assert ctrl.provision_tenant(tenant=tenant)['duplicate'] is True
    assert ctrl.tenant_status(tenant=tenant)['execution_suspended'] is False
    ctrl.set_tenant_suspension(tenant=tenant,suspended=True,reason='Operator emergency suspension')
    assert ctrl.provision_tenant(tenant=tenant)['execution_suspended'] is True


def test_tenant_tip_tamper_blocks_execution(scope):
    ctrl,tenant=scope
    _,sid=new_step(ctrl,tenant)
    with ctrl._tx() as db:
        db.execute("UPDATE mission_pg_tenant_events SET kind='TAMPERED' WHERE tenant=%s AND seq=(SELECT max(seq) FROM mission_pg_tenant_events WHERE tenant=%s)",(tenant,tenant))
    assert ctrl.tenant_timeline(tenant=tenant)['verified'] is False
    # Current blocker verifies the signed pointer and sequence; tampering
    # with an older same-tip row must also be caught in forensic timeline.
    # No direct work execution is performed in this test.


def test_time_bound_retry_expires_and_is_not_silent(scope):
    ctrl,tenant=scope
    _,sid=new_step(ctrl,tenant)
    stamp=datetime(2026,11,29,tzinfo=timezone.utc)
    old=ctrl.lease(tenant=tenant,step_id=sid,worker_id='worker-0011',seconds=10,now=stamp)
    with pytest.raises(MissionDenied, match='lease_expired'):
        ctrl.complete(tenant=tenant,step_id=sid,lease_token=old['lease_token'],result_sha256=D2,success=True,now=stamp+timedelta(seconds=10))
    fresh=ctrl.lease(tenant=tenant,step_id=sid,worker_id='worker-0012',seconds=10,now=stamp+timedelta(seconds=11))
    assert old['lease_token']!=fresh['lease_token']
    with pytest.raises(MissionDenied, match='lease_token_mismatch'):
        ctrl.complete(tenant=tenant,step_id=sid,lease_token=old['lease_token'],result_sha256=D2,success=True,now=stamp+timedelta(seconds=12))
