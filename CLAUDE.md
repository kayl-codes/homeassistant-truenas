# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Overview

This is a Home Assistant **custom integration** (HACS-distributed) that monitors and controls a TrueNAS device. All integration code lives under [custom_components/truenas_ce/](custom_components/truenas_ce/). It targets TrueNAS 25.04+ and Home Assistant 2025.8.0+, and communicates with TrueNAS exclusively over its modern JSON-RPC 2.0 **`/api/current`** WebSocket endpoint via the [`aiotruenas`](https://github.com/kayl-codes/aiotruenas) client library (`local_polling`, 60s interval).

## Commands

Linting/formatting and tooling mirror CI ([.github/workflows/ci.yml](.github/workflows/ci.yml)):

```bash
ruff check .            # lint (rules E, F, W, I, UP, ASYNC, FURB, PERF, PIE, PLE, PLW, RET, RSE; py313, line-length 88)
ruff format --check .   # formatting check; drop --check to auto-format
bandit -r custom_components/truenas_ce   # security scan (part of CI)
pytest                  # unit tests (tests/); pyproject.toml sets pythonpath=["."] so `custom_components` resolves
mypy                    # strict typing (config in pyproject.toml, scoped to custom_components/truenas_ce; part of CI)
```

- Ruff's `target-version` stays **py313** (Ruff 0.15.13's `py314` formatter is buggy — it collapses `except (A, B):` into invalid `except A, B:` — so don't bump it until that's fixed upstream). CI itself now runs on **Python 3.14**, because Home Assistant Core requires `>=3.14.2` from release 2026.5.x onward; `homeassistant` is only a test dependency here, but pinning CI below that threshold silently pulled in a stale, pre-3.14 release lacking newer `homeassistant.const` members.
- CI also runs Home Assistant **hassfest** validation and HACS validation on push/PR.
- Runtime deps come from [manifest.json](custom_components/truenas_ce/manifest.json) (`aiotruenas>=1.11.1` from PyPI plus `websockets>=15.0.1`); dev deps are in the [Pipfile](Pipfile). `.github/generate_requirements.py` regenerates `requirements*.txt` from the Pipfile during CI.
- Bumping the release: `version` in [manifest.json](custom_components/truenas_ce/manifest.json) is the source of truth (`.github/update_version.py` updates it during release).
- A [.pre-commit-config.yaml](.pre-commit-config.yaml) mirrors the CI Ruff checks locally; run `pre-commit install` once after cloning to enable it.

## Architecture

Data flows in one direction: **API → Coordinator → `coordinator.ds` dict → entities**. The system sensors take their state from a typed snapshot beside it, `coordinator.system_data` (see "Platforms and the entity-description pattern").

### Layers

- **[api.py](custom_components/truenas_ce/api.py) — `TrueNASAPI`**: A thin **native-async** adapter around [`aiotruenas.TrueNASClient`](https://github.com/kayl-codes/aiotruenas), which speaks TrueNAS's modern JSON-RPC 2.0 **`/api/current`** WebSocket endpoint (not the legacy `/websocket` DDP-style endpoint). `query(method, params)` awaits a JSON-RPC call and returns the unwrapped result (or `None` on any error), preserving the exact same public shape the old synchronous class had so call sites only needed `await` added. It maps every `aiotruenas.exceptions.TrueNASError` subclass 1:1 onto the existing `ERR_*` constants in [const.py](custom_components/truenas_ce/const.py) (see `_EXCEPTION_ERR_MAP`/`_classify_exception`), so `config_flow.py`'s `_map_error_to_ha` and the rest of the codebase's defensive `None`-handling are untouched. Connection/auth/subprotocol handling and locking now live inside `aiotruenas` itself, not here.

- **[coordinator.py](custom_components/truenas_ce/coordinator.py) — `TrueNASCoordinator`**: A `DataUpdateCoordinator`. `_async_update_data` runs a list of `get_*` jobs concurrently via `asyncio.gather` (each wrapped to swallow/log exceptions), then runs `get_pool` last because it depends on dataset data. Every `get_*` method `await`s one or more `self.api.query(...)` calls directly (no `hass.async_add_executor_job` — the API layer is natively async) and stores normalized results into `self.ds[<domain>]` (e.g. `system_info`, `disk`, `pool`, `dataset`, `vm`, `container`, `app`, `service`, `directoryservices`, `cloudsync`, `replication`, `rsynctask`, `snapshottask`, `cronjob`, `alerts`, `ups`, `interface`). The update check (`get_updatecheck`) runs at most every 12 hours. The whole `self.ds` dict is the coordinator's `data`.

- **[apiparser.py](custom_components/truenas_ce/apiparser.py) — `parse_api`**: The central normalization helper used by nearly every `get_*` method. It maps raw API entries into a flat dict keyed by `key` (e.g. `id`, `guid`, `identifier`). Field specs (`vals`) support nested source paths via `/` (e.g. `"scan/start_time/$date"`), type coercion (`"bool"`), defaults, and `convert: "utc_from_timestamp"`. `ensure_vals` guarantees keys exist with defaults even when absent from the source. When adding a new monitored field, add a spec entry here rather than post-processing.

- **[entity.py](custom_components/truenas_ce/entity.py) — `TrueNASEntity` + `async_add_entities`**: Shared base entity (a `CoordinatorEntity`) and the generic platform setup. `async_add_entities` is reused by all platforms: it reads each platform module's `SENSOR_TYPES`/`SENSOR_SERVICES`, uses a per-platform **`dispatcher`** dict (string class-name → class) to instantiate entities, dynamically creates entities for each `uid` under `data_path`, and registers entity services. New entities appear on the fly via the `"update_sensors"` dispatcher signal. Device grouping and unique IDs are derived from the entity description's `ha_group`/`ha_connection`/`data_reference` fields.

### Platforms and the entity-description pattern

Platforms registered in `PLATFORMS` ([const.py](custom_components/truenas_ce/const.py)): `SENSOR`, `BINARY_SENSOR`, `BUTTON`, `UPDATE`, `SWITCH`. Each platform has two files:

- `<platform>.py` — the entity classes and `async_setup_entry` (which only builds the `dispatcher` and calls the shared `async_add_entities`/`setup_entities`).
- `<platform>_types.py` — exports `SENSOR_TYPES` (a tuple of frozen-dataclass entity descriptions subclassing the HA `*EntityDescription`) and `SENSOR_SERVICES`.

Entity descriptions are **declarative**: each carries `data_path` (which `coordinator.ds` key to read), `data_attribute`/`data_is_on` (which field is the value, unless the description has a `value_fn`), `data_reference` (field used for the unique id when iterating multiple objects), `data_attributes_list` (extra state attributes), `ha_group` (device grouping), and `func` (the dispatcher key naming the entity class to instantiate). The system sensors (uptime, CPU, load, memory, ARC, network traffic) instead carry a `value_fn(data, uid)` that reads their state from `coordinator.system_data`, a typed `TrueNASData` snapshot of aiotruenas `TrueNASSystem` results (plus `attributes_fn` for the memory attributes); `ds` holds no copy of these values. A keyless `value_fn` sensor is created once `value_fn` returns a value; for the traffic sensors `data_path="interface"` still decides which interfaces get one. To add a sensor/switch, you usually only add a description entry plus, if needed, a new class in the dispatcher — no changes to `entity.py`.

### Services (actions)

User-facing actions (start/stop/restart VMs, containers and apps, service control, cloudsync/rsync/replication/snapshot-task run, dataset snapshot, system reboot/shutdown) are defined as `SERVICE_*`/`SCHEMA_SERVICE_*` constants in [const.py](custom_components/truenas_ce/const.py), declared in [services.yaml](custom_components/truenas_ce/services.yaml), and registered per-platform through the `SENSOR_SERVICES` list consumed by `async_add_entities`. **Home Assistant reads `services.yaml` for action names/descriptions/fields — NOT `actions.yaml`** (the old `actions.yaml` was removed; keep `services.yaml` the single source). The corresponding entity methods (`start`/`stop`/`restart`/`reload`/`snapshot`) are stubs in `TrueNASEntity` (which raise `ServiceValidationError` for unsupported targets) overridden by concrete entity classes, which call `self.coordinator.api.query(...)` and then `async_request_refresh()`. Run actions/buttons route through `coordinator.async_run_task(...)`, which fires the query and **optimistically** sets the object's state to `RUNNING` until the next poll re-syncs to TrueNAS. `app.start`/`app.stop` are middleware **jobs**, so a returned job id only means TrueNAS accepted the call: [app_jobs.py](custom_components/truenas_ce/app_jobs.py) follows the job through `core.get_jobs` (`async_follow_app_action` raises on a failed job). The update entity uses the same helpers to retry a failed restart after a failed upgrade (`APP_RESTART_RETRY_DELAYS`), and never when `async_app_changed_since` finds a later change to the app. The per-app switch (`TrueNASAppSwitch`, [switch.py](custom_components/truenas_ce/switch.py)) starts and stops apps the same way; it is on for `APP_ON_STATES` and skips the call for an app that is already there, unless a start/stop job of this integration is still pending. While a user's start/stop job runs, the coordinator shows `DEPLOYING`/`STOPPING` (`begin_app_transition`/`end_app_transition`), and `_set_app_status` derives the lowercase `status` attribute, translated under `state_attributes` in `strings.json`. The app watchdog ([app_watchdog.py](custom_components/truenas_ce/app_watchdog.py)) judges the watched apps after each poll: the decisions (report, start, give up) live in that module, and `_judge_watched_apps` in the coordinator carries them out (start, Repairs issue, push). A restart after a failed update holds the app (`begin_app_restart`), and the push's *Start app* button reaches the integration through `mobile_app_notification_action`.

### Repairs & maintenance

[repairs.py](custom_components/truenas_ce/repairs.py) implements the HA **Repairs** flow for orphaned recorder long-term statistics: after an entity-id rename the recorder can leave old `sensor.truenas_*` statistics behind. The coordinator detects these each poll (`async_detect_orphaned_statistics`, gated on the `recorder` component — see `after_dependencies` in [manifest.json](custom_components/truenas_ce/manifest.json)) and raises an `ir.async_create_issue`; the user can Fix (delete) or Ignore. A diagnostic **statistics-cleanup** button on the `BUTTON` platform does the same on demand (available only while orphans exist). While the `spook` component is loaded (`SPOOK_DOMAIN`), this statistics issue is not raised and an existing one is withdrawn, because Spook offers the same repair: `_sync_statistics_issue_before_poll` runs before every poll (also restoring the issue from known orphans when Spook is not loaded), `withdraw_statistics_issue_if_spook` also on unload. Detection and the button are unaffected. The issue id comes from `statistics_issue_id(entry_id)` (`statistics_orphaned_<entry_id>`); `async_remove_entry` deletes it, and a refresh that finishes after the removal no longer raises it (`_update_statistics_issue`). Issue translations live under `issues.<key>` in [strings.json](custom_components/truenas_ce/strings.json)/`translations/en.json`.

The coordinator also raises the non-fixable issue `username_unknown_<entry_id>` while a login cannot tell which user owns the API key (`_store_learned_username`). It is withdrawn once a username is known (by a login, or at setup when the entry already holds one) and deleted by `async_remove_entry`. A login for a removed entry, or for a host or API key the entry no longer holds, is ignored.

The app watchdog raises two issues per watched app, `app_stopped_<entry_id>_<app>` and `app_start_failed_<entry_id>_<app>` (ids from `ISSUE_APP_STOPPED` and `ISSUE_APP_START_FAILED`). `app_stopped` is fixable: its flow `AppStoppedRepairFlow` ([repairs.py](custom_components/truenas_ce/repairs.py)) starts the app and aborts with `entry_not_loaded`, `not_connected` or `start_refused`. `app_start_failed` is not fixable. Neither issue is persistent, so a still-stopped app is reported again after a restart, and `async_withdraw_app_watchdog_issues` removes both in `async_remove_entry`.

### Config flow

[config_flow.py](custom_components/truenas_ce/config_flow.py) collects host (bare hostname/IP, no scheme/path — enforced by `TrueNASAPI`), API key, an optional username (the user that owns the key, needed for `auth.login_ex`; left blank, it is learned from the login and stored in the entry, by the flow or by the coordinator for existing entries), SSL verification, and a `data_unit` option (`GB` vs `GiB`). The GB/GiB preference auto-migrates existing `DATA_SIZE` sensor units on setup (see `async_setup_entry` in [\_\_init\_\_.py](custom_components/truenas_ce/__init__.py)). It also hosts an **options flow** (`async_get_options_flow`, *Settings → TrueNAS → Configure*, applied via reload): poll interval, the data unit, behaviour toggles (skip disabled cronjobs / hide RX/TX of down NICs), the **monitored-groups** multi-select (disabling a group skips its API query and removes its entities + now-empty device) and an opt-in **app-upgrade snapshot retention** (days; the coordinator deletes old `ix-app-upgrade-*` snapshots at most once per 24 h, see `cleanup_upgrade_snapshots`). The two watchdog lists (`watchdog_monitor_apps`, `watchdog_auto_start_apps`) and the push targets (`watchdog_notify`) are settled by `_settle_watchdog_lists`: an app in the auto-start list leaves the monitor list, and the monitor list is stored only when it is not simply "every app". A malformed list is logged once per coordinator (`_warn_about_malformed_watchdog_options`) and treated as not set.

## Development Workflow

After each feature implementation:

1. **Code quality** (local):
   ```bash
   ruff check . && ruff format --check . && bandit -r custom_components/truenas_ce/
   ```

2. **Commit + Push**:
   ```bash
   git add custom_components/truenas_ce/ && git commit -m "..."
   git push origin feat/system-refresh-service
   ```

3. **Auto-sync to HA** (post-push):
   ```bash
   sync-to-ha
   ```
   This robocopy-syncs code to HA instance and calls HA API to restart the integration.
   HA will restart (~30-60 sec). New entities appear in Settings → Devices & Services.

4. **Verify new entities** (automatic via Claude MCP):
   After `sync-to-ha` completes, ask Claude Code:
   > "verify the new truenas entities — check the dev states and HA logs"

   Claude will use MCP to query HA state and logs, confirming entities exist and no errors occurred.
   See [[truenas-sync-to-ha-workflow]] for full setup instructions.

## Conventions

- Code is heavily defensive about malformed/empty API responses: `query` returns `None` on error and `parse_api` is invoked with `isinstance` guards. Match this style — never assume an API response shape; check types and fall back to defaults.
- Sensitive fields are redacted in diagnostics/debug logs via `TO_REDACT` ([const.py](custom_components/truenas_ce/const.py)); add new sensitive keys there.
- UI strings live in [strings.json](custom_components/truenas_ce/strings.json) and `translations/`; translations are managed via Lokalise (see [README.md](README.md)), so prefer editing `strings.json` / `en.json` and let Lokalise handle other locales.
- When porting changes to the ha-core slice (`D:\#Projekte\GIT\ha-core`, PR home-assistant/core#179103), keys in `strings.json`/`icons.json` must be inserted **alphabetically**: ha-core's prek runs prettier with `prettier-plugin-sort-json` (`jsonRecursiveSort`) over every `homeassistant/**/*.json`, and an unsorted key fails `Run prek checks`. (`translations/en.json` is gitignored there and never part of the diff.)
- Enable debug logging in HA via `logger: logs: custom_components.truenas_ce: debug`.
