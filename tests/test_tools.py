"""tools.py-Korrektheit — der Daten-Risiko-Pfad: Belege (Quell-Anker), Filter-Parität,
Sortierung, hole_rede-Roundtrip. Read-only gegen die echte Reden-DB; übersprungen, wenn
die DB (gitignored) nicht vorliegt.
"""
from __future__ import annotations

import pytest

import tools

pytestmark = pytest.mark.skipif(not tools.DB_PATH.exists(), reason="Reden-DB fehlt (gitignored)")

_ANKER = ("rede_id", "quelle_url", "sprecher", "datum", "partei")


def test_datenbestand():
    d = tools.datenbestand()
    assert d["reden"] > 0 and d["protokolle"] > 0 and d["redner"] > 0
    assert len(d["zeitspanne"]) == 2 and all(len(x) == 10 for x in d["zeitspanne"])  # ISO-Datum


def test_suche_reden_anker_und_limit():
    hits = tools.suche_reden("Klimaschutz", limit=3)
    assert 0 < len(hits) <= 3
    for h in hits:
        assert all(h[k] for k in _ANKER), h
        assert h["quelle_url"].startswith("http")
        assert h["auszug"]


def test_suche_reden_partei_filter():
    hits = tools.suche_reden("Rente", partei="SPD", limit=5)
    assert hits and all(h["partei"] == "SPD" for h in hits)


def test_suche_reden_datum_absteigend():
    daten = [h["datum"] for h in tools.suche_reden("Energie", limit=10)]
    assert daten == sorted(daten, reverse=True)


def test_suche_reden_limit_geklemmt():
    # limit wird intern auf [1, 50] geklemmt
    assert len(tools.suche_reden("der", limit=999)) <= 50


def test_hole_rede_roundtrip():
    hit = tools.suche_reden("Klimaschutz", limit=1)[0]
    rede = tools.hole_rede(hit["rede_id"])
    assert rede is not None
    assert rede["rede_id"] == hit["rede_id"]
    assert rede["text"] and rede["quelle_url"] == hit["quelle_url"]


def test_hole_rede_unbekannt_none():
    assert tools.hole_rede("gibt-es-nicht-xyz") is None


def test_sprecher_profil():
    p = tools.sprecher_profil("Scholz")
    assert p["reden"] > 0 and len(p["zeitspanne"]) == 2
    assert isinstance(p["partei"], dict)


def test_aggregiere_thema_partei():
    a = tools.aggregiere_thema("Digitalisierung", gruppiere_nach="partei")
    assert a["gruppiere_nach"] == "partei" and a["verteilung"]
    assert all(isinstance(v, int) and v > 0 for v in a["verteilung"].values())


def test_vergleiche_sprecher_struktur():
    v = tools.vergleiche_sprecher("Merz", "Scholz", limit=2)
    assert "Merz" in v and "Scholz" in v
    assert all(len(seite) <= 2 for seite in (v["Merz"], v["Scholz"]))


def test_parteien_referenz():
    p = tools.parteien()["parteien"]
    assert p and all(e["reden"] > 0 for e in p)
    # absteigend nach Reden-Anzahl sortiert
    assert [e["reden"] for e in p] == sorted((e["reden"] for e in p), reverse=True)
