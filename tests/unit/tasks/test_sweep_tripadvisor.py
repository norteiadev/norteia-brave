"""Unit tests for sweep_tripadvisor fail-fast session error behaviour (plan 12-04).

Tests verify:
  - SessionMissingError → immediate return, no self.retry called, needs_bootstrap key set
  - SessionExpiredError mid-sweep → immediate return, no retry, needs_bootstrap key set
  - Generic RuntimeError → self.retry IS called (regression)
  - SessionMissingError does NOT create a PoisonQuarantine row

All tests run 100% offline (fakeredis, no DB needed, no real TripAdvisor calls).
"""

from __future__ import annotations

import contextlib
import uuid
from collections.abc import AsyncIterator
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import fakeredis
import pytest
from celery.exceptions import Retry

from brave.config.settings import ScoreConfig
from brave.domains.tripadvisor import sweep_progress
from brave.domains.tripadvisor.client import SessionExpiredError, SessionMissingError
from brave.domains.tripadvisor.ibge import IbgeMunicipio
from tests.fakes.fake_nominatim import FakeGeocoderClient
from tests.fakes.fake_tripadvisor import FakeTripAdvisorClient

# The Redis key that sweep_tripadvisor sets when it fails fast on session errors.
_TA_NEEDS_BOOTSTRAP_KEY = "brave:ta:needs_bootstrap"

# All-Brazil geoId driven by the bulk national branch (Phase 15, TA-12).
_GEO_ID_BR = 294280


class _StubMissingSessionClient:
    """TripAdvisorClient-shaped stub that raises SessionMissingError on first use."""

    def __init__(self, *args, **kwargs):
        pass

    def _get_session(self):
        raise SessionMissingError("no session in Redis")

    async def fetch_destinations(self, *args, **kwargs):
        raise SessionMissingError("no session in Redis")

    async def fetch_attractions(self, *args, **kwargs):
        raise SessionMissingError("no session in Redis")


class _StubExpiredSessionClient:
    """Stub client that raises SessionExpiredError on fetch_destinations (mid-sweep expiry)."""

    def __init__(self, *args, **kwargs):
        pass

    def _get_session(self):
        return {"cookies": {}, "query_ids": {}, "user_agent": "", "acquired_at": ""}

    async def fetch_destinations(self, *args, **kwargs):
        raise SessionExpiredError("403 DataDome block")

    async def fetch_attractions(self, *args, **kwargs):
        raise SessionExpiredError("403 DataDome block")


class _StubGenericErrorClient:
    """Stub client that raises a generic RuntimeError (non-session error)."""

    def __init__(self, *args, **kwargs):
        pass

    def _get_session(self):
        return {"cookies": {}, "query_ids": {}, "user_agent": "", "acquired_at": ""}

    async def fetch_destinations(self, *args, **kwargs):
        raise RuntimeError("unexpected network error")

    async def fetch_attractions(self, *args, **kwargs):
        raise RuntimeError("unexpected network error")


def _run_sweep_with_stub_client(stub_client_class, fake_redis, monkeypatch):
    """Helper: patch pipeline to use a stub TripAdvisorClient + fakeredis, run sweep.

    Patching strategy:
    - patch pipeline.clients_for so the sweep gets the stub TA client (+ a Null geocoder).
    - patch redis.from_url to return fakeredis (for both the client and _mark_needs_bootstrap).
    - patch _get_session (SQLAlchemy factory) to return mock DB session/engine.
    - patch load_ibge_municipios to return empty list.
    - patch TripAdvisorAtrativosIngest so that its produce() raises the exception from
      the stub client directly (destinos step removed — oa3).
    """
    # Build a mock ScoreConfig
    mock_score_config = MagicMock()

    # Build mock DB session / engine (SQLAlchemy _get_session factory)
    mock_db_session = MagicMock()
    mock_db_session.execute.return_value = MagicMock(all=lambda: [])
    mock_db_engine = MagicMock()

    # Build stub TA client instance
    stub_client = stub_client_class()

    from brave.clients.factory import Clients  # noqa: PLC0415
    from brave.clients.null_nominatim import NullGeocoderClient  # noqa: PLC0415

    monkeypatch.setattr(
        "brave.tasks.pipeline.clients_for",
        lambda *a, **k: Clients(tripadvisor=stub_client, geocoder=NullGeocoderClient()),
    )

    # Patch the effective-config loader (score seam)
    monkeypatch.setattr(
        "brave.tasks.pipeline.load_effective_config",
        lambda session, redis=None: MagicMock(score=mock_score_config),
    )

    # Patch redis.from_url to return fakeredis
    monkeypatch.setattr("redis.from_url", lambda url, **kw: fake_redis)

    # Patch os.environ for Redis URL
    monkeypatch.setenv("BRAVE_DB_REDIS_URL", "redis://localhost:6379/0")

    # Patch _get_session (SQLAlchemy session factory)
    monkeypatch.setattr(
        "brave.tasks.pipeline._get_session",
        lambda: (mock_db_session, mock_db_engine),
    )

    # Patch load_ibge_csv to return empty list
    monkeypatch.setattr(
        "brave.domains.tripadvisor.ibge.load_ibge_municipios",
        lambda session: [],
    )

    # Patch the atrativos produce() to actually call the stub client
    # and propagate its errors (destinos step removed — oa3).
    async def _stub_produce(
        uf, run_rio=True, enrich_reviews=False, redis=None, max_per_uf=None, start_page=1,
        start_category=None,
    ):
        # Errors originate from the atrativos path (no destinos step — oa3).
        # enrich_reviews accepted because the per-UF path now passes enrich_reviews=True.
        # redis accepted because the per-UF path now passes redis= for the mid-run
        # Motor Pausado/Desligado halt gate (engine.should_halt_producer).
        # max_per_uf accepted because the per-UF path now threads the operator cap.
        await stub_client.fetch_attractions(geo_id=0)

    mock_atrativos_ingest = MagicMock()
    mock_atrativos_ingest.produce = AsyncMock(side_effect=_stub_produce)

    monkeypatch.setattr(
        "brave.domains.tripadvisor.atrativos.TripAdvisorAtrativosIngest",
        lambda **kw: mock_atrativos_ingest,
    )

    # Build mock Celery task self
    mock_self = MagicMock()

    retry_calls = []

    def _recording_retry(exc=None, max_retries=None, countdown=None):
        # What a worker's retry() does while retries are left: raise celery's Retry.
        # (Once exhausted it re-raises ``exc`` itself — never MaxRetriesExceededError
        # when exc= is given; tests/unit/tasks/test_failure_policy.py covers that path.)
        retry_calls.append(exc)
        raise Retry(exc=exc)

    mock_self.retry.side_effect = _recording_retry

    from brave.tasks.pipeline import sweep_tripadvisor  # noqa: PLC0415

    # For bind=True Celery tasks, the raw function is at __wrapped__.__func__.
    # Calling sweep_tripadvisor.run() uses the task's own self (no mock injection).
    # We need __func__ to inject our mock_self that records retry calls.
    raw_fn = sweep_tripadvisor.__wrapped__.__func__

    try:
        raw_fn(mock_self, uf="BA")
    except Exception:
        pass  # Expected for retry paths (Retry)

    return mock_self, retry_calls


class TestSweepTripAdvisorSessionFailFast:
    """sweep_tripadvisor must exit immediately on session errors without retrying."""

    def test_missing_session_fails_fast_no_retry(self, monkeypatch):
        """SessionMissingError → sweep returns, self.retry is NOT called."""
        fake_redis = fakeredis.FakeRedis()
        mock_self, retry_calls = _run_sweep_with_stub_client(
            _StubMissingSessionClient, fake_redis, monkeypatch
        )
        assert len(retry_calls) == 0, (
            f"self.retry should not be called on SessionMissingError, "
            f"but it was called {len(retry_calls)} time(s)"
        )

    def test_missing_session_marks_needs_bootstrap(self, monkeypatch):
        """After SessionMissingError, needs_bootstrap Redis key is set."""
        fake_redis = fakeredis.FakeRedis()
        _run_sweep_with_stub_client(_StubMissingSessionClient, fake_redis, monkeypatch)
        val = fake_redis.get(_TA_NEEDS_BOOTSTRAP_KEY)
        assert val is not None, (
            f"Expected '{_TA_NEEDS_BOOTSTRAP_KEY}' key in Redis after SessionMissingError, "
            f"but key was not set"
        )

    def test_session_expired_mid_sweep_stops(self, monkeypatch):
        """SessionExpiredError mid-sweep → sweep returns, no retry, needs_bootstrap set."""
        fake_redis = fakeredis.FakeRedis()
        mock_self, retry_calls = _run_sweep_with_stub_client(
            _StubExpiredSessionClient, fake_redis, monkeypatch
        )
        assert len(retry_calls) == 0, (
            f"self.retry should not be called on SessionExpiredError, "
            f"but it was called {len(retry_calls)} time(s)"
        )
        val = fake_redis.get(_TA_NEEDS_BOOTSTRAP_KEY)
        assert val is not None, (
            f"Expected '{_TA_NEEDS_BOOTSTRAP_KEY}' key set after SessionExpiredError"
        )

    def test_normal_exception_still_retries(self, monkeypatch):
        """Generic RuntimeError still triggers self.retry (existing retry unchanged)."""
        fake_redis = fakeredis.FakeRedis()
        mock_self, retry_calls = _run_sweep_with_stub_client(
            _StubGenericErrorClient, fake_redis, monkeypatch
        )
        assert len(retry_calls) == 1, (
            f"self.retry should be called once for a RuntimeError, "
            f"but was called {len(retry_calls)} time(s)"
        )

    def test_session_missing_error_not_quarantined(self, monkeypatch):
        """SessionMissingError does NOT create a PoisonQuarantine row."""
        fake_redis = fakeredis.FakeRedis()
        quarantine_calls = []

        with patch("brave.core.quarantine.quarantine_poison") as mock_q:
            mock_q.side_effect = lambda **kw: quarantine_calls.append(kw)
            _run_sweep_with_stub_client(_StubMissingSessionClient, fake_redis, monkeypatch)

        assert len(quarantine_calls) == 0, (
            f"quarantine_poison should NOT be called for SessionMissingError, "
            f"but was called {len(quarantine_calls)} time(s)"
        )

    def test_per_uf_session_expiry_no_unbound_local_error(self, monkeypatch):
        """REGRESSION (T-15-07-04): the per-UF (bulk_national=False) path reaches the
        SHARED fail-fast except with rc still None. The guarded
        `if rc is not None: sweep_progress.stop_needs_bootstrap(rc)` must keep it from
        raising UnboundLocalError — the task returns cleanly and NEVER writes the bulk
        progress hash (its state stays idle, proving the bulk write was guarded out).
        """
        fake_redis = fakeredis.FakeRedis()
        # If the rc guard regressed, the shared except would raise UnboundLocalError
        # here. The existing helper swallows exceptions, so assert the behavioural
        # fingerprint instead: needs_bootstrap set + bulk progress NEVER touched.
        mock_self, retry_calls = _run_sweep_with_stub_client(
            _StubExpiredSessionClient, fake_redis, monkeypatch
        )
        assert len(retry_calls) == 0, "per-UF SessionExpiredError must not retry"
        assert fake_redis.get(_TA_NEEDS_BOOTSTRAP_KEY) is not None
        # rc was None on the per-UF path → stop_needs_bootstrap was guarded out →
        # the progress hash was never written → state is the absent-hash default.
        assert sweep_progress.get_progress(fake_redis)["state"] == "idle", (
            "the per-UF path must NOT write the bulk sweep progress hash "
            "(guarded `if rc is not None` skipped stop_needs_bootstrap)"
        )


class TestSweepTripAdvisorPerUfDestinoBuild:
    """Per-UF destino_rio_map holds only the canonical IBGE destino of each município."""

    def test_per_uf_destino_rio_map_keeps_only_canonical_ibge_destino(self, monkeypatch):
        """destino_rio_map is keyed by municipio_id from the "ibge:{uf}:{ibge}" destino.

        Another destination row of the same município (a legacy mtur: ref) is listed AFTER
        the IBGE one and must not win by order: norteia-api only accepts the canonical ref
        as an attraction's destino.
        """
        import uuid as _uuid
        import asyncio as _asyncio

        fake_redis = fakeredis.FakeRedis()
        ibge_rio_id = _uuid.uuid4()
        ibge_source_ref = "ibge:BA:2927408"

        # Destino RioRecords for Salvador/BA: the canonical IBGE one, then a legacy mtur: one
        fake_row = MagicMock()
        fake_row.id = ibge_rio_id
        fake_row.source_ref = ibge_source_ref
        fake_row.municipio_id = "2927408"
        legacy_row = MagicMock()
        legacy_row.id = _uuid.uuid4()
        legacy_row.source_ref = "mtur:BA:2927408"
        legacy_row.municipio_id = "2927408"

        mock_db_session = MagicMock()
        mock_db_session.execute.return_value = MagicMock(all=lambda: [fake_row, legacy_row])
        mock_db_engine = MagicMock()

        captured: dict = {}

        class _CapturingAtrativosIngest:
            def __init__(self, **kw):
                captured["map"] = dict(kw.get("destino_rio_map") or {})

            async def produce(self, uf, *, run_rio=True, enrich_reviews=False, redis=None):
                pass  # no-op; constructor arg is what we assert

        mock_app_config = MagicMock()
        mock_app_config.run_real_externals = False  # uses NullTripAdvisorClient

        monkeypatch.setattr(
            "brave.tasks.pipeline.load_effective_config",
            lambda session, redis=None: mock_app_config,
        )
        monkeypatch.setattr("redis.from_url", lambda url, **kw: fake_redis)
        monkeypatch.setenv("BRAVE_DB_REDIS_URL", "redis://localhost:6379/0")
        monkeypatch.setattr(
            "brave.tasks.pipeline._get_session",
            lambda: (mock_db_session, mock_db_engine),
        )
        monkeypatch.setattr(
            "brave.domains.tripadvisor.ibge.load_ibge_municipios",
            lambda session: [],
        )
        monkeypatch.setattr(
            "brave.domains.tripadvisor.atrativos.TripAdvisorAtrativosIngest",
            lambda **kw: _CapturingAtrativosIngest(**kw),
        )

        mock_self = MagicMock()
        mock_self.retry.side_effect = lambda **kw: Retry()

        from brave.tasks.pipeline import sweep_tripadvisor  # noqa: PLC0415

        raw_fn = sweep_tripadvisor.__wrapped__.__func__
        try:
            raw_fn(mock_self, uf="BA")
        except Exception:
            pass  # Retry etc. are fine; we only check captured

        assert "2927408" in captured.get("map", {}), (
            f"destino_rio_map must contain ibge key '2927408'; "
            f"got keys: {list(captured.get('map', {}).keys())}"
        )
        assert captured["map"]["2927408"] == (ibge_rio_id, ibge_source_ref), (
            "Map entry must be (rio_id, source_ref) from the canonical IBGE destino row"
        )


# ---------------------------------------------------------------------------
# Bulk national branch (Phase 15, TA-12) — resume + fail-fast + done-state.
# ---------------------------------------------------------------------------


# Uberlândia (MG) IBGE seat — the bulk-path target município for geocode resolution.
_IBGE_RECORDS = [
    IbgeMunicipio("3170107", "Uberlândia", "MG", -18.9186, -48.2772),
]


def _make_config() -> ScoreConfig:
    return ScoreConfig(
        weight_origem=30.0,
        weight_completude=20.0,
        weight_corroboracao=20.0,
        weight_atualidade=15.0,
        weight_validacao_humana=15.0,
        threshold_mar=85.0,
        score_version="v1.1",
    )


def _make_card(location_id: int, name: str = "Parque do Sabiá") -> dict[str, Any]:
    """A normalized AttractionsFusion listing card (no lat/lng — geocoded nationally)."""
    return {
        "locationId": location_id,
        "name": name,
        "review_count": 100,
        "rating": 4.0,
        "category": "Parks",
    }


def _geo_near_uberlandia() -> dict[str, Any]:
    return {"lat": -18.92, "lon": -48.28, "osm_id": 1, "municipio_name": "Uberlândia"}


def _resolvable_geo_fixture(location_ids: list[str]) -> dict[str, dict[str, Any]]:
    """National-geocode fixture resolving every id near the Uberlândia IBGE seat."""
    return {lid: _geo_near_uberlandia() for lid in location_ids}


class _RaisingPaginatedClient:
    """Fake TA client whose paginated iterator raises SessionExpiredError mid-run.

    Yields `pages_before_raise` single-card pages, then raises — modelling a mid-run
    DataDome/session expiry (403/429) after some pages have already been ingested.
    """

    def __init__(
        self, *args, pages_before_raise: int = 1, exc: Exception | None = None, **kwargs
    ) -> None:
        self._pages_before_raise = pages_before_raise
        self._exc = exc

    async def fetch_attractions_paginated_gql(
        self, geo_id: int, start_page: int = 1, max_pages: int = 334
    ) -> AsyncIterator[tuple[int, list[dict[str, Any]]]]:
        for i in range(self._pages_before_raise):
            yield i * 30, [_make_card(location_id=1000 + i)]
        raise self._exc or SessionExpiredError("TripAdvisor GraphQL returned 403 — session expired.")


class _RecordingGqlClient:
    """Records the start_page passed to fetch_attractions_paginated_gql; yields nothing.

    Self-contained (independent of FakeTripAdvisorClient's internal call-recording
    attributes) so the resume assertion targets a stable, locally-owned surface.
    """

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        self.gql_calls: list[dict[str, Any]] = []

    async def fetch_attractions_paginated_gql(
        self, geo_id: int, start_page: int = 1, max_pages: int = 334
    ) -> AsyncIterator[tuple[int, list[dict[str, Any]]]]:
        self.gql_calls.append(
            {"geo_id": geo_id, "start_page": start_page, "max_pages": max_pages}
        )
        return
        yield  # unreachable — marks this coroutine as an async generator


def _run_bulk_sweep(
    *,
    fake_client,
    fake_geo,
    fake_redis,
    monkeypatch,
    start_page: int = 1,
    max_pages: int | None = None,
    pre_seed=None,
    mock_self=None,
    effective=None,
    depth=None,
    **task_kwargs,
):
    """Run sweep_tripadvisor's BULK branch end-to-end offline.

    Uses the REAL TripAdvisorAtrativosIngest.produce_paginated (not mocked) so the
    branch's resume/progress/fail-fast wiring is exercised. store_raw +
    process_nascente_record are patched (no DB). redis.from_url → the shared fakeredis,
    so `rc` and the progress hash are the same instance the asserts read.
    """
    from brave.clients.factory import Clients  # noqa: PLC0415

    mock_db_session = MagicMock()
    mock_db_engine = MagicMock()

    monkeypatch.setattr(
        "brave.tasks.pipeline.clients_for",
        lambda *a, **k: Clients(tripadvisor=fake_client, geocoder=fake_geo),
    )
    monkeypatch.setattr(
        "brave.tasks.pipeline.load_effective_config",
        lambda session, redis=None: effective or MagicMock(score=_make_config()),
    )
    monkeypatch.setattr("redis.from_url", lambda url, **kw: fake_redis)
    monkeypatch.setenv("BRAVE_DB_REDIS_URL", "redis://localhost:6379/0")
    monkeypatch.setattr(
        "brave.tasks.pipeline._get_session",
        lambda: (mock_db_session, mock_db_engine),
    )
    monkeypatch.setattr(
        "brave.domains.tripadvisor.ibge.load_ibge_municipios",
        lambda session: _IBGE_RECORDS,
    )

    if pre_seed is not None:
        pre_seed(fake_redis)

    mock_self = mock_self or MagicMock()
    retry_calls = []

    def _recording_retry(exc=None, max_retries=None, countdown=None):
        retry_calls.append(exc)
        raise Retry(exc=exc)

    mock_self.retry.side_effect = _recording_retry

    from brave.tasks.pipeline import sweep_tripadvisor  # noqa: PLC0415

    raw_fn = sweep_tripadvisor.__wrapped__.__func__

    with (
        patch("brave.domains.tripadvisor.atrativos.store_raw") as mock_store_raw,
        patch("brave.domains.tripadvisor.atrativos.process_nascente_record"),
        # The bulk links each card's parent destino (F43-b) — DB-free here.
        patch(
            "brave.domains.tripadvisor.atrativos.TripAdvisorAtrativosIngest._ensure_destino",
            return_value=(uuid.uuid4(), "ibge:MG:3170107"),
        ),
    ):
        mock_store_raw.return_value = MagicMock(id=uuid.uuid4())
        # NOTE: do NOT swallow — an UnboundLocalError regression must fail the test.
        raw_fn(
            mock_self,
            "BR",
            depth,
            bulk_national=True,
            start_page=start_page,
            max_pages=max_pages,
            geo_id=_GEO_ID_BR,
            **task_kwargs,
        )
        store_call_count = mock_store_raw.call_count

    return mock_self, retry_calls, store_call_count


class TestSweepTripAdvisorBulkNational:
    """The bulk national branch: happy-path done-state, fail-fast, and resume."""

    def test_bulk_happy_path_marks_done(self, monkeypatch):
        """2 pages × 30 cards → both ingested; progress state=done, pages_done=2."""
        page1 = [_make_card(location_id=10_000 + i) for i in range(30)]
        page2 = [_make_card(location_id=20_000 + i) for i in range(30)]
        all_ids = [str(c["locationId"]) for c in page1 + page2]
        fake_client = FakeTripAdvisorClient(
            gql_pages=[(0, page1), (30, page2)]
        )
        fake_geo = FakeGeocoderClient(
            fixture_national_results=_resolvable_geo_fixture(all_ids)
        )
        fake_redis = fakeredis.FakeRedis()

        _, retry_calls, store_call_count = _run_bulk_sweep(
            fake_client=fake_client,
            fake_geo=fake_geo,
            fake_redis=fake_redis,
            monkeypatch=monkeypatch,
            start_page=1,
            max_pages=2,
        )

        assert retry_calls == [], "happy path must not retry"
        snap = sweep_progress.get_progress(fake_redis)
        assert snap["state"] == "done"
        assert snap["pages_done"] == 2
        assert snap["attractions_ingested"] == 60
        assert store_call_count == 60, "all 60 cards must reach Nascente (rows > 0)"

    def test_bulk_mid_run_expiry_stops_needs_bootstrap(self, monkeypatch):
        """Page-2 SessionExpiredError → stopped_needs_bootstrap, page-1 durable, no retry."""
        fake_geo = FakeGeocoderClient(
            fixture_national_results=_resolvable_geo_fixture(["1000"])
        )
        fake_redis = fakeredis.FakeRedis()

        _, retry_calls, store_call_count = _run_bulk_sweep(
            fake_client=_RaisingPaginatedClient(pages_before_raise=1),
            fake_geo=fake_geo,
            fake_redis=fake_redis,
            monkeypatch=monkeypatch,
            start_page=1,
            max_pages=334,
        )

        assert retry_calls == [], "session expiry must NOT retry (fail-fast)"
        assert fake_redis.get(_TA_NEEDS_BOOTSTRAP_KEY) is not None, "needs_bootstrap marker set"
        snap = sweep_progress.get_progress(fake_redis)
        assert snap["state"] == "stopped_needs_bootstrap"
        # Page 1 (offset 0) committed its single card BEFORE the page-2 raise → durable.
        assert store_call_count == 1, "page-1 record must remain durable (per-page commit)"
        assert snap["pages_done"] == 1
        assert sweep_progress.get_resume_offset(fake_redis) == 0

    def test_bulk_halt_marks_stopped_not_done(self, monkeypatch):
        """Motor PAUSADO mid-run → produce_paginated halts → state=stopped, never done."""
        from brave.core import engine as collection_engine  # noqa: PLC0415

        page1 = [_make_card(location_id=10_000 + i) for i in range(30)]
        fake_redis = fakeredis.FakeRedis()

        _run_bulk_sweep(
            fake_client=FakeTripAdvisorClient(gql_pages=[(0, page1)]),
            fake_geo=FakeGeocoderClient(fixture_national_results={}),
            fake_redis=fake_redis,
            monkeypatch=monkeypatch,
            max_pages=1,
            pre_seed=lambda rc: collection_engine.set_mode(rc, collection_engine.PAUSADO),
        )

        snap = sweep_progress.get_progress(fake_redis)
        assert snap["state"] == "stopped"
        assert snap["pages_done"] == 0

    def test_bulk_provider_balance_marks_stopped_and_pauses(self, monkeypatch):
        """A billing wall mid-run → state=stopped (not done), motor paused, no retry."""
        from brave.core import engine as collection_engine  # noqa: PLC0415
        from brave.shared.exceptions import ProviderBalanceError  # noqa: PLC0415

        fake_redis = fakeredis.FakeRedis()

        _, retry_calls, _ = _run_bulk_sweep(
            fake_client=_RaisingPaginatedClient(
                pages_before_raise=1, exc=ProviderBalanceError("openrouter")
            ),
            fake_geo=FakeGeocoderClient(fixture_national_results={}),
            fake_redis=fake_redis,
            monkeypatch=monkeypatch,
        )

        assert retry_calls == []
        assert sweep_progress.get_progress(fake_redis)["state"] == "stopped"
        assert collection_engine.get_mode(fake_redis) == collection_engine.PAUSADO

    def test_bulk_resume_starts_after_last_completed_offset(self, monkeypatch):
        """A re-run with last_completed_offset=30 calls produce_paginated at start_page 3."""
        fake_client = _RecordingGqlClient()  # records start_page; yields nothing
        fake_geo = FakeGeocoderClient(fixture_national_results={})
        fake_redis = fakeredis.FakeRedis()

        def _seed(rc):
            # Prior run completed page 2 (offset 30) before stopping.
            sweep_progress.start(rc, pages_total=334)
            sweep_progress.record_page(rc, offset=30, ingested_delta=30)

        _run_bulk_sweep(
            fake_client=fake_client,
            fake_geo=fake_geo,
            fake_redis=fake_redis,
            monkeypatch=monkeypatch,
            start_page=1,  # ignored — resume offset takes precedence
            max_pages=334,
            pre_seed=_seed,
        )

        assert fake_client.gql_calls, "produce_paginated must drive the gql client"
        # resume_offset=30 → start_page = 30 // 30 + 2 = 3 (the page AFTER offset 30).
        assert fake_client.gql_calls[0]["start_page"] == 3, (
            "re-run must resume at the page after the last completed offset, not page 1"
        )


    def test_bulk_counts_its_pages_against_the_current_run(self, monkeypatch):
        """The bulk run, claimed by its dispatcher (the script's own engine run), counts
        each page as progress and pays the claim back when it ends."""
        from brave.core import engine as collection_engine

        page1 = [_make_card(location_id=10_000)]
        page2 = [_make_card(location_id=20_000)]
        fake_client = FakeTripAdvisorClient(gql_pages=[(0, page1), (30, page2)])
        fake_geo = FakeGeocoderClient(
            fixture_national_results=_resolvable_geo_fixture(["10000", "20000"])
        )
        fake_redis = fakeredis.FakeRedis()
        run_id = collection_engine.start(
            fake_redis, None, action="sweep", depth="nascente_rio",
            source="tripadvisor", ufs=["BR"], lane="atrativos",
        )
        claimed = collection_engine.claim_producer(fake_redis, run_id)

        _run_bulk_sweep(
            fake_client=fake_client,
            fake_geo=fake_geo,
            fake_redis=fake_redis,
            monkeypatch=monkeypatch,
            max_pages=2,
            run_id=claimed,
        )

        assert collection_engine.get_status(fake_redis)["ufs_done"] == 2
        # The bulk producer is done → only the dispatch side keeps the run open.
        assert collection_engine.dispatch_finished(fake_redis, None, run_id) is True

    def test_bulk_provider_balance_error_pauses_without_name_error(self, monkeypatch):
        """REGRESSION: a ProviderBalanceError in the bulk branch used to hit an unbound
        per-UF Redis client (NameError). It must pause the motor with a reason."""
        from brave.core import engine as collection_engine
        from brave.shared.exceptions import ProviderBalanceError

        class _BalanceClient:
            async def fetch_attractions_paginated_gql(self, geo_id, start_page=1, max_pages=334):
                raise ProviderBalanceError("places")
                yield  # unreachable — marks this coroutine as an async generator

        fake_redis = fakeredis.FakeRedis()
        _, retry_calls, _ = _run_bulk_sweep(
            fake_client=_BalanceClient(),
            fake_geo=FakeGeocoderClient(fixture_national_results={}),
            fake_redis=fake_redis,
            monkeypatch=monkeypatch,
            max_pages=2,
        )

        assert retry_calls == []
        status = collection_engine.get_status(fake_redis)
        assert status["mode"] == collection_engine.PAUSADO
        assert status["pause_reason"]["reason"] == "provider_balance"
        assert status["pause_reason"]["provider"] == "places"


# ---------------------------------------------------------------------------
# R1: session expiry turns the engine OFF (260629-e69)
# ---------------------------------------------------------------------------


class TestR1EngineOffOnSessionExpiry:
    """R1: when the sweep fails fast on SessionMissing/Expired, the engine latch
    must be turned OFF so the operator must inject a fresh session before re-starting.
    No auto-restart ever fires.
    """

    def test_r1_session_missing_disables_engine(self, monkeypatch):
        """SessionMissingError during per-UF sweep → engine latch set OFF + state=idle."""
        import fakeredis as _fr

        from brave.core import engine as collection_engine

        fake_redis = _fr.FakeRedis()
        # Seed engine as running (operator started a sweep)
        collection_engine.start(
            fake_redis, None, action="sweep", depth="nascente_rio",
            source="tripadvisor", ufs=["SP"], lane="atrativos",
        )
        assert collection_engine.is_enabled(fake_redis), "precondition: engine enabled"

        _run_sweep_with_stub_client(_StubMissingSessionClient, fake_redis, monkeypatch)

        assert collection_engine.is_enabled(fake_redis) is False, (
            "R1: engine latch must be OFF after SessionMissingError"
        )
        assert collection_engine.get_state(fake_redis) == collection_engine.IDLE, (
            "R1: engine state must be idle after SessionMissingError"
        )
        assert collection_engine.get_mode(fake_redis) == collection_engine.DESLIGADO, (
            "R1: operator mode must be DESLIGADO — leaving it LIGADO while enabled=0 "
            "makes the topbar 'Ligar' a no-op (stuck UI)"
        )

    def test_r1_session_expired_disables_engine(self, monkeypatch):
        """SessionExpiredError during per-UF sweep → engine latch set OFF + state=idle."""
        import fakeredis as _fr

        from brave.core import engine as collection_engine

        fake_redis = _fr.FakeRedis()
        collection_engine.start(
            fake_redis, None, action="sweep", depth="nascente_rio",
            source="tripadvisor", ufs=["SP"], lane="atrativos",
        )
        assert collection_engine.is_enabled(fake_redis), "precondition: engine enabled"

        _run_sweep_with_stub_client(_StubExpiredSessionClient, fake_redis, monkeypatch)

        assert collection_engine.is_enabled(fake_redis) is False, (
            "R1: engine latch must be OFF after SessionExpiredError"
        )
        assert collection_engine.get_state(fake_redis) == collection_engine.IDLE, (
            "R1: engine state must be idle after SessionExpiredError"
        )
        assert collection_engine.get_mode(fake_redis) == collection_engine.DESLIGADO, (
            "R1: operator mode must be DESLIGADO — leaving it LIGADO while enabled=0 "
            "makes the topbar 'Ligar' a no-op (stuck UI)"
        )


# ---------------------------------------------------------------------------
# T1: ta_config wired to TripAdvisorAtrativosIngest constructor in per-UF path
# ---------------------------------------------------------------------------


class TestSweepTripAdvisorTaConfig:
    """sweep_tripadvisor per-UF path must wire ta_config to TripAdvisorAtrativosIngest.

    Bug (260630-pfr #1): sweep_tripadvisor defined ta_config ONLY inside the
    `if run_real_externals:` block. The offline else-branch and the constructor
    call at the bottom of the per-UF path never saw ta_config — so fetch_attraction_geo
    (the ftx geo-linkage, plan 260630-ftx) was permanently dormant even in production.
    Fix: initialise ta_config=None before the if-block; pass ta_config=ta_config
    to the TripAdvisorAtrativosIngest constructor unconditionally.
    """

    def _run_per_uf_capture_ta_config(
        self,
        monkeypatch: Any,
        *,
        real_externals: bool,
    ) -> "tuple[Any, Any]":
        """Run sweep_tripadvisor per-UF path and return (captured_ta_config, sentinel).

        sentinel is the object() returned by our patched TripAdvisorConfig() when
        real_externals=True, or None when real_externals=False.
        """
        fake_redis = fakeredis.FakeRedis()
        mock_db_session = MagicMock()
        mock_db_session.execute.return_value = MagicMock(all=lambda: [])
        mock_db_engine = MagicMock()

        captured: dict[str, Any] = {}

        class _CapturingAtrativosIngest:
            def __init__(self, **kw: Any) -> None:
                captured.update(kw)

            async def produce(
                self,
                uf: str,
                *,
                run_rio: bool = True,
                enrich_reviews: bool = False,
                redis: Any = None,
                max_per_uf: int | None = None,
                start_page: int = 1,
                start_category: str | None = None,
            ) -> None:
                # Record produce() kwargs so the per-UF enrich_reviews wiring is assertable.
                captured["produce_enrich_reviews"] = enrich_reviews
                captured["produce_run_rio"] = run_rio
                captured["produce_redis_passed"] = redis is not None
                captured["produce_max_per_uf"] = max_per_uf

        mock_app_config = MagicMock()
        mock_app_config.run_real_externals = real_externals

        monkeypatch.setattr(
            "brave.tasks.pipeline.load_effective_config",
            lambda session, redis=None: mock_app_config,
        )
        monkeypatch.setattr("redis.from_url", lambda url, **kw: fake_redis)
        monkeypatch.setenv("BRAVE_DB_REDIS_URL", "redis://localhost:6379/0")
        monkeypatch.setattr(
            "brave.tasks.pipeline._get_session",
            lambda: (mock_db_session, mock_db_engine),
        )
        monkeypatch.setattr(
            "brave.domains.tripadvisor.ibge.load_ibge_municipios",
            lambda session: [],
        )
        # Patch TripAdvisorAtrativosIngest at module level so the lazy import in
        # pipeline.py picks up the capturing class.
        monkeypatch.setattr(
            "brave.domains.tripadvisor.atrativos.TripAdvisorAtrativosIngest",
            lambda **kw: _CapturingAtrativosIngest(**kw),
        )

        sentinel: Any = None
        if real_externals:
            # Build a unique sentinel so we can assert identity, not equality.
            sentinel = object()
            monkeypatch.setattr(
                "brave.config.settings.TripAdvisorConfig",
                lambda: sentinel,
            )
            from brave.clients.factory import Clients  # noqa: PLC0415
            from brave.clients.null_nominatim import NullGeocoderClient  # noqa: PLC0415

            monkeypatch.setattr(
                "brave.tasks.pipeline.clients_for",
                lambda *a, **k: Clients(tripadvisor=MagicMock(), geocoder=NullGeocoderClient()),
            )

        mock_self = MagicMock()
        mock_self.retry.side_effect = lambda **kw: Retry()

        from brave.tasks.pipeline import sweep_tripadvisor  # noqa: PLC0415

        raw_fn = sweep_tripadvisor.__wrapped__.__func__
        try:
            raw_fn(mock_self, uf="BA")
        except Exception:
            pass  # Retry or similar — only the captured kwargs matter

        self._last_captured = captured  # expose full capture for other assertions
        return captured.get("ta_config"), sentinel

    def test_per_uf_passes_enrich_reviews_true(self, monkeypatch: Any) -> None:
        """The per-UF sweep MUST call produce(enrich_reviews=True) so atualidade is
        populated. A regression dropping this kwarg would silently zero atualidade
        across every per-UF sweep (review-recency enrichment)."""
        self._run_per_uf_capture_ta_config(monkeypatch, real_externals=False)
        assert self._last_captured.get("produce_enrich_reviews") is True, (
            "per-UF sweep_tripadvisor must pass enrich_reviews=True to produce() "
            f"— got {self._last_captured.get('produce_enrich_reviews')!r}"
        )

    def test_passes_ta_config_when_real_externals(self, monkeypatch: Any) -> None:
        """With run_real_externals=True, TripAdvisorAtrativosIngest receives the
        TripAdvisorConfig instance (not None) — gate for fetch_attraction_geo ftx path."""
        ta_config_received, sentinel = self._run_per_uf_capture_ta_config(
            monkeypatch, real_externals=True
        )
        assert ta_config_received is sentinel, (
            f"expected ta_config to be the TripAdvisorConfig sentinel, "
            f"got {ta_config_received!r} — sweep_tripadvisor likely did not pass "
            "ta_config=ta_config to TripAdvisorAtrativosIngest"
        )

    def test_passes_ta_config_none_when_offline(self, monkeypatch: Any) -> None:
        """With run_real_externals=False (offline), TripAdvisorAtrativosIngest receives
        ta_config=None — the ftx guard (ta_config is not None) keeps geo-linkage dormant."""
        ta_config_received, _ = self._run_per_uf_capture_ta_config(
            monkeypatch, real_externals=False
        )
        assert ta_config_received is None, (
            f"expected ta_config=None in offline mode, got {ta_config_received!r}"
        )


# ---------------------------------------------------------------------------
# TA-lane enrichment is now INLINE: sweep_tripadvisor builds a PlacesEnrichmentAgent
# (description + distrito + hours/contact/price + liveness) and threads it into the
# ingest ctor, which runs it per record inside produce(). No post-produce dispatch.
# ---------------------------------------------------------------------------


class TestSweepTripAdvisorInlineEnrichment:
    """sweep_tripadvisor threads a non-None places_agent into TripAdvisorAtrativosIngest
    at every rio depth so enrichment runs inline per record (not as a separate task)."""

    def _run(self, monkeypatch, *, depth):
        fake_redis = fakeredis.FakeRedis()
        mock_db_session = MagicMock()
        mock_db_session.execute.return_value = MagicMock(all=lambda: [])

        captured: dict[str, Any] = {}

        class _StubIngest:
            def __init__(self, **kw: Any) -> None:
                captured.update(kw)

            async def produce(self, uf: str, **kw: Any) -> list[str]:
                return []

        mock_app_config = MagicMock()
        mock_app_config.run_real_externals = False
        mock_app_config.atrativo_voice_model_slug = "claude-sonnet-4-5"
        mock_app_config.places_match_max_distance_km = 20.0

        monkeypatch.setattr(
            "brave.tasks.pipeline.load_effective_config",
            lambda session, redis=None: mock_app_config,
        )
        monkeypatch.setattr(
            "brave.shared.ibge_distritos.load_distritos", lambda session: []
        )
        monkeypatch.setattr("redis.from_url", lambda url, **kw: fake_redis)
        monkeypatch.setenv("BRAVE_DB_REDIS_URL", "redis://localhost:6379/0")
        monkeypatch.setattr(
            "brave.tasks.pipeline._get_session",
            lambda: (mock_db_session, MagicMock()),
        )
        monkeypatch.setattr(
            "brave.domains.tripadvisor.ibge.load_ibge_municipios", lambda session: []
        )
        monkeypatch.setattr(
            "brave.domains.tripadvisor.atrativos.TripAdvisorAtrativosIngest",
            lambda **kw: _StubIngest(**kw),
        )

        mock_self = MagicMock()
        mock_self.retry.side_effect = lambda **kw: Retry()

        from brave.tasks.pipeline import sweep_tripadvisor  # noqa: PLC0415

        raw_fn = sweep_tripadvisor.__wrapped__.__func__
        try:
            raw_fn(mock_self, uf="ES", depth=depth)
        except Exception:
            pass
        return captured

    def test_inline_places_agent_at_nascente_rio(self, monkeypatch):
        captured = self._run(monkeypatch, depth="nascente_rio")
        assert captured.get("places_agent") is not None, (
            "sweep_tripadvisor must thread a places_agent into the ingest for inline "
            "enrichment at nascente_rio"
        )

    def test_inline_places_agent_at_nascente_rio_mar(self, monkeypatch):
        captured = self._run(monkeypatch, depth="nascente_rio_mar")
        assert captured.get("places_agent") is not None


# ---------------------------------------------------------------------------
# Hard split: the sweep never writes descriptions (brave.describe_uf owns them)
# ---------------------------------------------------------------------------


class TestSweepNeverDescribes:
    """Even with every description flag ON (real externals, description on, batch off,
    cascade on) the sweep builds its inline agent with description_enabled=False and a
    Null LLM — no copywriter client, no cascade build, no spend. An empty Gemini key
    therefore no longer matters to the sweep (the guard lives in the client factory)."""

    def _run(self, monkeypatch, *, gemini_key: str = "", model: str = "gemini-2.5-flash"):
        import contextlib

        from structlog.testing import capture_logs

        from brave.clients.null_nominatim import NullGeocoderClient
        from brave.config.settings import LLMConfig

        fake_redis = fakeredis.FakeRedis()
        mock_db_session = MagicMock()
        mock_db_session.execute.return_value = MagicMock(all=lambda: [])
        captured: dict[str, Any] = {}

        class _StubIngest:
            def __init__(self, **kw: Any) -> None:
                captured.update(kw)

            async def produce(self, uf: str, **kw: Any) -> list[str]:
                return []

        monkeypatch.setenv("RUN_REAL_EXTERNALS", "true")
        effective = MagicMock(
            run_real_externals=True,
            atrativo_voice_model_slug="claude-sonnet-4-5",
            places_match_max_distance_km=20.0,
            parallel_api_key="prl",
            parallel_search_mode="turbo",
            atrativo_cascade_model=model,
            llm=LLMConfig(openrouter_api_key="or", gemini_api_key=gemini_key),
            places_enrichment_enabled=True,
            description_enrichment_enabled=True,
            atrativo_description_batch_enabled=False,
            atrativo_description_cascade_enabled=True,
        )

        monkeypatch.setattr(
            "brave.tasks.pipeline.load_effective_config", lambda session, redis=None: effective
        )
        monkeypatch.setattr("brave.shared.ibge_distritos.load_distritos", lambda session: [])
        monkeypatch.setattr("redis.from_url", lambda url, **kw: fake_redis)
        monkeypatch.setenv("BRAVE_DB_REDIS_URL", "redis://localhost:6379/0")
        monkeypatch.setattr(
            "brave.tasks.pipeline._get_session", lambda: (mock_db_session, MagicMock())
        )
        monkeypatch.setattr("brave.domains.tripadvisor.ibge.load_ibge_municipios", lambda session: [])
        monkeypatch.setattr(
            "brave.domains.tripadvisor.atrativos.TripAdvisorAtrativosIngest",
            lambda **kw: _StubIngest(**kw),
        )
        monkeypatch.setattr("brave.config.settings.TripAdvisorConfig", lambda: MagicMock())
        monkeypatch.setattr(
            "brave.domains.tripadvisor.client.TripAdvisorClient", lambda **kw: MagicMock()
        )
        monkeypatch.setattr(
            "brave.clients.nominatim.NominatimGeocoderClient",
            lambda config, redis: NullGeocoderClient(),
        )
        # Places on (an agent is built only then); its client is irrelevant here.
        monkeypatch.setattr("brave.clients.places.RealPlacesClient", lambda **kw: MagicMock())

        mock_self = MagicMock()
        mock_self.retry.side_effect = lambda **kw: Retry()

        from brave.tasks.pipeline import sweep_tripadvisor  # noqa: PLC0415

        with capture_logs() as logs, contextlib.suppress(Exception):
            sweep_tripadvisor.__wrapped__.__func__(mock_self, uf="ES", depth="nascente_rio")
        return captured, [e["event"] for e in logs]

    def test_sweep_never_builds_the_copywriter(self, monkeypatch):
        from brave.clients.null_llm import NullLLMClient

        def _boom(*a, **kw):
            raise AssertionError("the sweep must not build a real copywriter client")

        monkeypatch.setattr("brave.clients.llm.RealLLMClient", _boom)
        monkeypatch.setattr("brave.clients.parallel.RealParallelClient", _boom)

        captured, events = self._run(monkeypatch)
        agent = captured["places_agent"]
        assert agent is not None and "inline_enrichment_build_failed" not in events
        assert agent._description_enabled is False
        assert isinstance(agent._llm_client, NullLLMClient)


# ---------------------------------------------------------------------------
# Wave-1 orchestration fixes: time budget (F04), resume cursor (F05), Places off (F10),
# 429 back-off, bulk → backfill chain.
# ---------------------------------------------------------------------------


class _SlowSecondPageClient:
    """Page 1 at once; page 2 only after a long await (the cooperative budget cuts it)."""

    async def fetch_attractions_paginated_gql(self, geo_id, start_page=1, max_pages=334):
        import asyncio as _aio

        yield (start_page - 1) * 30, [_make_card(location_id=7000 + start_page)]
        await _aio.sleep(5)
        yield start_page * 30, [_make_card(location_id=7001 + start_page)]


def _engine_run(fake_redis):
    from brave.core import engine as collection_engine

    run_id = collection_engine.start(
        fake_redis, None, action="sweep", depth="nascente_rio", source="tripadvisor",
        ufs=["BR"], lane="tripadvisor_bulk", units_total=334,
    )
    claimed = collection_engine.claim_producer(fake_redis, run_id)
    collection_engine.dispatch_finished(fake_redis, None, run_id)
    return claimed


class TestBulkTimeBudget:
    def test_budget_hands_the_remaining_pages_to_a_continuation(self, monkeypatch):
        """F04: a worker execution stops before the soft limit and re-enqueues itself for
        the pages left, on the same run token — no retry consumed, no 'running' left
        behind a FAILURE, and the run stays open for the continuation."""
        from brave.core import engine as collection_engine
        from brave.tasks import pipeline

        fake_redis = fakeredis.FakeRedis()
        run_id = _engine_run(fake_redis)
        sent: list[dict] = []
        monkeypatch.setattr(
            pipeline.sweep_tripadvisor, "apply_async",
            lambda args=(), kwargs=None, countdown=None: sent.append({"args": args, **kwargs}),
        )
        monkeypatch.setattr(pipeline, "_time_budget", lambda task: 0.2)

        _, retry_calls, store_calls = _run_bulk_sweep(
            fake_client=_SlowSecondPageClient(),
            fake_geo=FakeGeocoderClient(fixture_national_results=_resolvable_geo_fixture(["7001"])),
            fake_redis=fake_redis,
            monkeypatch=monkeypatch,
            max_pages=10,
            run_id=run_id,
        )

        assert retry_calls == []
        assert store_calls == 1  # page 1 durable
        assert sent == [{
            "args": ("BR", None), "bulk_national": True, "max_pages": 9,
            "geo_id": _GEO_ID_BR, "run_id": run_id,
        }]
        snap = sweep_progress.get_progress(fake_redis)
        assert snap["state"] == "running" and snap["pages_done"] == 1
        assert sweep_progress.get_resume_page(fake_redis) == 2
        # The continuation holds the inflight token: the run is still open.
        assert collection_engine.get_status(fake_redis)["state"] == collection_engine.RUNNING

    def test_unexpected_error_never_leaves_running(self, monkeypatch):
        """F04 safety net: any exit (here a retry) flips the panel to stopped."""
        fake_redis = fakeredis.FakeRedis()
        with contextlib.suppress(Retry):
            _run_bulk_sweep(
                fake_client=_RaisingPaginatedClient(pages_before_raise=1, exc=RuntimeError("boom")),
                fake_geo=FakeGeocoderClient(fixture_national_results=_resolvable_geo_fixture(["1000"])),
                fake_redis=fake_redis,
                monkeypatch=monkeypatch,
            )
        assert sweep_progress.get_progress(fake_redis)["state"] == "stopped"


class TestBulkResumeCursor:
    def test_halted_resume_keeps_its_place(self, monkeypatch):
        """F05: a resumed run halted before completing a page (motor off) must not fall
        back to page 1 on the next trigger — pages_done=0 is not 'no progress'."""
        from brave.core import engine as collection_engine

        fake_redis = fakeredis.FakeRedis()
        sweep_progress.start(fake_redis, pages_total=334)
        sweep_progress.record_page(fake_redis, offset=5970, ingested_delta=30)  # page 200 done
        sweep_progress.stop_needs_bootstrap(fake_redis)

        # Re-trigger with the motor still off: halts before any page.
        _run_bulk_sweep(
            fake_client=FakeTripAdvisorClient(gql_pages=[(6000, [_make_card(1)])]),
            fake_geo=FakeGeocoderClient(fixture_national_results={}),
            fake_redis=fake_redis,
            monkeypatch=monkeypatch,
            pre_seed=lambda rc: collection_engine.set_mode(rc, collection_engine.PAUSADO),
        )
        assert sweep_progress.get_progress(fake_redis)["state"] == "stopped"

        recorder = _RecordingGqlClient()
        _run_bulk_sweep(
            fake_client=recorder,
            fake_geo=FakeGeocoderClient(fixture_national_results={}),
            fake_redis=fake_redis,
            monkeypatch=monkeypatch,
            pre_seed=lambda rc: collection_engine.set_mode(rc, collection_engine.LIGADO),
        )
        assert recorder.gql_calls[0]["start_page"] == 201
        assert sweep_progress.get_progress(fake_redis)["pages_done"] == 1  # cumulative

    def test_a_done_run_starts_fresh(self, monkeypatch):
        """F05: after a finished national run a new bulk starts at start_page instead of
        an empty range past page 334 (a silent no-op forever)."""
        fake_redis = fakeredis.FakeRedis()
        sweep_progress.start(fake_redis, pages_total=334)
        sweep_progress.record_page(fake_redis, offset=9990, ingested_delta=30)
        sweep_progress.mark_done(fake_redis)

        recorder = _RecordingGqlClient()
        _run_bulk_sweep(
            fake_client=recorder, fake_geo=FakeGeocoderClient(fixture_national_results={}),
            fake_redis=fake_redis, monkeypatch=monkeypatch,
        )
        assert recorder.gql_calls[0]["start_page"] == 1

    def test_fresh_flag_overrides_a_stored_run(self, monkeypatch):
        fake_redis = fakeredis.FakeRedis()
        sweep_progress.start(fake_redis, pages_total=334)
        sweep_progress.record_page(fake_redis, offset=300, ingested_delta=30)
        sweep_progress.stop(fake_redis)

        recorder = _RecordingGqlClient()
        _run_bulk_sweep(
            fake_client=recorder, fake_geo=FakeGeocoderClient(fixture_national_results={}),
            fake_redis=fake_redis, monkeypatch=monkeypatch, start_page=50, fresh=True,
        )
        assert recorder.gql_calls[0]["start_page"] == 50


class TestBulkChainsIntoBackfill:
    def test_done_bulk_hands_its_token_to_the_backfill(self, monkeypatch):
        from brave.config.settings import AppConfig
        from brave.core import engine as collection_engine
        from brave.tasks import pipeline

        fake_redis = fakeredis.FakeRedis()
        run_id = _engine_run(fake_redis)
        sent: list[dict] = []
        monkeypatch.setattr(
            pipeline.backfill_ta_atrativos, "apply_async",
            lambda args=(), kwargs=None, countdown=None: sent.append(kwargs),
        )

        _run_bulk_sweep(
            fake_client=FakeTripAdvisorClient(gql_pages=[(0, [_make_card(1)])]),
            fake_geo=FakeGeocoderClient(fixture_national_results=_resolvable_geo_fixture(["1"])),
            fake_redis=fake_redis,
            monkeypatch=monkeypatch,
            max_pages=1,
            run_id=run_id,
            effective=AppConfig(score=_make_config()),
        )

        assert sweep_progress.get_progress(fake_redis)["state"] == "done"
        assert sent == [{"run_id": run_id}]
        assert collection_engine.get_status(fake_redis)["state"] == collection_engine.RUNNING

    @pytest.mark.parametrize(
        ("cfg_kw", "task_kw"),
        [({"ta_backfill_enabled": False}, {}), ({}, {"depth": "nascente"})],
        ids=["flag-off", "nascente-only"],
    )
    def test_no_backfill_when_off_or_nascente_only(self, monkeypatch, cfg_kw, task_kw):
        from brave.config.settings import AppConfig
        from brave.core import engine as collection_engine
        from brave.tasks import pipeline

        fake_redis = fakeredis.FakeRedis()
        run_id = _engine_run(fake_redis)
        sent: list[dict] = []
        monkeypatch.setattr(
            pipeline.backfill_ta_atrativos, "apply_async",
            lambda args=(), kwargs=None, countdown=None: sent.append(kwargs),
        )

        _run_bulk_sweep(
            fake_client=FakeTripAdvisorClient(gql_pages=[(0, [_make_card(1)])]),
            fake_geo=FakeGeocoderClient(fixture_national_results=_resolvable_geo_fixture(["1"])),
            fake_redis=fake_redis,
            monkeypatch=monkeypatch,
            max_pages=1,
            run_id=run_id,
            effective=AppConfig(score=_make_config(), **cfg_kw),
            **task_kw,
        )

        assert sent == []
        assert collection_engine.get_status(fake_redis)["state"] == collection_engine.IDLE

    def test_budget_spent_after_the_last_page_still_chains_the_backfill(self, monkeypatch):
        """The time budget (or a soft-limit signal) landing after the last page committed:
        all pages are in, so the backfill must start — it used to just mark_done and end."""
        from brave.config.settings import AppConfig
        from brave.tasks import pipeline

        async def _spent_after(coro, budget):
            await coro
            return pipeline._BUDGET_SPENT

        monkeypatch.setattr(pipeline, "_bounded", _spent_after)
        fake_redis = fakeredis.FakeRedis()
        run_id = _engine_run(fake_redis)
        sent: list[dict] = []
        monkeypatch.setattr(
            pipeline.backfill_ta_atrativos, "apply_async",
            lambda args=(), kwargs=None, countdown=None: sent.append(kwargs),
        )

        _run_bulk_sweep(
            fake_client=FakeTripAdvisorClient(gql_pages=[(0, [_make_card(1)])]),
            fake_geo=FakeGeocoderClient(fixture_national_results=_resolvable_geo_fixture(["1"])),
            fake_redis=fake_redis,
            monkeypatch=monkeypatch,
            max_pages=1,
            run_id=run_id,
            effective=AppConfig(score=_make_config()),
        )

        assert sweep_progress.get_progress(fake_redis)["state"] == "done"
        assert sent == [{"run_id": run_id}]


class TestRateLimitBackoff:
    def test_bulk_429_reenqueues_after_retry_after_without_killing_the_motor(self, monkeypatch):
        from brave.core import engine as collection_engine
        from brave.shared.exceptions import SourceRateLimitError
        from brave.tasks import pipeline

        fake_redis = fakeredis.FakeRedis()
        run_id = _engine_run(fake_redis)
        sent: list[dict] = []
        monkeypatch.setattr(
            pipeline.sweep_tripadvisor, "apply_async",
            lambda args=(), kwargs=None, countdown=None: sent.append({**kwargs, "countdown": countdown}),
        )

        _, retry_calls, _ = _run_bulk_sweep(
            fake_client=_RaisingPaginatedClient(
                pages_before_raise=1, exc=SourceRateLimitError(retry_after=30)
            ),
            fake_geo=FakeGeocoderClient(fixture_national_results=_resolvable_geo_fixture(["1000"])),
            fake_redis=fake_redis,
            monkeypatch=monkeypatch,
            max_pages=5,
            run_id=run_id,
        )

        assert retry_calls == []
        assert fake_redis.get(_TA_NEEDS_BOOTSTRAP_KEY) is None
        assert collection_engine.get_mode(fake_redis) == collection_engine.LIGADO
        assert sent == [{
            "bulk_national": True, "geo_id": _GEO_ID_BR, "max_pages": 4, "run_id": run_id,
            "backoffs": 1, "countdown": 30,
        }]

    def test_schema_error_stops_without_retry(self, monkeypatch):
        from brave.shared.exceptions import SourceSchemaError

        fake_redis = fakeredis.FakeRedis()
        _, retry_calls, _ = _run_bulk_sweep(
            fake_client=_RaisingPaginatedClient(pages_before_raise=0, exc=SourceSchemaError("x")),
            fake_geo=FakeGeocoderClient(fixture_national_results={}),
            fake_redis=fake_redis,
            monkeypatch=monkeypatch,
        )
        assert retry_calls == []
        assert sweep_progress.get_progress(fake_redis)["state"] == "stopped"


class TestPerUfPlacesOffAndBudget:
    def _run(self, monkeypatch, *, places_on: bool, produce=None, run_id=None, rc=None):
        captured: dict[str, Any] = {}

        class _Ingest:
            def __init__(self, **kw: Any) -> None:
                captured.update(kw)

            async def produce(self, uf: str, **kw: Any) -> list[str]:
                captured["start_page"] = kw.get("start_page")
                return await produce(self) if produce else []

        cfg = MagicMock(run_real_externals=False, places_enrichment_enabled=places_on)
        cfg.atrativo_voice_model_slug = "claude-sonnet-4-5"
        cfg.places_match_max_distance_km = 20.0
        fake_redis = rc or fakeredis.FakeRedis()
        session = MagicMock()
        session.execute.return_value = MagicMock(all=lambda: [])
        monkeypatch.setattr("brave.tasks.pipeline.load_effective_config", lambda s, redis=None: cfg)
        monkeypatch.setattr("brave.shared.ibge_distritos.load_distritos", lambda s: [])
        monkeypatch.setattr("redis.from_url", lambda url, **kw: fake_redis)
        monkeypatch.setattr("brave.tasks.pipeline._get_session", lambda: (session, MagicMock()))
        monkeypatch.setattr("brave.domains.tripadvisor.ibge.load_ibge_municipios", lambda s: [])
        monkeypatch.setattr(
            "brave.domains.tripadvisor.atrativos.TripAdvisorAtrativosIngest", _Ingest
        )
        from brave.tasks.pipeline import sweep_tripadvisor

        sweep_tripadvisor.__wrapped__.__func__(MagicMock(), uf="ES", depth="nascente_rio", run_id=run_id)
        return captured, fake_redis

    def test_places_off_builds_no_agent(self, monkeypatch):
        """F10: Places disabled → no inline agent (a Null-client agent marked every
        record google_enriched, so enabling Places later enriched nothing)."""
        captured, _ = self._run(monkeypatch, places_on=False)
        assert captured["places_agent"] is None

    def test_places_on_builds_the_agent(self, monkeypatch):
        captured, _ = self._run(monkeypatch, places_on=True)
        assert captured["places_agent"] is not None

    def test_per_uf_budget_hands_the_uf_on(self, monkeypatch):
        import asyncio as _aio

        from brave.core import engine as collection_engine
        from brave.tasks import pipeline

        sent: list[dict] = []
        monkeypatch.setattr(
            pipeline.sweep_tripadvisor, "apply_async",
            lambda args=(), kwargs=None, countdown=None: sent.append({"args": args, **kwargs}),
        )
        monkeypatch.setattr(pipeline, "_time_budget", lambda task: 0.05)

        async def _slow(ingest):
            ingest.resume_page = 81  # the page in flight when the budget cuts it
            await _aio.sleep(5)

        rc = fakeredis.FakeRedis()
        run_id = collection_engine.start(
            rc, None, action="sweep", depth="nascente_rio", source="tripadvisor",
            ufs=["ES"], lane="atrativos",
        )
        claimed = collection_engine.claim_producer(rc, run_id)
        collection_engine.dispatch_finished(rc, None, run_id)
        captured, _ = self._run(monkeypatch, places_on=False, produce=_slow, run_id=claimed, rc=rc)

        assert captured["start_page"] == 1
        # The continuation resumes at the cut page, not page 1 (no re-listing of pages done).
        assert sent == [{
            "args": ("ES", "nascente_rio"), "max_per_uf": None, "start_page": 81,
            "start_category": None, "run_id": claimed,
        }]
        # The continuation holds the token: without the hand-over the run would be done.
        assert collection_engine.get_status(rc)["state"] == collection_engine.RUNNING

    def test_per_uf_start_resumes_at_the_stored_cursor(self, monkeypatch):
        """A parcial run (pause, dead session, DB outage) left its page: a new engine/start
        resumes there instead of re-listing the UF from page 1."""
        rc = fakeredis.FakeRedis()
        sweep_progress.record_uf_page(rc, "ES", 57, 120)
        captured, _ = self._run(monkeypatch, places_on=False, rc=rc)
        assert captured["start_page"] == 57

    def test_per_uf_done_clears_the_cursor(self, monkeypatch):
        rc = fakeredis.FakeRedis()
        sweep_progress.record_uf_page(rc, "ES", 120, 120)
        self._run(monkeypatch, places_on=False, rc=rc)
        assert sweep_progress.get_uf_resume_page(rc, "ES") is None

    def test_per_uf_halt_keeps_the_cursor(self, monkeypatch):
        async def _halted(ingest):
            ingest.halted = True
            return []

        rc = fakeredis.FakeRedis()
        sweep_progress.record_uf_page(rc, "ES", 57, 120)
        self._run(monkeypatch, places_on=False, produce=_halted, rc=rc)
        assert sweep_progress.get_uf_resume_page(rc, "ES") == 57

    def test_per_uf_429_resumes_at_the_page_it_hit(self, monkeypatch):
        from brave.shared.exceptions import SourceRateLimitError
        from brave.tasks import pipeline

        sent: list[dict] = []
        monkeypatch.setattr(
            pipeline.sweep_tripadvisor, "apply_async",
            lambda args=(), kwargs=None, countdown=None: sent.append({**kwargs, "countdown": countdown}),
        )

        async def _rate_limited(ingest):
            ingest.resume_page = 42
            raise SourceRateLimitError(retry_after=30)

        self._run(monkeypatch, places_on=False, produce=_rate_limited)

        # Progress since page 1 resets the back-off counter; pages 1-41 are not re-listed.
        assert sent == [{
            "max_per_uf": None, "start_page": 42, "start_category": None, "run_id": None,
            "backoffs": 1, "countdown": 30,
        }]
