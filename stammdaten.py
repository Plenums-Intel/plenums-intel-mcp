#!/usr/bin/env python3
"""MdB-Stammdaten → Partei-Auflösung (OQ-7), stdlib-only.

Quelle: Bundestag Open Data, „Biografische Daten aller Abgeordneten seit 1949".
Das `<ID>`-Schema deckt sich mit der `redner id` im Protokoll; `<PARTEI_KURZ>` liefert
die Partei (z. B. CSU) — auch für Regierungsmitglieder, die im Protokoll keine `<fraktion>`
tragen. Nicht-MdB-Minister (kein Stammdaten-Eintrag) deckt MINISTER_FALLBACK ab.
"""
from __future__ import annotations

import io
import urllib.request
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path

DATA_DIR = Path(__file__).parent / "data"
ZIP_URL = "https://www.bundestag.de/resource/blob/472878/c1a07a64c9ea8c687df6634f2d9d805b/mdb-stammdaten-data.zip"
XML_PATH = DATA_DIR / "mdb-stammdaten.xml"

# Statischer Fallback für Regierungsmitglieder ohne MdB-Stammdaten-Eintrag
# (synthetische 99999xxxx-IDs = Nicht-MdB-Minister/Bundesrat). Partei verifiziert
# (Bundestag-Textarchiv, Wikipedia, Landesregierungs-/Bundesrats-Seiten). Wächst mit
# Vollimport/WP20. Grünen-String exakt wie in der DB ("BÜNDNIS 90/DIE GRÜNEN").
GRUENE = "BÜNDNIS 90/DIE GRÜNEN"
MINISTER_FALLBACK: dict[str, str] = {
    # --- WP21-Kabinett / Bundesrat (Session 004) ---
    "999990151": "SPD",        # Stefanie Hubig — BM der Justiz
    "999990152": "CDU",        # Karin Prien — BM für Bildung, Familie, Senioren, Frauen, Jugend
    "999990153": "parteilos",  # Karsten Wildberger — BM für Digitales und Staatsmodernisierung
    "999990154": "parteilos",  # Wolfram Weimer — Staatsminister für Kultur (BKAmt)
    "999990145": "SPD",        # Christian Pegel — Minister Mecklenburg-Vorpommern (Bundesrat)
    "999990158": "CDU",        # Regina Kraushaar — Staatsministerin Sachsen (Bundesrat)

    # --- WP20-Bundesminister (Kabinett Scholz) (Session 006) ---
    "999990119": "SPD",        # Nancy Faeser — BM des Innern und für Heimat
    "999990120": "SPD",        # Klara Geywitz — BM für Wohnen, Stadtentwicklung und Bauwesen
    "999990074": "SPD",        # Svenja Schulze — BM für wirtschaftliche Zusammenarbeit und Entwicklung
    "999990093": "SPD",        # Boris Pistorius — BM der Verteidigung
    "999990121": "SPD",        # Wolfgang Schmidt — BM für besondere Aufgaben (Chef BKAmt)
    "999990146": "SPD",        # Dr. Jörg Kukies — BM der Finanzen (ab 2024)
    "999990122": GRUENE,       # Anne Spiegel — BM für Familie, Senioren, Frauen und Jugend

    # --- WP20-Länder/Bundesrat (Session 006) ---
    "999990099": "SPD",        # Manuela Schwesig — MP Mecklenburg-Vorpommern
    "999990133": "SPD",        # Anke Rehlinger — MP Saarland
    "999990148": "SPD",        # Stephan Weil — MP Niedersachsen
    "999990149": "SPD",        # Alexander Schweitzer — MP Rheinland-Pfalz
    "999990082": "SPD",        # Dr. Dietmar Woidke — MP Brandenburg
    "999990124": "SPD",        # Dr. Andreas Bovenschulte — Bürgermeister Bremen
    "999990131": "SPD",        # Dr. Jörg Steinbach — Minister Brandenburg
    "999990136": "SPD",        # Daniela Behrens — Ministerin Niedersachsen
    "999990094": "CDU",        # Dr. Reiner Haseloff — MP Sachsen-Anhalt
    "999990150": "CDU",        # Boris Rhein — MP Hessen
    "999990125": "CDU",        # Sven Schulze — Minister Sachsen-Anhalt
    "999990127": "CDU",        # Peter Beuth — Staatsminister Hessen
    "999990138": "CDU",        # Dr. Roman Poseck — Innenminister Hessen (CDU-Mitglied seit 2006)
    "999990139": "CDU",        # Thomas Schmidt — Staatsminister Sachsen
    "999990140": "CDU",        # Dr. Kristina Sinemus — Digitalministerin Hessen (CDU-Mitglied)
    "999990143": "CDU",        # Marion Gentges — Ministerin Baden-Württemberg
    "999990155": "CDU",        # Dr. Nicole Hoffmeister-Kraut — Ministerin Baden-Württemberg
    "999990157": "CDU",        # Christian Heinz — Staatsminister Hessen
    "999990147": "CSU",        # Dr. Markus Söder — MP Bayern
    "999990141": "CSU",        # Judith Gerlach — Staatsministerin Bayern
    "999990078": "FDP",        # Dr. Joachim Stamp — Minister Nordrhein-Westfalen
    "999990137": GRUENE,       # Bettina Jarasch — Senatorin Berlin
    "999990156": GRUENE,       # Katrin Eder — Staatsministerin Rheinland-Pfalz
    "999990144": "parteilos",  # Dr. Felor Badenberg — Justizsenatorin Berlin (CDU-nominiert; CDU-Mitglied erst ab 05/2024)
    # 999990134 / "11005217 999990074": verklebte Quell-Datensätze → REDNER_KORREKTUR (OQ-9).
}

# Kanonisierung von Partei-Strings: Varianten aus dem Quell-XML auf die DB-Kanonform
# abbilden (verhindert getrennte Aggregations-Buckets). OQ-9.
PARTEI_NORM: dict[str, str] = {
    "DIE LINKE": "DIE LINKE.",   # Protokoll-Fraktion ohne Punkt ↔ Stammdaten "DIE LINKE."
}

# Korrektur einzelner Redner-Datensätze, die das amtliche Quell-XML fehlerhaft
# ausliefert (verklebte/verdoppelte <name>-Blöcke). Wahrheit aus dem inline gerenderten
# Sprechernamen + Redeinhalt verifiziert. Key = `redner id` im Protokoll (OQ-9).
REDNER_KORREKTUR: dict[str, dict[str, str]] = {
    # 20-082 ID208205200: Quell-XML verklebt zwei Personen ("Dirk-UlrichLena Mende Kreck").
    # Echte Sprecherin laut Inline-Name "Dr. Lena Kreck, Senatorin (Berlin)" + Inhalt (DIE LINKE).
    "999990134": {"titel": "Dr.", "vorname": "Lena", "nachname": "Kreck",
                  "name": "Dr. Lena Kreck", "partei": "DIE LINKE."},
    # Verdoppelter Block: id "11005217 999990074", "SvenjaSvenja SchulzeSchulze", "SPDSPD".
    # Svenja Schulze — BM für wirtschaftl. Zusammenarbeit und Entwicklung, SPD.
    "11005217 999990074": {"titel": "", "vorname": "Svenja", "nachname": "Schulze",
                           "name": "Svenja Schulze", "partei": "SPD"},
}


def normalisiere_partei(partei: str) -> str:
    """Partei-String auf DB-Kanonform bringen (z. B. 'DIE LINKE' → 'DIE LINKE.')."""
    return PARTEI_NORM.get(partei, partei)


def fetch(force: bool = False) -> Path:
    if XML_PATH.exists() and not force:
        return XML_PATH
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    req = urllib.request.Request(ZIP_URL, headers={"User-Agent": "Mozilla/5.0 (BundestagIntelligence/0.0)"})
    data = urllib.request.urlopen(req, timeout=120).read()
    zf = zipfile.ZipFile(io.BytesIO(data))
    name = next(n for n in zf.namelist() if n.upper().endswith(".XML"))
    XML_PATH.write_bytes(zf.read(name))
    return XML_PATH


def load_partei_map(path: Path | None = None) -> dict[str, str]:
    """ID → PARTEI_KURFZ (nbsp normalisiert). Plus statischer Minister-Fallback."""
    root = ET.parse(path or fetch()).getroot()
    out: dict[str, str] = {}
    for m in root.iter("MDB"):
        mid = (m.findtext("ID") or "").strip()
        partei = (m.findtext("BIOGRAFISCHE_ANGABEN/PARTEI_KURZ") or "").replace("\xa0", " ").strip()
        if mid and partei:
            out[mid] = partei
    out.update(MINISTER_FALLBACK)
    return out


if __name__ == "__main__":
    m = load_partei_map()
    print(f"Partei-Map: {len(m)} Einträge (XML: {XML_PATH})")
