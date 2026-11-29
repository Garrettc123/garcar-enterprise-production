"""No database required: checkpoint signature, privacy, integrity contracts."""
from copy import deepcopy
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import stat

import pytest
from enterprise.mission_control import MissionDenied
from enterprise.mission_pg_anchor import (
    capture, private_read, private_write, sign, verify, FORMAT, MAX_MISSIONS,
)

KEY=b"local-test-only-independent-operator-signing-secret-0001"
KID="test-key-v1"


def checkpoint():
    return {
        "format": FORMAT, "tenant":"garcar", "captured_at":"2026-11-29T23:00:00+00:00",
        "schema_version":1, "tenant_revision":3, "execution_suspended":True,
        "tenant_chain":{"event_count":2,"last_hash":"a"*64},
        "mission_chains":[{"mission_id":"mis_00001111","event_count":1,"last_hash":"b"*64}],
        "mission_count":1, "total_audit_events":3,
        "external_anchor_verified":False,"live_payment_or_fulfillment_verified":False,
    }


def test_sign_and_verify_non_mutating_checkpoint():
    doc=sign(checkpoint(),key=KEY,kid=KID)
    assert doc['signature']['kid']==KID
    assert verify(doc,key=KEY,expected_kid=KID)['verified']
    assert not verify(doc,key=KEY,expected_kid=KID)['independently_retained']
    assert 'local-test-only' not in json.dumps(doc)


@pytest.mark.parametrize('modify',[
    lambda x:x['checkpoint'].update({'tenant':'someoneelse'}),
    lambda x:x['checkpoint']['tenant_chain'].update({'last_hash':'c'*64}),
    lambda x:x['checkpoint']['mission_chains'].append({'mission_id':'mis_00002222','event_count':1,'last_hash':'a'*64}),
    lambda x:x['signature'].update({'kid':'other-key'}),
    lambda x:x['signature'].update({'mac':'0'*64}),
])
def test_changed_document_is_rejected(modify):
    doc=sign(checkpoint(),key=KEY,kid=KID)
    modify(doc)
    with pytest.raises(MissionDenied):verify(doc,key=KEY,expected_kid=KID)


def test_wrong_key_and_weak_signing_key_rejected():
    doc=sign(checkpoint(),key=KEY,kid=KID)
    with pytest.raises(MissionDenied):verify(doc,key=b"another-wrong-key-that-is-at-least-32-chars",expected_kid=KID)
    with pytest.raises(MissionDenied):sign(checkpoint(),key=b"weak",kid=KID)
    with pytest.raises(MissionDenied):sign(checkpoint(),key=KEY,kid="invalid key!")


def test_structural_unsafe_claim_and_duplicate_missions_rejected():
    source=checkpoint();source['external_anchor_verified']=True
    with pytest.raises(MissionDenied):sign(source,key=KEY,kid=KID)
    source=checkpoint();source['mission_chains'].append(deepcopy(source['mission_chains'][0]));source['mission_count']=2;source['total_audit_events']=4
    with pytest.raises(MissionDenied):sign(source,key=KEY,kid=KID)


def test_private_file_and_no_overwrite(tmp_path):
    doc=sign(checkpoint(),key=KEY,kid=KID)
    out=tmp_path/'safe-dir'/'checkpoint.json'
    private_write(doc,output=out)
    assert stat.S_IMODE(out.stat().st_mode)==0o600
    assert verify(private_read(out),key=KEY,expected_kid=KID)['verified']
    with pytest.raises(MissionDenied):private_write(doc,output=out)
    out.chmod(0o644)
    with pytest.raises(MissionDenied):private_read(out)


def test_reject_git_paths_and_symlink(tmp_path):
    doc=sign(checkpoint(),key=KEY,kid=KID)
    root=tmp_path/'repo';(root/'.git').mkdir(parents=True)
    with pytest.raises(MissionDenied,match='checkpoint_inside_git_checkout'):
        private_write(doc,output=root/'data'/'signed.json')
    original=tmp_path/'good.json'
    private_write(doc,output=original)
    symlink=tmp_path/'shortcut.json';symlink.symlink_to(original)
    with pytest.raises(MissionDenied):private_read(symlink)


def test_reject_duplicate_json_keys(tmp_path):
    f=tmp_path/'bad.json';f.write_text('{"checkpoint":{},"checkpoint":{},"signature":{}}')
    f.chmod(0o600)
    with pytest.raises(MissionDenied,match='duplicate_checkpoint_json_key'):
        private_read(f)


def test_limit_and_wrong_timestamp_or_boolean():
    s=checkpoint();s['mission_count']=MAX_MISSIONS+1
    with pytest.raises(MissionDenied):sign(s,key=KEY,kid=KID)
    s=checkpoint();s['captured_at']='not-timestamp'
    with pytest.raises(MissionDenied):sign(s,key=KEY,kid=KID)
    s=checkpoint();s['external_anchor_verified']='no'
    with pytest.raises(MissionDenied):sign(s,key=KEY,kid=KID)


def test_capture_requires_valid_tenant_before_db():
    class ExplodingControl:
        def _tx(self):raise AssertionError('must validate tenant before database')
    with pytest.raises(Exception,match='invalid_tenant'):
        capture(ExplodingControl(),tenant='*bad*')
