#!/usr/bin/env python3
"""Batch-Ingestion-Pipeline (Phase 1): Sitzungen laden → parsen → SQLite.

Idempotent + höflich (Crawl-Delay). CLI:
    python pipeline.py batch <wp> <von> <bis>     # Sitzungen [von..bis] laden
    python pipeline.py last  <wp> <n>             # die letzten n verfügbaren Sitzungen
    python pipeline.py update [<wp> ...]           # inkrementell fehlende Sitzungen nachladen (OQ-5; default WP 20 21)
    python pipeline.py resolve-partei              # Minister-/Partei-Auflösung (OQ-7) nachziehen
    python pipeline.py stats                       # DB-Übersicht
    python pipeline.py wer-sagt <suchwort>         # Demo-Query (Vorläufer Toolserver)
"""
from __future__ import annotations

import sys
import time
import urllib.error

import db
import ingest
import stammdaten

CRAWL_DELAY = 0.7  # s, höflich gegenüber dserver (robots: Crawl-delay 1)


def _exists(wp: int, n: int) -> bool:
    import urllib.request
    u = ingest.URL_TMPL.format(wp=wp, nnn=n)
    req = urllib.request.Request(u, method="HEAD", headers={"User-Agent": "Mozilla/5.0 (BundestagIntelligence/0.0)"})
    try:
        urllib.request.urlopen(req, timeout=20)
        return True
    except Exception:
        return False


def highest_session(wp: int) -> int:
    hi, last = 1, 0
    while hi < 500 and _exists(wp, hi):
        last, hi = hi, hi * 2
    for n in range(max(1, hi // 2), hi + 2):
        if _exists(wp, n):
            last = n
        elif n > last + 3:
            break
    return last


def _lade(conn, partei_map, wp: int, nummern) -> tuple[int, int]:
    """Lädt die angegebenen Sitzungsnummern einer WP in die DB (idempotent, mit Crawl-Delay).

    Gibt (geladene Sitzungen, geladene Reden) zurück.
    """
    geladen = total_reden = 0
    for n in nummern:
        try:
            path = ingest.fetch(wp, n)
        except urllib.error.HTTPError as e:
            print(f"  SKIP {wp}/{n:03d}: HTTP {e.code}")
            continue
        p = ingest.parse(path)
        res = db.store(conn, p, partei_map)
        total_reden += res["reden"]
        geladen += 1
        print(f"  STORED {res['protokoll']} ({p.datum}): {res['reden']} Reden")
        time.sleep(CRAWL_DELAY)
    return geladen, total_reden


def vorhandene_sitzungen(conn, wp: int) -> set[int]:
    """Sitzungsnummern, die für diese WP bereits in der DB liegen."""
    return {r[0] for r in conn.execute("SELECT sitzung_nr FROM protokoll WHERE wp = ?", (wp,))}


def batch(wp: int, von: int, bis: int) -> None:
    conn = db.connect()
    partei_map = stammdaten.load_partei_map()
    geladen, total_reden = _lade(conn, partei_map, wp, range(von, bis + 1))
    conn.close()
    print(f"\nFertig: {geladen} Sitzungen, {total_reden} Reden in DB ({db.DB_PATH}).")


def update(wps: list[int]) -> None:
    """Inkrementell (OQ-5): je WP höchste verfügbare Sitzung ermitteln, in der DB
    fehlende Nummern nachladen, anschließend Partei-Auflösung nachziehen.

    Idempotent + no-op-freundlich: ist nichts neu, wird auch resolve-partei übersprungen.
    """
    conn = db.connect()
    partei_map = stammdaten.load_partei_map()
    geladen_gesamt = 0
    for wp in wps:
        vorhanden = vorhandene_sitzungen(conn, wp)
        hi = highest_session(wp)
        fehlend = [n for n in range(1, hi + 1) if n not in vorhanden]
        print(f"WP{wp}: höchste verfügbar = {hi}, in DB = {len(vorhanden)}, "
              f"fehlend = {len(fehlend)}" + (f" → {fehlend}" if fehlend else ""))
        if fehlend:
            geladen, _ = _lade(conn, partei_map, wp, fehlend)
            geladen_gesamt += geladen
    conn.close()
    if geladen_gesamt:
        print(f"\n{geladen_gesamt} neue Sitzung(en) geladen → ziehe Partei-Auflösung nach …\n")
        resolve_partei()
        _embedde_neue_reden()
    else:
        print("\nNichts Neues — DB ist aktuell. (resolve-partei + Embedding übersprungen)")


def _embedde_neue_reden() -> None:
    """Inkrementeller Embedding-Schritt (Build #3, OQ-14): neue Reden in den Vektor-Index
    aufnehmen. Optional & resilient — fehlt fastembed/sqlite-vec, läuft `update` ohne Semantik
    weiter. (Reload bestehender Sitzungen via `batch` aktualisiert Chunks NICHT automatisch;
    dafür `embeddings.py backfill --rebuild`.)"""
    try:
        import embeddings
    except ImportError:
        print("(semantische Suche nicht installiert — Embedding-Schritt übersprungen)")
        return
    try:
        conn = embeddings.verbinde_schreibend()
        try:
            res = embeddings.backfill(conn)
            print(f"Semantik-Index aktualisiert: +{res['chunks']} Chunks aus {res['reden']} Reden.")
        finally:
            conn.close()
    except Exception as exc:  # Index-/Modellfehler dürfen den Update-Lauf nicht abbrechen
        print(f"(Embedding-Schritt übersprungen: {exc})")


def resolve_partei() -> None:
    """Backfill: Partei für bestehende Redner aus MdB-Stammdaten setzen (OQ-7)."""
    conn = db.connect()
    pmap = stammdaten.load_partei_map()
    rows = conn.execute("SELECT id, fraktion FROM redner").fetchall()
    gesetzt = 0
    korrigiert = 0
    for rid, fraktion in rows:
        partei = pmap.get(rid) or (fraktion or "")
        partei = stammdaten.normalisiere_partei(partei)
        korr = stammdaten.REDNER_KORREKTUR.get(rid)
        if korr:  # verklebter Quell-Datensatz: Identität + Partei richtigstellen (OQ-9)
            partei = korr["partei"]
            conn.execute(
                "UPDATE redner SET titel=?, vorname=?, nachname=?, name=? WHERE id=?",
                (korr["titel"], korr["vorname"], korr["nachname"], korr["name"], rid),
            )
            korrigiert += 1
        conn.execute("UPDATE redner SET partei = ? WHERE id = ?", (partei, rid))
        if partei:
            gesetzt += 1
    conn.commit()
    print(f"Partei gesetzt für {gesetzt}/{len(rows)} Redner (Map: {len(pmap)} Einträge); "
          f"{korrigiert} Datensätze richtiggestellt.")
    # Verbleibende Redner mit Reden, aber ohne Partei (= Kandidaten für MINISTER_FALLBACK)
    miss = conn.execute(
        "SELECT DISTINCT rd.id, rd.name, rd.rolle, COUNT(r.id) k "
        "FROM redner rd JOIN rede r ON r.redner_id = rd.id "
        "WHERE rd.partei IS NULL OR rd.partei = '' GROUP BY rd.id ORDER BY k DESC"
    ).fetchall()
    if miss:
        print(f"\nNoch ohne Partei ({len(miss)} Redner mit Reden):")
        for rid, name, rolle, k in miss[:20]:
            print(f"  {k:3d} Reden  {name}  id={rid}  [{rolle or '—'}]")
    else:
        print("\nAlle Redner mit Reden haben eine Partei. ✓")
    conn.close()


def stats() -> None:
    conn = db.connect()
    c = conn.cursor()
    np_ = c.execute("SELECT COUNT(*) FROM protokoll").fetchone()[0]
    nr = c.execute("SELECT COUNT(*) FROM rede").fetchone()[0]
    nred = c.execute("SELECT COUNT(*) FROM redner").fetchone()[0]
    spanne = c.execute("SELECT MIN(datum), MAX(datum) FROM protokoll").fetchone()
    print(f"Protokolle: {np_}  |  Reden: {nr}  |  Redner: {nred}")
    print(f"Zeitspanne: {spanne[0]} … {spanne[1]}")
    print("\nReden je Fraktion (protokollarisch, Top 12):")
    for frak, k in c.execute(
        "SELECT COALESCE(NULLIF(fraktion,''), '(Regierung/keine)') f, COUNT(*) k "
        "FROM rede GROUP BY f ORDER BY k DESC LIMIT 12"
    ):
        print(f"  {k:5d}  {frak}")
    ohne = c.execute(
        "SELECT COUNT(*) FROM rede r JOIN redner rd ON rd.id=r.redner_id "
        "WHERE rd.partei IS NULL OR rd.partei=''"
    ).fetchone()[0]
    print(f"\nReden je Partei (aufgelöst via Stammdaten; {ohne} ohne Partei):")
    for partei, k in c.execute(
        "SELECT COALESCE(NULLIF(rd.partei,''), '(unaufgelöst)') p, COUNT(*) k "
        "FROM rede r JOIN redner rd ON rd.id=r.redner_id GROUP BY p ORDER BY k DESC LIMIT 12"
    ):
        print(f"  {k:5d}  {partei}")
    print("\nFleißigste Redner (Top 10):")
    for name, partei, k in c.execute(
        "SELECT rd.name, rd.partei, COUNT(*) k FROM rede r JOIN redner rd ON rd.id=r.redner_id "
        "GROUP BY r.redner_id ORDER BY k DESC LIMIT 10"
    ):
        print(f"  {k:4d}  {name} ({partei or '—'})")
    conn.close()


def wer_sagt(suchwort: str) -> None:
    """Demo-Volltextsuche (LIKE) — Vorläufer eines Toolserver-Tools, mit Quell-Anker."""
    conn = db.connect()
    rows = conn.execute(
        "SELECT rd.name, rd.partei, p.datum, p.id, r.top, p.quelle_url, r.text "
        "FROM rede r JOIN redner rd ON rd.id=r.redner_id JOIN protokoll p ON p.id=r.protokoll_id "
        "WHERE r.text LIKE ? ORDER BY p.datum DESC LIMIT 8",
        (f"%{suchwort}%",),
    ).fetchall()
    print(f'Treffer für „{suchwort}“: {len(rows)} (max 8 gezeigt)\n')
    for name, frak, datum, pid, top, url, text in rows:
        idx = text.lower().find(suchwort.lower())
        schnipsel = text[max(0, idx - 60): idx + 80].replace("\n", " ")
        print(f"• {name} ({frak or '—'}), {datum}, Protokoll {pid}, {top}")
        print(f"    …{schnipsel}…")
        print(f"    Quelle: {url}\n")
    conn.close()


def main(argv: list[str]) -> int:
    try:  # Windows-Konsole (cp1252) → UTF-8, damit Umlaute/Symbole sauber drucken
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass
    if len(argv) >= 5 and argv[1] == "batch":
        batch(int(argv[2]), int(argv[3]), int(argv[4]))
    elif len(argv) == 4 and argv[1] == "last":
        wp, n = int(argv[2]), int(argv[3])
        hi = highest_session(wp)
        print(f"WP{wp}: höchste Sitzung = {hi}; lade {hi - n + 1}..{hi}")
        batch(wp, max(1, hi - n + 1), hi)
    elif len(argv) >= 2 and argv[1] == "update":
        wps = [int(x) for x in argv[2:]] or [20, 21]
        update(wps)
    elif len(argv) == 2 and argv[1] == "resolve-partei":
        resolve_partei()
    elif len(argv) == 2 and argv[1] == "stats":
        stats()
    elif len(argv) == 3 and argv[1] == "wer-sagt":
        wer_sagt(argv[2])
    else:
        print(__doc__)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
