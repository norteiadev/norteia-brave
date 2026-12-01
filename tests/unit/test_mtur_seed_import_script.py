"""The CLI of scripts/mtur_seed_import.py: dry run by default or with --dry-run, writes only with
--apply, and the two together are an error. The DB session and the import are faked."""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

_SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "mtur_seed_import.py"
_spec = importlib.util.spec_from_file_location("mtur_seed_import", _SCRIPT)
cli = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(cli)


class FakeSession:
    def __init__(self) -> None:
        self.committed = False

    def commit(self) -> None:
        self.committed = True

    def rollback(self) -> None:
        pass

    def close(self) -> None:
        pass


@pytest.fixture
def run(monkeypatch):
    calls: list[bool] = []
    session = FakeSession()
    monkeypatch.setattr(cli, "_get_session", lambda: (session, None))
    monkeypatch.setattr(
        cli.mtur_seed, "import_dir", lambda s, root, *, apply: calls.append(apply) or []
    )

    def _run(*args: str) -> tuple[int, list[bool], bool]:
        return cli.main(list(args)), calls, session.committed

    return _run


@pytest.mark.parametrize("flags", [(), ("--dry-run",)])
def test_dry_run_is_the_default_and_can_be_asked_for_explicitly(
    run, tmp_path, flags, capsys
) -> None:
    assert run(str(tmp_path), *flags) == (0, [False], False)
    assert "DRY RUN (nothing written)" in capsys.readouterr().out


def test_apply_writes_and_commits(run, tmp_path, capsys) -> None:
    assert run(str(tmp_path), "--apply") == (0, [True], True)
    assert "APPLY" in capsys.readouterr().out


def test_dry_run_and_apply_together_is_a_clear_error(run, tmp_path, capsys) -> None:
    with pytest.raises(SystemExit) as exc:
        run(str(tmp_path), "--dry-run", "--apply")
    assert exc.value.code == 2
    assert "--apply" in capsys.readouterr().err


def test_a_missing_directory_is_an_error_before_any_session(run, tmp_path, capsys) -> None:
    code, calls, _ = run(str(tmp_path / "nope"))
    assert (code, calls) == (2, [])
    assert "not a directory" in capsys.readouterr().err
