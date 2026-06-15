#!/usr/bin/env python3
"""End-to-End-Smoke-Test des MCP-Servers über echtes stdio-JSON-RPC.

Startet `mcp_server.py` als Subprozess, führt den MCP-Handshake durch
(initialize → tools/list → tools/call → resources/list + read → prompts/list + get)
und prüft, dass die 8 Tools, 3 Resources und 3 Prompts registriert sind und
`datenbestand`/`suche_reden_hybrid` real über die DB antworten.

Lauf:  python smoke_mcp_stdio.py
"""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

SERVER = str(Path(__file__).parent / "mcp_server.py")
ERWARTETE_TOOLS = {
    "datenbestand", "suche_reden", "hole_rede",
    "sprecher_profil", "vergleiche_sprecher", "aggregiere_thema",
    "suche_reden_semantisch", "suche_reden_hybrid",
}
ERWARTETE_RESOURCES = {
    "bundestag://datenbestand", "bundestag://parteien", "bundestag://anleitung",
}
ERWARTETE_PROMPTS = {"wer_sagt_was", "vergleiche_parteien", "standpunkte_neutral"}


async def main() -> int:
    params = StdioServerParameters(command=sys.executable, args=[SERVER])
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()

            tools = await session.list_tools()
            namen = {t.name for t in tools.tools}
            fehlend = ERWARTETE_TOOLS - namen
            assert not fehlend, f"Tools fehlen: {fehlend}"
            print(f"[OK] tools/list: {len(namen)} Tools -> {sorted(namen)}")

            res = await session.call_tool("datenbestand", {})
            text = res.content[0].text if res.content else "(leer)"
            assert not res.isError, f"datenbestand meldete Fehler: {text}"
            print(f"[OK] tools/call datenbestand -> {text[:200]}")

            hyb = await session.call_tool("suche_reden_hybrid", {"suchbegriff": "Klimaschutz", "limit": 5})
            htext = hyb.content[0].text if hyb.content else "(leer)"
            assert not hyb.isError, f"suche_reden_hybrid meldete Fehler: {htext}"
            assert "treffer_art" in htext, "Hybrid-Treffer ohne treffer_art-Feld"
            print(f"[OK] tools/call suche_reden_hybrid -> {htext[:160].replace(chr(10),' ')}…")

            resources = await session.list_resources()
            uris = {str(r.uri) for r in resources.resources}
            fehlend_r = ERWARTETE_RESOURCES - uris
            assert not fehlend_r, f"Resources fehlen: {fehlend_r}"
            print(f"[OK] resources/list: {len(uris)} -> {sorted(uris)}")

            inhalt = await session.read_resource("bundestag://parteien")
            rtext = inhalt.contents[0].text if inhalt.contents else "(leer)"
            assert "parteien" in rtext, "parteien-Resource ohne erwarteten Inhalt"
            print(f"[OK] resources/read bundestag://parteien -> {rtext[:120].replace(chr(10),' ')}…")

            prompts = await session.list_prompts()
            pnamen = {p.name for p in prompts.prompts}
            fehlend_p = ERWARTETE_PROMPTS - pnamen
            assert not fehlend_p, f"Prompts fehlen: {fehlend_p}"
            print(f"[OK] prompts/list: {len(pnamen)} -> {sorted(pnamen)}")

            got = await session.get_prompt("wer_sagt_was", {"thema": "Klimaschutz"})
            assert got.messages, "wer_sagt_was lieferte keine Nachrichten"
            print(f"[OK] prompts/get wer_sagt_was -> {len(got.messages)} Nachricht(en)")
    print("[OK] MCP-stdio-Handshake vollstaendig.")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
