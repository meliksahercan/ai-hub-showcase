"""Kota farkindali yonlendirici (PLAN 1.3) ve veri kapisi (PLAN 1.4).

Saglayici cagrisi enjekte edilir (``call``); bu modul litellm'e bagimli degildir.
Kural: 429 / zaman asimi / sema hatasi -> ayni katmanda siradaki saglayici -> ust katman.
Mesaj icerigi hicbir log satirina ya da hata mesajina yazilmaz.
"""

from __future__ import annotations

import json
import logging
import os
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import yaml

log = logging.getLogger(__name__)

HERE = Path(__file__).resolve().parent
# Depo kokune sabit: calisma dizininden bagimsiz (aksi halde sayac her cwd'de sifirlanir).
DEFAULT_STATE_PATH = HERE.parent / ".state" / "quota.json"


# --- hatalar -----------------------------------------------------------------------------


class ProviderError(Exception):
    """Saglayici kaynakli, bir sonraki adaya gecmeyi tetikleyen hata."""


class RateLimited(ProviderError):
    """HTTP 429."""


class ProviderTimeout(ProviderError):
    """Zaman asimi."""


class ProviderUnavailable(ProviderError):
    """Baglanti kurulamadi / 5xx: saglayici (veya ozel dugum) su an ulasilamaz."""


class SchemaError(ProviderError):
    """Yanit semaya uymuyor."""


class InfraUnavailable(RuntimeError):
    """Altyapi hazir degil (ornegin litellm kurulu degil). Saglayici hatasi DEGILDIR:
    siradaki adaya gecmek cozmez, gorev deneme hakki tuketmemelidir."""


# Sonuc adlari: "ortam hazir degil" anlamina gelenler (model/sema hatasi degil).
INFRA_RESULTS = frozenset({"ProviderUnavailable", "ProviderTimeout", "RateLimited", "quota"})


class AllProvidersFailed(Exception):
    """Hicbir aday (yukseltme dahil) basarili olmadi."""

    def __init__(self, message: str, attempts: tuple[tuple[str, str], ...] = ()) -> None:
        super().__init__(message)
        self.attempts = attempts

    @property
    def infra_only(self) -> bool:
        """Tum denemeler ortam kaynakliysa (baglanti/zaman asimi/kota) True."""
        return bool(self.attempts) and all(r in INFRA_RESULTS for _, r in self.attempts)


# --- saglayici tanimi ----------------------------------------------------------------------


@dataclass(frozen=True)
class ProviderSpec:
    role: str  # takma ad
    model: str  # config.yaml'daki litellm model dizgisi (kota anahtari)
    kind: str  # "free" | "paid" | "private"
    api_base: str | None = None  # yalniz private (Ollama adresi); 1.10


# Rol -> saglayici turu. Bilinmeyen rol reddedilir (fail-closed).
# embed: ucretsiz anahtar ustunden gider, egitimde kullanilmama garantisi yok -> "free".
ROLE_KIND: dict[str, str] = {
    "free": "free",
    "embed": "free",
    "cheap": "paid",
    "coder": "paid",
    "verifier": "free",  # fail-closed: Gemini ucretli katman dogrulanana kadar
    "orchestrator": "paid",
    "private": "private",
}


def load_providers(
    config_path: str | Path = HERE / "config.yaml",
) -> dict[str, list[ProviderSpec]]:
    """config.yaml model_list'ini rol -> sirali saglayici listesine cevir."""
    data = yaml.safe_load(Path(config_path).read_text(encoding="utf-8")) or {}
    out: dict[str, list[ProviderSpec]] = {}
    for entry in data.get("model_list", []):
        role = entry["model_name"]
        kind = ROLE_KIND.get(role, "unknown")
        out.setdefault(role, []).append(
            ProviderSpec(role=role, model=entry["litellm_params"]["model"], kind=kind)
        )
    return out


@dataclass(frozen=True)
class Limits:
    per_minute: int | None = None
    per_day: int | None = None


@dataclass(frozen=True)
class QuotaConfig:
    limits: dict[str, Limits] = field(default_factory=dict)
    escalation: dict[str, str] = field(default_factory=dict)


def quota_share(env: dict[str, str] | None = None) -> int:
    """`HUB_QUOTA_SHARE` (pozitif tamsayi); yoksa/gecersizse 1. Gecersizse uyari yazar."""
    raw = (os.environ if env is None else env).get("HUB_QUOTA_SHARE")
    if raw is None or raw.strip() == "":
        return 1
    try:
        value = int(raw.strip())
    except ValueError:
        value = 0
    if value < 1:
        log.warning("HUB_QUOTA_SHARE gecersiz (pozitif tamsayi olmali), 1 kullaniliyor")
        return 1
    return value


def _divide(limit: int | None, share: int) -> int | None:
    if limit is None or share <= 1:
        return limit
    return max(1, limit // share)


def load_quotas(path: str | Path = HERE / "quotas.yaml") -> QuotaConfig:
    data = yaml.safe_load(Path(path).read_text(encoding="utf-8")) or {}
    share = quota_share()
    limits = {
        k: Limits(
            # dakika siniri BOLUNMEZ: yonlendirici beklemez, bolmek cagrilari dusurur
            #; asilirsa saglayici 429 verir.
            per_minute=(v or {}).get("per_minute"),
            per_day=_divide((v or {}).get("per_day"), share),
        )
        for k, v in (data.get("providers") or {}).items()
    }
    return QuotaConfig(limits=limits, escalation=dict(data.get("escalation") or {}))


# --- kalici sayaclar -----------------------------------------------------------------------


class QuotaStore:
    """Dakika/gun sayaclari; her degisiklikte atomik olarak diske yazilir."""

    def __init__(
        self,
        limits: dict[str, Limits],
        path: str | Path = DEFAULT_STATE_PATH,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.limits = limits
        self.path = Path(path)
        self.clock = clock
        self._state: dict[str, dict[str, Any]] = self._load()

    def _load(self) -> dict[str, dict[str, Any]]:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
        except FileNotFoundError:
            pass
        except (OSError, ValueError):
            log.warning("kota durum dosyasi okunamadi; sifirdan baslaniyor")
        return {}

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_name(self.path.name + ".tmp")
        tmp.write_text(json.dumps(self._state, sort_keys=True), encoding="utf-8")
        os.replace(tmp, self.path)

    def _buckets(self) -> tuple[int, str]:
        now = self.clock()
        return int(now // 60), datetime.fromtimestamp(now, UTC).strftime("%Y-%m-%d")

    def _current(self, key: str) -> tuple[int, int]:
        minute, day = self._buckets()
        st = self._state.get(key, {})
        m = st.get("minute_count", 0) if st.get("minute") == minute else 0
        d = st.get("day_count", 0) if st.get("day") == day else 0
        return m, d

    def available(self, key: str) -> bool:
        lim = self.limits.get(key)
        if lim is None:
            return True
        m, d = self._current(key)
        if lim.per_minute is not None and m >= lim.per_minute:
            return False
        return not (lim.per_day is not None and d >= lim.per_day)

    def record(self, key: str) -> None:
        minute, day = self._buckets()
        m, d = self._current(key)
        self._state[key] = {
            "minute": minute,
            "minute_count": m + 1,
            "day": day,
            "day_count": d + 1,
        }
        self._save()


# --- veri kapisi (PLAN 1.4) --------------------------------------------------------------------

# TEK kural noktasi: veri sinifi -> izinli saglayici turleri.
# personal: yalniz private (bulut = free/paid asla). profile_lite: ucretli + private.
_ALLOWED_KINDS: dict[str, frozenset[str]] = {
    "public": frozenset({"free", "paid", "private"}),
    "profile_lite": frozenset({"paid", "private"}),
    "personal": frozenset({"private"}),
}


def personal_cloud_enabled(env: Any = None) -> bool:
    """GECICI gevsetme (istege bagli): HUB_PERSONAL_CLOUD=1 ise `personal` ucretli katmana
    (egitimde kullanilmayan) gidebilir. Varsayilan KAPALI. Ucretsiz havuza ASLA."""
    e = os.environ if env is None else env
    return str(e.get("HUB_PERSONAL_CLOUD", "")).strip() == "1"


_PERSONAL_RELAXED_KINDS = frozenset({"paid", "private"})  # free HARIC


class DataClassError(ValueError):
    """data_class eksik veya gecersiz."""


class DataGateViolation(Exception):
    """Istenen rol/saglayici bu veri sinifi icin yasak."""


class NoPrivateNode(Exception):
    """Canli ozel dugum yok (1.5/1.10 bunu Deferred'e cevirir)."""


def validate_data_class(data_class: object) -> str:
    if not isinstance(data_class, str) or data_class not in _ALLOWED_KINDS:
        raise DataClassError("data_class zorunlu: public | profile_lite | personal")
    return data_class


def gate_allows(data_class: str, spec: ProviderSpec) -> bool:
    """Fail-closed: bilinmeyen sinif veya tur -> False."""
    allowed = _ALLOWED_KINDS.get(data_class)
    if data_class == "personal" and personal_cloud_enabled():
        allowed = _PERSONAL_RELAXED_KINDS
    return allowed is not None and spec.kind in allowed


def gate_filter(data_class: str, candidates: Sequence[ProviderSpec]) -> list[ProviderSpec]:
    return [c for c in candidates if gate_allows(data_class, c)]


# --- yonlendirici ------------------------------------------------------------------------------

Call = Callable[[ProviderSpec, list[dict[str, Any]]], Any]
PrivateResolver = Callable[[], "ProviderSpec | None"]
BudgetGuardFn = Callable[[], bool]  # True = ucretli katman acik (PLAN 1.7)
# Basarisiz denemeler icin kullanim kaydi; core.usage.UsageLog.record imzasi (icerik yok).
AttemptLogger = Callable[..., Any]


class BudgetExceeded(Exception):
    """Aylik tavan asildi/tanimsiz ve istek ucretli katman gerektiriyor."""


@dataclass(frozen=True)
class RouteResult:
    provider: ProviderSpec
    response: Any
    attempts: tuple[tuple[str, str], ...]  # (model, sonuc)


class Router:
    def __init__(
        self,
        providers: dict[str, list[ProviderSpec]],
        quotas: QuotaConfig,
        call: Call,
        *,
        state_path: str | Path = DEFAULT_STATE_PATH,
        clock: Callable[[], float] = time.time,
        private_resolver: PrivateResolver | None = None,
        budget_guard: BudgetGuardFn | None = None,
        attempt_logger: AttemptLogger | None = None,
    ) -> None:
        self.attempt_logger = attempt_logger
        # Butce ek bir filtredir; veri kapisini (_ALLOWED_KINDS) degistirmez. None = sinirsiz.
        self.budget_guard = budget_guard
        self.providers = providers
        self.escalation = quotas.escalation
        self.call = call
        self.private_resolver = private_resolver or (lambda: None)
        self.store = QuotaStore(quotas.limits, state_path, clock)

    def _candidates(self, role: str) -> list[ProviderSpec]:
        if role == "private":
            spec = self.private_resolver()
            if spec is None:
                raise NoPrivateNode("canli ozel dugum yok")
            return [spec]
        return list(self.providers.get(role, []))

    def _log_failure(self, spec: ProviderSpec, dc: str, outcome: str) -> None:
        """Basarisiz cagriyi kullanim kaydina yaz (yalniz meta veri; icerik yok)."""
        if self.attempt_logger is None:
            return
        try:
            self.attempt_logger(
                role=spec.role,
                model=spec.model,
                kind=spec.kind,
                data_class=dc,
                usage={},
                outcome=outcome,
            )
        except Exception as exc:  # noqa: BLE001 - kayit hatasi yonlendirmeyi durdurmaz
            log.warning("kullanim kaydi yazilamadi: %s", type(exc).__name__)

    def complete(
        self,
        role: str,
        data_class: object,
        messages: list[dict[str, Any]],
        validate: Callable[[Any], None] | None = None,
    ) -> RouteResult:
        dc = validate_data_class(data_class)
        if role not in ROLE_KIND:
            raise DataGateViolation(f"bilinmeyen rol: {role!r}")
        attempts: list[tuple[str, str]] = []
        seen: set[str] = set()
        current: str | None = role
        first = True
        budget_blocked = False
        paid_open = self.budget_guard() if self.budget_guard is not None else True
        while current is not None and current not in seen:
            seen.add(current)
            cands = self._candidates(current)
            allowed = gate_filter(dc, cands)
            if first and cands and not allowed:
                # Istenen rolun kendisi bu sinif icin yasak: sessizce yeniden yonlendirme yok.
                raise DataGateViolation(f"{dc} verisi {current!r} rolune gonderilemez")
            first = False
            for spec in allowed:
                if spec.kind == "paid" and not paid_open:
                    budget_blocked = True
                    attempts.append((spec.model, "budget"))
                    continue
                if not self.store.available(spec.model):
                    attempts.append((spec.model, "quota"))
                    log.info("kota dolu, atlandi: %s", spec.model)
                    continue
                # Savunma: cagridan hemen once kapiyi tekrar dogrula.
                if not gate_allows(dc, spec):
                    raise DataGateViolation("kapi son kontrolde reddetti")
                self.store.record(spec.model)
                try:
                    response = self.call(spec, messages)
                    if validate is not None:
                        try:
                            validate(response)
                        except ProviderError:
                            raise
                        except Exception as exc:
                            raise SchemaError("sema dogrulama basarisiz") from exc
                except ProviderError as exc:
                    attempts.append((spec.model, type(exc).__name__))
                    log.warning("saglayici hatasi: %s %s", spec.model, type(exc).__name__)
                    self._log_failure(spec, dc, type(exc).__name__)
                    continue
                except TimeoutError:
                    attempts.append((spec.model, "ProviderTimeout"))
                    log.warning("saglayici hatasi: %s TimeoutError", spec.model)
                    self._log_failure(spec, dc, "ProviderTimeout")
                    continue
                attempts.append((spec.model, "ok"))
                return RouteResult(spec, response, tuple(attempts))
            current = self.escalation.get(current)
        if budget_blocked:
            raise BudgetExceeded("aylik butce tavani asildi veya tanimsiz; ucretli katman kapali")
        summary = ", ".join(f"{m}={r}" for m, r in attempts) or "aday yok"
        raise AllProvidersFailed(
            f"{role}: hicbir saglayici basarili olmadi ({summary})", tuple(attempts)
        )
