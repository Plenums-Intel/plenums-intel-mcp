#!/usr/bin/env python3
"""Semantische Suche über Reden-Passagen (Phase 3c, Build #3, OQ-14 / ADR 150).

Bettet Reden-Passagen mit einem LOKALEN multilingualen Modell (ONNX via `fastembed`,
KEIN torch) ein und indexiert sie mit `sqlite-vec` (Vektor-Extension) direkt in der
Reden-DB. Damit findet der Agent inhaltlich passende Stellen auch ohne wörtliche
Übereinstimmung (Paraphrasen/Synonyme) — die exakte `suche_reden` (LIKE) bleibt als
Belegpfad daneben (hybrid).

Modell ist GEPINNT (`EMBED_MODELL`): Anfrage und Korpus müssen mit demselben Modell
eingebettet werden. Ein Modellwechsel erzwingt einen Korpus-Reembedding (Backfill neu).

Dependencies sind OPTIONAL und werden lazy importiert: ohne `fastembed`/`sqlite-vec`
laufen Ingestion (ingest/db/pipeline) und die übrigen Tools unverändert weiter.

CLI:
    python embeddings.py backfill [--limit N] [--rebuild]   # Korpus einbetten/indexieren
    python embeddings.py stats                              # Index-Übersicht
    python embeddings.py suche "<frage>" [k]                # semantische Suche testen
"""
from __future__ import annotations

import os
import sqlite3
import sys
from pathlib import Path

import db
import tools  # für _quelle() — gleiche Quell-Anker-Form wie suche_reden

# GEPINNT (ADR 150): fastembed liefert e5-small nicht ohne torch; das 384-dim-Pendant
# ist MiniLM-L12-v2 (multilingual, ~220 MB ONNX). Query/Passage symmetrisch (keine
# e5-Präfixe). Über Env überschreibbar — dann zwingend Korpus-Reembedding + passende DIM.
EMBED_MODELL = os.environ.get(
    "BUNDESTAG_EMBED_MODELL", "sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2"
)
EMBED_DIM = int(os.environ.get("BUNDESTAG_EMBED_DIM", "384"))

CHUNK_ZIEL = int(os.environ.get("BUNDESTAG_CHUNK_ZIEL", "1200"))   # Ziel-Zeichen je Passage
CHUNK_OVERLAP = int(os.environ.get("BUNDESTAG_CHUNK_OVERLAP", "150"))  # bei harten Splits

_VEC_SCHEMA = f"""
CREATE TABLE IF NOT EXISTS rede_chunk (
    id         INTEGER PRIMARY KEY,   -- = vec_chunk.rowid
    rede_id    TEXT NOT NULL,
    chunk_idx  INTEGER NOT NULL,
    start_char INTEGER,
    text       TEXT,
    quelle_typ TEXT NOT NULL DEFAULT 'rede'   -- spiegelt rede.quelle_typ (ADR Erweiterbarkeits-Architektur)
);
CREATE INDEX IF NOT EXISTS idx_chunk_rede ON rede_chunk(rede_id);
CREATE TABLE IF NOT EXISTS embed_meta (schluessel TEXT PRIMARY KEY, wert TEXT);
CREATE VIRTUAL TABLE IF NOT EXISTS vec_chunk USING vec0(embedding float[{EMBED_DIM}] distance_metric=cosine);
"""


def _ensure_schema(conn: sqlite3.Connection) -> None:
    """Vektor-Schema anlegen + additive Migration (quelle_typ auf rede_chunk nachrüsten).

    Konstanter NOT-NULL-Default → bestehende Chunks werden rückwirkend zu 'rede'; kein
    Reembedding nötig. No-op, solange es nur den Reden-Connector gibt (OQ-15, Phase B).
    """
    conn.executescript(_VEC_SCHEMA)
    cols = {r[1] for r in conn.execute("PRAGMA table_info(rede_chunk)")}
    if "quelle_typ" not in cols:
        conn.execute("ALTER TABLE rede_chunk ADD COLUMN quelle_typ TEXT NOT NULL DEFAULT 'rede'")
        conn.commit()

# ── Embedding-Modell (lazy) ────────────────────────────────────────────────────
_emb = None


def _modell():
    global _emb
    if _emb is None:
        import warnings
        from fastembed import TextEmbedding  # lazy: schwere Dependency erst bei Bedarf
        # mean-pooling ist gewollt: Index mit ==0.8.0/mean gebaut (ADR „Embedding-Version
        # exakt pinnen"). Die fastembed-Warnung zu CLS→mean ist hier erwartet → unterdrücken.
        with warnings.catch_warnings():
            warnings.filterwarnings("ignore", message=".*mean pooling instead of CLS.*")
            _emb = TextEmbedding(model_name=EMBED_MODELL)
    return _emb


def embed_texts(texts: list[str]) -> list[bytes]:
    """Bettet Texte ein → Liste von little-endian float32-Blobs (für sqlite-vec)."""
    import numpy as np
    return [np.asarray(v, dtype="<f4").tobytes() for v in _modell().embed(list(texts))]


def warmup() -> bool:
    """Lädt das Embedding-Modell vor — IMMER aus dem Hauptthread aufrufen.

    Hintergrund: Wird `fastembed`/`onnxruntime` erst beim ersten Tool-Aufruf in einem
    Worker-Thread importiert (FastMCP-Tool-Thread bzw. `asyncio.to_thread` im Web-Agent),
    verklemmt der Import unter Windows und der Aufruf kehrt nie zurück. Einmal im Hauptthread
    beim Serverstart geladen, ist das Modell danach in allen Threads nutzbar (reiner
    sys.modules-/Objekt-Zugriff). Best-effort: gibt False zurück, wenn die Optional-Dependency
    fehlt (semantische Suche bleibt dann zur Laufzeit mit klarer Meldung deaktiviert)."""
    try:
        _modell()
        return True
    except Exception:  # noqa: BLE001 — Start darf nie an der Optional-Dependency scheitern
        return False


def embed_query(frage: str) -> bytes:
    return embed_texts([frage])[0]


# ── Chunking ───────────────────────────────────────────────────────────────────
def chunk_text(text: str, ziel: int = CHUNK_ZIEL, overlap: int = CHUNK_OVERLAP) -> list[tuple[str, int]]:
    """Reden-Text absatzweise in Passagen ~`ziel` Zeichen schneiden.

    Absätze (Zeilen) werden gesammelt, bis `ziel` erreicht ist; überlange Einzelabsätze
    werden hart mit `overlap` zerlegt. Gibt (passage, start_char) zurück; start_char ist
    ein Best-Effort-Offset in den Originaltext (nur Metadatum).
    """
    text = (text or "").replace("\r", "").strip()
    if not text:
        return []
    segmente: list[str] = []
    for para in text.split("\n"):
        para = para.strip()
        if not para:
            continue
        if len(para) <= ziel:
            segmente.append(para)
        else:  # langer Absatz → hart schneiden, mit Overlap
            i = 0
            while i < len(para):
                segmente.append(para[i:i + ziel])
                i += max(1, ziel - overlap)

    chunks: list[str] = []
    buf: list[str] = []
    cur = 0
    for s in segmente:
        if cur and cur + len(s) + 1 > ziel:
            chunks.append(" ".join(buf))
            buf, cur = [], 0
        buf.append(s)
        cur += len(s) + 1
    if buf:
        chunks.append(" ".join(buf))

    out: list[tuple[str, int]] = []
    von = 0
    for ch in chunks:
        k = text.find(ch[:30], von)
        start = k if k >= 0 else von
        out.append((ch, start))
        von = max(von, start + 1)
    return out


# ── Verbindungen (sqlite-vec geladen) ──────────────────────────────────────────
def _lade_vec(conn: sqlite3.Connection) -> None:
    import sqlite_vec
    conn.enable_load_extension(True)
    sqlite_vec.load(conn)
    conn.enable_load_extension(False)


def verbinde_schreibend() -> sqlite3.Connection:
    """Schreib-Verbindung auf die Reden-DB (WAL + Basis-Schema via db.connect), vec geladen."""
    conn = db.connect()              # bringt WAL + busy_timeout + Reden-Schema mit
    _lade_vec(conn)
    _ensure_schema(conn)
    return conn


def verbinde_lesend() -> sqlite3.Connection:
    """Read-only-Verbindung für die Tool-/Query-Seite (vec geladen, Row-Factory)."""
    conn = sqlite3.connect(f"file:{db.DB_PATH}?mode=ro", uri=True, timeout=10)
    conn.execute("PRAGMA busy_timeout=8000")
    _lade_vec(conn)
    conn.row_factory = sqlite3.Row
    return conn


def index_bereit(conn: sqlite3.Connection) -> bool:
    """True, wenn die Vektortabelle existiert und mindestens einen Eintrag hat."""
    row = conn.execute(
        "SELECT name FROM sqlite_master WHERE name IN ('vec_chunk','rede_chunk')"
    ).fetchall()
    if len({r[0] for r in row}) < 2:
        return False
    return conn.execute("SELECT EXISTS(SELECT 1 FROM rede_chunk)").fetchone()[0] == 1


def _pruefe_modell(conn: sqlite3.Connection) -> None:
    """Stellt sicher, dass nicht zwei Modelle gemischt werden (sonst inkonsistente Vektoren)."""
    cur = conn.execute("SELECT wert FROM embed_meta WHERE schluessel='modell'").fetchone()
    if cur and cur[0] != EMBED_MODELL:
        raise SystemExit(
            f"Index wurde mit '{cur[0]}' gebaut, aktuell ist '{EMBED_MODELL}'. "
            f"Erst 'backfill --rebuild' (Korpus neu einbetten)."
        )
    conn.execute("INSERT OR REPLACE INTO embed_meta VALUES ('modell',?)", (EMBED_MODELL,))
    conn.execute("INSERT OR REPLACE INTO embed_meta VALUES ('dim',?)", (str(EMBED_DIM),))
    conn.commit()


# ── Backfill / inkrementelles Einbetten ────────────────────────────────────────
def entferne_reden(conn: sqlite3.Connection, rede_ids: list[str]) -> int:
    """Chunks + Vektoren der genannten Reden löschen (für Reload-Idempotenz)."""
    n = 0
    for rid in rede_ids:
        ids = [r[0] for r in conn.execute("SELECT id FROM rede_chunk WHERE rede_id=?", (rid,))]
        for cid in ids:
            conn.execute("DELETE FROM vec_chunk WHERE rowid=?", (cid,))
        conn.execute("DELETE FROM rede_chunk WHERE rede_id=?", (rid,))
        n += len(ids)
    conn.commit()
    return n


def reden_ohne_chunks(conn: sqlite3.Connection, limit: int | None = None) -> list[tuple[str, str]]:
    sql = ("SELECT r.id, r.text FROM rede r "
           "WHERE LENGTH(COALESCE(r.text,''))>0 "
           "AND NOT EXISTS (SELECT 1 FROM rede_chunk c WHERE c.rede_id=r.id)")
    if limit:
        sql += f" LIMIT {int(limit)}"
    return conn.execute(sql).fetchall()


def backfill(conn: sqlite3.Connection, *, batch_size: int = 256, limit: int | None = None,
             rebuild: bool = False, fortschritt: bool = True) -> dict:
    """Bettet noch nicht indexierte Reden ein (idempotent, resumierbar, Commit je Batch).

    `rebuild=True` verwirft den kompletten Index zuvor (z. B. nach Modellwechsel).
    """
    _ensure_schema(conn)
    if rebuild:
        conn.execute("DELETE FROM vec_chunk")
        conn.execute("DELETE FROM rede_chunk")
        conn.execute("DELETE FROM embed_meta")
        conn.commit()
    _pruefe_modell(conn)

    pending = reden_ohne_chunks(conn, limit)
    if fortschritt:
        print(f"Backfill: {len(pending)} Reden ohne Chunks (Modell {EMBED_MODELL}, dim {EMBED_DIM}).")

    buf_meta: list[tuple] = []
    buf_text: list[str] = []
    total_chunks = 0
    reden_done = 0

    def flush() -> None:
        nonlocal total_chunks
        if not buf_text:
            return
        vecs = embed_texts(buf_text)
        for (rid, idx, start, txt), blob in zip(buf_meta, vecs):
            cur = conn.execute(
                "INSERT INTO rede_chunk(rede_id,chunk_idx,start_char,text) VALUES (?,?,?,?)",
                (rid, idx, start, txt),
            )
            conn.execute("INSERT INTO vec_chunk(rowid,embedding) VALUES (?,?)", (cur.lastrowid, blob))
        conn.commit()
        total_chunks += len(buf_text)
        buf_meta.clear()
        buf_text.clear()

    for rid, text in pending:
        for idx, (txt, start) in enumerate(chunk_text(text)):
            buf_meta.append((rid, idx, start, txt))
            buf_text.append(txt)
            if len(buf_text) >= batch_size:
                flush()
        reden_done += 1
        if fortschritt and reden_done % 500 == 0:
            print(f"  … {reden_done}/{len(pending)} Reden · {total_chunks} Chunks")
    flush()

    if fortschritt:
        print(f"Fertig: {reden_done} Reden → {total_chunks} neue Chunks indexiert.")
    return {"reden": reden_done, "chunks": total_chunks}


# ── Suche ──────────────────────────────────────────────────────────────────────
def suche(conn: sqlite3.Connection, frage: str, limit: int = 8,
          quelle_typ: str | None = None) -> list[dict]:
    """Semantische k-NN-Suche → Passagen mit Quell-Anker (sprecher/partei/datum/…), Auszug, score.

    `quelle_typ` (optional, Erweiterbarkeits-Weiche): auf einen Inhaltstyp einschränken
    (heute nur `'rede'`). None = alle Typen. Bei aktivem Filter wird der kNN-Pool überzogen,
    damit nach dem Post-Filter genug Treffer bleiben.
    """
    frage = (frage or "").strip()
    if not frage or not index_bereit(conn):
        return []  # leere/whitespace-Frage → kein degenerierter Null-Vektor mit Pseudo-Treffern
    frage = frage[:2000]  # Längen-Deckel: überlange Frage unnötig teuer im Encoder
    conn.row_factory = sqlite3.Row  # self-sufficient: _quelle() braucht Spaltenzugriff per Name
    qv = embed_query(frage)
    limit = max(1, min(limit, 25))
    knn_limit = limit if quelle_typ is None else min(limit * 10, 500)  # Post-Filter-Reserve
    sql = (
        "WITH knn AS (SELECT rowid, distance FROM vec_chunk "
        "             WHERE embedding MATCH ? ORDER BY distance LIMIT ?) "
        "SELECT k.distance, c.text AS chunk, "
        "       rd.name, rd.partei, rd.fraktion, p.datum, p.id AS protokoll_id, "
        "       r.top, c.rede_id AS rede_id, p.quelle_url "
        "FROM knn k JOIN rede_chunk c ON c.id = k.rowid "
        "JOIN rede r ON r.id = c.rede_id "
        "JOIN redner rd ON rd.id = r.redner_id "
        "JOIN protokoll p ON p.id = r.protokoll_id "
    )
    args: list = [qv, knn_limit]
    if quelle_typ is not None:
        sql += "WHERE c.quelle_typ = ? "
        args.append(quelle_typ)
    sql += "ORDER BY k.distance LIMIT ?"
    args.append(limit)
    rows = conn.execute(sql, args).fetchall()
    out: list[dict] = []
    for row in rows:
        d = tools._quelle(row)
        auszug = (row["chunk"] or "").replace("\n", " ").strip()
        d["auszug"] = f"…{auszug[:240]}…"
        d["score"] = round(1.0 - row["distance"], 3)  # cosine-Ähnlichkeit (1 = identisch)
        out.append(d)
    return out


def _verhindere_ruhezustand() -> None:
    """Hält das System während eines langen Backfills wach (Windows). Sonst killt der
    Ruhezustand den Prozess (verlustfrei resümierbar, aber lästig). Display darf weiter
    schlafen; der Lock löst sich automatisch beim Prozess-Ende. No-op außerhalb Windows."""
    if not sys.platform.startswith("win"):
        return
    try:
        import ctypes
        ES_CONTINUOUS = 0x80000000
        ES_SYSTEM_REQUIRED = 0x00000001
        ctypes.windll.kernel32.SetThreadExecutionState(ES_CONTINUOUS | ES_SYSTEM_REQUIRED)
        print("[wake-lock] System bleibt während des Backfills wach (Display darf schlafen).")
    except Exception as exc:
        print(f"[wake-lock] nicht gesetzt ({exc}) — Backfill läuft, kann bei Sleep abbrechen.")


def stats(conn: sqlite3.Connection) -> dict:
    _ensure_schema(conn)
    nc = conn.execute("SELECT COUNT(*) FROM rede_chunk").fetchone()[0]
    nr = conn.execute("SELECT COUNT(DISTINCT rede_id) FROM rede_chunk").fetchone()[0]
    total = conn.execute("SELECT COUNT(*) FROM rede WHERE LENGTH(COALESCE(text,''))>0").fetchone()[0]
    modell = conn.execute("SELECT wert FROM embed_meta WHERE schluessel='modell'").fetchone()
    return {"chunks": nc, "reden_indexiert": nr, "reden_gesamt": total,
            "modell": modell[0] if modell else None, "dim": EMBED_DIM}


# ── CLI ─────────────────────────────────────────────────────────────────────────
def main(argv: list[str]) -> int:
    try:  # Windows-Konsole cp1252 → UTF-8; line_buffering = Live-Fortschritt im Backfill
        sys.stdout.reconfigure(encoding="utf-8", line_buffering=True)
    except Exception:
        pass
    if len(argv) >= 2 and argv[1] == "backfill":
        limit = None
        rebuild = "--rebuild" in argv
        if "--limit" in argv:
            limit = int(argv[argv.index("--limit") + 1])
        _verhindere_ruhezustand()
        conn = verbinde_schreibend()
        backfill(conn, limit=limit, rebuild=rebuild)
        conn.close()
    elif len(argv) == 2 and argv[1] == "stats":
        conn = verbinde_schreibend()
        import json
        print(json.dumps(stats(conn), ensure_ascii=False, indent=2))
        conn.close()
    elif len(argv) >= 3 and argv[1] == "suche":
        k = int(argv[3]) if len(argv) > 3 else 8
        conn = verbinde_lesend()
        for t in suche(conn, argv[2], limit=k):
            print(f"[{t['score']}] {t['sprecher']} ({t['partei']}), {t['datum']}, {t['protokoll']}")
            print(f"    {t['auszug']}")
            print(f"    {t['quelle_url']}\n")
        conn.close()
    else:
        print(__doc__)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
