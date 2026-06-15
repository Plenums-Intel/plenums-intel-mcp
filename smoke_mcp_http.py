#!/usr/bin/env python3
"""End-to-End-Smoke-Test der gehosteten MCP-Instanz über echtes Streamable-HTTP.

Startet `mcp_server.py` als Subprozess im HTTP-Transport (`BUNDESTAG_MCP_TRANSPORT=
streamable-http`) auf einem freien Loopback-Port, wartet bis der Port offen ist (der
Modell-Warmup läuft VOR `mcp.run()`, der Port öffnet also erst, wenn der Server bereit
ist) und führt denselben Handshake wie der stdio-Smoke durch
(initialize → tools/list → tools/call → resources/list + read → prompts/list + get).
Prüft, dass die 8 Tools, 3 Resources und 3 Prompts auch über HTTP registriert sind und
`datenbestand`/`suche_reden_hybrid` real über die DB antworten.

Lauf:  python smoke_mcp_http.py
"""
from __future__ import annotations

import asyncio
import os
import socket
import sys
from pathlib import Path

from mcp import ClientSession
from mcp.client.streamable_http import streamablehttp_client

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


def _freier_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _warte_auf_port(port: int, timeout: float = 90.0) -> bool:
    """Pollt den Loopback-Port; True, sobald er Verbindungen annimmt (Server bereit)."""
    import time
    ende = time.monotonic() + timeout
    while time.monotonic() < ende:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.settimeout(1.0)
            if s.connect_ex(("127.0.0.1", port)) == 0:
                return True
        time.sleep(0.5)
    return False


async def _handshake(url: str) -> int:
    # streamablehttp_client liefert ein 3-Tupel (read, write, get_session_id).
    async with streamablehttp_client(url) as (read, write, _):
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
    return 0


def main() -> int:
    import subprocess

    port = _freier_port()
    env = {
        **os.environ,
        "BUNDESTAG_MCP_TRANSPORT": "streamable-http",
        "BUNDESTAG_MCP_HOST": "127.0.0.1",
        "BUNDESTAG_MCP_PORT": str(port),
        "BUNDESTAG_MCP_ALLOWED_HOSTS": f"127.0.0.1:{port},localhost:{port}",
    }
    proc = subprocess.Popen([sys.executable, SERVER], env=env)
    try:
        if not _warte_auf_port(port):
            raise SystemExit(f"[FAIL] MCP-HTTP-Server kam auf Port {port} nicht hoch.")
        url = f"http://127.0.0.1:{port}/mcp"
        rc = asyncio.run(_handshake(url))
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
    print("[OK] MCP-streamable-http-Handshake vollstaendig.")
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
