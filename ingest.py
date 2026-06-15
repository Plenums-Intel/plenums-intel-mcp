#!/usr/bin/env python3
"""Phase-0 Ingestion-Prototyp: Bundestags-Plenarprotokoll-XML → normalisierte Reden.

Quelle: Open Data, stabiles Muster
    https://dserver.bundestag.de/btp/<wp>/<wp><nnn-3stellig>.xml
Format: dbtplenarprotokoll-DTD (strukturiert, mit <rede>/<redner id=...>/<tagesordnungspunkt>).

Stdlib-only (kein externes Paket). CLI:
    python ingest.py fetch <wp> <sitzung>     # XML nach data/ laden
    python ingest.py parse <pfad-zur-xml>      # parsen → data/<basename>.reden.json + Stats
    python ingest.py run   <wp> <sitzung>      # fetch + parse in einem
"""
from __future__ import annotations

import dataclasses
import json
import sys
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path

DATA_DIR = Path(__file__).parent / "data"
URL_TMPL = "https://dserver.bundestag.de/btp/{wp}/{wp}{nnn:03d}.xml"

# <p>-Klassen, die KEIN Redetext sind (Sprecher-Zeile + Anlagen/Listen/Drucksachen)
NON_SPEECH_KLASSEN = {
    "redner", "AL_Namen", "AL_Partei", "Anlage_2", "Anlage_3",
    "T_Drs", "T_NaS", "T_Beratung", "T_ZP_NaS",
}


@dataclasses.dataclass
class Redner:
    id: str | None
    titel: str
    vorname: str
    nachname: str
    fraktion: str        # Partei/Fraktion (bei MdB); bei Regierungsmitgliedern leer
    rolle: str           # rolle_lang, z. B. "Bundesminister des Innern" (sonst leer)
    rolle_kurz: str      # z. B. "Bundesminister BMI"

    @property
    def name(self) -> str:
        return " ".join(p for p in (self.titel, self.vorname, self.nachname) if p).strip()


@dataclasses.dataclass
class Rede:
    rede_id: str | None
    top: str | None
    redner: Redner
    text: str
    zwischenrufe: list[str]
    n_absaetze: int


@dataclasses.dataclass
class Protokoll:
    wp: str
    sitzung_nr: str
    datum: str
    ort: str
    quelle_url: str
    reden: list[Rede]


def _txt(el: ET.Element | None) -> str:
    return "".join(el.itertext()).strip() if el is not None else ""


def fetch(wp: int, sitzung: int) -> Path:
    url = URL_TMPL.format(wp=wp, nnn=sitzung)
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (BundestagIntelligence/0.0)"})
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    out = DATA_DIR / f"{wp}{sitzung:03d}.xml"
    with urllib.request.urlopen(req, timeout=60) as r:
        out.write_bytes(r.read())
    print(f"FETCHED {url} -> {out} ({out.stat().st_size} bytes)")
    return out


def _parse_redner(rede: ET.Element) -> Redner:
    r = rede.find(".//redner")
    name = r.find("name") if r is not None else None
    g = (lambda tag: _txt(name.find(tag)) if name is not None else "")
    rolle_el = name.find("rolle") if name is not None else None
    return Redner(
        id=(r.get("id") if r is not None else None),
        titel=g("titel"),
        vorname=g("vorname"),
        nachname=g("nachname"),
        fraktion=g("fraktion"),  # bei Regierungsmitgliedern leer (kein <fraktion>)
        rolle=_txt(rolle_el.find("rolle_lang")) if rolle_el is not None else "",
        rolle_kurz=_txt(rolle_el.find("rolle_kurz")) if rolle_el is not None else "",
    )


def _parse_rede(rede: ET.Element, top: str | None) -> Rede:
    absaetze: list[str] = []
    zwischenrufe: list[str] = []
    for child in rede:
        if child.tag == "p" and child.get("klasse") not in NON_SPEECH_KLASSEN:
            t = _txt(child)
            if t:
                absaetze.append(t)
        elif child.tag == "kommentar":
            t = _txt(child)
            if t:
                zwischenrufe.append(t)
    return Rede(
        rede_id=rede.get("id"),
        top=top,
        redner=_parse_redner(rede),
        text="\n".join(absaetze),
        zwischenrufe=zwischenrufe,
        n_absaetze=len(absaetze),
    )


def parse(xml_path: Path) -> Protokoll:
    root = ET.parse(xml_path).getroot()
    reden: list[Rede] = []
    # Reden liegen unter <tagesordnungspunkt top-id="...">; TOP als Kontext mitführen.
    for top_el in root.iter("tagesordnungspunkt"):
        top = top_el.get("top-id")
        for rede in top_el.findall(".//rede"):
            reden.append(_parse_rede(rede, top))
    # Sicherheitsnetz: Reden außerhalb eines TOP (sollte selten sein) nicht verlieren.
    seen = {id(r) for top_el in root.iter("tagesordnungspunkt") for r in top_el.findall(".//rede")}
    for rede in root.iter("rede"):
        if id(rede) not in seen:
            reden.append(_parse_rede(rede, None))
    return Protokoll(
        wp=root.get("wahlperiode", ""),
        sitzung_nr=root.get("sitzung-nr", ""),
        datum=root.get("sitzung-datum", ""),
        ort=root.get("sitzung-ort", ""),
        quelle_url=URL_TMPL.format(wp=int(root.get("wahlperiode")), nnn=int(root.get("sitzung-nr"))),
        reden=reden,
    )


def _verify(p: Protokoll) -> None:
    print(f"\n=== Protokoll WP{p.wp} Sitzung {p.sitzung_nr} ({p.datum}, {p.ort}) ===")
    print(f"Quelle: {p.quelle_url}")
    print(f"Reden gesamt: {len(p.reden)}")
    ohne_id = [r for r in p.reden if not r.redner.id]
    ohne_text = [r for r in p.reden if not r.text.strip()]
    print(f"  davon ohne Redner-ID: {len(ohne_id)}   ohne Redetext: {len(ohne_text)}")
    from collections import Counter
    frakt = Counter((r.redner.fraktion or r.redner.rolle or "?") for r in p.reden)
    print(f"  Fraktionen/Rollen: {dict(frakt)}")
    chars = sum(len(r.text) for r in p.reden)
    zwr = sum(len(r.zwischenrufe) for r in p.reden)
    print(f"  Redetext gesamt: {chars} Zeichen   Zwischenrufe: {zwr}")
    if p.reden:
        ex = next((r for r in p.reden if r.text.strip()), p.reden[0])
        print("\n  Beispiel-Rede:")
        print(f"    {ex.redner.name} ({ex.redner.fraktion or ex.redner.rolle}) | id={ex.redner.id} | {ex.top} | rede_id={ex.rede_id}")
        print(f"    Text-Anfang: {ex.text[:160]!r}")
        if ex.zwischenrufe:
            print(f"    Zwischenruf[0]: {ex.zwischenrufe[0][:80]!r}")


def _to_json(p: Protokoll, out: Path) -> None:
    payload = {
        "wp": p.wp, "sitzung_nr": p.sitzung_nr, "datum": p.datum,
        "ort": p.ort, "quelle_url": p.quelle_url,
        "reden": [
            {
                "rede_id": r.rede_id, "top": r.top,
                "redner": dataclasses.asdict(r.redner),
                "redner_name": r.redner.name,
                "text": r.text, "zwischenrufe": r.zwischenrufe,
                "n_absaetze": r.n_absaetze,
            }
            for r in p.reden
        ],
    }
    out.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\nWROTE {out} ({out.stat().st_size} bytes)")


def main(argv: list[str]) -> int:
    try:  # Windows-Konsole (cp1252) → UTF-8
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass
    if len(argv) < 2:
        print(__doc__)
        return 2
    cmd = argv[1]
    if cmd == "fetch" and len(argv) == 4:
        fetch(int(argv[2]), int(argv[3]))
    elif cmd == "parse" and len(argv) == 3:
        xml_path = Path(argv[2])
        p = parse(xml_path)
        _verify(p)
        _to_json(p, xml_path.with_suffix(".reden.json"))
    elif cmd == "run" and len(argv) == 4:
        xml_path = fetch(int(argv[2]), int(argv[3]))
        p = parse(xml_path)
        _verify(p)
        _to_json(p, xml_path.with_suffix(".reden.json"))
    else:
        print(__doc__)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
