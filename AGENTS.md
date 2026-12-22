# AGENTS.md

This file provides guidance to AI coding agents (Claude Code, Codex, etc.) when working with code in this repository.

## Overview

Metrics API of Mosquito Alert: a Django 5.2 / DRF backend that ingests H3-indexed metric values (e.g. RM0, sampling effort) from CSV files, serves them as time series and aggregates, and can rasterize them into map layers. PostgreSQL holds metadata, ClickHouse holds the values, RustFS (S3-compatible) holds the rasters, and Redis is the cache and Celery broker.

Detailed docs are in the engineering wiki, under `Metrics/`: `Apps/Metrics.md` for models, views and tasks; `Metrics.md` for services and nginx. See "Wiki pages to keep in sync" below.

## Commands

Everything runs in Docker Compose. The Makefile uses `docker-compose.local.yml` unless `PRODUCTION=true` is set (it also loads `.env`).

```bash
make start         # up -d --force-recreate; the api container migrates both databases, then runserver on :8000
make logs
make shell         # bash in a new api container
make psql          # PostgreSQL shell
make dbshell_olap  # ClickHouse shell
make help
```

Tests (pytest, `project.settings.test`) need `db` and `olap`. `run` starts `db` by itself but not `olap`, so start that first. `src/utils/tests` needs no services:

```bash
docker compose -f docker-compose.local.yml up -d olap
docker compose -f docker-compose.local.yml run --rm -e DEBUG=False -e DJANGO_SETTINGS_MODULE=project.settings.test api pytest
docker compose -f docker-compose.local.yml run --rm -e DEBUG=False -e DJANGO_SETTINGS_MODULE=project.settings.test api pytest src/metrics/tests/test_api.py
docker compose -f docker-compose.local.yml run --rm -e DEBUG=False -e DJANGO_SETTINGS_MODULE=project.settings.test api pytest src/metrics/tests/test_models.py -k test_duplicate_key
```

The `-e` overrides are required because the container environment takes precedence over `pytest.ini` and loads the local settings; Silk then breaks the query-count tests. `pytest.ini` sets `--reuse-db`; pass `--create-db` after changing migrations. No linter is configured.

Migrations must be applied to each database:

```bash
python manage.py makemigrations
python manage.py migrate
python manage.py migrate --database clickhouse
```

`make db_backup` / `make db_restore` take `DB_TYPE=postgres|olap|s3` (backup also `all`); parameters are in `README.md`. Stop `api`, `worker` and `worker_flower` before restoring.

A new *full* metric needs its spatial dimensions loaded before any upload is accepted: `python manage.py create_spatial_dimensions <metric_id> <csv>` (column `h3_index`). *Sparse* metrics create them from the uploaded cells.

`python manage.py fail_stale_metric_versions [--metric ID] [--hours N] [--dry-run]` marks snapshot versions stuck in *loading* as failed and deletes their values.

CI (`.github/workflows/`): `tests.yml` runs the test suite (with the `docker-compose.local.yml` services) and `makemigrations --check` on every pull request to `main`; its "Run the tests" check is meant to be required before merging. Pushing a `v*` tag runs `publish-api-image.yml`, which calls `tests.yml` first and only builds and publishes the production image to ghcr.io if the tests pass.

## Architecture

### Two databases

`project/dbrouters.py` sends every `ClickhouseModel` subclass to the `clickhouse` connection and everything else to `default`. `MetricValue` is the only ClickHouse model. Consequences:

- **No foreign keys or cascades.** `MetricValue` stores `metric_id`, `h3_index` and `time`; its `metric`, `spatial_dimension` and `time_dimension` properties each query PostgreSQL. Deleting a `Metric` drops its ClickHouse partitions and deletes its rasters folder once the deletion commits (`signals.py`, `MetricValueManager.delete_metric`, `storage.py`); deleting a time dimension (e.g. a time a new snapshot doesn't have) deletes its raster; `python manage.py delete_orphan_metric_values` removes the values of metrics deleted otherwise. Deleting a dimension does not delete its values.
- **The key `(metric_id, h3_index, time, version)` cannot be updated.** `save()` excludes those fields from updates. The table is a `ReplacingMergeTree`, so duplicates are only collapsed on merge; uniqueness is enforced by a check in `save()`, which `bulk_create` skips.
- **Values are versioned.** Every value has a `version`, and only `Metric.active_version` is served: read through `MetricValue.objects.for_metric(metric)` (or filter by `version`), never by `metric_id` alone. Batch uploads write to the active version; snapshots load a new one (see below).
- **Partitioned by `(metric_id, toYear(time))`**, so a part never mixes metrics. The reasons are in the comment on `MetricValue.Meta`. Changing the partition or sorting key means rebuilding the table, as migration `0003` does; it can't be done in place.
- **Delete values with `MetricValue.objects.lightweight_delete(...)`**, not `QuerySet.delete()`: the latter is a mutation that rewrites every data part holding a matching row. Lightweight deletes hide the rows at once; the disk is freed later by merges.
- **The default manager hides rows with `value IS NULL`** (`MetricValueManager.get_queryset`), so prediction-only rows are invisible through `objects`.
- **Tests that touch `MetricValue` or `MetricTimeDimension`** need `@pytest.mark.django_db(databases=['default', 'clickhouse'])`; `MetricTimeDimension.save()` counts values in ClickHouse on creation. Test settings add a ClickHouse mutation setting.

`RealField` and `ArrayField` on the dimension models are PostgreSQL-only.

### Metric configuration

- **`MetricGroup`** groups related metrics (e.g. `rm0`, `sampling_effort`), and holds the optional metadata of their dataset: `source_url`, `doi` (bare, e.g. `10.5281/zenodo.1234567`), `license`, `license_url` and `citation`. The release served is each metric's active version `label`. A metric's `code` is unique within its group; its key is `<group code>.<code>` (or just `<code>` without a group): `metric.key`, `Metric.objects.get_by_key()`, `GET /metrics/?key=...`.
- **`spatial_coverage`**: *full* (values for every spatial dimension) or *sparse* (only cells with data; `fill_value`, if set, stands in for absent cells in aggregations).
- **`aggregation`**: *mean*, *sum* or *probability union*. It combines the cells of a region into a time series (`POST .../values/aggregate_by_time/`, with a GeoJSON geometry) and the times of a range into one value per cell, for a map (`GET .../values/aggregate_by_cell/`). Both endpoints share `combine_values` in `querysets.py`.
- **`is_rasterized`** (default false): whether uploads produce rasters.
- `h3_resolution`, `time_dimension_step` and `spatial_coverage` can't change once the metric has data.

### Ingestion: batch uploads (one time per file)

1. `POST /api/v2/metrics/{id}/values/batch/` (token auth) receives one CSV per timestamp, named `{reanalysis|forecast}_<ISO date[time]>.csv`, with columns `h3_index,value`. `MetricFileSerializer` validates it, taking type and time from the filename. Only forecasts may be in the future. While a snapshot of the metric is loading, the endpoint returns 409.
2. The file is written to `SHARED_TEMP_DIR`, a volume shared by `api` and `worker`, and `create_metric_values` (Celery) is queued. The response is 202 with a task ID to poll at `/api/v2/tasks/{id}/status/`.
3. The task reads and validates the whole file before touching stored values, so a rejected upload keeps them. For a *full* metric the set of `h3_index` must **exactly equal** its `MetricSpatialDimension` rows; for a *sparse* one the cells must be valid and unique, and missing spatial dimensions are created.
4. It upserts the `MetricTimeDimension`. If one already existed, its values are deleted (lightweight) and replaced. Type can change from forecast to reanalysis but not back.
5. Values are bulk inserted in the active version and the count is verified. If `is_rasterized`, `rasterize_cells_for_time_dimension` is queued: it writes a Cloud Optimized GeoTIFF in EPSG:3857 to `<metric.storage_path>/rasters/<YYYY-MM-DDTHH:MM>.tiff` in the S3 bucket (`<group code>/<code>`, or `<code>` without a group).

### Ingestion: snapshots (all the values of a metric in one file)

For datasets whose whole history is republished (e.g. sampling effort, every night):

1. `POST /api/v2/metrics/{id}/values/snapshot/` receives a CSV, optionally gzipped, with columns `time,h3_index,value`, plus an optional `label` (e.g. the dataset release) and `allow_data_loss`. It creates a `MetricVersion` (*loading*) and queues `create_metric_snapshot`.
2. The task fails stale versions of the metric, validates the file, refuses it if it loses more than `METRICS_SNAPSHOT_MAX_LOSS` of the served values or times (unless `allow_data_loss`), and inserts the values under the new version number.
3. In one PostgreSQL transaction it activates the version (`Metric.active_version`) and replaces the time dimensions. Then the older versions' values are deleted. If anything fails, the version is *failed*, its values are deleted, and the previous version is still served.
4. Versions are listed at `GET /api/v2/metrics/{id}/versions/`. A version still *loading* after `METRICS_SNAPSHOT_STALE_HOURS` is considered dead.

Times are truncated to the metric's step (`clean_time_field`) and H3 cells must match the metric's `h3_resolution`. Prediction is not implemented: `refresh_prediction()` is a no-op, although the fields, `PredictorConfig` and progress counters exist.

### API conventions

- All URLs are under `/api/v2/` (prefix set in `project/urls.py`): ReDoc at the root, plus `admin/` and `schema/openapi.yml`. Swagger and Silk are only routed when `DEBUG` is on. Nginx additionally serves `/api/v2/tiles/` from S3.
- Values, versions, spatial and time dimensions are viewsets nested inside `MetricViewSet`; metric groups have their own viewset. The custom routers in `src/metrics/routers.py` make the parent lookup kwarg plain `id`.
- The OpenAPI schema feeds the published TypeScript SDK (`metrics-typescript-sdk`), so treat schema and `operation_id` changes as public API changes. The schema is pinned to 3.0.3 for the generator.
- `page_size=-1` disables pagination (`src/utils/pagination.py`).
- Errors use the `drf_standardized_errors` format.

## Wiki pages to keep in sync

Paths are relative to the engineering wiki. After a change in this repo, check the matching pages:

| When you change                                           | Check                                                                       |
| --------------------------------------------------------- | --------------------------------------------------------------------------- |
| Models, serializers, views, Celery tasks, ingestion rules | `Metrics/Apps/Metrics.md`, `Metrics/Apps/Tasks.md`, `Metrics/Apps/Utils.md` |
| docker-compose files, nginx, Makefile, env vars, services | `Metrics/Metrics.md`                                                        |
| requirements, dependencies                                | `Metrics/Requirements.md`                                                   |
| OpenAPI schema or `operation_id`                          | `Metrics/Apps/Metrics.md`, `SDK Generator.md`                               |
| Release or deploy workflow                                | `Platform Infraestructure/Services deployment.md`                           |
