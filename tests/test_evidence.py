from datetime import UTC, date, datetime

import pytest

from core.evidence import Rejected, Verified, normalize, record_rejections, verify, verify_all
from core.schemas import Evidence, Finding, RunReport

NOW = datetime(2026, 1, 1, tzinfo=UTC)
URL = "https://hibe.example.org/cagri"
PAGE = """Genel Bilgiler
Basvurular 15 Mart 2026 tarihine kadar   cevrim ici sistem uzerinden
yapilmalidir. Proje basina azami destek tutari 1.250.000 TL'dir.
Kurumun “yenilikci” projeleri — oncelikli olarak — degerlendirilir.
"""


def mk(quote, fields=None, fid="f1", url=URL):
    return Finding(
        id=fid,
        module="hibe",
        kind="grant",
        title="t",
        fields=fields or {},
        evidence=Evidence(source_url=url, quote=quote, retrieved_at=NOW),
    )


def test_exact_quote_accepted():
    q = "Basvurular 15 Mart 2026 tarihine kadar"
    assert isinstance(verify(mk(q), PAGE), Verified)


def test_fabricated_quote_rejected():
    r = verify(mk("Basvurular 30 Nisan 2026 tarihine kadar uzatilmistir"), PAGE)
    assert isinstance(r, Rejected) and r.code == "quote_not_found"


def test_case_whitespace_typography_accepted():
    q = "BASVURULAR 15 mart 2026 tarihine kadar cevrim ici\n sistem uzerinden yapilmalidir."
    assert isinstance(verify(mk(q), PAGE), Verified)
    q2 = 'Kurumun "yenilikci" projeleri - oncelikli olarak - degerlendirilir.'
    assert isinstance(verify(mk(q2), PAGE), Verified)
    assert normalize("A \n B­C—D") == "a bc-d"


@pytest.mark.parametrize(
    "q",
    [
        "Basvurular 15 Mart 2026 tarihine kadar cevrim disi sistem uzerinden",  # kelime degisti
        "Basvurular 15 Mart 2026 kadar cevrim ici sistem uzerinden",  # kelime eksik
        "Basvurular 15 Mart 2026 tarihine kadar mutlaka cevrim ici sistem",  # kelime eklendi
    ],
)
def test_changed_word_rejected(q):
    r = verify(mk(q), PAGE)
    assert isinstance(r, Rejected) and r.code == "quote_not_found"


@pytest.mark.parametrize(
    "q", ["15 Mart 2026", "1.250.000", "Genel Bilgiler", "1.250.000 TL 2026 15"]
)
def test_generic_quote_rejected(q):
    r = verify(mk(q), PAGE)
    assert isinstance(r, Rejected) and r.code == "generic_quote"


def test_fields_supported_in_quote():
    q = "Basvurular 15 Mart 2026 tarihine kadar"
    for deadline in (date(2026, 3, 15), "2026-03-15", "15.03.2026"):
        res = verify(mk(q, {"deadline": deadline, "note": "serbest metin"}), PAGE)
        assert isinstance(res, Verified) and res.checked_fields == ("deadline",)
    q2 = "azami destek tutari 1.250.000 TL'dir"
    for amount in (1250000, 1250000.0, "1.250.000 TL", "1,250,000"):
        assert isinstance(verify(mk(q2, {"amount": amount}), PAGE), Verified)


@pytest.mark.parametrize(
    ("q", "fields"),
    [
        ("Basvurular 15 Mart 2026 tarihine kadar", {"deadline": date(2026, 4, 15)}),
        ("Basvurular 15 Mart 2026 tarihine kadar", {"amount": 500000}),
        ("azami destek tutari 1.250.000 TL'dir", {"amount": 1500000}),
    ],
)
def test_unsupported_field_rejected(q, fields):
    r = verify(mk(q, fields), PAGE)
    assert isinstance(r, Rejected) and r.code == "unsupported_field"
    assert "kanitsiz alan" in r.reason


def test_verify_all_and_report():
    good = mk("Basvurular 15 Mart 2026 tarihine kadar", fid="ok")
    fake = mk("Basvurular 30 Nisan 2026 tarihine kadar uzatildi", fid="fake")
    generic = mk("1.250.000 TL", fid="gen")
    nopage = mk("Basvurular 15 Mart 2026 tarihine kadar", fid="np", url="https://baska.org/x")
    accepted, rejected = verify_all([good, fake, generic, nopage], {URL + "/": PAGE})
    assert [f.id for f in accepted] == ["ok"]
    assert {r.finding.id: r.code for r in rejected} == {
        "fake": "quote_not_found",
        "gen": "generic_quote",
        "np": "no_page",
    }
    rep = record_rejections(RunReport(module="hibe", started=NOW), rejected)
    assert rep.rejected_no_evidence == 3
    assert len(rep.errors) == 3 and any("fake" in e and "bulunamadi" in e for e in rep.errors)


# --- sinir duyarliligi (K2) ----------------------------------------------------------------------


def test_quote_cannot_start_inside_date():
    page = "Son basvuru tarihi 21 Mart 2026 olarak belirlenmistir."
    q = "1 Mart 2026 olarak belirlenmistir"
    r = verify(mk(q, {"deadline": "2026-03-01"}), page)
    assert isinstance(r, Rejected) and r.code == "quote_not_found"
    ok = verify(mk("21 Mart 2026 olarak belirlenmistir", {"deadline": "2026-03-21"}), page)
    assert isinstance(ok, Verified)


def test_quote_cannot_start_inside_amount():
    page = "Aylik burs 15.000 TL olarak odenir burada."
    r = verify(mk("5.000 TL olarak odenir", {"amount": 5000}), page)
    assert isinstance(r, Rejected) and r.code == "quote_not_found"
    assert isinstance(verify(mk("000 TL olarak odenir burada"), page), Rejected)
    ok = verify(mk("15.000 TL olarak odenir", {"amount": 15000}), page)
    assert isinstance(ok, Verified)


def test_quote_word_boundary_both_ends():
    page = "Programa katilim ucretsizdir ve herkese aciktir."
    assert isinstance(verify(mk("rograma katilim ucretsizdir ve"), page), Rejected)
    assert isinstance(verify(mk("Programa katilim ucretsizdir ve herkese acik"), page), Rejected)
    assert isinstance(verify(mk("Programa katilim ucretsizdir ve herkese"), page), Verified)
    # sayi sonda kesilemez: "tutar 15" + ".000"
    p2 = "Odenecek toplam tutar 15.000 TL"
    assert isinstance(verify(mk("Odenecek toplam tutar 15"), p2), Rejected)


def test_field_numbers_are_whole_tokens():
    q = "Son tarih 21 Mart 2026, tutar 15.000 TL olarak odenir"
    page = q + "."
    for fields in ({"deadline": "2026-03-01"}, {"amount": 5000}, {"amount": 1000}):
        r = verify(mk(q, fields), page)
        assert isinstance(r, Rejected) and r.code == "unsupported_field", fields
    ok = verify(mk(q, {"deadline": "2026-03-21", "amount": 15000}), page)
    assert isinstance(ok, Verified)
