"""Local crypto-backed OIDC access token tests; no network or real IdP."""
from __future__ import annotations
import base64
import json
import os
import time
from unittest.mock import patch

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import FastAPI
from fastapi.testclient import TestClient

from enterprise.mission_control import MissionControl
from enterprise.mission_api import router
from enterprise.mission_oidc import load_oidc_config, InvalidIdentityConfiguration, verify_operator_access_token

ISS = "https://identity.example.invalid/tenant"
AUD = "garcar-mission-control-api"
OP_SUB = "verified-subject-123"
WORKER = "scoped-m2m-worker-token-only-0123456789012"


def rsa_fixture():
    private = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    public = private.public_key().public_numbers()
    enc = lambda n: base64.urlsafe_b64encode(n.to_bytes((n.bit_length()+7)//8,"big")).rstrip(b"=").decode()
    jwk = {"kid":"rotation-key-1", "kty":"RSA", "alg":"RS256", "use":"sig", "n":enc(public.n),"e":enc(public.e)}
    return private, jwk


@pytest.fixture(scope="module")
def keypair():
    return rsa_fixture()


@pytest.fixture
def identity_env(monkeypatch,keypair):
    private, jwk = keypair
    tenants = {"garcar","client-a"}
    monkeypatch.setenv("GARCAR_MISSION_AUTH_MODE","oidc")
    monkeypatch.setenv("GARCAR_MISSION_OIDC_ISSUER",ISS)
    monkeypatch.setenv("GARCAR_MISSION_OIDC_AUDIENCE",AUD)
    monkeypatch.setenv("GARCAR_MISSION_OIDC_JWKS_JSON",json.dumps({"keys":[jwk]}))
    monkeypatch.setenv("GARCAR_MISSION_OIDC_OPERATORS_JSON",json.dumps({"garcar":[OP_SUB],"client-a":["client-only"]}))
    monkeypatch.setenv("GARCAR_MISSION_TENANTS", "garcar,client-a")
    monkeypatch.setenv("GARCAR_MISSION_TENANT_TOKENS_JSON",json.dumps({
        "garcar":{"worker":WORKER},
        "client-a":{"worker":"client-a-worker-token-only-98765432101234567890"},
    }))
    return private,jwk,tenants


def issue(private, *, sub=OP_SUB, tenant="garcar", issuer=ISS, audience=AUD, scope="mission-control:operator", overrides=None, typ="at+jwt", kid="rotation-key-1"):
    now=int(time.time())
    claims={"iss":issuer,"aud":audience,"sub":sub,"iat":now-2,"nbf":now-2,
            "exp":now+300,"scope":scope,"garcar_tenant":tenant}
    if overrides: claims.update(overrides)
    return jwt.encode(claims, private, algorithm="RS256",headers={"kid":kid,"typ":typ})


def test_trusted_access_token_is_accepted(identity_env):
    private,_,tenants=identity_env
    config=load_oidc_config(tenants)
    assert verify_operator_access_token(issue(private),tenant="garcar",config=config)


@pytest.mark.parametrize("alter", [
    {"sub":"unlisted-user"},{"garcar_tenant":"client-a"},
    {"scope":"mission-control:worker"},{"aud":"other-service"},
    {"iss":"https://wrong.example.invalid"},
    {"exp":1}, {"iat":0}, {"nbf":4102444800},
])
def test_different_claims_rejected(identity_env,alter):
    private,_,tenants=identity_env
    config=load_oidc_config(tenants)
    assert not verify_operator_access_token(issue(private,overrides=alter),tenant="garcar",config=config)


def test_no_id_token_or_unknown_kid(identity_env):
    private,_,tenants=identity_env
    c=load_oidc_config(tenants)
    assert not verify_operator_access_token(issue(private,typ="JWT"),tenant="garcar",config=c)
    assert not verify_operator_access_token(issue(private,kid="unknown"),tenant="garcar",config=c)
    assert not verify_operator_access_token("garbage",tenant="garcar",config=c)


def test_signature_forgery_rejected(identity_env):
    private,_,tenants=identity_env
    intruder,_=rsa_fixture()
    c=load_oidc_config(tenants)
    assert not verify_operator_access_token(issue(intruder),tenant="garcar",config=c)
    assert verify_operator_access_token(issue(private),tenant="garcar",config=c)


def test_hs256_algorithm_confusion_rejected(identity_env):
    _,_,tenants=identity_env
    t=jwt.encode({"scope":"mission-control:operator"},"attacker-secret-long-enough-to-avoid-warning-123",algorithm="HS256",headers={"kid":"rotation-key-1","typ":"at+jwt"})
    assert not verify_operator_access_token(t,tenant="garcar",config=load_oidc_config(tenants))


def test_token_validity_max_15_minutes(identity_env):
    private,_,tenants=identity_env
    c=load_oidc_config(tenants)
    now=int(time.time())
    assert not verify_operator_access_token(issue(private,overrides={"iat":now-5,"exp":now+1000}),tenant="garcar",config=c)


def test_operator_revocation_by_subject_allowlist(identity_env,monkeypatch):
    private,_,tenants=identity_env
    token=issue(private)
    assert verify_operator_access_token(token,tenant="garcar",config=load_oidc_config(tenants))
    monkeypatch.setenv("GARCAR_MISSION_OIDC_OPERATORS_JSON",json.dumps({"garcar":["other"],"client-a":["client-only"]}))
    assert not verify_operator_access_token(token,tenant="garcar",config=load_oidc_config(tenants))


def test_reject_duplicated_or_private_signing_keys(identity_env,monkeypatch):
    _,jwk,tenants=identity_env
    monkeypatch.setenv("GARCAR_MISSION_OIDC_JWKS_JSON",json.dumps({"keys":[jwk,{**jwk}]}))
    with pytest.raises(InvalidIdentityConfiguration): load_oidc_config(tenants)
    monkeypatch.setenv("GARCAR_MISSION_OIDC_JWKS_JSON",json.dumps({"keys":[{**jwk,"d":"secret"}]}))
    with pytest.raises(InvalidIdentityConfiguration): load_oidc_config(tenants)
    monkeypatch.setenv("GARCAR_MISSION_OIDC_JWKS_JSON",'{"keys":[],"keys":[]}')
    with pytest.raises(InvalidIdentityConfiguration): load_oidc_config(tenants)


def test_cross_tenant_subject_and_short_rsa_key_rejected(identity_env,monkeypatch):
    private,jwk,tenants=identity_env
    c=load_oidc_config(tenants)
    assert not verify_operator_access_token(issue(private,sub="client-only",tenant="client-a"),tenant="garcar",config=c)
    bad_key=rsa.generate_private_key(public_exponent=65537,key_size=1024).public_key().public_numbers()
    enc=lambda n:base64.urlsafe_b64encode(n.to_bytes((n.bit_length()+7)//8,"big")).rstrip(b"=").decode()
    monkeypatch.setenv("GARCAR_MISSION_OIDC_JWKS_JSON",json.dumps({"keys":[{**jwk,"n":enc(bad_key.n),"e":enc(bad_key.e)}]}))
    with pytest.raises(InvalidIdentityConfiguration): load_oidc_config(tenants)


def test_real_api_operator_oidc_worker_machine_token_and_static_no_fallback(identity_env,tmp_path):
    private,_,_=identity_env
    db=tmp_path/"db.sqlite"
    MissionControl(db).bootstrap()
    with patch.dict(os.environ,{"GARCAR_MISSION_DB_PATH":str(db)}):
        app=FastAPI();app.include_router(router);client=TestClient(app)
        root="/v1/mission-control/tenants/garcar"
        op={"X-Garcar-Tenant":"garcar","Authorization":"Bearer "+issue(private)}
        worker={"X-Garcar-Tenant":"garcar","Authorization":"Bearer "+WORKER}
        static={"X-Garcar-Tenant":"garcar","Authorization":"Bearer " + "x"*48}
        assert client.get("/v1/mission-control/readyz").status_code==200
        from hashlib import sha256
        payload={"idempotency_key":"oidc-mission-0001","objective":"Analyze internal evidence only with operator identity","evidence_sha256":sha256(b"input").hexdigest()}
        res=client.post(root+"/missions",json=payload,headers=op)
        assert res.status_code==201,res.text
        assert client.post(root+"/missions",json=payload,headers=worker).status_code==401
        assert client.post(root+"/missions",json=payload,headers=static).status_code==401
        assert client.get(root+"/missions/"+res.json()["mission_id"],headers=op).status_code==200
        assert client.get("/v1/mission-control/tenants/client-a/missions/"+res.json()["mission_id"],headers=op).status_code==404


def test_bad_oidc_configuration_blocks_api(identity_env,monkeypatch,tmp_path):
    path=tmp_path/"db.sqlite";MissionControl(path).bootstrap()
    monkeypatch.setenv("GARCAR_MISSION_DB_PATH",str(path))
    monkeypatch.setenv("GARCAR_MISSION_OIDC_ISSUER","http://insecure.example.invalid")
    app=FastAPI();app.include_router(router);client=TestClient(app)
    assert client.get("/v1/mission-control/readyz").status_code==503
    assert client.get("/v1/mission-control/tenants/garcar/runtime",headers={"Authorization":"Bearer broken","X-Garcar-Tenant":"garcar"}).status_code==503


def test_tenant_emergency_stop_needs_additional_admin_scope(identity_env,tmp_path,monkeypatch):
    private,_,_=identity_env
    db=tmp_path/"ledger.sqlite";MissionControl(db).bootstrap()
    monkeypatch.setenv("GARCAR_MISSION_DB_PATH",str(db))
    # Create an eligible tenant runtime record without taking any external action.
    MissionControl(db).create_mission(tenant="garcar",idempotency_key="role-test-mission-01",
        objective="Internal audit of operator emergency policy scope",evidence_sha256="a"*64)
    app=FastAPI();app.include_router(router);client=TestClient(app)
    url="/v1/mission-control/tenants/garcar/runtime/suspend"
    def headers(scope):
        return {"X-Garcar-Tenant":"garcar", "Authorization":"Bearer "+issue(private,scope=scope)}
    body={"reason":"Authorized local tenant suspension test"}
    assert client.post(url,headers=headers("mission-control:operator"),json=body).status_code==401
    result=client.post(url,headers=headers("mission-control:operator mission-control:tenant-admin"),json=body)
    assert result.status_code==200,result.text
    assert result.json()["execution_suspended"] is True
    # The worker token cannot resume a suspended tenant.
    worker_headers={"X-Garcar-Tenant":"garcar", "Authorization":"Bearer "+WORKER}
    assert client.post(url.replace("suspend","resume"),headers=worker_headers,json=body).status_code==401
