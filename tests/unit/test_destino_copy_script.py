"""The CLI of scripts/destino_copy.py: a dry run lists the destinations, their contexts and the
estimated cost without building any paid client; --apply refuses offline and an unpriced model.
The DB session and the lane are faked."""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

from brave.config.settings import AppConfig
from brave.domains.editorial.destino_copy import Target

_SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "destino_copy.py"
_spec = importlib.util.spec_from_file_location("destino_copy_script", _SCRIPT)
cli = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(cli)

TARGETS = [
    Target("3200102", "ES", "Afonso Cláudio", {"Região turística": "Montanhas Capixabas"}),
    Target("3200201", "ES", "Alegre", {}),
]


class FakeSession:
    def rollback(self) -> None:
        pass

    def close(self) -> None:
        pass


@pytest.fixture
def lane(monkeypatch):
    seen: dict = {}
    monkeypatch.setattr(cli, "_get_session", lambda: (FakeSession(), None))
    monkeypatch.setattr(
        cli,
        "pending_destinos",
        lambda s, uf, limit=None: seen.update(uf=uf, limit=limit) or TARGETS,
    )

    def no_paid_client(*a, **k):
        raise AssertionError("a dry run must not build any client")

    monkeypatch.setattr(cli, "clients_for", no_paid_client)
    monkeypatch.setattr(cli, "fill", no_paid_client)
    return seen


def test_the_default_destination_writer_is_the_cascade_writer() -> None:
    from brave.clients.llm import gemini_is_priced

    cfg = AppConfig()
    assert cfg.destino_copy_model == cfg.atrativo_cascade_model == "gemini-3.5-flash-lite"
    assert gemini_is_priced(cfg.destino_copy_model)
    assert cfg.destino_copy_est_usd_per_entity == pytest.approx(0.004)


def test_dry_run_lists_count_cost_and_contexts_without_paid_calls(
    lane, monkeypatch, capsys
) -> None:
    monkeypatch.setattr(cli, "_effective_config", lambda s: AppConfig())
    assert cli.main(["--uf", "es", "--limit", "5"]) == 0
    out = capsys.readouterr().out
    assert lane == {"uf": "ES", "limit": 5}
    assert "DRY RUN" in out and "2 destinations" in out
    assert "US$ 0.0080" in out  # 2 x 0.004
    assert "3200102 Afonso Cláudio" in out and "Região turística: Montanhas Capixabas" in out


def test_apply_refuses_offline(lane, monkeypatch, capsys) -> None:
    monkeypatch.setattr(cli, "_effective_config", lambda s: AppConfig(run_real_externals=False))
    assert cli.main(["--uf", "ES", "--apply"]) == 2
    assert "RUN_REAL_EXTERNALS" in capsys.readouterr().err


def test_apply_refuses_an_unpriced_model(lane, monkeypatch, capsys) -> None:
    monkeypatch.setattr(
        cli,
        "_effective_config",
        lambda s: AppConfig(run_real_externals=True, destino_copy_model="gemini-0-unpriced"),
    )
    assert cli.main(["--uf", "ES", "--apply"]) == 2
    assert "no Gemini price" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("gemini", "parallel", "missing"),
    [("", "test-parallel", "BRAVE_LLM_GEMINI_API_KEY"), ("test-gemini", "", "PARALLEL_API_KEY")],
)
def test_apply_refuses_a_missing_key_before_any_paid_call(
    lane, monkeypatch, capsys, gemini, parallel, missing
) -> None:
    """Like the atrativo cascade (factory.check_search): a missing key is a clear error and not
    one search is paid (clients_for / fill would raise in this fixture)."""
    from brave.config.settings import LLMConfig

    cfg = AppConfig(
        run_real_externals=True, llm=LLMConfig(gemini_api_key=gemini), parallel_api_key=parallel
    )
    monkeypatch.setattr(cli, "_effective_config", lambda s: cfg)
    assert cli.main(["--uf", "ES", "--apply"]) == 2
    assert missing in capsys.readouterr().err
