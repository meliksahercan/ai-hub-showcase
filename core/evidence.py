"""Kanit dogrulayici (PLAN 4.5, K8 - kritik).

Her bulgunun ``Evidence.quote`` degeri kaynak sayfa METNINDE birebir bulunmalidir.

Normalizasyon (yalnizca bicimsel farklari siler, kelimeye dokunmaz):
- Unicode NFKC (NBSP, tam genislik karakterler, ligaturler vb.),
- gorunmez karakterler (yumusak tire, sifir genislikli bosluk/birlestirici, BOM) silinir,
- tipografik tirnaklar ``"`` / ``'`` ye, tire/eksi turleri ``-`` ye esitlenir, ``…`` -> ``...``,
- buyuk/kucuk harf farki yok sayilir (casefold),
- her bosluk/satir sonu dizisi tek bosluga daraltilir; bas/son bosluk kirpilir.

Eslesme sinir duyarlidir: alintinin iki ucu sayfada bir kelimeyi ya da sayiyi bolemez
("21 Mart" icinden "1 Mart", "15.000 TL" icinden "5.000 TL" gecmez).

Bunun disinda hicbir esneklik yoktur: bir kelimenin degismesi, eksilmesi, araya kelime
girmesi veya alintinin sayfada hic olmamasi bulguyu eler. Bulanik eslestirme bilerek yoktur.

Jenerik alinti reddi: normalize alinti ``MIN_QUOTE_CHARS`` karakterden kisaysa veya en az
``MIN_QUOTE_WORDS`` harf iceren kelime tasimiyorsa (or. yalnizca sayi/tarih/tutar) elenir.

Alan karari (belgelenmis): ``fields`` icindeki TARIH ve TUTAR degerleri alintida gecmelidir;
gecmiyorsa bulgu "kanitsiz alan" nedeniyle ELENIR (isaretleyip gecirmek yerine). Gerekce: K8
uydurma son tarih/sart riskine karsi konmustur; uydurma tarih/tutar tam da bu risktir ve
alintisi dogru olup alani uydurulmus bir bulgu, alintisi uydurulmus bir bulgu kadar zararlidir.
- Tarih alani: ``date``/``datetime`` degeri veya ``parse_date`` ile cozulen metin. Alintidaki
  tarih ifadeleri ``parse_date`` ile cozulur; ayni gun bulunmalidir (bicim farki serbest).
- Tutar alani: ``int``/``float``/``Decimal`` (bool haric) veya tek sayi + istege bagli para
  birimi iceren metin (``"1.250,50 TL"``). Alintidaki sayilar hem TR (``1.250,50``) hem EN
  (``1,250.50``) okunusuyla cozulur; deger esit olmalidir.
- Diger alanlar (serbest metin, bool, None, liste...) denetlenmez: ozet/sinif niteligindedir.

5.0c: ``verify`` degismedi. Motor (``hub.engine``), ham ifadesi sayfada birebir gecen ama
alintida olmayan tarih/tutar alanini dogrulamadan ONCE bulgudan CIKARIR (deger hicbir yere
yazilmaz, bulgu "kontrol et" etiketi alir). Sayfada da olmayan deger cikarilmaz: ``verify``
bulguyu eskisi gibi eler.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from typing import Any

from core.schemas import Finding, RunReport, parse_date

__all__ = [
    "MIN_QUOTE_CHARS",
    "MIN_QUOTE_WORDS",
    "Rejected",
    "Verified",
    "appears_in",
    "field_in_quote",
    "normalize",
    "record_rejections",
    "verify",
    "verify_all",
]

MIN_QUOTE_CHARS = 20
MIN_QUOTE_WORDS = 3

_INVISIBLE = dict.fromkeys(map(ord, "­​‌‍⁠﻿"))
_TYPO = str.maketrans(
    {
        **dict.fromkeys("‘’‚‛′´`", "'"),
        **dict.fromkeys("“”„‟″«»", '"'),
        **dict.fromkeys("‐‑‒–—―−﹘﹣－", "-"),
        "…": "...",
    }
)
_WS = re.compile(r"\s+")
_ALPHA_WORD = re.compile(r"[^\W\d_]{2,}")
_NUM = re.compile(r"(?<![\d.,])\d+(?:[.,]\d+)*(?![\d])")
_CUR = r"(?:[$€£₺%]|[A-Z]{2,3})"
_AMOUNT_STR = re.compile(rf"(?:{_CUR}\s?)?(\d+(?:[.,]\d+)*)(?:\s?{_CUR})?")
# Tarih ifadeleri tam belirtec olmali: "21 mart" icinden "1 mart", "12026-03-01" icinden
# "2026-03-01" cikmaz (onceki karakter kelime/sayi parcasi olamaz; sonrasi sayiyla surmez).
_DB, _DE = r"(?<![\w.,/-])", r"(?![\w]|[.,/-]\d)"
_DATE_PATTERNS = [
    re.compile(_DB + p + _DE)
    for p in (
        r"\d{4}-\d{1,2}-\d{1,2}",
        r"\d{1,2}\.\d{1,2}\.\d{4}",
        r"\d{1,2}/\d{1,2}/\d{4}",
        r"\d{1,2}\s+[^\W\d_]+\.?,?\s+\d{4}",
        r"[^\W\d_]+\.?\s+\d{1,2}(?:st|nd|rd|th)?,?\s+\d{4}",
    )
]


@dataclass(frozen=True)
class Verified:
    finding: Finding
    checked_fields: tuple[str, ...] = ()


@dataclass(frozen=True)
class Rejected:
    finding: Finding
    reason: str
    code: str  # no_page | generic_quote | quote_not_found | unsupported_field


def normalize(text: str) -> str:
    """Bicimsel farklari siler; kelime icerigine dokunmaz."""
    s = unicodedata.normalize("NFKC", text).translate(_INVISIBLE).translate(_TYPO)
    return _WS.sub(" ", s.casefold()).strip()


def _generic_reason(nq: str) -> str | None:
    if len(nq) < MIN_QUOTE_CHARS:
        return f"alinti cok kisa ({len(nq)} < {MIN_QUOTE_CHARS} karakter)"
    if len(_ALPHA_WORD.findall(nq)) < MIN_QUOTE_WORDS:
        return f"alinti jenerik (en az {MIN_QUOTE_WORDS} harfli kelime yok; yalnizca sayi?)"
    return None


def _as_date(value: Any) -> date | None:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        return parse_date(value)
    return None


def _num_readings(token: str) -> set[Decimal]:
    """Bir sayi dizgisinin TR ve EN okunuslari (binlik/ondalik ayiraci belirsizligi)."""
    out: set[Decimal] = set()
    for thousands, decimal_sep in ((".", ","), (",", ".")):
        parts = token.split(decimal_sep)
        if len(parts) > 2:
            continue
        int_part = parts[0]
        groups = int_part.split(thousands)
        if len(groups) > 1 and not all(len(g) == 3 for g in groups[1:]):
            continue
        s = "".join(groups) + ("." + parts[1] if len(parts) == 2 else "")
        try:
            out.add(Decimal(s))
        except InvalidOperation:
            continue
    return out


def _as_amount(value: Any) -> set[Decimal] | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int | float | Decimal):
        try:
            return {Decimal(str(value))}
        except InvalidOperation:
            return None
    if isinstance(value, str) and (m := _AMOUNT_STR.fullmatch(value.strip())):
        return _num_readings(m[1]) or None
    return None


def _quote_dates(nq: str) -> set[date]:
    found: set[date] = set()
    for pat in _DATE_PATTERNS:
        for m in pat.finditer(nq):
            if d := parse_date(m[0]):
                found.add(d)
    return found


def _quote_amounts(nq: str) -> set[Decimal]:
    out: set[Decimal] = set()
    for m in _NUM.finditer(nq):
        out |= _num_readings(m[0])
    return out


def _check_fields(fields: Mapping[str, Any], nq: str) -> tuple[tuple[str, ...], str | None]:
    checked: list[str] = []
    q_dates: set[date] | None = None
    q_amounts: set[Decimal] | None = None
    for key, value in fields.items():
        if (d := _as_date(value)) is not None:
            q_dates = _quote_dates(nq) if q_dates is None else q_dates
            if d not in q_dates:
                return tuple(checked), f"kanitsiz alan: {key}={d.isoformat()} alintida yok"
            checked.append(key)
        elif (amounts := _as_amount(value)) is not None:
            q_amounts = _quote_amounts(nq) if q_amounts is None else q_amounts
            if not amounts & q_amounts:
                return tuple(checked), f"kanitsiz alan: {key}={value!r} alintida yok"
            checked.append(key)
    return tuple(checked), None


def field_in_quote(key: str, value: Any, quote: str) -> bool:
    """``verify``in alan denetimi, tek alan icin: tarih/tutar degeri alintida var mi?
    Tarih/tutar olmayan deger denetlenmez (``True``)."""
    return _check_fields({key: value}, normalize(quote))[1] is None


def appears_in(text: str | None, page_text: str) -> bool:
    """Ham ifade sayfa metninde birebir (ayni normalizasyon ve sinir kurali) geciyor mu?"""
    needle = normalize(text or "")
    return bool(needle) and _find_bounded(needle, normalize(page_text))


def _cuts_token(left: str, right: str, left2: str, right2: str) -> bool:
    """``left|right`` siniri bir kelimeyi ya da sayiyi bolur mu? ``left2``: ``left``in
    solundaki, ``right2``: ``right``in sagindaki karakter (yoksa bos)."""
    if left.isalnum() and right.isalnum():
        return True
    # sayi ayiraclarla surer: "15.|000", "15|.000"
    if right.isdigit() and left in ".," and left2.isdigit():
        return True
    return left.isdigit() and right in ".," and right2.isdigit()


def _find_bounded(nq: str, npage: str) -> bool:
    """Alinti sayfada iki ucu da kelime/sayi sinirinda olacak sekilde geciyor mu?
    "21 Mart" icinde "1 Mart", "15.000 TL" icinde "5.000 TL" GECMEZ."""
    start = npage.find(nq)
    while start != -1:
        end = start + len(nq)
        before = npage[start - 1] if start else ""
        before2 = npage[start - 2] if start > 1 else ""
        after = npage[end] if end < len(npage) else ""
        after2 = npage[end + 1] if end + 1 < len(npage) else ""
        q1 = nq[1] if len(nq) > 1 else ""
        q2 = nq[-2] if len(nq) > 1 else ""
        cut_left = bool(before) and _cuts_token(before, nq[0], before2, q1)
        cut_right = bool(after) and _cuts_token(nq[-1], after, q2, after2)
        if not (cut_left or cut_right):
            return True
        start = npage.find(nq, start + 1)
    return False


def verify(finding: Finding, page_text: str | None) -> Verified | Rejected:
    """Tek bulguyu kaynak sayfa metnine karsi dogrular."""
    if not page_text or not page_text.strip():
        return Rejected(finding, "kaynak sayfa metni yok", "no_page")
    nq = normalize(finding.evidence.quote)
    if reason := _generic_reason(nq):
        return Rejected(finding, reason, "generic_quote")
    if not _find_bounded(nq, normalize(page_text)):
        return Rejected(finding, "alinti kaynak sayfada birebir bulunamadi", "quote_not_found")
    checked, reason = _check_fields(finding.fields, nq)
    if reason:
        return Rejected(finding, reason, "unsupported_field")
    return Verified(finding, checked)


def verify_all(
    findings: Iterable[Finding], pages: Mapping[str, str]
) -> tuple[list[Finding], list[Rejected]]:
    """Toplu dogrulama. ``pages``: ``source_url -> sayfa metni``. Doner: (kabul, elenen)."""
    accepted: list[Finding] = []
    rejected: list[Rejected] = []
    for f in findings:
        url = f.evidence.source_url
        page = pages.get(url)
        if page is None:
            page = pages.get(url.rstrip("/")) or pages.get(url.rstrip("/") + "/")
        res = verify(f, page)
        if isinstance(res, Verified):
            accepted.append(f)
        else:
            rejected.append(res)
    return accepted, rejected


def record_rejections(report: RunReport, rejected: Iterable[Rejected]) -> RunReport:
    """Elenenleri ``RunReport``a isler: sayac + nedenli satir (``errors`` listesine)."""
    items = list(rejected)
    report.rejected_no_evidence += len(items)
    report.errors.extend(
        f"evidence_rejected[{r.code}] {r.finding.id} ({r.finding.evidence.source_url}): {r.reason}"
        for r in items
    )
    return report
