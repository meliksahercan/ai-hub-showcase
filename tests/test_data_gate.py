import logging

import pytest

from gateway.router import (
    AllProvidersFailed,
    DataClassError,
    DataGateViolation,
    NoPrivateNode,
    ProviderSpec,
    QuotaConfig,
    RateLimited,
    Router,
    gate_allows,
    load_providers,
)

SECRET = "TC-12345678901-GIZLI-CV-METNI"
MSG = [{"role": "user", "content": SECRET}]
PRIV = ProviderSpec("private", "ollama/local", "private")


def build(tmp_path, call, resolver=None, providers=None):
    return Router(
        providers or load_providers(),
        QuotaConfig(escalation={"free": "cheap", "cheap": "orchestrator"}),
        call,
        state_path=tmp_path / "q.json",
        clock=lambda: 1_800_000_000.0,
        private_resolver=resolver,
    )


def test_missing_or_invalid_data_class_errors(tmp_path):
    called = []
    r = build(tmp_path, lambda s, m: called.append(s))
    for bad in (None, "", "secret", "PERSONAL", 3):
        with pytest.raises(DataClassError):
            r.complete("free", bad, MSG)
    assert called == []


def test_personal_never_reaches_cloud_even_when_all_cloud_429(tmp_path):
    cloud_calls = []

    def call(spec, messages):
        if spec.kind != "private":
            cloud_calls.append(spec.model)
            raise RateLimited()
        raise RateLimited()  # ozel dugum da 429 verse bile yukselme buluta cikmaz

    r = build(tmp_path, call, resolver=lambda: PRIV)
    with pytest.raises(AllProvidersFailed):
        r.complete("private", "personal", MSG)
    assert cloud_calls == []


@pytest.mark.parametrize("role", ["free", "cheap", "coder", "verifier", "orchestrator", "embed"])
def test_personal_to_cloud_role_rejected_without_call(tmp_path, role):
    cloud_calls = []
    r = build(tmp_path, lambda s, m: cloud_calls.append(s), resolver=lambda: PRIV)
    with pytest.raises(DataGateViolation):
        r.complete(role, "personal", MSG)
    assert cloud_calls == []


def test_personal_escalation_path_cannot_leave_private(tmp_path):
    # Yukselme tablosu private'i buluta baglasa bile kapi buluta cikmayi engeller.
    cloud_calls = []

    def call(spec, messages):
        cloud_calls.append(spec.kind)
        raise RateLimited()

    r = Router(
        load_providers(),
        QuotaConfig(escalation={"private": "free", "free": "cheap"}),
        call,
        state_path=tmp_path / "q.json",
        private_resolver=lambda: PRIV,
    )
    with pytest.raises(AllProvidersFailed):
        r.complete("private", "personal", MSG)
    assert cloud_calls == ["private"]


def test_personal_goes_to_private(tmp_path):
    r = build(tmp_path, lambda s, m: "yanit", resolver=lambda: PRIV)
    res = r.complete("private", "personal", MSG)
    assert res.provider.kind == "private"


def test_no_private_node_raises(tmp_path):
    r = build(tmp_path, lambda s, m: "x", resolver=lambda: None)
    with pytest.raises(NoPrivateNode):
        r.complete("private", "personal", MSG)
    with pytest.raises(NoPrivateNode):
        r.complete("private", "public", MSG)


def test_profile_lite_never_hits_free_pool(tmp_path):
    called = []

    def call(spec, messages):
        called.append(spec.kind)
        return "ok"

    r = build(tmp_path, call, resolver=lambda: PRIV)
    with pytest.raises(DataGateViolation):
        r.complete("free", "profile_lite", MSG)
    assert called == []
    assert r.complete("cheap", "profile_lite", MSG).provider.kind == "paid"
    assert r.complete("private", "profile_lite", MSG).provider.kind == "private"


def test_profile_lite_escalation_stays_paid(tmp_path):
    kinds = []

    def call(spec, messages):
        kinds.append(spec.kind)
        raise RateLimited()

    r = build(tmp_path, call)
    with pytest.raises(AllProvidersFailed):
        r.complete("cheap", "profile_lite", MSG)
    assert "free" not in kinds and kinds


def test_public_goes_anywhere(tmp_path):
    r = build(tmp_path, lambda s, m: "ok", resolver=lambda: PRIV)
    for role in ("free", "cheap", "orchestrator", "private"):
        assert r.complete(role, "public", MSG)


def test_fail_closed_unknown_kind_and_unknown_role(tmp_path):
    assert not gate_allows("public", ProviderSpec("x", "m", "unknown"))
    assert not gate_allows("bogus", ProviderSpec("x", "m", "private"))
    r = build(tmp_path, lambda s, m: "ok")
    with pytest.raises(DataGateViolation):
        r.complete("nonexistent", "public", MSG)
    # config'te bilinmeyen rol -> kind "unknown" -> hicbir sinifa gitmez
    odd = {"free": [ProviderSpec("free", "z/z", "unknown")]}
    r2 = build(tmp_path, lambda s, m: "ok", providers=odd)
    with pytest.raises(DataGateViolation):
        r2.complete("free", "public", MSG)


def test_message_content_does_not_leak_into_logs_or_errors(tmp_path, caplog):
    caplog.set_level(logging.DEBUG)

    def call(spec, messages):
        raise RateLimited(f"provider echoed {messages[0]['content']}")

    r = build(tmp_path, call, resolver=lambda: PRIV)
    with pytest.raises(AllProvidersFailed) as ei:
        r.complete("free", "public", MSG)
    assert SECRET not in str(ei.value)
    assert SECRET not in caplog.text
    with pytest.raises(DataGateViolation) as ei2:
        r.complete("free", "personal", MSG)
    assert SECRET not in str(ei2.value)
    assert SECRET not in caplog.text
    assert caplog.text  # log gercekten uretildi
