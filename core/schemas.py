"""Hub sema katmani (PLAN 4.1): Evidence, Finding, ModuleConfig, RunReport.

Tarih/tutar kodda islenir (K9): ``parse_date`` belirsiz metinde None doner, tahmin etmez.
"""

from __future__ import annotations

import re
from datetime import date, datetime
from enum import StrEnum
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

__all__ = [
    "AttachmentsConfig",
    "DropReason",
    "DroppedItem",
    "EducationRule",
    "Eligibility",
    "Evidence",
    "Finding",
    "ModuleConfig",
    "RunReport",
    "SourceHealth",
    "SourcePolicy",
    "parse_date",
]

DataClass = Literal["public", "profile_lite", "personal"]
Status = Literal["new", "updated", "dismissed"]

_MONTHS = {
    "ocak": 1, "subat": 2, "şubat": 2, "mart": 3, "nisan": 4, "mayis": 5, "mayıs": 5,
    "haziran": 6, "temmuz": 7, "agustos": 8, "ağustos": 8, "eylul": 9, "eylül": 9,
    "ekim": 10, "kasim": 11, "kasım": 11, "aralik": 12, "aralık": 12,
    "january": 1, "february": 2, "march": 3, "april": 4, "may": 5, "june": 6,
    "july": 7, "august": 8, "september": 9, "october": 10, "november": 11, "december": 12,
    "jan": 1, "feb": 2, "mar": 3, "apr": 4, "jun": 6, "jul": 7, "aug": 8,
    "sep": 9, "sept": 9, "oct": 10, "nov": 11, "dec": 12,
}  # fmt: skip


def _mk(y: int, m: int, d: int) -> date | None:
    try:
        return date(y, m, d)
    except ValueError:
        return None


def parse_date(text: str | None) -> date | None:
    """Metinden tarih ayristirir; belirsiz/gecersizse None (K9).

    Desteklenen: ISO ``2026-03-15``; ``15.03.2026`` (GG.AA.YYYY); ``15/03/2026`` (iki parca da
    <=12 ve farkliysa GG/AA mi AA/GG mi belirsiz -> None); ``15 Mart 2026``; ``March 15, 2026``.
    Yilsiz veya iki haneli yil reddedilir.
    """
    if not text or not isinstance(text, str):
        return None
    s = text.strip().replace("İ", "i").lower()  # "EKİM".lower() ay adini bozar
    if m := re.fullmatch(r"(\d{4})-(\d{1,2})-(\d{1,2})(?:[t ].*)?", s):
        return _mk(int(m[1]), int(m[2]), int(m[3]))
    if m := re.fullmatch(r"(\d{1,2})\.(\d{1,2})\.(\d{4})", s):
        return _mk(int(m[3]), int(m[2]), int(m[1]))
    if m := re.fullmatch(r"(\d{1,2})/(\d{1,2})/(\d{4})", s):
        a, b = int(m[1]), int(m[2])
        if a <= 12 and b <= 12 and a != b:
            return None
        if a > 12 and b > 12:
            return None
        day, mon = (a, b) if a > 12 or a == b else (b, a)
        return _mk(int(m[3]), mon, day)
    if m := re.fullmatch(r"(\d{1,2})\s+([a-zçğıöşü]+)\.?,?\s+(\d{4})", s):
        mon = _MONTHS.get(m[2])
        return _mk(int(m[3]), mon, int(m[1])) if mon else None
    if m := re.fullmatch(r"([a-zçğıöşü]+)\.?\s+(\d{1,2})(?:st|nd|rd|th)?,?\s+(\d{4})", s):
        mon = _MONTHS.get(m[1])
        return _mk(int(m[3]), mon, int(m[2])) if mon else None
    return None


class Evidence(BaseModel):
    model_config = ConfigDict(extra="forbid")

    source_url: str
    quote: str
    retrieved_at: datetime

    @field_validator("source_url", "quote")
    @classmethod
    def _non_blank(cls, v: str) -> str:
        if not v.strip():
            raise ValueError("bos olamaz")
        return v

    @field_validator("source_url")
    @classmethod
    def _http(cls, v: str) -> str:
        if not re.match(r"https?://\S+$", v.strip(), re.I):
            raise ValueError("source_url http(s) olmali")
        return v.strip()


class Finding(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str = Field(min_length=1)
    module: str = Field(min_length=1)
    kind: str = Field(min_length=1)
    title: str = Field(min_length=1)
    fields: dict[str, Any] = Field(default_factory=dict)
    evidence: Evidence
    score: float | None = None
    status: Status = "new"
    pending_private: bool = False


class EducationRule(BaseModel):
    """Egitim duzeyi ve katilimci olcutu (5.0b). Varsayilan kullanici profili lisans duzeyidir.

    Lise/ortaokul/ilkokul/K-12 her zaman KESIN uyumsuzdur. ``advanced``: yuksek lisans/doktora/
    yeni mezun arayan ilan icin karar (``pass``: uygun say; ``maybe``: "kontrol et").
    ``student``: ogrenci olarak katilabilmeyi ara (yalniz profesyonel/calisan -> kesin uyumsuz).
    """

    model_config = ConfigDict(extra="forbid")

    advanced: Literal["pass", "maybe"] = "maybe"
    student: bool = False


class Eligibility(BaseModel):
    """Isteyen modul icin uygunluk olcutleri (5.0). Karsilastirma kodla yapilir (K9).

    ``scope``: modulun kabul ettigi ilan bolgesi (turkiye | yurtdisi | hepsi). ``locations``
    yalniz Turkiye ilanlarina uygulanir; yurt disi ilanlarda konum filtresi yoktur.
    """

    model_config = ConfigDict(extra="forbid")

    class_year: int | None = Field(default=None, ge=1, le=8)
    locations: list[str] = Field(default_factory=list)
    departments: list[str] = Field(default_factory=list)
    scope: Literal["turkiye", "yurtdisi", "hepsi"] = "hepsi"
    education: EducationRule | None = None
    # True: "yalniz X ulkesi ikamet/vatandaslari" sarti Turkiye disinda ise kesin uyumsuz.
    residence_open: bool = False

    @field_validator("locations", "departments")
    @classmethod
    def _items(cls, v: list[str]) -> list[str]:
        if any(not isinstance(x, str) or not x.strip() for x in v):
            raise ValueError("bos olmayan metin listesi olmali")
        return v


class AttachmentsConfig(BaseModel):
    """HTML kaynaklardaki PDF/XLSX eklerini takip et (5.8b). Giris/oturum yok."""

    model_config = ConfigDict(extra="forbid")

    follow: list[Literal["pdf", "xlsx"]] = Field(
        default_factory=lambda: ["pdf", "xlsx"], min_length=1
    )
    same_host: bool = True
    max_per_page: int = Field(default=5, ge=1, le=20)
    max_bytes: int = Field(default=5_000_000, gt=0, le=25_000_000)


class SourcePolicy(BaseModel):
    """Kaynaga ozgu ayar (5.2c). Anahtar: alan adi (alt alan adlari dahil) ya da kaynak URL'si.

    ``local_only``: sayfa metni YALNIZ ``private`` role gider (bulut/ucretsiz havuz ASLA), kuyruga
    ve diske yazilmaz; nota yalniz baslik, sirket, son tarih, baglanti ve kisa alinti yazilir.
    """

    model_config = ConfigDict(extra="forbid")

    local_only: bool = False
    min_interval_hours: float = Field(default=0, ge=0, le=24 * 31)
    store: Literal["full", "minimal"] | None = None
    # auto: duz sayfa/JSON/RSS; links: HTML kartlari (``item_link``); jsonld_events: schema.org
    # Event kayitlari; sitemap: ``item_link`` ile eslesen <loc> adresleri.
    parse: Literal["auto", "links", "jsonld_events", "sitemap"] = "auto"
    item_link: str | None = None
    include: str | None = None  # liste ogesi bu regex'e uymuyorsa alinmaz (limitten ONCE)
    prefer: str | None = None  # uyan ogeler listede one alinir (or. staj)
    follow: bool = False  # secilen ogenin detay sayfasini da getir

    @field_validator("item_link", "include", "prefer")
    @classmethod
    def _regex(cls, v: str | None) -> str | None:
        if v is not None:
            try:
                re.compile(v)
            except re.error as exc:
                raise ValueError(f"gecersiz regex: {exc}") from None
        return v

    @model_validator(mode="after")
    def _consistent(self) -> SourcePolicy:
        if self.local_only and (self.follow or self.store == "full"):
            raise ValueError("local_only: follow ve store: full yasak")
        if self.parse in ("links", "sitemap") and not self.item_link:
            raise ValueError(f"parse: {self.parse} icin item_link zorunlu")
        return self

    @property
    def minimal(self) -> bool:
        return self.local_only or self.store == "minimal"


class ModuleConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1)
    schedule: str = Field(min_length=1)
    sources: list[str] = Field(min_length=1)
    skill: str = Field(min_length=1)
    data_class: DataClass = "public"
    max_items_per_run: int = Field(default=50, gt=0)
    # 5.0c: sayfa basina aday siniri; None: max_items_per_run. Her durumda onu asamaz.
    max_items_per_page: int | None = Field(default=None, gt=0)
    max_cost_usd: float = Field(default=0.5, ge=0)
    min_interval_seconds: float = Field(default=2.0, ge=0)
    eligibility: Eligibility | None = None
    attachments: AttachmentsConfig | None = None  # 5.8b: PDF/XLSX ek takibi (yoksa kapali)
    # Liste ogeleri icin baslik on filtresi (regex, buyuk/kucuk harf duyarsiz): ogenin basligi ya
    # da "Type:" satiri uymuyorsa ADIL PAYDAN ONCE elenir (model cagrilmaz); neden raporlanir.
    title_include: str | None = None
    scoring: dict[str, float] = Field(default_factory=dict)  # olcut: agirlik (4.7)
    source_policy: dict[str, SourcePolicy] = Field(default_factory=dict)  # 5.2c

    @field_validator("title_include")
    @classmethod
    def _title_regex(cls, v: str | None) -> str | None:
        if v is not None:
            try:
                re.compile(v)
            except re.error as exc:
                raise ValueError(f"gecersiz regex: {exc}") from None
        return v


class DropReason(StrEnum):
    """Elenme nedenleri (kapali kume): sessiz dusus yok."""

    KANIT_YOK = "kanit_yok"  # K8: alinti kaynakta bulunmadi
    UYGUNLUK_UYUMSUZ = "uygunluk_uyumsuz"  # eligibility kesin fail
    KOPYA = "kopya"  # ayni alinti ya da kasada ayni icerikle var
    LIMIT_DISI = "limit_disi"  # max_items_per_run / sayfa basi aday siniri
    ALAKASIZ = "alakasiz"  # siniflandirici ilgisiz buldu
    BOS_SAYFA = "bos_sayfa"  # sayfadan metin cikmadi
    BASLIK_YOK = "baslik_yok"
    MODEL_ATLANDI = "model_atlandi"  # model hata/butce/ertelendi: sayfa islenmedi
    YAZMA_HATASI = "yazma_hatasi"
    SURESI_GECMIS = "suresi_gecmis"  # son basvuru tarihi gecmis (K9)


class SourceHealth(BaseModel):
    """Kaynak basina saglik kaydi. Icerik/metin yok: yalniz tur adi ve sayac."""

    model_config = ConfigDict(extra="forbid")

    url: str
    status: Literal["ok", "hata", "robots_engeli", "atlandi"]
    fetched: int = Field(default=0, ge=0)
    error_type: str | None = None
    duration_ms: int = Field(default=0, ge=0)


class DroppedItem(BaseModel):
    """Elenen kayit. ``level``: ``sayfa`` (sayfa/kaynak duzeyi) ya da ``aday`` (model adayi)."""

    model_config = ConfigDict(extra="forbid")

    url: str
    level: Literal["sayfa", "aday"] = "aday"
    reason: DropReason
    detail: str | None = None  # kisa kod (or. class_year:uyumsuz); sayfa metni yok
    finding_id: str | None = None


class RunReport(BaseModel):
    model_config = ConfigDict(extra="forbid")

    module: str
    started: datetime
    finished: datetime | None = None
    fetched: int = Field(default=0, ge=0)
    extracted: int = Field(default=0, ge=0)
    rejected_no_evidence: int = Field(default=0, ge=0)
    written: int = Field(default=0, ge=0)
    updated: int = Field(default=0, ge=0)  # yazilanlardan degisenler (status: updated)
    unchanged: int = Field(default=0, ge=0)  # kasada ayni icerikle var; atlandi (4.6)
    errors: list[str] = Field(default_factory=list)
    cost_usd: float = Field(default=0.0, ge=0)
    candidates: int = Field(default=0, ge=0)  # modelin dondurdugu aday; = written + aday elenenler
    source_health: list[SourceHealth] = Field(default_factory=list)
    dropped: list[DroppedItem] = Field(default_factory=list)
    # Modul kancalarinin okunabilir listeleri (or. "14 gun icinde biten"): baslik -> satirlar
    sections: dict[str, list[str]] = Field(default_factory=dict)
