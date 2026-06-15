#!/usr/bin/env python3
"""MCP-Toolserver für das Bundestags-Reden-Archiv (Phase 2).

Exponiert die Tool-Logik aus `tools.py` als MCP-Tools über stdio. Damit kann
Claude (Claude Desktop / Claude Code / Agent SDK) das Archiv agentisch nutzen:
suchen, Reden abrufen, Sprecher vergleichen, aggregieren — jede Antwort trägt
Quell-Anker (Protokoll-Nr., Datum, TOP, bundestag.de-Link).

Start (stdio):  python mcp_server.py
Client-Registrierung (z. B. Claude Code):
    claude mcp add bundestag -- python <abs-pfad>/mcp_server.py

Gehostete Instanz (Streamable-HTTP, derselbe Tool-Kern, ein Prozess):
    BUNDESTAG_MCP_TRANSPORT=streamable-http \
    BUNDESTAG_MCP_ALLOWED_HOSTS=mcp.plenums-intel.de  python mcp_server.py
Dieser Server ruft KEIN Anthropic und KEIN Ledger auf — reine read-only Reden-DB-/Vektor-
Abfragen. Eine gehostete Instanz kostet daher kein LLM-Budget und teilt dieselbe aktuelle DB.
"""
from __future__ import annotations

import json
import os
import sys
import threading
import time

from mcp.server.fastmcp import FastMCP

import tools

# ── Transport-Weiche ─────────────────────────────────────────────────────────────
# stdio (Default) für lokale Clients (Claude Desktop/Code); streamable-http für die
# gehostete öffentliche Instanz. Die FastMCP-Settings (host/port/Sicherheit) müssen am
# Konstruktor gesetzt werden — die @mcp.tool/-resource/-prompt-Decorators referenzieren
# `mcp` schon beim Import, also VOR der Instanziierung auswerten.
_transport = os.getenv("BUNDESTAG_MCP_TRANSPORT", "stdio")
_fastmcp_kwargs: dict = {}
if _transport == "streamable-http":
    from mcp.server.transport_security import TransportSecuritySettings

    _port = int(os.getenv("BUNDESTAG_MCP_PORT", "8001"))
    # DNS-Rebinding-Schutz: nur diese Host-/Origin-Header akzeptieren. Lokal die
    # Loopback-Variante (mit Port), in Prod via Env auf `mcp.plenums-intel.de` (Caddy
    # reicht den Original-Host durch, Port 443 = kein Port im Header).
    _allowed_hosts = [h.strip() for h in os.getenv(
        "BUNDESTAG_MCP_ALLOWED_HOSTS", f"127.0.0.1:{_port},localhost:{_port}"
    ).split(",") if h.strip()]
    _allowed_origins = [f"http://{h}" for h in _allowed_hosts] + [f"https://{h}" for h in _allowed_hosts]
    _fastmcp_kwargs = dict(
        host=os.getenv("BUNDESTAG_MCP_HOST", "0.0.0.0"),
        port=_port,
        stateless_http=True,   # keine Server-Session-State -> horizontal/robust, RAM-schonend
        json_response=True,    # einfache JSON-Antworten statt SSE-Stream (Tools sind kurz)
        transport_security=TransportSecuritySettings(
            allowed_hosts=_allowed_hosts,
            allowed_origins=_allowed_origins,
        ),
    )

mcp = FastMCP("bundestag-intelligence", **_fastmcp_kwargs)


# ── Rate-Limit für die öffentliche HTTP-Instanz (OQ-20) ──────────────────────────
# Die gehostete Streamable-HTTP-Instanz ist öffentlich erreichbar und ruft zwar weder
# Anthropic noch das Ledger (kein Geldpfad) — aber die semantische Suche lastet die CPU des
# geteilten VPS aus. Ohne Bremse könnte ein Anfrage-Flood den (spendenfinanzierten) Web-Agent
# mitreißen. Daher ein schlanker Per-IP-Sliding-Window-Limiter als ASGI-Middleware.
# Bewusst eigenständig (mcp_server.py importiert NICHT server.py: kein Anthropic/Ledger,
# eigener Prozess, public-Repo-tauglich) — Zwilling der RateLimiter-Logik im Web-Agent.
_MCP_RATE_LIMIT = int(os.getenv("BUNDESTAG_MCP_RATE_LIMIT", "120"))     # Anfragen je Fenster/IP
_MCP_RATE_WINDOW = float(os.getenv("BUNDESTAG_MCP_RATE_WINDOW", "60"))
# Die HTTP-Instanz steht IMMER hinter Caddy → die echte Client-IP kommt aus X-Forwarded-For
# (rechtes Ende = vom Proxy angehängt; links wäre client-spoofbar). Default daher an.
_MCP_TRUST_PROXY = os.getenv("BUNDESTAG_MCP_TRUST_PROXY", "1").lower() in ("1", "true", "yes")
_MCP_PROXY_HOPS = max(1, int(os.getenv("BUNDESTAG_MCP_TRUSTED_PROXY_HOPS", "1")))


class _SlidingWindowLimiter:
    """In-memory Sliding-Window-Limiter pro Schlüssel (IP). Thread-sicher."""

    def __init__(self, limit: int, window_s: float):
        self.limit, self.window_s = limit, window_s
        self._hits: dict[str, list[float]] = {}
        self._lock = threading.Lock()
        self._last_sweep = 0.0

    def erlaubt(self, key: str) -> bool:
        now = time.monotonic()
        with self._lock:
            hits = [t for t in self._hits.get(key, []) if now - t < self.window_s]
            if len(hits) >= self.limit:
                self._hits[key] = hits
                return False
            hits.append(now)
            self._hits[key] = hits
            if now - self._last_sweep >= self.window_s:  # tote Schlüssel gelegentlich kehren
                self._last_sweep = now
                self._hits = {k: v for k, v in self._hits.items()
                              if any(now - t < self.window_s for t in v)}
            return True


def _client_ip_from_scope(scope: dict) -> str:
    """Echte Client-IP aus dem ASGI-Scope — XFF nur bei vertrauenswürdigem Proxy (rechtes Ende)."""
    if _MCP_TRUST_PROXY:
        for k, v in scope.get("headers", []):
            if k == b"x-forwarded-for":
                teile = [p.strip() for p in v.decode("latin1").split(",") if p.strip()]
                if teile:
                    return teile[-min(_MCP_PROXY_HOPS, len(teile))]
                break
    client = scope.get("client")
    return client[0] if client else "unbekannt"


class RateLimitMiddleware:
    """Pure-ASGI Per-IP-Rate-Limit vor der MCP-App. Bewusst KEIN BaseHTTPMiddleware (das
    verträgt sich schlecht mit dem Streamable-HTTP-Transport); über dem Limit: 429, ohne die
    App zu erreichen."""

    def __init__(self, app, limiter: _SlidingWindowLimiter):
        self.app = app
        self.limiter = limiter

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        ip = _client_ip_from_scope(scope)
        if not self.limiter.erlaubt(ip):
            print(f"[rate-limit] MCP 429 fuer {ip}", file=sys.stderr, flush=True)
            body = b'{"error":"rate limit exceeded"}'
            await send({"type": "http.response.start", "status": 429,
                        "headers": [(b"content-type", b"application/json"),
                                    (b"content-length", str(len(body)).encode())]})
            await send({"type": "http.response.body", "body": body})
            return
        return await self.app(scope, receive, send)


def _warmup_semantik() -> None:
    """Embedding-Modell im HAUPTTHREAD vorladen — vor `mcp.run()`.

    Grund: Wird `fastembed`/`onnxruntime` erst beim ersten Tool-Aufruf in einem
    FastMCP-Worker-Thread importiert, verklemmt der Import unter Windows im stdio-Server
    (der Aufruf kehrt nie zurück). Einmal im Hauptthread beim Start geladen, bedient der
    Tool-Aufruf danach nur noch das warme Modell. Best-effort: fehlt die optionale
    Dependency, bleibt die semantische Suche zur Laufzeit mit klarer Meldung deaktiviert."""
    try:
        import embeddings
        if not embeddings.warmup():
            print("[warmup] semantische Suche nicht vorgeladen (Optional-Dependency fehlt).", file=sys.stderr, flush=True)
    except Exception as exc:  # noqa: BLE001 — Start darf nie an der Optional-Dependency scheitern
        print(f"[warmup] semantische Suche nicht vorgeladen: {exc}", file=sys.stderr, flush=True)


@mcp.tool()
def datenbestand() -> dict:
    """Überblick über den Datenbestand (Anzahl Protokolle/Reden/Redner, Zeitspanne).
    Nutze dies zuerst, um zu sehen, welche Wahlperioden/Zeiträume abgedeckt sind."""
    return tools.datenbestand()


@mcp.tool()
def suche_reden(suchbegriff: str, sprecher: str | None = None, partei: str | None = None,
                von: str | None = None, bis: str | None = None, limit: int = 10) -> list[dict]:
    """Durchsucht die Plenarreden im Volltext. Nutze dies für „Was hat X zu Thema Y gesagt?".
    Filter optional: `sprecher` (Namensteil), `partei` (z. B. CDU, SPD, AfD), `von`/`bis`
    (ISO-Datum YYYY-MM-DD). Liefert je Treffer einen Textauszug + Quell-Anker
    (Sprecher/Partei/Datum/Protokoll/TOP/bundestag.de-URL). Für den Volltext einer Rede
    danach `hole_rede` mit der `rede_id` aufrufen."""
    return tools.suche_reden(suchbegriff, sprecher, partei, von, bis, limit)


@mcp.tool()
def hole_rede(rede_id: str) -> dict | None:
    """Liefert den Volltext einer einzelnen Rede samt Metadaten (Sprecher, Partei, Rolle,
    TOP, Quelle). `rede_id` stammt aus einem `suche_reden`-/`vergleiche_sprecher`-Ergebnis.
    Nutze dies, um eine Aussage im vollen Kontext zu zitieren/prüfen."""
    return tools.hole_rede(rede_id)


@mcp.tool()
def sprecher_profil(sprecher: str) -> dict:
    """Profil eines Sprechers (Namensteil reicht): Reden-Anzahl, Partei(en), Rolle,
    Zeitspanne, häufigste Tagesordnungspunkte. Nutze dies für „Wer ist X / worüber spricht X?"."""
    return tools.sprecher_profil(sprecher)


@mcp.tool()
def vergleiche_sprecher(sprecher_a: str, sprecher_b: str, suchbegriff: str | None = None,
                        limit: int = 5) -> dict:
    """Stellt die Reden zweier Sprecher gegenüber, optional zu einem Thema (`suchbegriff`).
    Nutze dies für „Vergleiche, was A und B zu Thema Z gesagt haben". Liefert je Seite
    Treffer mit Quell-Anker."""
    return tools.vergleiche_sprecher(sprecher_a, sprecher_b, suchbegriff, limit)


@mcp.tool()
def aggregiere_thema(suchbegriff: str, gruppiere_nach: str = "partei") -> dict:
    """Zählt, wie oft ein Thema (`suchbegriff`) in Reden vorkommt, gruppiert nach
    `partei` oder `sprecher`. Nutze dies für „Welche Partei spricht am meisten über X?"
    oder Trend-/Übersichtsfragen."""
    return tools.aggregiere_thema(suchbegriff, gruppiere_nach)


@mcp.tool()
def suche_reden_semantisch(frage: str, limit: int = 8) -> list[dict] | dict:
    """Sinngemäße (semantische) Suche über Reden-Passagen via lokalem Embedding-Modell.
    Findet inhaltlich passende Stellen auch OHNE wörtliche Übereinstimmung (Paraphrasen,
    Synonyme). Nutze dies für thematische/konzeptuelle Fragen („Was wird zu sozialer
    Gerechtigkeit gesagt?"); für exakte Begriffe/Namen/Zitate ist `suche_reden` besser.
    Liefert Passagen mit Quell-Anker + `score` (Ähnlichkeit 0–1)."""
    return tools.suche_reden_semantisch(frage, limit)


@mcp.tool()
def suche_reden_hybrid(suchbegriff: str, sprecher: str | None = None, partei: str | None = None,
                       von: str | None = None, bis: str | None = None, limit: int = 10) -> list[dict]:
    """Hybride Suche: kombiniert exakte Volltexttreffer (LIKE) UND sinngemäße Treffer
    (semantisch) und fusioniert sie per Reciprocal Rank Fusion zu EINER Rangliste.
    **Empfohlener Default** für Stichwort-/Themenfragen — fängt sowohl wörtliche Fundstellen
    (starker Beleg) als auch Paraphrasen/Synonyme ab; Reden in beiden Listen ranken oben.
    Filter optional: `sprecher`, `partei`, `von`/`bis` (ISO-Datum). Liefert je Treffer
    Quell-Anker + `treffer_art` (`exakt`|`semantisch`|`beide`) + fusionierten `score`.
    Für rein wörtliche Suche `suche_reden`, für rein konzeptuelle `suche_reden_semantisch`."""
    return tools.suche_reden_hybrid(suchbegriff, sprecher, partei, von, bis, limit)


# ── Resources ───────────────────────────────────────────────────────────────────
# Read-only Kontext, den ein Client laden kann (ohne Tool-Aufruf). Bewusst inhaltstyp-
# agnostisch gehalten (Erweiterbarkeits-Weiche): heute = Plenarreden, später additiv
# weitere `quelle_typ`. Belege bleiben das tragende Prinzip.

@mcp.resource("bundestag://datenbestand", mime_type="application/json",
              title="Datenbestand", description="Live-Überblick: Protokolle/Reden/Redner + Zeitspanne.")
def res_datenbestand() -> str:
    return json.dumps(tools.datenbestand(), ensure_ascii=False, indent=2)


@mcp.resource("bundestag://parteien", mime_type="application/json",
              title="Parteien im Korpus", description="Belegte Parteien/Fraktionen (gültige Filterwerte) mit Reden-Anzahl.")
def res_parteien() -> str:
    return json.dumps(tools.parteien(), ensure_ascii=False, indent=2)


@mcp.resource("bundestag://anleitung", mime_type="text/markdown",
              title="Nutzungs-Leitfaden", description="Wann welches Tool, Belegpflicht, Neutralität.")
def res_anleitung() -> str:
    return (
        "# Plenums-Intel — Nutzungs-Leitfaden\n\n"
        "Amtliches Archiv der Bundestags-Plenarreden (WP20/21, Open-Data-XML). **Jede Aussage "
        "ist mit ihrem Quell-Anker zu belegen** (Sprecher/Partei/Datum/Protokoll/TOP/bundestag.de-URL).\n\n"
        "## Welches Tool wann\n"
        "- **`suche_reden`** — exakte Begriffe, Namen, wörtliche Zitate (Volltext/LIKE). Filter: "
        "`sprecher`, `partei`, `von`/`bis` (ISO-Datum).\n"
        "- **`suche_reden_semantisch`** — sinngemäße/thematische Fragen ohne Wortgleichheit "
        "(Paraphrasen, Synonyme). Liefert `score` (0–1).\n"
        "- **`hole_rede`** — Volltext + Metadaten einer Rede (`rede_id` aus einem Treffer) zum Zitieren/Prüfen.\n"
        "- **`sprecher_profil`** — Reden-Anzahl, Partei(en), Rolle, Zeitspanne, häufige TOPs eines Sprechers.\n"
        "- **`vergleiche_sprecher`** — Reden zweier Sprecher gegenüberstellen (optional zu einem Thema).\n"
        "- **`aggregiere_thema`** — zählen, wie oft ein Begriff fällt, gruppiert nach `partei`/`sprecher`.\n"
        "- **`datenbestand`** — Abdeckung prüfen (Wahlperioden/Zeitraum), bevor Aussagen zur Breite gemacht werden.\n\n"
        "## Prinzipien\n"
        "- **Neutralität:** kein Bewerten/Scoring, keine Tonalitäts-Etiketten. Wiedergeben, was belegt ist — "
        "thematischer Zugriff über semantische Suche + amtlichen TOP, keine eigenen Themen-Labels.\n"
        "- **Belege:** jede Behauptung mit Quell-Anker; für ein wörtliches Zitat erst `hole_rede`.\n"
        "- **Ausgewogenheit:** bei Streitthemen Positionen mehrerer Parteien zeigen (s. `bundestag://parteien`).\n\n"
        "## Erweiterbarkeit\n"
        "Inhalte tragen einen `quelle_typ` (heute durchgängig `rede`). Künftige Quellen (Drucksachen, "
        "Vorgänge, Presse) kommen additiv unter dasselbe Dach — derselbe Belegmechanismus.\n"
    )


# ── Prompts ─────────────────────────────────────────────────────────────────────
# Wiederverwendbare Vorlagen, die gute Mehr-Tool-Nutzung + die Belege-/Neutralitäts-
# Ethik anleiten. Der Client kann sie als Startnachricht einsetzen.

@mcp.prompt(title="Wer sagt was zu …",
            description="Recherchiert belegt, was zu einem Thema (optional: ein Sprecher) gesagt wurde.")
def wer_sagt_was(thema: str, sprecher: str = "") -> str:
    wen = f" von **{sprecher}**" if sprecher else ""
    sp = f', sprecher="{sprecher}"' if sprecher else ""
    return (
        f"Recherchiere im Bundestags-Reden-Archiv, was{wen} zum Thema „{thema}“ gesagt wurde.\n\n"
        f"Vorgehen:\n"
        f"1. `suche_reden_semantisch(frage=\"{thema}\")` für sinngemäße Treffer UND "
        f"`suche_reden(suchbegriff=\"{thema}\"{sp})` für wörtliche Fundstellen.\n"
        f"2. Die relevantesten Reden mit `hole_rede(rede_id=…)` im Volltext prüfen, bevor du zitierst.\n"
        f"3. Antworte sachlich und **belege jede Aussage** mit Quell-Anker (Sprecher, Partei, Datum, "
        f"Protokoll, bundestag.de-URL). Keine Wertung — nur wiedergeben, was belegt ist."
    )


@mcp.prompt(title="Parteien zu einem Thema vergleichen",
            description="Stellt die Positionen mehrerer Parteien zu einem Thema ausgewogen und belegt gegenüber.")
def vergleiche_parteien(thema: str) -> str:
    return (
        f"Vergleiche, wie die Parteien im Bundestag zum Thema „{thema}“ sprechen.\n\n"
        f"Vorgehen:\n"
        f"1. `aggregiere_thema(suchbegriff=\"{thema}\", gruppiere_nach=\"partei\")` für die Verteilung; "
        f"`bundestag://parteien` nennt die belegten Parteien.\n"
        f"2. Pro relevanter Partei mit `suche_reden(suchbegriff=\"{thema}\", partei=…)` typische Aussagen holen, "
        f"Schlüsselstellen via `hole_rede` prüfen.\n"
        f"3. Stelle die Positionen **ausgewogen** nebeneinander, jede mit Quell-Anker belegt. "
        f"Bewerte oder gewichte nicht — beschreibe nur die belegten Standpunkte und nenne, wo Belege fehlen."
    )


@mcp.prompt(title="Neutraler Themen-Überblick",
            description="Gibt einen neutralen, quellenbasierten Überblick über die Bandbreite der Positionen zu einem Thema.")
def standpunkte_neutral(thema: str) -> str:
    return (
        f"Gib einen **neutralen Überblick** über die Bandbreite der im Bundestag belegten Positionen zum Thema „{thema}“.\n\n"
        f"Vorgehen:\n"
        f"1. Mit `suche_reden_semantisch` die thematisch passenden Passagen finden, mit `suche_reden` exakte Stellen ergänzen.\n"
        f"2. Auffällige Positionen via `hole_rede` im Kontext absichern.\n"
        f"3. Fasse die **verschiedenen** Standpunkte zusammen — ohne Partei zu bevorzugen, ohne zu bewerten, "
        f"jede Position mit Quell-Anker. Mach Dissens und unklare/unbelegte Punkte explizit kenntlich."
    )


if __name__ == "__main__":
    _warmup_semantik()  # Modell im Hauptthread laden (sonst Worker-Thread-Deadlock, s. o.)
    if _transport == "streamable-http":
        # `mcp.run()` würde die Starlette-App intern NEU bauen → die Middleware ginge verloren.
        # Daher die App selbst holen, den Rate-Limit davorhängen und mit uvicorn starten
        # (identisch zu FastMCP.run_streamable_http_async, nur mit unserer Middleware).
        import uvicorn

        app = mcp.streamable_http_app()
        app.add_middleware(RateLimitMiddleware,
                           limiter=_SlidingWindowLimiter(_MCP_RATE_LIMIT, _MCP_RATE_WINDOW))
        uvicorn.run(app, host=mcp.settings.host, port=mcp.settings.port,
                    log_level=mcp.settings.log_level.lower())
    else:
        mcp.run(transport=_transport)  # stdio (lokale Clients: Claude Desktop/Code)
