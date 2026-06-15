"""pytest-Setup für die Tool-Tests.

Hängt das Repo-Wurzelverzeichnis an den Importpfad (Tests liegen in `tests/`), damit
`import tools` ohne Paket-Installation funktioniert.
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
