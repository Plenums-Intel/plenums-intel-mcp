#!/usr/bin/env python3
"""SQLite-Persistenz für geparste Plenarprotokolle (Phase 1, stdlib-only).

Schema: protokoll 1—n rede n—1 redner. Idempotent: erneutes Laden einer Sitzung
ersetzt deren Reden (DELETE+INSERT), Protokoll/Redner via UPSERT.
"""
from __future__ import annotations

import json
import os
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

import stammdaten
from ingest import Protokoll

# Reden-DB-Pfad: per Env überschreibbar, damit das Deployment ihn auf ein
# beschreibbares, PERSISTENTES Volume legen kann (PaaS-FS ist oft ephemer/read-only).
# Default = projektlokal (Dev). tools.py liest dieselbe Env-Variable.
DB_PATH = Path(os.environ.get("BUNDESTAG_DB_PATH", str(Path(__file__).parent / "data" / "bundestag.sqlite")))

SCHEMA = """
CREATE TABLE IF NOT EXISTS protokoll (
    id          TEXT PRIMARY KEY,   -- "<wp>-<sitzung:03d>"
    wp          INTEGER,
    sitzung_nr  INTEGER,
    datum       TEXT,               -- ISO (YYYY-MM-DD)
    ort         TEXT,
    quelle_url  TEXT,
    geladen_am  TEXT
);
CREATE TABLE IF NOT EXISTS redner (
    id        TEXT PRIMARY KEY,
    titel     TEXT, vorname TEXT, nachname TEXT, name TEXT,
    fraktion  TEXT, rolle TEXT, rolle_kurz TEXT,
    partei    TEXT   -- aufgelöst aus MdB-Stammdaten (OQ-7); sonst = fraktion
);
CREATE TABLE IF NOT EXISTS rede (
    id            TEXT PRIMARY KEY,   -- rede_id (z. B. ID21508100)
    protokoll_id  TEXT REFERENCES protokoll(id),
    redner_id     TEXT REFERENCES redner(id),
    fraktion      TEXT,
    top           TEXT,
    text          TEXT,
    n_absaetze    INTEGER,
    zwischenrufe_json TEXT,
    quelle_typ    TEXT NOT NULL DEFAULT 'rede'   -- Inhaltstyp-Diskriminator (ADR Erweiterbarkeits-Architektur)
);
CREATE INDEX IF NOT EXISTS idx_rede_redner    ON rede(redner_id);
CREATE INDEX IF NOT EXISTS idx_rede_protokoll ON rede(protokoll_id);
"""


def _iso(datum: str) -> str:
    try:
        d, m, y = datum.split(".")
        return f"{y}-{int(m):02d}-{int(d):02d}"
    except Exception:
        return datum


def _norm(s: str) -> str:
    # geschütztes Leerzeichen u. ä. normalisieren (XML-Cleanup, OQ-3)
    return (s or "").replace("\xa0", " ").strip()


def connect(path: Path = DB_PATH) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    # WAL: ein Schreiber (täglicher `pipeline.py update`) blockiert die vielen
    # Leser (Web-Agent/MCP) nicht; busy_timeout fängt kurze Schreib-Locks ab.
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=8000")
    conn.executescript(SCHEMA)
    # Migration: partei-Spalte zu bestehender redner-Tabelle nachrüsten
    cols = {r[1] for r in conn.execute("PRAGMA table_info(redner)")}
    if "partei" not in cols:
        conn.execute("ALTER TABLE redner ADD COLUMN partei TEXT")
        conn.commit()
    # Migration: quelle_typ-Diskriminator additiv nachrüsten (Erweiterbarkeits-Weiche).
    # Konstanter NOT-NULL-Default → Bestandsreden werden rückwirkend zu 'rede'; No-op,
    # solange es nur den Reden-Connector gibt (ADR Erweiterbarkeits-Architektur, OQ-15).
    rede_cols = {r[1] for r in conn.execute("PRAGMA table_info(rede)")}
    if "quelle_typ" not in rede_cols:
        conn.execute("ALTER TABLE rede ADD COLUMN quelle_typ TEXT NOT NULL DEFAULT 'rede'")
        conn.commit()
    return conn


def protokoll_pk(wp: str | int, sitzung_nr: str | int) -> str:
    return f"{int(wp)}-{int(sitzung_nr):03d}"


def store(conn: sqlite3.Connection, p: Protokoll, partei_map: dict[str, str] | None = None) -> dict:
    partei_map = partei_map or {}
    pid = protokoll_pk(p.wp, p.sitzung_nr)
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    conn.execute(
        "INSERT OR REPLACE INTO protokoll VALUES (?,?,?,?,?,?,?)",
        (pid, int(p.wp), int(p.sitzung_nr), _iso(p.datum), _norm(p.ort), p.quelle_url, now),
    )
    # Reden dieser Sitzung neu aufbauen (idempotent)
    conn.execute("DELETE FROM rede WHERE protokoll_id = ?", (pid,))
    for i, r in enumerate(p.reden):
        rid = r.redner.id or f"_anon-{pid}-{i}"
        # Partei: Stammdaten bevorzugt (CDU/CSU-Granularität, deckt Minister ab), sonst Fraktion
        partei = stammdaten.normalisiere_partei(partei_map.get(rid) or _norm(r.redner.fraktion))
        titel, vorname = _norm(r.redner.titel), _norm(r.redner.vorname)
        nachname, name = _norm(r.redner.nachname), _norm(r.redner.name)
        korr = stammdaten.REDNER_KORREKTUR.get(rid)  # verklebter Quell-Datensatz (OQ-9)
        if korr:
            titel, vorname, nachname = korr["titel"], korr["vorname"], korr["nachname"]
            name, partei = korr["name"], korr["partei"]
        conn.execute(
            "INSERT OR REPLACE INTO redner VALUES (?,?,?,?,?,?,?,?,?)",
            (rid, titel, vorname, nachname, name, _norm(r.redner.fraktion),
             _norm(r.redner.rolle), _norm(r.redner.rolle_kurz), partei),
        )
        rede_id = r.rede_id or f"{pid}-rede-{i}"
        # Benannte Spalten: quelle_typ wird vom Default 'rede' gefüllt (ingest.py = Reden-Connector),
        # und der Insert bleibt robust gegen künftige additive Spalten.
        conn.execute(
            "INSERT OR REPLACE INTO rede"
            " (id,protokoll_id,redner_id,fraktion,top,text,n_absaetze,zwischenrufe_json)"
            " VALUES (?,?,?,?,?,?,?,?)",
            (rede_id, pid, rid, _norm(r.redner.fraktion), _norm(r.top or ""),
             r.text, r.n_absaetze, json.dumps(r.zwischenrufe, ensure_ascii=False)),
        )
    conn.commit()
    return {"protokoll": pid, "reden": len(p.reden)}
