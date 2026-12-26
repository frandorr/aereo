"""Tests for LocalExecutor pre-pool TaskResultCache short-circuiting."""

from __future__ import annotations

from datetime import datetime
from typing import Any, cast
from unittest.mock import MagicMock, patch

import geopandas as gpd
import pytest
from pandera.typing.geopandas import GeoDataFrame
from shapely.geometry import box

from aereo.executors import LocalExecutor
from aereo.executors.core import _TaskOutcome
from aereo.interfaces import ExtractionTask
from aereo.pipeline import ExtractionJob
from aereo.schemas import ArtifactSchema, AssetSchema


def _make_task(task_id: str, *, overwrite: bool = False) -> ExtractionTask:
    job = ExtractionJob(
        name="cache-test",
        grid_dist=10_000,
        output_uri="/tmp/aereo_cache_test",
        overwrite=overwrite,
        read=lambda task: None,  # type: ignore[arg-type]
        write=lambda ds, path, **kwargs: str(path),
        target_aoi=box(0.0, 0.0, 0.1, 0.1),
    )
    assets = gpd.GeoDataFrame(
        [
            {
                "id": f"asset-{task_id}",
                "collection": "test",
                "geometry": box(0.0, 0.0, 0.1, 0.1),
                "start_time": datetime(2024, 1, 1),
                "end_time": datetime(2024, 1, 1),
                "href": f"https://example.com/{task_id}.tif",
            }
        ],
        geometry="geometry",
        crs="EPSG:4326",
    )
    return ExtractionTask(
        id=task_id,
        assets=cast(GeoDataFrame[AssetSchema], AssetSchema.validate(assets)),
        job=job,
    )


def _make_artifact_gdf(label: str) -> GeoDataFrame[ArtifactSchema]:
    gdf = gpd.GeoDataFrame(
        [
            {
                "id": f"art-{label}",
                "job_name": "cache-test",
                "cell_id": "0U_0R",
                "collection": "test",
                "start_time": datetime(2024, 1, 1),
                "end_time": datetime(2024, 1, 1),
                "artifact_uri": f"/tmp/{label}.tif",
                "geometry": box(0.0, 0.0, 0.1, 0.1),
            }
        ],
        geometry="geometry",
        crs="EPSG:4326",
    )
    return cast(GeoDataFrame[ArtifactSchema], gdf)


def test_parallel_all_cached_skips_worker_pool() -> None:
    """When every task hits cache, LocalExecutor never spawns joblib Parallel workers."""
    tasks = [_make_task("t0"), _make_task("t1"), _make_task("t2")]
    cache = MagicMock()
    cache.load.side_effect = [_make_artifact_gdf(f"t{i}") for i in range(3)]

    executor = LocalExecutor(workers=4, cache=cache)
    with patch("aereo.executors.core.Parallel") as parallel_cls:
        out = executor(tasks)

    parallel_cls.assert_not_called()
    assert executor._ran_parallel is False
    assert list(out["id"]) == ["art-t0", "art-t1", "art-t2"]


def test_parallel_partial_cache_dispatches_only_misses_and_preserves_order() -> None:
    """Only uncached tasks go to joblib, n_jobs caps at len(pending), and order is kept."""
    tasks = [_make_task("t0"), _make_task("t1"), _make_task("t2"), _make_task("t3")]
    cache = MagicMock()
    cache.load.side_effect = [
        _make_artifact_gdf("t0"),
        None,
        _make_artifact_gdf("t2"),
        None,
    ]

    captured_n_jobs: list[Any] = []

    def _fake_parallel(*, n_jobs: Any, backend: str) -> Any:
        captured_n_jobs.append((n_jobs, backend))

        def _call(gen: Any) -> list[_TaskOutcome]:
            calls = list(gen)
            assert len(calls) == 2
            return [
                _TaskOutcome(idx=1, artifacts=_make_artifact_gdf("t1-computed")),
                _TaskOutcome(idx=3, artifacts=_make_artifact_gdf("t3-computed")),
            ]

        return _call

    executor = LocalExecutor(workers=4, cache=cache)
    with patch("aereo.executors.core.Parallel", side_effect=_fake_parallel):
        out = executor(tasks)

    assert captured_n_jobs == [(2, "loky")]
    assert executor._ran_parallel is True
    assert list(out["id"]) == ["art-t0", "art-t1-computed", "art-t2", "art-t3-computed"]


def test_parallel_overwrite_bypasses_prepool_cache_lookup() -> None:
    """Tasks with job.overwrite=True skip pre-pool cache.load and run via Parallel."""
    tasks = [_make_task("t0", overwrite=True), _make_task("t1", overwrite=True)]
    cache = MagicMock()

    def _fake_parallel(*, n_jobs: Any, backend: str) -> Any:
        def _call(gen: Any) -> list[_TaskOutcome]:
            list(gen)
            return [
                _TaskOutcome(idx=0, artifacts=_make_artifact_gdf("t0-fresh")),
                _TaskOutcome(idx=1, artifacts=_make_artifact_gdf("t1-fresh")),
            ]

        return _call

    executor = LocalExecutor(workers=4, cache=cache)
    with patch("aereo.executors.core.Parallel", side_effect=_fake_parallel):
        out = executor(tasks)

    cache.load.assert_not_called()
    assert list(out["id"]) == ["art-t0-fresh", "art-t1-fresh"]


def test_parallel_cache_load_error_respects_failure_mode() -> None:
    """Cache load failure raises in strict mode and logs+continues in best_effort mode."""
    tasks = [_make_task("t0"), _make_task("t1")]
    cache = MagicMock()
    cache.load.side_effect = [RuntimeError("corrupt parquet"), _make_artifact_gdf("t1")]

    strict_exec = LocalExecutor(workers=2, failure_mode="strict", cache=cache)
    with pytest.raises(RuntimeError, match="corrupt parquet"):
        strict_exec(tasks)

    cache.load.side_effect = [RuntimeError("corrupt parquet"), _make_artifact_gdf("t1")]
    best_exec = LocalExecutor(workers=2, failure_mode="best_effort", cache=cache)
    with patch("aereo.executors.core.Parallel") as parallel_cls:
        out = best_exec(tasks)
    parallel_cls.assert_not_called()
    assert list(out["id"]) == ["art-t1"]
