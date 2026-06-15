#!/usr/bin/env python3
"""Tool-Logik über die Reden-DB (Phase 2). Reine Funktionen, stdlib-only.

Diese Funktionen werden vom MCP-Server (`mcp_server.py`) als Tools exponiert,
sind aber unabhängig davon testbar. Jedes Ergebnis trägt seinen Quell-Anker
(Sprecher/Partei/Datum/Protokoll/TOP/URL) — die Belegmechanik des Archivs.

DB wird **read-only** geöffnet (stört parallele Ingestion nicht; busy_timeout
überbrückt kurze Schreib-Commits).
"""
from __future__ import annotations

import os
import sqlite3
from pathlib import Path

# Reden-DB-Pfad: per Env überschreibbar (Deployment legt ihn auf ein persistentes
# Volume). Identische Env-Variable + Default wie db.DB_PATH → beide Pfade decken sich.
DB_PATH = Path(os.environ.get("BUNDESTAG_DB_PATH", str(Path(__file__).parent / "data" / "bundestag.sqlite")))


def _like(term: str | None) -> str:
    """LIKE-Substringmuster mit escapeden Wildcards (`%`/`_`/`\\`).

    Ohne Escaping wirken `%`/`_` aus Nutzer-/Tool-Eingaben als Platzhalter — ein `%`
    als Suchbegriff matcht den GESAMTEN Korpus (falsche Treffer + teurer Volltabellen-
    Scan). Alle LIKE-Klauseln nutzen dazu `ESCAPE '\\'`.
    """
    t = (term or "").replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{t}%"


def _conn() -> sqlite3.Connection:
    conn = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True, timeout=10)
    conn.execute("PRAGMA busy_timeout = 8000")
    conn.row_factory = sqlite3.Row
    return conn


def _quelle(row: sqlite3.Row) -> dict:
    return {
        "sprecher": row["name"],
        "partei": row["partei"] or row["fraktion"] or "—",
        "datum": row["datum"],
        "protokoll": row["protokoll_id"],
        "top": row["top"],
        "rede_id": row["rede_id"],
        "quelle_url": row["quelle_url"],
    }


def suche_reden(suchbegriff: str, sprecher: str | None = None, partei: str | None = None,
                von: str | None = None, bis: str | None = None, limit: int = 10,
                quelle_typ: str | None = None) -> list[dict]:
    """Volltextsuche über Reden, optional gefiltert nach Sprecher/Partei/Zeitraum.

    Gibt je Treffer einen Textauszug rund um die Fundstelle + Quell-Anker zurück.
    `von`/`bis` als ISO-Datum (YYYY-MM-DD). Sortiert nach Datum absteigend.
    `quelle_typ` (optional, Erweiterbarkeits-Weiche): auf einen Inhaltstyp einschränken
    (heute nur `'rede'`); None = kein Filter.
    """
    sql = [
        "SELECT rd.name, rd.partei, rd.fraktion, p.datum, p.id AS protokoll_id,",
        "       r.top, r.id AS rede_id, p.quelle_url, r.text",
        "FROM rede r JOIN redner rd ON rd.id = r.redner_id",
        "JOIN protokoll p ON p.id = r.protokoll_id WHERE r.text LIKE ? ESCAPE '\\'",
    ]
    args: list = [_like(suchbegriff)]
    if quelle_typ:
        sql.append("AND r.quelle_typ = ?"); args.append(quelle_typ)
    if sprecher:
        sql.append("AND rd.name LIKE ? ESCAPE '\\'"); args.append(_like(sprecher))
    if partei:
        sql.append("AND (rd.partei = ? OR rd.fraktion = ?)"); args += [partei, partei]
    if von:
        sql.append("AND p.datum >= ?"); args.append(von)
    if bis:
        sql.append("AND p.datum <= ?"); args.append(bis)
    sql.append("ORDER BY p.datum DESC LIMIT ?"); args.append(max(1, min(limit, 50)))

    with _conn() as conn:
        rows = conn.execute(" ".join(sql), args).fetchall()
    out = []
    for row in rows:
        text = row["text"]
        idx = text.lower().find(suchbegriff.lower())
        auszug = text[max(0, idx - 90): idx + 110].replace("\n", " ") if idx >= 0 else text[:200]
        d = _quelle(row)
        d["auszug"] = f"…{auszug.strip()}…"
        out.append(d)
    return out


def hole_rede(rede_id: str) -> dict | None:
    """Volltext einer Rede + Metadaten (Sprecher, Partei, Rolle, TOP, Quelle)."""
    with _conn() as conn:
        row = conn.execute(
            "SELECT rd.name, rd.partei, rd.fraktion, rd.rolle, p.datum, p.id AS protokoll_id,"
            " r.top, r.id AS rede_id, p.quelle_url, r.text, r.zwischenrufe_json"
            " FROM rede r JOIN redner rd ON rd.id = r.redner_id"
            " JOIN protokoll p ON p.id = r.protokoll_id WHERE r.id = ?",
            (rede_id,),
        ).fetchone()
    if not row:
        return None
    d = _quelle(row)
    d["rolle"] = row["rolle"] or None
    d["text"] = row["text"]
    return d


def sprecher_profil(sprecher: str) -> dict:
    """Profil eines Sprechers: Reden-Anzahl, Partei(en), Zeitspanne, häufige Themen (TOP)."""
    with _conn() as conn:
        rows = conn.execute(
            "SELECT rd.name, rd.partei, rd.rolle, p.datum, r.top"
            " FROM rede r JOIN redner rd ON rd.id = r.redner_id"
            " JOIN protokoll p ON p.id = r.protokoll_id WHERE rd.name LIKE ? ESCAPE '\\'",
            (_like(sprecher),),
        ).fetchall()
    if not rows:
        return {"sprecher": sprecher, "reden": 0, "hinweis": "keine Reden gefunden"}
    from collections import Counter
    namen = Counter(r["name"] for r in rows)
    parteien = Counter(r["partei"] for r in rows if r["partei"])
    daten = sorted(r["datum"] for r in rows)
    tops = Counter(r["top"] for r in rows if r["top"])
    return {
        "sprecher": namen.most_common(1)[0][0],
        "treffer_namen": dict(namen),
        "reden": len(rows),
        "partei": dict(parteien),
        "rolle": next((r["rolle"] for r in rows if r["rolle"]), None),
        "zeitspanne": [daten[0], daten[-1]],
        "haeufige_tops": dict(tops.most_common(8)),
    }


def vergleiche_sprecher(sprecher_a: str, sprecher_b: str, suchbegriff: str | None = None,
                        limit: int = 5) -> dict:
    """Stellt Reden zweier Sprecher (optional zu einem Suchbegriff/Thema) gegenüber."""
    def seite(name: str) -> list[dict]:
        if suchbegriff:
            return suche_reden(suchbegriff, sprecher=name, limit=limit)
        with _conn() as conn:
            rows = conn.execute(
                "SELECT rd.name, rd.partei, rd.fraktion, p.datum, p.id AS protokoll_id,"
                " r.top, r.id AS rede_id, p.quelle_url"
                " FROM rede r JOIN redner rd ON rd.id = r.redner_id"
                " JOIN protokoll p ON p.id = r.protokoll_id WHERE rd.name LIKE ? ESCAPE '\\'"
                " ORDER BY p.datum DESC LIMIT ?",
                (_like(name), limit),
            ).fetchall()
        return [_quelle(r) for r in rows]
    return {"thema": suchbegriff, sprecher_a: seite(sprecher_a), sprecher_b: seite(sprecher_b)}


def aggregiere_thema(suchbegriff: str, gruppiere_nach: str = "partei") -> dict:
    """Zählt Reden zu einem Suchbegriff, gruppiert nach 'partei' oder 'sprecher'."""
    spalte = "rd.partei" if gruppiere_nach == "partei" else "rd.name"
    with _conn() as conn:
        rows = conn.execute(
            f"SELECT COALESCE(NULLIF({spalte},''),'—') g, COUNT(*) k"
            " FROM rede r JOIN redner rd ON rd.id = r.redner_id"
            " WHERE r.text LIKE ? ESCAPE '\\' GROUP BY g ORDER BY k DESC LIMIT 20",
            (_like(suchbegriff),),
        ).fetchall()
    return {"suchbegriff": suchbegriff, "gruppiere_nach": gruppiere_nach,
            "verteilung": {r["g"]: r["k"] for r in rows}}


def suche_reden_semantisch(frage: str, limit: int = 8,
                           quelle_typ: str | None = None) -> list[dict] | dict:
    """Semantische (sinngemäße) Suche über Reden-Passagen via lokalem Embedding-Modell.

    Findet inhaltlich passende Stellen auch OHNE wörtliche Übereinstimmung (Paraphrasen,
    Synonyme) — ergänzt die exakte `suche_reden` (LIKE). Liefert Passagen mit Quell-Anker
    + `score` (Ähnlichkeit 0–1). Setzt den Embedding-Index voraus (`embeddings.py backfill`);
    ist er nicht gebaut/verfügbar, kommt ein Hinweis statt Treffer.
    """
    try:  # schwere Optional-Deps (fastembed/sqlite-vec) erst hier laden
        import embeddings
    except ImportError:
        return {"fehler": "semantische Suche nicht verfügbar (fastembed/sqlite-vec nicht installiert)."}
    try:
        conn = embeddings.verbinde_lesend()
    except Exception:
        return {"fehler": "Vektor-Index nicht verfügbar."}
    try:
        return embeddings.suche(conn, frage, limit=limit, quelle_typ=quelle_typ)
    finally:
        conn.close()


def parteien() -> dict:
    """Im Korpus vertretene Parteien/Fraktionen (gültige `partei`-Filterwerte) mit Reden-Anzahl.

    Neutrale Referenz für die Agent-Seite — sagt, welche Filterwerte real belegt sind
    (keine Wertung, reine Zählung). Sortiert nach Anzahl absteigend.
    """
    with _conn() as conn:
        rows = conn.execute(
            "SELECT COALESCE(NULLIF(rd.partei,''), NULLIF(rd.fraktion,''), '—') p, COUNT(*) k"
            " FROM rede r JOIN redner rd ON rd.id = r.redner_id"
            " GROUP BY p ORDER BY k DESC"
        ).fetchall()
    return {"parteien": [{"name": r["p"], "reden": r["k"]} for r in rows]}


def _passt_meta(t: dict, sprecher: str | None, partei: str | None,
                von: str | None, bis: str | None) -> bool:
    """Metadaten-Filter-Parität für die semantische Seite (LIKE filtert nativ in SQL)."""
    if sprecher and sprecher.lower() not in (t.get("sprecher") or "").lower():
        return False
    if partei and partei.lower() != (t.get("partei") or "").lower():
        return False
    if von and (t.get("datum") or "") < von:
        return False
    if bis and (t.get("datum") or "") > bis:
        return False
    return True


def suche_reden_hybrid(suchbegriff: str, sprecher: str | None = None, partei: str | None = None,
                       von: str | None = None, bis: str | None = None, limit: int = 10,
                       quelle_typ: str | None = None) -> list[dict]:
    """Hybride Suche: fusioniert exakte Volltext-Treffer (LIKE) und semantische Treffer
    (Embedding) per Reciprocal Rank Fusion (RRF) zu EINER Reden-Rangliste.

    Empfohlener Default für Stichwort-/Themenfragen: findet sowohl wörtliche Fundstellen
    (starker Beleg) als auch sinngemäße Passagen (Paraphrasen/Synonyme). Reden, die in
    BEIDEN Listen auftauchen, ranken oben. Gleiche Filter wie `suche_reden`
    (`sprecher`/`partei`/`von`/`bis`/`quelle_typ`). Jeder Treffer trägt Quell-Anker,
    `treffer_art` (`exakt`|`semantisch`|`beide`) und fusionierten `score` (RRF, höher = besser).
    Ist die semantische Seite nicht verfügbar (Index/Deps fehlen), liefert die Funktion die
    reinen LIKE-Treffer — reine Retrieval-Fusion, keine Wertung.
    """
    limit = max(1, min(limit, 50))
    pool = max(limit * 3, 20)

    exakt = suche_reden(suchbegriff, sprecher, partei, von, bis, limit=pool, quelle_typ=quelle_typ)
    sem = suche_reden_semantisch(suchbegriff, limit=pool, quelle_typ=quelle_typ)
    semantisch = [t for t in sem if _passt_meta(t, sprecher, partei, von, bis)] if isinstance(sem, list) else []

    def erste_raenge(treffer: list[dict]) -> tuple[dict[str, int], dict[str, dict]]:
        rang: dict[str, int] = {}
        repr_: dict[str, dict] = {}
        for i, t in enumerate(treffer):
            rid = t["rede_id"]
            if rid not in rang:        # erster (bester) Rang je Rede gewinnt
                rang[rid] = i
                repr_[rid] = t
        return rang, repr_

    r_exakt, rep_exakt = erste_raenge(exakt)
    r_sem, rep_sem = erste_raenge(semantisch)

    K = 60  # RRF-Dämpfung (Standardwert); macht die Fusion robust gegen Ausreißer-Ränge
    fusion: list[tuple[float, dict]] = []
    for rid in set(r_exakt) | set(r_sem):
        score = 0.0
        if rid in r_exakt:
            score += 1.0 / (K + r_exakt[rid])
        if rid in r_sem:
            score += 1.0 / (K + r_sem[rid])
        art = "beide" if (rid in r_exakt and rid in r_sem) else ("exakt" if rid in r_exakt else "semantisch")
        basis = rep_exakt.get(rid) or rep_sem.get(rid)   # exakt bevorzugt → literaler Beleg-Auszug
        d = {k: v for k, v in basis.items() if k != "score"}
        d["treffer_art"] = art
        d["score"] = round(score, 5)
        fusion.append((score, d))

    fusion.sort(key=lambda x: x[0], reverse=True)
    return [d for _, d in fusion[:limit]]


def datenbestand() -> dict:
    """Überblick: Anzahl Protokolle/Reden/Redner und abgedeckte Zeitspanne."""
    with _conn() as conn:
        c = conn.cursor()
        np_ = c.execute("SELECT COUNT(*) FROM protokoll").fetchone()[0]
        nr = c.execute("SELECT COUNT(*) FROM rede").fetchone()[0]
        nred = c.execute("SELECT COUNT(*) FROM redner").fetchone()[0]
        span = c.execute("SELECT MIN(datum), MAX(datum) FROM protokoll").fetchone()
    return {"protokolle": np_, "reden": nr, "redner": nred, "zeitspanne": list(span)}


if __name__ == "__main__":  # Schnelltest
    import json
    print(json.dumps(datenbestand(), ensure_ascii=False))
    print(json.dumps(suche_reden("Klimaschutz", limit=2), ensure_ascii=False, indent=2))
