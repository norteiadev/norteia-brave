"""Pre-flight check of the two TA cURLs a UF sync needs. One OK/WARN/FAIL line each.

- Paginação (ta_paginacao.curl): the GET of a UF's Attractions listing page
  (Attractions-gNNN-Activities…) with its datadome cookie. Since 02/12/2026 TA's
  listing makes no GraphQL call in the browser; the sweep's listing qid is pinned in
  the client, so only the cookies matter.
- Página Brazil (ta_brazil.curl): a load of the Brazil attractions page
  (g294280) with a fresh datadome cookie — DataDome 403s the attraction
  pages on a stale one while the listing still answers (24/10, 28/10).
"""

import contextlib
import importlib.util
import io
import re
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[4]
DIR = ROOT / "scripts" / "single_attraction"
MAX_AGE_H = 6


def check(name: str, label: str, test) -> None:
    path = DIR / name
    if not path.is_file():
        print(f"FAIL  cURL {label} ausente: salve em scripts/single_attraction/{name}")
        return
    age_h = (time.time() - path.stat().st_mtime) / 3600
    try:
        problem, note = test(path.read_text(encoding="utf-8"))
    except Exception as exc:  # a crash would print no FAIL line and preflight.sh would count 0
        problem, note = f"ilegível ({type(exc).__name__})", ""
    if problem:
        print(f"FAIL  cURL {label}: {problem} (references/events.md › TA session)")
        return
    if note:
        print(f"WARN  cURL {label}: {note}")
    if age_h > MAX_AGE_H:
        print(f"WARN  cURL {label} tem {age_h:.0f} h: capture de novo antes de uma UF grande")
    elif not note:
        print(f"OK    cURL {label} ({age_h:.1f} h)")


def injectable(curl: str) -> str:
    """What the inject would refuse, judged by the parser that builds its payload
    (scripts/ta_bootstrap.py): no datadome cookie. The canary judges the rest."""
    spec = importlib.util.spec_from_file_location(
        "ta_bootstrap", ROOT / "scripts" / "ta_bootstrap.py"
    )
    ta_bootstrap = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(ta_bootstrap)
    with contextlib.redirect_stderr(io.StringIO()):  # its per-qid warnings are not ours
        parsed = ta_bootstrap.parse_curl(curl)
    if "datadome" not in parsed["cookies"]:
        return "sem cookie datadome"
    return ""


def paginacao(curl: str) -> tuple[str, str]:
    if problem := injectable(curl):
        return problem, ""
    if not re.search(r"Attractions-g\d+-Activities", curl):
        return "não veio de uma página de listagem (Attractions-g…-Activities)", ""
    return "", ""


def brazil(curl: str) -> tuple[str, str]:
    if problem := injectable(curl):
        return problem, ""
    if "g294280" not in curl:
        return "não veio da página Brazil (g294280)", ""
    return "", ""


if __name__ == "__main__":
    check("ta_paginacao.curl", "paginação", paginacao)
    check("ta_brazil.curl", "página Brazil", brazil)
    sys.exit(0)
