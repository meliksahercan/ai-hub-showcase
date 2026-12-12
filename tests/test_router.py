import json

import pytest

from gateway.router import (
    AllProvidersFailed,
    Limits,
    ProviderSpec,
    ProviderTimeout,
    QuotaConfig,
    QuotaStore,
    RateLimited,
    Router,
    SchemaError,
    load_providers,
    load_quotas,
)

MSG = [{"role": "user", "content": "merhaba"}]


class Clock:
    def __init__(self, t=1_800_000_000.0):
        self.t = t

    def __call__(self):
        return self.t


def specs():
    return {
        "free": [
            ProviderSpec("free", "a/free1", "free"),
            ProviderSpec("free", "b/free2", "free"),
        ],
        "cheap": [ProviderSpec("cheap", "c/cheap1", "paid")],
        "orchestrator": [ProviderSpec("orchestrator", "d/orch", "paid")],
    }


def quotas(**limits):
    return QuotaConfig(limits=limits, escalation={"free": "cheap", "cheap": "orchestrator"})


def make(tmp_path, call, q=None, clock=None):
    return Router(
        specs(),
        q or quotas(),
        call,
        state_path=tmp_path / "q.json",
        clock=clock or Clock(),
    )


def test_fake_429_moves_to_next_provider(tmp_path):
    seen = []

    def call(spec, messages):
        seen.append(spec.model)
        if spec.model == "a/free1":
            raise RateLimited()
        return "ok"

    res = make(tmp_path, call).complete("free", "public", MSG)
    assert seen == ["a/free1", "b/free2"]
    assert res.provider.model == "b/free2"


def test_timeout_and_schema_error_move_on(tmp_path):
    def call(spec, messages):
        if spec.model == "a/free1":
            raise TimeoutError
        if spec.model == "b/free2":
            raise ProviderTimeout()
        return {"x": 1}

    res = make(tmp_path, call).complete("free", "public", MSG)
    assert res.provider.model == "c/cheap1"

    def bad_schema(resp):
        raise ValueError("bad")

    def call2(spec, messages):
        return "r"

    with pytest.raises(AllProvidersFailed) as ei:
        make(tmp_path, call2).complete("free", "public", MSG, validate=bad_schema)
    assert "SchemaError" in str(ei.value)
    assert issubclass(SchemaError, Exception)


def test_escalates_to_upper_tier_when_tier_exhausted(tmp_path):
    def call(spec, messages):
        if spec.role == "free":
            raise RateLimited()
        return "ok"

    res = make(tmp_path, call).complete("free", "public", MSG)
    assert res.provider.model == "c/cheap1"


def test_all_fail_raises(tmp_path):
    def call(spec, messages):
        raise RateLimited()

    with pytest.raises(AllProvidersFailed):
        make(tmp_path, call).complete("free", "public", MSG)


def test_quota_full_is_skipped(tmp_path):
    calls = []

    def call(spec, messages):
        calls.append(spec.model)
        return "ok"

    r = make(tmp_path, call, quotas(**{"a/free1": Limits(per_minute=2)}))
    for _ in range(2):
        assert r.complete("free", "public", MSG).provider.model == "a/free1"
    res = r.complete("free", "public", MSG)
    assert res.provider.model == "b/free2"
    assert ("a/free1", "quota") in res.attempts
    assert calls.count("a/free1") == 2


def test_minute_window_resets_and_day_limit(tmp_path):
    clock = Clock()
    lim = {"a/free1": Limits(per_minute=1, per_day=2)}
    store = QuotaStore(lim, tmp_path / "s.json", clock)
    store.record("a/free1")
    assert not store.available("a/free1")
    clock.t += 61
    assert store.available("a/free1")
    store.record("a/free1")
    clock.t += 61
    assert not store.available("a/free1")  # gunluk 2 doldu
    clock.t += 86400
    assert store.available("a/free1")


def test_counters_persist_across_restart(tmp_path):
    clock = Clock()
    lim = {"a/free1": Limits(per_minute=2)}
    path = tmp_path / "state" / "q.json"
    s1 = QuotaStore(lim, path, clock)
    s1.record("a/free1")
    s1.record("a/free1")
    s2 = QuotaStore(lim, path, clock)
    assert not s2.available("a/free1")
    assert json.loads(path.read_text())["a/free1"]["minute_count"] == 2
    assert not list(path.parent.glob("*.tmp"))


def test_corrupt_state_starts_fresh(tmp_path):
    p = tmp_path / "q.json"
    p.write_text("{not json")
    assert QuotaStore({}, p, Clock()).available("x")


def test_shipped_config_and_quotas_load():
    providers = load_providers()
    q = load_quotas()
    assert [s.model for s in providers["free"]][0] == "gemini/gemini-3.5-flash-lite"
    assert q.limits["gemini/gemini-3.5-flash-lite"] == Limits(10, 500)
    assert q.limits["nvidia_nim/nvidia/nemotron-3-ultra-550b-a55b"].per_minute == 40
    assert q.limits["openrouter/nvidia/nemotron-3-ultra-550b-a55b:free"] == Limits(20, 50)
    assert "free" not in q.escalation  # ucretsiz -> ucretli otomatik kayma varsayilan KAPALI
    assert {s.kind for s in providers["free"]} == {"free"}
    assert {s.kind for s in providers["orchestrator"]} == {"paid"}


def _quota_file(tmp_path):
    f = tmp_path / "q.yaml"
    f.write_text(
        "providers:\n  a: {per_minute: 10, per_day: 500}\n  b: {per_minute: null}\n"
        "  c: {per_minute: 2, per_day: 1}\n",
        encoding="utf-8",
    )
    return f


def test_quota_share_default_unchanged(tmp_path, monkeypatch):
    from gateway.router import load_quotas

    monkeypatch.delenv("HUB_QUOTA_SHARE", raising=False)
    lim = load_quotas(_quota_file(tmp_path)).limits
    assert (lim["a"].per_minute, lim["a"].per_day) == (10, 500)


def test_quota_share_divides_and_keeps_null(tmp_path, monkeypatch):
    from gateway.router import load_quotas

    monkeypatch.setenv("HUB_QUOTA_SHARE", "3")
    lim = load_quotas(_quota_file(tmp_path)).limits
    assert (lim["a"].per_minute, lim["a"].per_day) == (10, 166)  # dakika bolunmez
    assert lim["b"].per_minute is None and lim["b"].per_day is None
    assert (lim["c"].per_minute, lim["c"].per_day) == (2, 1)


def test_quota_share_invalid_warns_and_uses_one(tmp_path, monkeypatch, caplog):
    from gateway.router import load_quotas

    for bad in ("0", "-2", "abc"):
        caplog.clear()
        monkeypatch.setenv("HUB_QUOTA_SHARE", bad)
        with caplog.at_level("WARNING"):
            lim = load_quotas(_quota_file(tmp_path)).limits
        assert lim["a"].per_minute == 10
        assert "HUB_QUOTA_SHARE" in caplog.text
