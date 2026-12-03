"""Pre-flight's TA cURL checker (.claude/skills/run-uf-sync/scripts/check_curls.py)."""

from __future__ import annotations

import importlib.util
import json
import os
import time
from pathlib import Path

import pytest

_SCRIPT = Path(__file__).resolve().parents[2] / ".claude/skills/run-uf-sync/scripts/check_curls.py"
_spec = importlib.util.spec_from_file_location("check_curls", _SCRIPT)
check_curls = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(check_curls)

_TELEMETRY = {
    "variables": {"events": []},
    "extensions": {"preRegisteredQueryId": "636d0b9184b2fc29"},
}


def _get(page: str, cookie: str = "datadome=abc; TASID=X") -> str:
    """DevTools Copy-as-cURL of a page load (no body)."""
    return (
        f"curl 'https://www.tripadvisor.com.br/{page}' \\\n"
        "  -H 'accept: text/html' \\\n"
        f"  -b '{cookie}' \\\n"
        "  -H 'user-agent: Mozilla/5.0'"
    )


def _post(batch: list, referer: str) -> str:
    return (
        "curl --url 'https://www.tripadvisor.com.br/data/graphql/ids' \\\n"
        "  -b 'datadome=abc; TASID=X' \\\n"
        f"  -H 'referer: https://www.tripadvisor.com.br/Attractions-{referer}.html' \\\n"
        f"  --data-raw '{json.dumps(batch)}'"
    )


_SP = "Attractions-g303598-Activities-oa30-State_of_Sao_Paulo.html"


def test_paginacao_passes_the_listing_page_get():
    """02/12/2026: TA's listing makes no GraphQL call; the page GET carries the cookies."""
    assert check_curls.paginacao(_get(_SP)) == ("", "")


def test_paginacao_needs_datadome():
    problem, _ = check_curls.paginacao(_get(_SP, cookie="TASID=X"))
    assert "datadome" in problem


def test_paginacao_needs_a_listing_page():
    problem, _ = check_curls.paginacao(_get("Attraction_Review-g303631-d1-Reviews-X.html"))
    assert "listagem" in problem


def test_brazil_accepts_a_telemetry_only_batch():
    """The inject no longer needs query_ids (qid pinned): the cookies are what count."""
    assert check_curls.brazil(_post([_TELEMETRY], referer="g294280")) == ("", "")


def test_brazil_needs_the_brazil_page():
    problem, _ = check_curls.brazil(_get(_SP))
    assert "g294280" in problem


@pytest.mark.parametrize(
    ("note", "age_h", "expected"),
    [
        ("", 1, ["OK"]),
        ("qid", 1, ["WARN"]),
        ("", 10, ["WARN"]),
        ("qid", 10, ["WARN", "WARN"]),
    ],
)
def test_check_prints_one_line_per_signal(tmp_path, monkeypatch, capsys, note, age_h, expected):
    monkeypatch.setattr(check_curls, "DIR", tmp_path)
    f = tmp_path / "x.curl"
    f.write_text("curl")
    old = time.time() - age_h * 3600
    os.utime(f, (old, old))
    check_curls.check("x.curl", "x", lambda _curl: ("", note))
    assert [line.split()[0] for line in capsys.readouterr().out.splitlines()] == expected
