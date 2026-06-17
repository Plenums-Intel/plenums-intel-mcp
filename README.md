# Plenums-Intel — MCP-Server

> Mach die **amtlichen Plenarreden des Deutschen Bundestags** (WP20 + WP21) für deinen
> KI-Assistenten fragbar, über das [Model Context Protocol (MCP)](https://modelcontextprotocol.io).
> Acht **read-only** Tools, jede Antwort mit Quell-Anker (Sprecher · Fraktion · Datum ·
> Protokoll · TOP · `bundestag.de`-Link).

**Plenums-Intel** macht die Reden des Deutschen Bundestags durchsuchbar und agentisch befragbar,
sachlich und belegt, ohne politische Wertung. Dieses Repository enthält einen eigenständigen
**MCP-Server** für KI-Assistenten wie **Claude Desktop** oder **Claude Code** samt Daten-Pipeline.
Der Server ruft **kein** LLM auf und erzeugt **keine** eigenen Antworten — er gibt nur Fundstellen
aus den amtlichen Reden wortgetreu mit Quellenangabe zurück; das Sprachmodell sitzt beim Client.

> **Neutralität:** Kein normatives Scoring, keine Wertung, nur Fakten und Fundstellen.
> Dieses Projekt steht in **keiner** Verbindung zum Deutschen Bundestag.
>
> **Ohne Gewähr:** Die amtlichen Plenarprotokolle (amtliche Werke, § 5 UrhG, gemeinfrei) werden
> nach bestem Bemühen, aber **ohne Gewähr** für Richtigkeit, Vollständigkeit oder Aktualität
> bereitgestellt. Maßgeblich ist stets die amtliche Quelle, auf die jede Fundstelle verweist.
> Nutzung auf eigene Verantwortung (siehe [MIT-Lizenz](LICENSE)).

---

## Die 8 Tools

| Tool | Parameter | Liefert |
|---|---|---|
| `datenbestand` | – | `{protokolle, reden, redner, zeitspanne:[min,max]}`, also die Abdeckung. **Zuerst aufrufen.** |
| `suche_reden` | `suchbegriff`, `sprecher?`, `partei?`, `von?`, `bis?`, `limit=10` | Volltext-/Filtersuche (LIKE). Je Treffer Auszug + Quell-Anker. `von`/`bis` als ISO-Datum `YYYY-MM-DD`; `limit` auf 1 bis 50 begrenzt. |
| `suche_reden_semantisch` | `frage`, `limit=8` | Sinngemäße Suche (Vektor-Index, k-NN). Passagen mit Quell-Anker + `score` (0 bis 1). Setzt gebauten Embedding-Index voraus (s. u.). |
| `suche_reden_hybrid` | `suchbegriff`, `sprecher?`, `partei?`, `von?`, `bis?`, `limit=10` | **Empfohlener Default.** Kombiniert exakte (LIKE) und semantische Treffer und fusioniert sie per Reciprocal Rank Fusion zu einer Rangliste. Je Treffer Quell-Anker + `treffer_art` (`exakt`/`semantisch`/`beide`) + fusionierter `score`. |
| `hole_rede` | `rede_id` | Volltext einer Rede + Metadaten (Sprecher, Partei, Rolle, TOP, Quelle). `rede_id` stammt aus einem Suchergebnis. |
| `sprecher_profil` | `sprecher` | Profil (Namensteil reicht): Reden-Anzahl, Partei(en), Rolle, Zeitspanne, häufigste TOPs. |
| `vergleiche_sprecher` | `sprecher_a`, `sprecher_b`, `suchbegriff?`, `limit=5` | Reden zweier Sprecher gegenübergestellt, optional zu einem Thema. |
| `aggregiere_thema` | `suchbegriff`, `gruppiere_nach="partei"` | Häufigkeit eines Themas, gruppiert nach `partei` oder `sprecher`. |

Dazu 3 **Resources** (`bundestag://datenbestand`, `://parteien`, `://anleitung`) und 3
**Prompts** (`wer_sagt_was`, `vergleiche_parteien`, `standpunkte_neutral`).

Alle Tools sind **ausschließlich lesend**. Die Reden-DB wird read-only geöffnet
(`file:...?mode=ro`); der Server kann nichts verändern, und indirekte Prompt-Injection hat keinen
Schreibpfad als Angriffsfläche.

---

## Einbinden: zwei Wege

### Weg 1 (empfohlen): gehostete Instanz, ohne lokalen Aufbau

Die gehostete Instanz läuft unter **`https://mcp.plenums-intel.de/mcp`** (Streamable-HTTP). Kein
DB-Download, kein Index-Bau, immer der aktuelle Datenstand.

**Claude Code:**
```bash
claude mcp add --transport http bundestag https://mcp.plenums-intel.de/mcp
```

**Claude Desktop / projekt-scoped `.mcp.json`:**
```json
{
  "mcpServers": {
    "bundestag": {
      "url": "https://mcp.plenums-intel.de/mcp",
      "transport": "http"
    }
  }
}
```

### Weg 2: selbst hosten (lokal, stdio)

Du baust DB + Index lokal und registrierst den Server über stdio. Sinnvoll für Offline-Nutzung,
eigene Erweiterungen oder volle Datenhoheit.

---

## Selbst hosten: Schnellstart (Weg 2)

### 1. Voraussetzungen
- **Python 3.12+**
- Die Ingestion (`ingest.py`/`db.py`/`pipeline.py`/`stammdaten.py`) ist **stdlib-only**.
  Nur der MCP-Server braucht eine Abhängigkeit:

```bash
pip install -r requirements.txt
# Minimal reicht:  pip install "mcp>=1.0"
```

### 2. Daten beschaffen

Die SQLite-DB (`data/bundestag.sqlite`, inkl. fertigem Vektor-Index) ist **nicht im Repo** (zu
groß). Zwei Varianten:

**Variante A — fertige DB herunterladen (empfohlen, schnell):**
Der komplette Korpus (WP20 + WP21) inkl. Embedding-Index als versioniertes Release-Artefakt
(~286 MB gepackt, ~529 MB entpackt). Semantische/hybride Suche funktioniert damit sofort (passend
zum unten gepinnten `fastembed==0.8.0`).

```bash
mkdir -p data
curl -L -o data/bundestag.sqlite.gz \
  https://github.com/Plenums-Intel/plenums-intel-mcp/releases/latest/download/bundestag.sqlite.gz
gunzip data/bundestag.sqlite.gz
```

**Variante B — selbst aus dem amtlichen Open-Data-XML bauen:**
Volle Datenhoheit / Offline-Reproduktion. Höflich gedrosselt (Crawl-Delay), idempotent.

```bash
# Schneller Test (5 jüngste WP20-Sitzungen), danach Partei-Auflösung:
python pipeline.py last 20 5
python pipeline.py resolve-partei

# Voller Korpus (WP20 + WP21, lädt alle fehlenden Sitzungen, löst Partei automatisch auf):
python pipeline.py update

# Bestand prüfen:
python pipeline.py stats
```

### 3. Semantische + hybride Suche
`suche_reden_semantisch` und `suche_reden_hybrid` nutzen einen lokalen Embedding-Index. Bei
**Variante A** ist er bereits in der DB enthalten — du brauchst nur die Bibliotheken (das ONNX-Modell
lädt beim ersten Aufruf einmalig). Bei **Variante B** baust du ihn selbst mit `backfill`. Ohne Index
meldet sich die semantische Suche ab; die übrigen Tools laufen weiter.

```bash
pip install "fastembed==0.8.0" "sqlite-vec>=0.1.9"
python embeddings.py backfill          # NUR Variante B: einbetten + indexieren (resumierbar)
python embeddings.py suche "soziale Gerechtigkeit" 5   # Smoke-Check (beide Varianten)
```

Lokales ONNX-Modell `paraphrase-multilingual-MiniLM-L12-v2` (384d) via `fastembed`: **kein**
externer Dienst, **kein** torch. Der erste Lauf lädt das Modell einmalig herunter. `fastembed` ist
**exakt** auf `0.8.0` gepinnt (das Pooling driftet über Versionen; eine andere Version desynct
Query- von Index-Embeddings still). Auf Windows den Single-Process-Backfill nutzen
(`fastembed`-`parallel` ist dort unbrauchbar).

### 4. Lokal registrieren (stdio)

**Claude Code:**
```bash
claude mcp add bundestag -- python "/abs/pfad/zu/mcp_server.py"
```

Oder **projekt-scoped** über eine `.mcp.json`:
```json
{
  "mcpServers": {
    "bundestag": {
      "command": "python",
      "args": ["/abs/pfad/zu/mcp_server.py"]
    }
  }
}
```

**Claude Desktop:** In der `claude_desktop_config.json` (macOS:
`~/Library/Application Support/Claude/`, Windows: `%APPDATA%\Claude\`) denselben Block unter
`mcpServers` eintragen, dann Claude Desktop neu starten. Absolute Pfade verwenden.

> **Tipp (Windows):** Wenn `python` nicht im PATH der App liegt, den absoluten Interpreter-Pfad als
> `command` setzen, z. B. `C:\\Users\\<du>\\AppData\\Local\\Programs\\Python\\Python312\\python.exe`.

---

## Selbst gehostete HTTP-Instanz (optional)

Derselbe Server kann statt stdio auch Streamable-HTTP sprechen:

```bash
BUNDESTAG_MCP_TRANSPORT=streamable-http \
BUNDESTAG_MCP_ALLOWED_HOSTS=deine-domain.example  python mcp_server.py
# Endpunkt dann: http(s)://deine-domain.example/mcp
```

`BUNDESTAG_MCP_ALLOWED_HOSTS` (DNS-Rebinding-Schutz), `BUNDESTAG_MCP_HOST`/`_PORT` sind per Env
konfigurierbar. Hinter einen TLS-Reverse-Proxy stellen.

---

## Beispiel-Prompts

Sobald der Server registriert ist, einfach natürlich fragen, der Assistent wählt die Tools selbst:

- „Wie groß ist der Datenbestand?" → `datenbestand`
- „Was hat die SPD zum Thema Mindestlohn gesagt?" → `suche_reden` / `suche_reden_hybrid`
- „Finde Reden über soziale Gerechtigkeit, auch ohne das genaue Wort." → `suche_reden_semantisch`
- „Vergleiche, wie CDU/CSU und Grüne über Migration sprechen." → `vergleiche_sprecher`
- „Welche Fraktion spricht am meisten über Klimaschutz?" → `aggregiere_thema`
- „Zeig mir das Profil von <Name>." → `sprecher_profil`
- „Gib mir den vollen Wortlaut von Rede <id>." → `hole_rede`

---

## Verifizieren

```bash
python smoke_mcp_stdio.py     # vollständiger MCP-stdio-Handshake (E2E)
python smoke_mcp_http.py      # vollständiger MCP-Streamable-HTTP-Handshake (E2E)
python tools.py               # Schnelltest der Tool-Logik gegen die DB
python -m pytest tests/ -q    # Tool-Tests
```

---

## Wie es zusammenhängt

```
Bundestag Open Data (XML)
        │  ingest.py  (fetch + parse: rede / redner / TOP)
        ▼
   SQLite  (protokoll · redner · rede)   +  stammdaten.py  (Partei-Auflösung, Minister-Fallback)
        │  tools.py  (8 read-only Funktionen, jede mit Quell-Anker)
        ▼
   mcp_server.py  ──►  Claude Desktop / Claude Code
```

| Datei | Rolle |
|---|---|
| `mcp_server.py` | MCP-Toolserver (FastMCP, stdio oder Streamable-HTTP), exponiert die 8 Tools |
| `tools.py` | gemeinsamer read-only Tool-Kern über die Reden-DB |
| `embeddings.py` | semantische/hybride Suche (fastembed/MiniLM + sqlite-vec), optional |
| `ingest.py` · `db.py` · `pipeline.py` · `stammdaten.py` | Ingestion-Pipeline (stdlib-only) |
| `smoke_mcp_stdio.py` · `smoke_mcp_http.py` | E2E-Smokes (stdio + Streamable-HTTP) |

---

## Lizenz & Quellen

- **Daten:** Plenarprotokolle des Deutschen Bundestags sind amtliche Werke (§5 UrhG,
  gemeinfrei). Bezug über [Bundestag Open Data](https://www.bundestag.de/services/opendata).
  Bitte stets auf `bundestag.de` attribuieren. Dieses Tool nimmt **keine** politische Wertung vor.
- **Code-Lizenz:** [MIT](LICENSE), frei nutzbar, modifizierbar und weiterverteilbar
  (mit Copyright-/Lizenzhinweis).
