# Review instructions for `truenas_ce`

Home Assistant custom integration (HACS) for TrueNAS; code in `custom_components/truenas_ce/`, tests in `tests/`.
Use this file as a review checklist. Flag a violation only when the diff actually introduces it.

## Home Assistant version compatibility

- [ ] **Tests for version-gated HA APIs use the same gate as the production code.**
  The integration supports HA releases older than the newest API it feature-detects, and CI runs the tests against the locked HA version: `ci.yml` installs `pytest-homeassistant-custom-component==0.13.375`, which pins `homeassistant==2026.10.4` (same as `Pipfile`). A test that uses a constant/attribute from a newer HA than the one the integration supports still breaks CI on older HA releases users run.
  - Production pattern: `sensor_types.py` imports `UnitOfRatio` (HA >= 2026.7) in `try/except ImportError` with a plain `"%"` fallback (`UNIT_PERCENTAGE`); `entity.py` feature-detects instead of version-comparing: `_is_shared_device` (`hasattr(device_entry, "config_entry_id")`, HA >= 2026.8), `_find_entry_device` (entry-scoped `async_get_devices` vs. global `async_get_device`), `_supports_via_device_id` (`inspect.signature` check for `via_device_id`).
  - Test pattern: `tests/test_sensor_types.py` (`_HAS_UNIT_OF_RATIO = hasattr(ha_const, "UnitOfRatio")` + `pytest.mark.skipif`) and `tests/test_entity_setup.py` (`_HAS_ENTRY_SCOPED_LOOKUP = hasattr(dr.DeviceRegistry, "async_get_devices")` with `_requires_entry_scoped_lookup` / `_requires_shared_devices`). Cover the fallback branch too (e.g. `monkeypatch.delattr` + reloading the module), so both sides are tested on whichever HA is installed.
- [ ] **New feature detection carries a removal note** ("Drop this fallback once the minimum HA version is >= X") like the existing ones.

## Defensive API handling

- [ ] **Never assume a response shape.** `TrueNASAPI.query()` returns `None` when a call fails with an `aiotruenas` `TrueNASError` (other exceptions propagate: inside a coordinator poll job, `_run_job` logs them; direct callers such as `async_run_task`, service handlers and entity actions get them unhandled). Callers must check `None`/types (`isinstance`) before indexing or iterating a result.
  - Pass a possibly-`None` result **directly** to `parse_api`. For keyed data (`key`/`key_search`), `None` means "query failed" and keeps the previous snapshot, while an empty list means "nothing left" and prunes it, so substituting `[]`/`{}` for `None` turns a transient failure into removed entities. Keyless calls never prune: both `None` and an empty source only fill missing defaults into the existing values.
- [ ] **Read the values a call needs before its `await`.** A poll can replace `coordinator.data` or `coordinator.ds` while the coroutine waits, so a value read after the `await` may come from a newer or removed object. `async_release_notes` reads `app_id` and `installed` before `query("app.upgrade_summary", ...)`; `test_app_update_async_release_notes_use_versions_read_before_query` pins that order.
- [ ] **Check a URL from the API before it becomes a link.** A catalog or API value that is used as a link (e.g. `release_url`) must be http(s) with a valid host and port, and must not carry credentials (`user:pass@`): a link to a URL with userinfo would show those credentials. `_http_url` in `update.py` checks scheme, host and port but does not reject userinfo yet (open follow-up, see the backlog). Test valid, malformed and credential-carrying values, like `test_http_url_accepts_only_web_links` in `tests/test_update.py`.
- [ ] **New monitored fields go through `parse_api` specs** (`vals` / `ensure_vals` in `apiparser.py`: `/` paths, `type`, `default`, `convert`), not ad-hoc post-processing in the coordinator.
- [ ] **New sensitive keys** (like the existing passwords/passphrases, `api_key`, serials, host/IP addresses, certificates/private keys) are added to `TO_REDACT` in `const.py` so diagnostics stay redacted. The debug logging in `api.py` masks `TO_REDACT` keys via `_redact` (query params, summarized responses and subscription events); any new log line that prints API params or payloads must go through `_redact`/`_summarize_payload` too (never log raw payloads with `%r`); where `api.py` cannot be imported (e.g. `apiparser.py`, which tests load standalone), log only `type(value).__name__`. Exception texts and error reasons go through `scrub_exception` (free-text secrets such as `password=…`, `--token …` or URL credentials are masked by `scrub_text`); new log lines that print an exception must pass it through `scrub_exception` too, and diagnostics wrap `async_redact_data` output in `scrub_strings`.

## Typed snapshots (`coordinator.system_data`)

- [ ] **Normalization also covers the first poll.** A rule that cleans up a reading (e.g. `physical_memory == 0` treated as missing) must also apply when there is no previous snapshot, not only while merging with `previous`. Test both paths: `previous=None` and a later poll (like `test_system_data_treats_zero_physical_memory_as_missing_on_first_poll` in `tests/test_coordinator.py`).
- [ ] **A snapshot filters like its `ds` counterpart.** `coordinator.system_data` holds only objects that the matching `ds` key also holds (e.g. throughput only for interfaces in `ds["interface"]`, see `_retain_known_system_stats` in `coordinator.py`). Otherwise it keeps values for objects the integration does not create or has removed.
- [ ] **A new data path updates the architecture rules in `CLAUDE.md` in the same PR** (the data-flow line and the entity-description pattern).

## Blocking calls

- [ ] **No unbounded blocking call runs on Home Assistant's shared executor.**
  A thread that blocks in a call nobody can cancel (e.g. `socket.gethostbyname` against a DNS server that never answers) stays busy after an `asyncio.timeout` gives up, so repeated attempts tie up threads that unrelated jobs need (#196). Bound the wait **and** run such calls on an own small pool that cannot pile up stalled work, like `_HOST_GUESS_EXECUTOR` + `_HostGuessState` in `config_flow.py` (one guess at a time, no new batch while an earlier one still occupies the pool). The call itself must still end on its own (the OS resolver gives up after its own timeouts): an own pool only isolates the shared executor, and Python joins `ThreadPoolExecutor` workers at interpreter exit, so a call that can hang forever would also stall Home Assistant's shutdown; such a call needs a real deadline of its own (e.g. a socket timeout) or a separate process. Short, bounded file or recorder work may keep using `hass.async_add_executor_job`.

## Cancellation and teardown

- [ ] **A re-raised `CancelledError` does not skip the caller's clean-up.**
  When a teardown helper re-raises a cancellation (or an `await` lets one through), check every caller that lets it propagate: the statements after that line are skipped. The clean-up has to sit where the cancellation passes through, for example a `finally` block, a context manager's `__exit__` / `__aexit__`, or a handler that catches it (`except asyncio.CancelledError`, `except BaseException`; `except Exception` does not). In #257 a cancelled unload skipped `del config_entry.runtime_data` and the removal of the persisted connection-failing marker, so a stopped coordinator stayed reachable (see `async_unload_entry` in `__init__.py`). Test the cancelled path and assert that the caller's clean-up still ran.

## Tests

- [ ] **Thread tests synchronise on events, never on wall-clock time.**
  `time.sleep`/`asyncio.sleep` delays or short timeouts that "should be enough" for a worker make tests flaky on a slow CI runner and still pass when the ordering under test is wrong.
  - Let workers signal and wait on `threading.Event`s (`started`/`entered` set by the worker, `release` set by the test) and assert on those, like the `_async_guess_ip` tests in `tests/test_config_flow.py`. To wait until workers are done, wait on their futures (`await asyncio.to_thread(concurrent.futures.wait, futures, timeout=5)`, as `test_guess_ip_runs_again_once_earlier_lookups_finished` does) instead of polling `Future.done()` in a sleep loop. A timeout on `Event.wait`/`wait` is only a hang guard, never part of the assertion; the one exception is a test whose subject is a timeout cap itself, which may assert the elapsed time with generous slack.
  - Keep every patch the workers rely on active until all of them are joined: shut the test's pool down (`executor.shutdown(wait=True, cancel_futures=True)`) **inside** the `with patch...` block, as the host-guess executor fixture does. A worker that reaches the patched call after the patch is gone hits the real function (e.g. the real resolver).
  - Freeze `time.monotonic` for cooldown/debounce logic instead of relying on the test finishing inside the window. `patch.object(config_flow.time, "monotonic", ...)` patches the **global** `time` module, so the asyncio event loop reads the same clock: use a `side_effect` list (one value per read the code makes) only in synchronous tests with no running loop; in async tests use a fixed `return_value` and only when nothing under test waits on a loop timer (`asyncio.sleep`, `asyncio.timeout`, `call_later`).
- [ ] **Tests for log output and error messages pin the exact behaviour, not just a fragment.**
  A substring check (`match="..."`, `"..." in caplog.text`) or a check for the expected log level alone still passes when a message gains wrong or contradictory guidance, or when the same call also logs an ERROR/traceback.
  - Compare an error message with the full text or with the module constant it comes from (e.g. `str(excinfo.value) == coordinator_module._SYSTEM_INFO_PERMISSION_DENIED`); for an expected log record, compare its full `record.getMessage()` the same way instead of searching `caplog.text`, and assert its exact `levelno`; where two branches raise or log similar messages, also assert that the other branch's wording is absent.
  - When a test expects a quieter level (DEBUG/INFO/WARNING instead of ERROR), also assert that no record above the expected level and no `exc_info` traceback was logged by the integration (for an expected WARNING: `not any(r.levelno > logging.WARNING or r.exc_info for r in caplog.records if r.name.startswith("custom_components.truenas_ce"))`, so unrelated loggers cannot fail the test), including after state transitions such as a failure cause changing. If an earlier phase of the same test logs an ERROR on purpose, call `caplog.clear()` before the phase under test so only its records are checked.
  - Filter `caplog.records` to the integration's logger (`r.name.startswith("custom_components.truenas_ce")`) before asserting, so records from Home Assistant or `aiotruenas` can neither fail the test nor hide a missing record. The quieter-level check above uses the same filter.

## Services and UI strings

- [ ] **Actions are declared in `services.yaml`** (Home Assistant reads it for names/fields); never add an `actions.yaml`.
- [ ] **UI strings change in `strings.json` and `translations/en.json` together** - the integration loads `translations/*.json` at runtime, and `tests/test_translation_parity.py::test_en_json_matches_strings_json` requires identical keys and values; `test_no_locale_contains_key_references` rejects `[%key:...%]` references in every locale (HA does not resolve them for custom integrations).
- [ ] **Locale files stay key-compatible with `en.json`**: `.github/validate_translations.py` (CI) fails on missing/extra keys or differing `{placeholder}` sets in any `translations/<lang>.json`.

## GitHub Actions

- [ ] **External actions are pinned to full commit SHAs** with a `# vX.Y.Z` comment (SonarQube S7637); repository-local `uses: ./...` actions are exempt.
  Exception: `home-assistant/actions/hassfest@master` and `hacs/action@main` intentionally track their branch so validation never goes stale.
- [ ] **Every workflow has least-privilege `permissions:`** (start from `contents: read`), set at workflow level (inherited by all jobs) or per job; a job without its own block is fine when the workflow-level one is already minimal.
- [ ] **Secrets are passed via `env:`**, not expanded inline in `run:` (S7636).

## Recurring finding classes

- [ ] **Discovery matches the right existing entry.** Does a discovered device match an existing entry by IP, hostname, port, link scope or system ID without suppressing another device or sending credentials to the wrong endpoint? (Resolved list RS-003, 42 findings.)
- [ ] **Unexpected data does not fail silently.** Are `None`, wrong types, bool/float, overflow, placeholders such as `"unknown"` and missing fields checked, and does a fallback log instead of returning a wrong value? (RS-008, 92 findings.)
- [ ] **Repair issues and persisted markers stay consistent.** Do repair issues, markers, legacy or rollback state and caches stay correct after an error, restart, unload or external change (order, fingerprint, sync before poll)? (RS-009, 46 findings.)
- [ ] **Unique IDs and keys stay stable.** Do `unique_id`, device identifiers and map keys keep their type, avoid collisions and renames, and does the migration cover the special cases? (RS-010, 22 findings.)
- [ ] **Release-notes baseline is the right one.** Does the generator pick the right baseline and tag snapshot (SHA rather than name, version comparison, paging beyond 250 commits), and do its tests check the full text? (RS-012, 19 findings.)
- [ ] **Actions do not rely on a stale pre-check.** Does an action (scrub, upgrade restart, job adoption) run on a pre-check that may be outdated, and are job results assigned to the right run? (RS-014, 21 findings.)
