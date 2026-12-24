# Changelog

This integration is a **maintained fork** of the original
[tomaae/homeassistant-truenas](https://github.com/tomaae/homeassistant-truenas).
This file summarizes everything that has changed under the current maintainer
([kayl-codes](https://github.com/kayl-codes)) since taking over the fork, newest first.

The full, curated notes for each version live on the
[Releases page](https://github.com/kayl-codes/homeassistant-truenas/releases).
Items reference the related issue/PR as `(#NN)` where applicable.

The format is loosely based on [Keep a Changelog](https://keepachangelog.com/).
Minimum requirements throughout this fork: **Home Assistant 2025.8.0**, **TrueNAS 25.04**.

## [Unreleased]

### Added
- **A switch per app.** Each TrueNAS app gets a switch that starts and stops it and shows
  its state: on while the app is running or deploying, off while it is stopped, stopping or
  crashed. If TrueNAS could not start or stop the app, the switch shows an error.
  (#284, [discussion #271](https://github.com/kayl-codes/homeassistant-truenas/discussions/271))
- **App watchdog.** Watched apps are handled when they stop or crash: either reported with a
  repair and a push to your phone (with a *Start app* button), or started again automatically,
  up to three times one minute apart. Apps that are being updated are left alone. (#296)
- **App status.** The app binary sensor and the app switch have a translated *Status*
  attribute (running, starting, stopping, stopped, crashed). Starting and stopping is shown
  as soon as you trigger it from Home Assistant. (#284)

### Fixed
- **A failed restart after a failed app update is no longer reported as requested.** The
  integration now follows the `app.start` job to its result. If it fails, the notification
  shows the TrueNAS reason and the start is repeated every 15 minutes, up to four times,
  unless the app runs again, was changed meanwhile or the start was aborted. (#282, #283)
- **The `app_start` and `app_stop` actions now raise an error when TrueNAS could not start or
  stop the app**, instead of reporting success. They wait for the TrueNAS job, up to
  5 minutes. (#282, #283)
- **The pool scrub buttons now use the current TrueNAS API on TrueNAS 27.** TrueNAS 27.0
  deprecates `pool.scrub.scrub`; from 27.0 the buttons call its replacement
  `zpool.scrub.run`. *Run scrub* sends a threshold of 0, so TrueNAS does not skip the scrub
  because the last one is recent, and *Stop scrub* sends `CANCEL`. Earlier TrueNAS versions,
  and an unreadable version, keep using `pool.scrub.scrub`. (#268)
- **A failed pool scrub is reported, and Run scrub is refused while a scrub runs or is paused.**
  The scrub buttons follow the TrueNAS job of their action. If the job fails, the button shows
  TrueNAS's reason instead of reporting success. *Run scrub* refuses while a scrub runs or is
  paused, so stop the scrub first. Waiting for the job no longer holds the scrub lock, so Stop or
  Pause is not held up by it. (#287, #289)
- **Run scrub no longer shows a finished scrub as running.** Right after *Run scrub*, the
  scrub task is shown as running until the next poll. That now only holds while the pool still
  reports the scrub from before the press. If the pool already reports a finished or canceled
  scrub that cannot be matched to the press, because its start time is unreadable, the real state
  is kept instead of `RUNNING`. The same goes for a scrub that was stopped while *Run scrub*
  still followed its job, or that already finished before the re-read. (#290, #291, #292, #297)
- **A scrub TrueNAS accepted but whose result could not be read is reported.** After the scrub
  buttons send an action, the integration looks up its TrueNAS job. If that lookup fails, the
  pools are read again and the button shows an error that says the result is unknown (with the
  lookup error) instead of success. Check the pool's scrub state before pressing again. A job
  TrueNAS no longer reports stays an unknown outcome without an error, as before, and a reply
  without a usable job id counts as sent and logs a warning. (#294)
- **The TrueNAS device link is built safely from the configured host.** A host Home Assistant
  cannot turn into a valid web address, such as a bare IPv6 address from an older entry or a
  port that is not a number, made the device registration fail. The link is now built with
  `yarl`, so a host with a port (`nas.local:8443`) and IPv6 addresses (`[fd00::1]:8443`) keep
  working. A host with no usable address (for example an IPv6 zone ID, which browsers cannot
  open) gets no link instead of a broken one. (#293)

## [2.15.0] — System Update Release Notes & Repair Cleanups

### Added
- **Release notes for TrueNAS system updates.** When TrueNAS offers a new version, the system
  **Update** entity now shows its release notes in the update dialog, taken from the official
  TrueNAS documentation (the `truenas/documentation` repository on GitHub) when the dialog is
  opened, with the links made absolute. The entity also links to the matching section of the
  version notes page; for 25.10 that is the tab which groups the version (25.10.1 to 25.10.8
  share one tab). If the notes cannot be fetched, the dialog shows "No update data
  available." and the reason is logged. Versions without a documentation page (older than
  25.10, nightlies) get that text as well. (#276, #277, #279)

### Fixed
- **Two Repairs entries for the same orphaned statistics with Spook.**
  [Spook](https://github.com/frenck/spook) offers its own repair for recorder statistics without
  an entity, TrueNAS ones included, so both showed up under **Repairs**. While the `spook`
  integration is loaded, TrueNAS CE no longer raises its own issue and withdraws an existing one.
  Once Home Assistant runs without Spook, the integration raises it again, unless you chose to
  ignore it. Detection and the **Clean up orphaned statistics** button keep working. Covered by
  automated tests; not yet verified on a real Home Assistant with orphaned statistics present. (#270)
- **Orphaned-statistics repair stayed after removing the integration.** Deleting the TrueNAS CE
  entry now also removes its Repairs issue for orphaned statistics, and a poll still running at
  that moment no longer raises it again. Before Home Assistant 2026.11 a Repairs issue is not tied
  to its config entry, so it could stay in the list with no integration left behind its fix. The
  statistics themselves stay in the recorder. Covered by automated tests; not yet verified on a
  real Home Assistant. (#274)
- **Rollback repair stayed after removing the integration.** Deleting the TrueNAS CE entry now
  also removes an unanswered "rollback available" entry under **Repairs**, raised by the
  **Roll back migration** button. That entry is not tied to its config entry on any Home Assistant
  version, so it stayed in the list with no integration left behind it. Covered by automated tests;
  not yet verified on a real Home Assistant. (#275)

## [2.14.0] — App-Upgrade Backups, Username Login & Resilver Sensors

### Added
- **Release notes for app updates.** The app **Update** entities now show the installed and the
  new human version (application plus catalog version, e.g. `10.6.109_2.1.24` →
  `10.6.109_2.1.26`) and the changelog text from TrueNAS when the update dialog is opened, plus a
  link to the application's changelog where the catalog provides one. The versions shown as
  installed/latest and the update behaviour are unchanged. Needs `aiotruenas` 1.11.0. (#258)
- **Optional host-path snapshots before app upgrades.** App **Update** entities now support
  Home Assistant's **Backup** option. When selected, the integration asks TrueNAS to snapshot
  the app's host-path datasets before upgrading; this is not a full backup of app config,
  databases, or ix-volumes, and has no effect when the app has no host paths. (#251)
- **Optional clean-up of old app-upgrade snapshots.** The snapshots from the Backup option
  (`<dataset>@ix-app-upgrade-<app>-<old version>`) stay on the pool until someone deletes
  them. A new option under *Configure*, **Delete app upgrade snapshots after (days)**, removes
  the ones older than the chosen number of days; it is off (`0`) by default. The check runs
  every 24 hours while Home Assistant is running (and again after a restart or reload), only
  touches names that start with `ix-app-upgrade-` after the `@`, skips snapshots with a hold or
  an unknown age, deletes at most 20 per run and logs every deletion. If the snapshots cannot
  be listed or deleted, a warning is logged. The clean-up runs in the background, so the
  entity updates do not wait for it. It shares their connection, though: if one of its calls
  times out, an update running at that moment can fail once. Checked against TrueNAS 25.10
  with a throwaway snapshot; not yet verified over a full retention period. (#255)
- **Username field and a login that TrueNAS keeps supporting.** TrueNAS deprecates
  `auth.login_with_api_key` and plans to remove it in 27 or 28. Its replacement,
  `auth.login_ex`, needs the user that owns the API key, so the setup, reconfigure and
  reauthentication forms get an optional **Username** field. Existing entries need no action:
  on their next login the integration looks the owner up, stores it and logs in with
  `auth.login_ex`; if the lookup fails, a log warning and a notice under **Repairs** ask you to
  enter the name under *Reconfigure*. The notice disappears once the username is known, and when
  the entry is removed. Clearing the field looks it up again. A wrong name fails the login like a
  wrong key, and the login error texts now name both. The username is redacted in diagnostics.
  Checked against TrueNAS 25.10.8; not yet verified against a real TrueNAS without the old login
  method, or with an Active Directory or LDAP user. The Repairs notice is covered by automated
  tests only. (#242, #248, #256)
- **Resilvering sensors and scan time remaining.** Each pool gets five read-only diagnostic
  sensors for a resilver (**Resilvering started**, **Resilvering finished**, **Resilvering
  state**, **Resilvering progress** and **Resilvering time remaining**) and a **Scrub time
  remaining** sensor. They read the pool scan data the integration already fetches, and add no
  controls. The resilvering sensors show `unknown` while the pool's scan record is not a
  resilver; **Resilvering progress** shows 100 % once finished and the last value for a
  canceled resilver. Both time-remaining sensors report TrueNAS's estimate as a duration, and
  only while the matching scan is running (not paused) with a positive estimate. Per the
  contributor, only **Resilvering progress** was checked on a running Home Assistant instance;
  the other new sensors are covered by automated tests only. Thanks @zxcvbnm3057 for the
  contribution! (#245)

### Changed
- The install and removal instructions in the README now cover the Home Assistant Marketplace (HACS is built into Home Assistant since 2026.11), and the HACS-only install steps are wrapped in the `ha-marketplace:exclude` markers that Home Assistant 2026.12 honours.
- On Home Assistant 2026.11 or later, the *orphaned statistics* repair issue is tied to its
  TrueNAS config entry, so Home Assistant removes it together with the entry. Older Home
  Assistant versions keep the previous behaviour. (#244)
- **aiotruenas 1.11.0 or later is required.** According to its release notes, 1.10.0 also
  keeps the API key out of the websockets DEBUG log and no longer raises on TrueNAS 25.04, where
  the directory-service method does not exist. (#247)

### Fixed
- **The scrub sensors showed a resilver's values.** TrueNAS keeps a single scan record per
  pool, so after a resilver **Scrub state**, **Scrub started** and **Scrub finished** showed
  the resilver's state and timestamps. They now show `unknown` while the record is not a scrub,
  as **Scrub progress** already did. The attributes `scrub_state`, `scrub_start`, `scrub_end`
  and `scrub_secs_left` (on the pool's free, size, allocated, usage and fragmentation sensors
  and its health binary sensor) are left out for the same time, so check automations that read
  them. This also means the last scrub's start and end time are not shown after a resilver
  until the next scrub. Not yet verified against a real resilver. (#246)
- **Hosts that aiotruenas 1.10.0 rejects are handled.** A stored host the library no longer
  accepts (for example one with a `user@` part or a space) ends setup with a message that points
  to *Reconfigure* instead of an unexpected error. A bracketed IPv6 address with a port, such as
  `[fe80::1]:8443`, keeps working, a rejected candidate no longer aborts discovery, and the log
  line for a rejected host leaves out any `user:password@` part. (#247)
- **Stale buttons of vanished objects are cleaned up.** After a pool was exported and
  re-imported, TrueNAS gave its scrub a new task id. The buttons of the old task (for example
  **Run scrub**) stayed in Home Assistant's entity registry, so the new buttons got entity ids
  with a `_2` suffix. The orphaned-entity cleanup now includes the button platform: on the first
  poll after the update, buttons whose object TrueNAS no longer reports are removed before the
  new ones are created, so they get the plain entity id. Nothing is removed while TrueNAS reports
  no objects of that kind at all or a query fails, and the diagnostic buttons are never touched.
  Entity ids that already carry a `_2` suffix are not renamed; rename them by hand once the old
  entries are gone. A button whose old entry is removed is registered again under the current
  naming scheme, so its entity id can differ from the old one. Checked on a live Home Assistant
  instance by giving a pool's scrub task a new id (deleted and recreated with the same settings);
  not yet verified against a real pool export and import. (#252, #254)

## [2.13.2] — SMB Log, Unit Choice & Repair Fixes

### Changed
- Requires `aiotruenas` 1.9.0 or later (installed automatically). (#220)
- The integration declares the Home Assistant category *NAS servers* (`computers_network.nas_servers`)
  in its manifest, so it is grouped with the NAS integrations. (#238)
- The system sensors (CPU, CPU temperature, memory, ZFS ARC, load, uptime, network traffic)
  now read their data through aiotruenas' typed system reader. Entities and units are
  unchanged; the load averages now come from `system.info` instead of a separate reporting
  graph. (#222)
- The network link sensors now read the interface list through the same system reader.
  Entities and attributes are unchanged. If TrueNAS suddenly reports no interfaces at all,
  the integration now keeps the last known interfaces and shows their sensors as unavailable
  until the list is back, instead of dropping the interfaces. (#225)
- The system sensors and the network traffic sensors now take their state straight from
  aiotruenas' typed data. A value TrueNAS has not reported yet (right after a restart, or
  for a newly added interface) shows as unknown instead of 0; a reading that drops out
  later keeps its last known value. The traffic sensors now report kbit/s natively and are
  still shown in MB/s. (#226)
- The system sensors no longer keep a second copy of their values in the integration's
  internal data. Diagnostics now show these values in a new `system_data` section instead
  of under `system_info` and `interface`. A system sensor is added once TrueNAS first
  reports its value, as the CPU temperature sensor already was. The memory sensors leave out
  their `memory-free_value` / `memory-total_value` attributes until TrueNAS reports them.
  (#228)

### Fixed
- **TrueNAS logged a warning every poll while the SMB connections sensor was enabled.** Even
  with a Full Admin key, every `smb.status` call wrote "Private method 'smb.status' called on a
  connection without private_methods enabled" to the TrueNAS middleware log, because the call
  went over a connection that had not enabled private methods. The connection now enables them
  first, so the sensor keeps working without the warning; you no longer need to disable the
  sensor to keep the log clean. With a read-only key, the first refused call stops the query
  until the next reload, and the sensor stays unavailable. (#220; the request to disable the SMB connections sensor by default for new installs is not part of this release)
- **A unit you chose in the entity settings was reset on every restart.** The integration set
  the display unit of its data-size sensors (for example the backup size) itself on
  every start, which overwrote a unit picked under *Settings → Entities → (sensor) → Unit of
  measurement*. It now remembers the unit it set last. A different unit is treated as your
  choice and kept, also over the GB/GiB option; clearing the unit in the entity settings
  hands the sensor back to the automatic scaling. A unit chosen before this update is
  overwritten once, so re-select it after updating. Thanks @dominatorstang for the report.
  (#232)
- **The statistics cleanup repair failed when reopened for metadata-only leftovers.** If the
  orphaned statistics had no data points, reopening the repair dialog (for example when the
  frontend reloaded it) raised an "UnknownStep" error. It now shows the menu again with the
  current count. Thanks @obur5 for the fix. (#229, #234)
- **Home Assistant 2026.11 logged a deprecation warning for the integration.** The config flow
  still imported the connection-class constant `CONN_CLASS_LOCAL_POLL`, which Home Assistant
  removes in 2027.5.0. The unused import is gone; the connection class is already declared
  through `iot_class` in the manifest, so nothing changes in behavior. Thanks @Lurick73 for
  the report. (#230)

## [2.13.1] — Reload & SMB Polling Fixes

### Changed
- Requires `aiotruenas` 1.8.0 or later (installed automatically). Nothing changes in the
  integration yet; the new version prepares the switch of the system sensors to the library's
  typed system reader. (#217)

### Fixed
- **Entities stayed unavailable after reloading the integration.** A poll result or a push event
  that arrived while the integration was unloading added the entities again to the platforms that
  had just been reset. These leftover entities stayed `unavailable` and kept their entity IDs, so
  after the reload the log showed "Platform truenas_ce does not generate unique IDs" and the real
  entities were not added until Home Assistant restarted. A reload while the NAS itself was still
  starting up hit this easily. Entities are no longer added while the integration unloads, and an
  add that was already running is undone. Existing leftover entities disappear with one Home
  Assistant restart. Thanks @V4ler1an for the report! (#212, #213)
- **TrueNAS logged a warning every poll while the SMB connections sensor was disabled.** The
  integration called `smb.status` on every poll even with that sensor disabled. On TrueNAS 25.10
  this is a private, full-admin-only method: a read-only API key gets "Not authorized" each time,
  and TrueNAS writes "Private method 'smb.status' called on a connection without private_methods
  enabled" to its middleware log for every call. The call is now skipped while the sensor is
  disabled, and re-enabling the sensor brings it back on the next poll. The README's permissions
  note now explains this for monitoring-only setups with a read-only key. Thanks @cdgraham for the
  report and the fix! (#218, #219)

## [2.13.0] — Scrub Control, On-Demand NAS Reconnect & Setup Fixes

### Added
- **Pause, resume and stop a pool scrub.** Each pool's scrub task now has **Pause scrub**,
  **Resume scrub** and **Stop scrub** buttons next to **Run scrub**. They read the pool again first
  and only act when the scrub is in a matching state (for example, Resume needs a paused scrub);
  otherwise Home Assistant shows an error and nothing is sent to TrueNAS. A change made elsewhere,
  for example in the TrueNAS web UI, in the moment between that check and the action cannot be
  caught. Thanks @V4ler1an for the suggestion! (#204, #209)
- **Scrub progress sensor and a `PAUSED` scrub state.** A new **Scrub progress** sensor shows the
  scrub's percentage (100 % once finished, the last value for a canceled scrub). The **Scrub state**
  sensor shows `PAUSED` for a paused scrub; TrueNAS itself keeps reporting `SCANNING`. (#204, #209)

### Changed
- Requires `aiotruenas` 1.7.0 or later (installed automatically), which reports whether a scrub is
  paused and how far it has progressed. (#209)
- After a scrub button press, the pool data is read again right away, so the **Scrub state** sensor
  shows the new state without waiting for the next poll. (#209)

### Fixed
- **The Run scrub button did nothing when the scrub schedule was disabled.** The button skipped
  disabled scrub tasks. It now starts a scrub on the pool regardless of the schedule. Thanks
  @V4ler1an for the report! (#203, #208)
- **A NAS that was offline when Home Assistant started took up to 10 minutes to show up.** Home
  Assistant retries a failed setup with a growing delay of up to 10 minutes. The integration now
  retries right away when the NAS announces itself on the network (zeroconf), once its API
  answers. For networks where the announcement does not reach Home Assistant (e.g. VLANs), the new
  [wiki page](https://github.com/kayl-codes/homeassistant-truenas/wiki/On-Demand-NAS) shows an
  automation that does the same. Thanks @V4ler1an for the suggestion! (#196)
- **"Unable to get manifest for integration truenas" after uninstalling the old integration in
  HACS.** Uninstalling it in HACS removes only its files; its disabled entry stayed behind. A
  Repairs issue now offers to remove that entry, and the migration guide explains where to delete
  it. The rollback button also stays unavailable once the old integration's files are gone,
  because a rollback could no longer work then. Thanks @bluemonkeysuit07 for the report! (#201)
- **README fixes.** Actions are prefixed with `truenas_ce.`, not `truenas.`, and debug logging is
  enabled for `custom_components.truenas_ce`.
- **"Config flow could not be loaded" (504) when adding the integration.** Before the setup form
  opened, the integration tried to guess the TrueNAS host by resolving up to ten hostnames one
  after another, with no time limit. With a slow or unresponsive DNS server this took minutes, and
  a reverse proxy such as NGINX Proxy Manager gave up with a 504. The guess now runs in parallel and
  stops after 3 seconds; if nothing answers, the host field is pre-filled with `truenas.local`
  (previously the misspelled `trueas.local`). Thanks @V4ler1an for reporting! (#196, #198)
- **Entities were missing on a fresh install until Home Assistant restarted.** The cleanup of empty
  devices removed the just-created TrueNAS System device before any entity was attached to it, so
  other devices such as the apps could not link to it and their entities were not added. The
  System device is now kept. (#196, #198)
- **Zeroconf offered an already configured TrueNAS again.** A TrueNAS that is already set up, for
  example by IP address, was offered under *Discovered* once more, also via its IPv6 address. The
  discovery now recognises it by its stored host and the addresses that host resolves to, and
  (while the entry is loaded and connected) by the addresses the TrueNAS itself reports, and no
  longer offers it. Discovery never sends the stored API key of an existing entry to a
  newly discovered device. (#195, #197)

## [2.12.0] — Pool Usage, Alert Levels, App-Update Recovery & Zeroconf Discovery

### Added
- **New pool usage sensor.** Each pool now has a **Usage** sensor that shows how full it is, in
  percent, with long-term statistics. You no longer need a template sensor built from the pool's
  `available` and `total` attributes. Thanks @broyuken for the suggestion! (#171, #172)
- **Alert levels on the alerts sensor.** The alerts sensor now covers all seven TrueNAS alert
  levels, so ERROR, ALERT, EMERGENCY and NOTICE alerts are no longer dropped. New attributes:
  - `highest_level`: the most severe active level.
  - `levels`: one entry per alert, in the same order as `messages` and `uuids`.
  - counters `emergency`, `alert`, `error`, `notice` and `unknown`, alongside the existing
    `critical`, `warning` and `info`.

  Existing attribute names are unchanged. (#171, #175)
- **Recovery when an app update fails.** A failed TrueNAS app upgrade can leave the app stopped.
  The app is now started again, and a persistent notification shows the TrueNAS reason without the
  Python traceback. A later successful update dismisses the notification. Starting an update for an
  app that is not running now shows a clear error. (#165, #166)
- **Polish translation.** Thanks @bieniu! (#167)

### Changed
- **Secrets are redacted in debug logs and diagnostics.** This covers:
  - API keys, passwords and tokens in `api.py` debug logs;
  - cloud, SSH and replication credentials, including OAuth access and refresh tokens;
  - secrets embedded in free text, exception messages and scripts.

  Malformed API entries are logged by type only. The TrueNAS host stays visible in debug logs so
  that several instances can be told apart; it is still redacted in diagnostics.
  (#182, #183, #184, #185)
- **A lost API-key role is reported clearly.** If the API key's user loses its TrueNAS role, the
  integration logs a single WARNING without a traceback, naming the missing privilege. If system
  information can no longer be read, setup fails with a message that says which privilege to grant.
  The config flow's "unknown error" text now points to the Home Assistant log. (#187)
- Requires `aiotruenas` 1.6.1 or later. Pool capacity, dataset used/available and pool usage now
  show `unknown` instead of `0` when TrueNAS reports no value, so a faulted pool no longer writes
  zeros into long-term statistics. (#177)

### Fixed
- **Zeroconf discovery never found a TrueNAS.** The discovery check treated the expected
  "invalid API key" reply as a failure, so Home Assistant never offered a discovered TrueNAS for
  setup. A TrueNAS on the local network is now discovered again. (#191)
- **App updates are still tracked after a Home Assistant restart or reload.** Upgrade jobs that are
  still running are picked up again, and a failure still triggers the notification. A failed
  upgrade is logged once instead of twice. (#189)
- **An action could report another call's error.** Concurrent actions and polls could overwrite
  each other's error state, so a successful action could be reported as failed, or a real failure
  could be hidden. Each call now reports only its own outcome. (#190)
- **The config flow showed "Unknown error occurred."** in two cases where it now shows the real
  cause:
  - TrueNAS dropped the connection during login or the connection test (#169);
  - the API key's user may not read system information (#170).
- **An unreadable TrueNAS version could silently select removed API methods.** On TrueNAS 26 this
  made update and service actions fail with "method does not exist". The last known version is now
  kept, a WARNING is logged, and update and service actions use the current API while the version is unknown. (#168)
- **App network (RX/TX) sensors were unavailable for an extra poll interval after every restart.**
  They now subscribe on the first refresh. (#178)
- **Home Assistant 2026.10 logged a deprecation warning for `DeviceEntry.config_entries`** (the
  property stops working in 2027.10). On Home Assistant 2026.8+ the integration now uses
  `DeviceEntry.config_entry_id` and keeps the previous check on older versions. Thanks @ErikvO for
  the report! (#174, #176)

## [2.11.2] — Legacy Takeover, Long Task Names & Device-Registry Fixes

### Fixed
- **Taking over a legacy `truenas` configuration could not be submitted with a blank API key**,
  even though the form says to leave it blank to keep the previously configured key. The field is
  now optional, so the takeover works as described. A brand-new setup with a blank key now gets a
  clear "API key required" error on the key field instead of a misleading connection error. (#158, #159)
- **After a takeover, the adopted entities did not reconnect to their original entity IDs and
  history**, so they reappeared under new entity IDs and every device had to be assigned to a room
  again. Legacy unique IDs are now translated into the current format before matching, and each
  device's area and custom name are carried over to the new device (only where none is set yet).
  (#158, #161)
- **Cron job and cloudsync entities used the full TrueNAS `description` as their name**, so a
  paragraph-long description produced very long names, entity IDs near Home Assistant's
  255-character limit and `_2` collisions. Names now use only the first non-blank line of the
  description, capped at 60 characters. The full text is still available in the `description`
  attribute. Existing entity IDs are kept; only the display name changes. (#160, #162)
- **Home Assistant 2026.8+ logged a deprecation warning for `device_registry.async_get_device` on
  every startup** (the call stops working in 2027.8). The device-identifier migrations now use the
  per-config-entry lookup on Home Assistant 2026.8+ and keep the previous behaviour on older
  versions. (#140, #163)

## [2.11.1] — Config-Flow, App-Stats & Connection-Log Fixes

### Fixed
- **Config-flow setup could try a `ws` fallback scheme that TrueNAS's modern `/api/current`
  endpoint never speaks**, masking real setup problems behind a doomed retry. Host probing during
  setup now tries `wss` only. Separately, an unexpected error from the connection test itself
  could escape the config flow instead of being reported as a normal form error; it's now caught
  and surfaced correctly. (#154)
- **The four standard `app_stats` sensors (CPU, RAM, Block I/O read/write) went `unavailable` for
  roughly 60–120s after every Home Assistant restart or integration reload**, because TrueNAS's
  `app.stats` push subscription needs a full poll interval of buffered events before it can emit
  its first reading. These sensors are now created eagerly and restore their last known value
  across a restart, bridging the gap until live data resumes. (Network rx/tx sensors are
  data-driven by design and unaffected.) Note: the very first restart after upgrading to this
  version may still show a brief gap, since no restore data exists yet — every restart after that
  is covered. (#152)
- **A subscription-read failure in the `app.stats` background job could be silently swallowed**
  under concurrent polling, leaving `app_stats`-backed entities serving a frozen last-good snapshot
  forever instead of surfacing an update failure. The read result is now returned directly instead
  of relying on shared, unsynchronized instance state. (#150)
- **The config-flow validation client could leak an open WebSocket** if `connection_test()` raised
  an unexpected error, since disconnect only ran on the happy path; it's now guaranteed via a
  `finally` block. (#151)
- **The startup migration that applies the configured GB/GiB display unit was forcing that unit
  onto *every* `DATA_SIZE` sensor**, including ones with a deliberately fixed unit (app memory,
  block I/O — always MiB) that never opted into the GB/GiB preference. The migration is now scoped
  to GB/GiB-scaled sensors only, and any stale forced unit the earlier bug already wrote to an
  affected install's entity registry is corrected on next startup. (#149)
- **Deliberately shutting down or restarting TrueNAS via the integration's own actions could still
  log one full ERROR traceback on the very first reconnect attempt**, and repeated Home Assistant
  setup retries during a genuine outage re-logged a fresh ERROR roughly every 10 minutes
  indefinitely, since the dedup introduced in 2.11.0 reset with every retry. Both are now deduped:
  an expected shutdown/reboot arms a short-lived marker so even the first reconnect failure logs at
  DEBUG, and the dedup state now persists per config entry across setup retries. (#145, #153)

## [2.11.0] — Entity-Unavailable Detection for Silently Stale Data

### Added
- **Entities now go unavailable when TrueNAS silently keeps serving stale data, not just when a
  background job outright fails.** As of `aiotruenas` 1.5.5, several endpoints swallow a failed
  refresh internally and keep returning the last-known-good snapshot forever instead of raising —
  previously invisible from Home Assistant's side. `pool`, `dataset`, `directoryservices`,
  `alerts`, `smb`, `ups`, `scrub`, `interface`, `service`, `vm` and `system_info` entities now also
  go unavailable in that case, alongside the pre-existing job-failure detection. See the
  `entity-unavailable`/`log-when-unavailable` quality-scale notes for the exact mechanism and its
  known accepted tradeoffs.
- **App-stats entities now go unavailable if the `app.stats` event subscription can't be
  (re-)established**, instead of silently serving a frozen last-good snapshot forever.

### Changed
- **SMB sensor data now lives under its own coordinator key** instead of being folded into the
  system-info fetch. No user-facing change for a normally configured API key. **Known behavior
  change:** an API key restricted to read-only/limited SMB permissions previously made the SMB
  sensor show `0`; it may now go `unavailable` instead, since that response shape is
  indistinguishable from a genuine transient fetch failure under the new stale-data detection
  above. If this affects you, please open an issue so we can look at a more targeted fix.

### Fixed
- **Deliberately shutting down TrueNAS via the integration's own `truenas_ce.system_shutdown`
  action logged a full ERROR traceback on every poll while the host stayed down.** Connection
  failures are now deduped the same way as the existing background-job failures: one ERROR on the
  first failed reconnect, DEBUG on repeats, and an INFO line once the connection recovers. Thanks
  @SpeedyQ for reporting! (#145)

### Notes
- **UPS entities can all go unavailable together if a single UPS netdata graph gets permanently
  stuck failing after once succeeding** (e.g. issue #142's `upscurrent`) — `aiotruenas` folds
  per-graph UPS staleness into the same `stale_endpoints` signal this feature relies on, so this is
  a known, accepted side effect rather than a new bug.
- Bumps `aiotruenas` to `>=1.5.5` (adds the `TrueNASState.stale_endpoints` domain-layer signal this
  feature is built on).

## [2.10.3] — Quieter UPS Netdata Readings

### Fixed
- **A UPS that never reports a given metric logged a WARNING on every Home Assistant restart.**
  Some UPS/NUT drivers permanently never provide a particular reading (observed for
  `upscurrent` / UPS Input Current) — TrueNAS's netdata graph response is structurally valid but
  empty (`data: []`, empty `aggregations`), and TrueNAS's own reporting UI shows no value for it
  either. The integration treated this like a real failure and warned once per `TrueNASState`
  instance, so it re-fired on every restart. Bumped to `aiotruenas` 1.5.3, which generalizes the
  v2.10.2 disk-temperature fix to the UPS path: a recognized-but-empty netdata response is now a
  DEBUG trace, while a genuinely malformed payload or a failed RPC still warns (once). Thanks
  @mmattel for reporting! (#142)

## [2.10.2] — Quieter Disk-Temperature Fallback

### Fixed
- **NVMe disk-temperature sensors logged a WARNING on every poll cycle even though nothing was
  wrong.** TrueNAS's netdata `disktemp` graph can legitimately return zero samples for a poll
  (observed for NVMe drives on SCALE 25.10.x) even though the RPC itself succeeds, and the
  `disk.temperatures` API fallback already populated the temperature correctly — the warning was
  pure log noise. Bumped to `aiotruenas` 1.5.2, which demotes this to a DEBUG trace, adds a
  raw-sample fallback for one more empty-`aggregations` response shape, and still warns (once) on
  a genuinely malformed netdata payload. Thanks @ErikvO for reporting! (#139)

## [2.10.1] — UPS Sensor & Coordinator Resilience Fixes

### Fixed
- **A single failing background job (e.g. the throttled update-check) could take every entity
  unavailable.** The update-check job ran outside the coordinator's per-job exception isolation,
  so a middleware hiccup there (e.g. on `update.status`) raised out of the whole coordinator
  refresh instead of degrading gracefully like every other per-endpoint job. It's now routed
  through the same isolation, and its 12h throttle only advances on success, so a transient
  failure retries on the next poll instead of silently suppressing checks for a full 12h. Thanks
  @Korkd for reporting! (#134)
- **UPS current sensor could stay `unavailable` forever after a restart.** TrueNAS's netdata
  backend can return a present-but-empty `aggregations` map for an all-zero-valued metric series
  (e.g. a UPS drawing 0 A), which the integration treated as "no usable reading." Combined with
  the in-memory last-known-value cache resetting on every Home Assistant restart, an affected UPS
  metric could never recover. Bumped to `aiotruenas` 1.5.1, which falls back to averaging the raw
  netdata samples when `aggregations.mean` is missing or empty.

## [2.10.0] — TrueNAS 26 Support

**This release makes the integration TrueNAS 26 ready.**

### Fixed
- **Service control (start/stop/restart/reload) now works on TrueNAS 26**, which removed
  the legacy `service.start`/`service.stop`/`service.restart`/`service.reload` methods in
  favor of a unified `service.control` API; the integration now detects which API is
  available and calls the right one.
- **A source field resolving to a JSON `null` no longer leaked as `None`** into entity
  state (e.g. a job's `progress`/`percent` before it starts progressing); it now falls
  back to the field's declared default, same as a genuinely missing field.
- **Disk temperature sensors could silently freeze** if TrueNAS's netdata graph stopped
  reporting a disk's temperature after the integration's first successful reading — the
  value never refreshed again via the API fallback, with no error in the log. Bumped to
  `aiotruenas` 1.5.0, which also hardens several other silent-failure paths (directory
  services, UPS, interface throughput) and adds further TrueNAS 26 compatibility fixes
  (container attribute normalization, version-string parsing). Thanks @Prythi for
  reporting! (#131)

## [2.9.0] — Entity Identity Rework & Core-Review Hardening

### Fixed
- **Entity identity, unique IDs and device identifiers reworked to prevent silent
  collisions:** two TrueNAS servers sharing the same display name, or two dataset/app
  references differing only in case or `-`/`_` (e.g. `tank/Data` vs `tank/data`),
  previously collided onto the same `unique_id` and silently dropped one entity.
  Renaming your TrueNAS host also used to orphan the System device. All of this is now
  keyed off a stable identity instead of the editable name/hostname, and every existing
  entity/device is **renamed in place on upgrade** (not recreated), so `entity_id`s,
  history and long-term statistics are preserved — a dedicated test proves the
  2.8.0 → 2.9.0 upgrade path orphans nothing. If you still see an "orphaned statistics"
  Repairs card after upgrading, please open an issue. (#103, #107, #108, #109, #110, #111)
- **VM stop now defaults to a graceful ACPI shutdown** instead of an immediate force
  power-off, matching the TrueNAS UI's own "Stop" button; opt back into the old behavior
  with the new `force` field on `vm_stop`. Thanks @Chouffy for reporting! (#112, #114)
- **Certificates now keyed by common name, surviving external rotation tools** (e.g. ACME
  renewal scripts) that mint a fresh internal `name` on every run — no more orphaned-
  statistics prompts on every renewal. Thanks @janusn for reporting! (#113, #115)
- **Query errors no longer masked as empty/zero state:** a transient API error now
  preserves the last known good data instead of wiping it. (#106)
- **Legacy config secrets redacted in migration backup snapshots.** (#104)
- **State attribute keys are now generally stable raw API names** (e.g. `model`,
  `cpu`), with some source keys retaining characters such as hyphens (e.g.
  `memory-free_value`), instead of humanized display labels (e.g. `"Model"`,
  `"CPU"`). **This is a breaking change** for any template/automation reading
  these attributes by name (e.g. `state_attr('sensor.xyz', 'Model')`); use the
  raw API key (`state_attr('sensor.xyz', 'model')`). (#120)
- **IPv6 hosts are now correctly bracketed** in the WebSocket connection URL (both
  manual entry and zeroconf discovery), fixing setup failures against bare IPv6
  literals. Stat-graph fetches are also now parallelized instead of serial, and a
  malformed stat-graph response no longer bypasses the type-specific defaulting,
  leaving the actual sensor stale instead of zeroed. (#118)
- **The GB/GiB data-unit preference now lives in config-entry options** instead of
  immutable connection data, so it can actually be changed later via the options
  flow, and existing entries keep showing their real current preference instead of
  silently reverting to the default. (#124)
- **Hardening surfaced during the Home Assistant Core Bronze-quality-scale review:**
  a broken poll could silently proceed past the essential-hostname check because
  the sentinel default value ("unknown") was mistaken for a real hostname; entities
  now correctly report unavailable when their referenced disk/dataset/VM/
  container/pool/app is gone instead of showing stale or empty state; and a
  snapshot-task schedule pinning both day-of-month and day-of-week is no longer
  mislabeled "Monthly" (cron OR-semantics treat that combination as "either
  match"). (#126)
- **The TrueNAS API connection is now closed if the very first refresh fails**,
  preventing a leaked open WebSocket on every setup retry. (#127)
- **Config-flow timeouts now report a specific "timeout" error** instead of a
  generic "Unknown error occurred," and malformed non-string date values are
  normalized consistently with other timestamp fields. (#128)
- **A TrueNAS API response made up entirely of malformed entries no longer wipes
  the previous snapshot** — matches the existing "query failed" safety behavior
  instead of being treated as proof everything was removed. (#129)

### Changed
- **Coordinator delegates normalization to `aiotruenas`'s new `TrueNASState` domain
  layer** for 19 endpoints instead of doing it inline — no user-facing behavior change.
  (#116)
- **System-stats polling also migrated to the TrueNASState domain layer**,
  completing the interface/system-info/system-stats migration. (#123)

### Notes
- Bumps `aiotruenas` to `>=1.4.2` (required for the `TrueNASState` domain layer,
  plus two follow-up fixes: a send-error deadlock and a parallel-fetch regression).

## [2.8.0] — Live Push Updates & Migration/Security Hardening

### Added
- **Live push updates via TrueNAS event subscriptions:** Alerts, Services, Pools, Cloudsync,
  Replication and Rsync tasks, VMs, Containers and Apps now update as soon as TrueNAS reports a
  change instead of waiting for the next poll. Each source keeps polling unconditionally as a
  safety net, and a shared circuit breaker automatically falls back to plain polling (with cooldown
  + retry) if a source's subscription turns out to be too noisy or drops. (#101)

### Fixed
- **Security — API key no longer replayed against an unauthenticated discovered host (#98):**
  zeroconf rediscovery no longer probes a newly discovered device with every configured entry's
  real API key; a rediscovered host now always goes through the normal user-facing confirmation
  step instead.
- **Security — API key no longer pre-filled during migration takeover (#91):** the config-flow
  field for adopting a legacy `truenas` entry always starts blank; leaving it blank keeps the
  previously stored key instead of exposing it in the frontend's form state.
- **Case-insensitive host handling could create duplicate entries or miss a legacy entry (#90,
  #100):** hostnames differing only in casing (e.g. `NAS.local` vs `nas.local`) are now recognized
  as the same device for duplicate detection and for matching a legacy entry during migration.
- **Device identifier collisions across multiple TrueNAS instances (#94):** device identifiers
  built from data-prefixed groups (e.g. pools/datasets) now include the instance prefix
  consistently, preventing two same-named objects on different instances from colliding.
- **Migration backup collisions with multiple config entries (#95):** the `.storage`
  migration-backup snapshot key is now namespaced per config entry, so migrating two instances
  around the same time can no longer overwrite or prune the wrong backup.
- **Migration flow edge cases:**
  - A manual "start from scratch" takeover is now recorded as done, so it can no longer be silently
    overridden by legacy-entity adoption running afterwards. Adoption also now aborts (without
    marking migration done) if disabling the legacy entry fails, instead of stripping entities out
    from under a still-active legacy coordinator. (#97)
  - When multiple old `truenas` entries exist, the correct one is now matched by host instead of
    always offering the first one found. (#100)
  - Two distinct TrueNAS boxes sharing the same display name are no longer blocked from both being
    added — host/system-id already guard against real duplicates. (#100)
  - A Repairs issue is now raised if the migration-rollback background task fails (#99) or
    completes without actually rolling anything back (#100), instead of that only being logged
    (#92, #93 laid the diagnostic-logging groundwork this builds on).
- **Defensive hardening** surfaced during the Home Assistant Core Bronze-quality-scale submission's
  review, mirrored back here: guards against non-dict app-stats/unit-of-measurement data, removal
  of a dead `{port}` translation placeholder and other unreachable fallback code, and a namespaced
  `update_sensors` dispatcher signal to avoid cross-integration collisions. No user-facing behavior
  change under normal operation. (#87, #88, #89, #92, #96)

## [2.7.0] — App Update Progress & TrueNAS 26 Container Support

### Added
- **App update progress tracking:** contributed by @cedricziel — many thanks! The app update
  entity now supports HA's progress feature. After starting an `app.upgrade`, the entity polls
  the TrueNAS job every 2 s, exposes its percent as `update_percentage`, mirrors
  `update_state`/`update_description` in the app data and reports a `FAILED`/`ABORTED` job as an
  error instead of silently finishing. The coordinator poll keeps tracking (and clearing) jobs as
  a safety net, e.g. after an HA restart. (#75)

### Fixed
- **TrueNAS 26.0+ containers:** TrueNAS 26 removed the Incus-based `virt.*` API, so every poll
  logged `API error: Method does not exist` and the Containers group stayed empty. Containers are
  now read from `container.query` on 26.0+ (LXC / libvirt) with `container.start` /
  `container.stop` for the actions (restart = stop job + start); TrueNAS 25.x keeps using
  `virt.instance.*`. The 26.x entries carry no memory, image or IP information, so those
  attributes read `0` / description / `unknown` there. Contributed by @cedricziel — many thanks!
  (#77) Thanks also to @mmattel for reporting the underlying issue. (#81)
- **App network sensors deleted on every app stop:** also contributed by @cedricziel. A stopped
  app reports no interfaces in `app.stats`, so its per-interface RX/TX sensors are removed from
  the entity registry (losing history and customisations) and re-created on the next start. The
  last known interfaces are now kept as stale entries and the sensors simply become `unavailable`
  while the app is stopped. (#76)
- **Cross-entry app-stats sensor discovery with multiple TrueNAS config entries:** the app-stats
  discovery callback reacted to every config entry's coordinator refresh, not just its own,
  occasionally producing entities for another entry's coordinator and a `Platform truenas does
  not generate unique IDs ... already exists` error. Discovery now ignores refreshes whose
  coordinator instance doesn't match the platform's own. (#78)

### Changed
- **API error-log diagnostics:** TrueNAS API error logs now include which service, event or
  subscription call actually failed, not just the host and error text — makes recurring errors
  traceable back to a specific method from the log alone. (#83)
- **Hardened against malformed API responses:** several code paths that process TrueNAS API
  payloads (keymap generation, app-network sensor resolution, new-entity discovery) now guard
  against unexpected non-dict data instead of risking an `AttributeError`; also dropped a
  redundant duplicate log line for an expected unsubscribe-during-shutdown failure and removed an
  unused sensor attribute. No user-facing behavior change under normal operation. (#79, #80, #82,
  #84)

## [2.6.2] — TrueNAS 25.10+ update fix & device-registry hardening

### Fixed
- **"Unable to start TrueNAS update" on TrueNAS 25.10+ (#72):** TrueNAS 25.10 split the legacy
  `update.update` API method in two — it's now settings-only, and the actual update installer
  moved to a new `update.run` method. Calling the old method still worked for checking updates, but
  clicking **Install** on the system Update entity now failed server-side with
  `[EINVAL] data.reboot: Extra inputs are not permitted`. The integration now detects the running
  TrueNAS version and calls `update.run` on 25.10+, while still using `update.update` on 25.04–25.09
  installs. Thanks to @Regnator for reporting and confirming the fix.

### Changed
- **Device-registry & coordinator internals hardened against upcoming Home Assistant Core
  deprecations:** `DataUpdateCoordinator` now receives `config_entry` explicitly instead of relying
  on its deprecated `ContextVar` fallback, and device linking prefers the newer `via_device_id` over
  `via_device` where the running Home Assistant Core version supports it (with automatic runtime
  feature-detection, so installs on older Core versions are unaffected). No user-facing behavior
  change on any currently-supported Home Assistant version.

## [2.6.1] — Certificate orphaned-statistics & app-stats name fix

### Fixed
- **Orphaned statistics after a certificate update (#61):** certificate entities
  (`certificate_expiry`, `certificate_expiration_time`, `certificate_expired`) are now keyed by
  the certificate's stable `name` instead of TrueNAS's internal `id`, which changes on a
  content-replacing renew/reissue (as opposed to TrueNAS's own passive scheduled auto-renewal).
  Detection is also now scoped to each config entry's own device, so installs with multiple
  TrueNAS instances no longer raise a duplicate Repairs issue for another entry's orphaned
  statistics. Thanks to @janusn for reporting and verifying both release candidates.
- **`UndefinedType._singleton` leaking into app-stats sensor names (#66):** app CPU/memory/
  network/block-I/O sensors could briefly show a literal `UndefinedType._singleton` fragment in
  their name before translations loaded, because a custom `name` override bypassed the safe
  translation-lookup helper used by every other entity. Thanks to @testuser7 for the fix.

## [2.5.2] — Read-only API key log noise fix

### Fixed
- **Repeated ERROR-level log spam with a Read-Only Admin API key (#46):** calls like
  `smb.status` return an `EACCES` permission error under a read-only-scoped key. That's an
  expected, permanent condition for that key, not an integration bug, so every ~60s poll no
  longer logs it at ERROR with a full traceback — it's now logged at DEBUG instead. Other call
  errors are unaffected and still log at ERROR. Thanks to @jkadin for reporting.

## [2.5.1] — Sensor platform hotfix

### Fixed
- **Sensor platform failed to load entirely (regression from 2.5.0):** the `snapshottask`
  sensor description referenced `TrueNASSnapshotTaskSensor`, but the class was missing from
  `sensor.py`'s dispatcher map. Any config entry monitoring the Snapshots group hit a
  `KeyError` during platform setup, aborting entity creation for **all** sensors (not just
  snapshot tasks) and leaving them "Unavailable". Restored the missing dispatcher entry and
  added a real-`hass` regression test that exercises the dispatcher end to end.

## [2.5.0] — App Monitoring & Automatic Reauthentication

### Added
- **App resource monitoring (#38):** each running TrueNAS app now exposes live CPU, memory,
  network RX/TX and block I/O sensors, updated event-driven via TrueNAS's `app.stats`
  subscription. Toggle the group under *Settings → TrueNAS → Configure → Monitored groups →
  Apps*.
- **Automatic reauthentication (#28):** if the stored TrueNAS API key becomes invalid or is
  revoked, the integration now raises a guided Repair flow to enter a new key — no more silent
  "unavailable" state and no need to remove/re-add the integration.

### Changed
- **Async API client — now powered by `aiotruenas` (#27):** the integration's TrueNAS API layer
  was rewritten from a synchronous, thread-based WebSocket client to a native `asyncio` client
  built on the new [`aiotruenas`](https://github.com/kayl-codes/aiotruenas) library (a standalone,
  independently maintained TrueNAS client). This also moves the integration onto TrueNAS's modern
  JSON-RPC 2.0 **`/api/current`** endpoint, replacing the legacy `/websocket` endpoint the old
  client spoke. Purely an internal architecture change — connection behavior, error messages,
  sensors and actions all work exactly as before. If you run TrueNAS behind a reverse proxy with a
  path-specific bypass rule, update it from `/websocket` to `/api/current` (see
  [Remote access, reverse proxies & Cloudflare](README.md#remote-access-reverse-proxies--cloudflare)).
- **Action error reporting (#40):** entity actions (VM/container/app control, service control,
  cloudsync, snapshots, reboot/shutdown, scrub, alerts) now raise a proper error when the
  underlying TrueNAS call actually fails, instead of failing silently.
- **Quality & test hardening:** completed the Home Assistant **Bronze** and **Silver**
  quality-scale tiers (`mypy --strict` typing, 99% CI test coverage, proper action-error
  handling).

### Fixed
- **Scrub timestamp crash on never-scrubbed pools (#35, #39):** timestamp sensors no longer
  error out for pools that have never been scrubbed (or while a scrub is actively running) —
  both report cleanly as *unknown* until a real timestamp exists.

### Requirements
- Dependency bump: `aiotruenas>=1.1.0`.

## [2.4.1] — Deprecated update-listener fix

### Fixed
- **HA 2026.12 deprecation — config entry update listener (#24):** the options flow now
  reloads the config entry via `OptionsFlowWithReload` instead of a manual
  `add_update_listener` callback, removing the `custom integration 'truenas' has an update
  listener and should use it for scheduling a reload` warning logged on every options save
  (would have stopped working in Home Assistant 2026.12.0). No functional change — saving
  options or reconfiguring the integration still reloads it exactly as before.

### Changed
- **Minimum Home Assistant version raised to 2025.8.0** (from 2024.8.0): required by the
  `OptionsFlowWithReload` API used in the fix above.

## [2.4.0] — Cron job controls & HA 2026.7 compatibility

### Added
- **Cron job switch & run button (#22):** each TrueNAS cron job is now exposed as a dedicated
  device under **TrueNAS Cron jobs**. Two entities per job: an **Enabled** switch (enable/disable
  the job via `cronjob.update`) and a **Run** button that triggers the job immediately on demand
  (`cronjob.run`). The group can be toggled under *Settings → TrueNAS → Configure → Monitored
  groups → Cron Jobs*. On an existing install, add **Cron Jobs** once after upgrading.

### Fixed
- **HA 2026.7 deprecation — `UnitOfRatio.PERCENTAGE`:** percentage-based sensors (CPU usage,
  memory usage, pool fragmentation, UPS charge/load, scrub progress, ARC hit rate) now declare
  `native_unit_of_measurement=UnitOfRatio.PERCENTAGE` instead of the deprecated `PERCENTAGE`
  string constant, as required by Home Assistant 2026.7+.

## [2.3.0] — Scrub controls, disk icons & dataset passphrase store

### Added
- **Disk-type icons:** disk temperature sensors now show a type-specific icon based on
  the storage medium reported by TrueNAS (`disk.query` → `type`): a platter icon
  (`mdi:harddisk`) for HDDs, a chip icon (`mdi:chip`) for SSDs and SEDs, and a PCIe
  card icon (`mdi:expansion-card-variant`) for NVMe drives.
- **Stored dataset passphrases (#11):** passphrases for encrypted datasets can now be
  stored securely in the HA config entry. Enter `DatasetName#Passphrase` pairs (one per
  line) under *Settings → Devices & Services → TrueNAS → Configure* → **Add/update
  dataset passphrases**. Stored passphrases are used automatically by `dataset_unlock`
  — no need to type the passphrase each time. Stored passphrases survive HA restarts
  and can be removed individually via the new `passphrase_remove` action.
- **Certificate expiry in years:** the "time until expiry" sensor now displays the
  value in **years** (unit `a`) when 365 or more days remain, making long-lived
  self-signed certificates readable at a glance. The unit switches back to days
  automatically as the expiry date approaches.

### Fixed
- **Pool scrub button now reliably starts a scrub (#9):** the previous implementation
  called `pool.scrub.run`, which silently skips a scrub when the last run is within
  the task's configured threshold (default 35 days). Replaced with `pool.scrub.scrub`
  (`action=START`), which bypasses the threshold check entirely and starts the scrub
  immediately.

## [2.2.0] — Alert actions & disk temperature history fix

### Added
- **Alert dismiss / restore (#8):** new domain-level actions `alert_dismiss`, `alert_restore`
  and `alert_list`. Dismiss an active alert by UUID, restore a dismissed one, or retrieve a
  structured list of all active alerts (with selectable properties) directly from Developer
  Tools → Actions. All three actions accept an optional `config_entry` selector when multiple
  TrueNAS instances are configured.

### Fixed
- **Disk temperature history no longer frozen (#16):** when the netdata temperature source was
  unavailable, the fallback query was only triggered for disks that already had `null` in the
  previous poll, not for all disks. Fixed so the disk-temperatures API is queried whenever
  netdata returns nothing. Additionally, disk temperature sensors now use `force_update=True`
  so each poll result is written to the HA recorder even when the value is unchanged — history
  graphs no longer show gaps or a frozen last-known value.
- **Removed deprecated `pytz` dependency (SonarCloud S6890):** `apiparser.py` now uses the
  stdlib `datetime.UTC` constant (Python 3.11+, our target is 3.13) instead of
  `from pytz import utc`. No user-visible change; `pytz` was never listed as a runtime
  requirement.

## [2.1.0] — Certificate expiry, ARC hit ratio & system refresh

### Added
- **Certificate expiry monitoring (#6):** each TrueNAS certificate is exposed as a sensor
  showing the expiry datetime, a companion sensor with the days remaining, and a binary
  sensor that turns `on` when the certificate has expired. All three carry the certificate
  name, subject, issuer and valid-from date as attributes.
- **ARC hit ratio (#7):** a new `arc_hit_ratio` sensor (unit `%`) shows the ZFS ARC cache
  effectiveness, complementing the existing ARC size sensor.
- **System Refresh action (#10):** a new `system_refresh` domain-level action triggers an
  immediate out-of-schedule coordinator update — useful in automations or when you need
  fresh data right after a TrueNAS change. A dedicated **System Refresh** button also
  appears on the system device page.

---

## [2.0.0] — Independent project: rename to `truenas_ce`, dataset lock/unlock

> **Breaking change.** The integration **domain** changed from `truenas` to
> `truenas_ce` as the project became an independent, standalone integration.
> Updating is safe: the old code stays in place, and when you add **TrueNAS CE**
> your existing entities, **history and long-term statistics are migrated
> automatically** (one-click config takeover, with a Repairs-based rollback while
> the old integration is still installed). See [docs/migration.md](docs/migration.md).

### Added
- **Lock / unlock encrypted datasets (#53):** new `dataset_lock` and `dataset_unlock`
  actions (target a dataset sensor) for passphrase-encrypted datasets, plus new
  dataset attributes **Encrypted**, **Locked** and **Encryption key format**
  (passphrase/key). Unlock failures (e.g. a wrong passphrase) surface as a clear
  error, and locking/unlocking a non-encrypted dataset is rejected up front.
- **Community-Edition migration (config takeover):** adding **TrueNAS CE** detects an
  existing `truenas` integration and imports its host, API key and options in one
  click; existing entity IDs, history and statistics are adopted, and a
  post-migration notification summarizes what was migrated.
- **Rollback safety net:** a diagnostic button opens a **Repairs** confirmation flow
  that undoes the migration (re-enables the old integration) while it is still
  installed; a `.storage` backup snapshot is written before any change.

### Changed
- **The project is now independent** (de-forked) and renamed to `truenas_ce`. The
  display name stays **TrueNAS** and entity IDs are preserved across the migration.
- CI: the release upload action was bumped to a Node 24 version (SHA-pinned) and
  curated release notes are now preserved on publish (#52).

### Notes
- ⭐ **The repository was re-created** to become a standalone (non-fork) project. If
  you had **starred** the old repository, please **re-star** the new one — the old
  stars stay on the legacy repository and don't carry over.

## [1.9.1] — Orphaned statistics cleanup, reverse-proxy detection & translations

### Added
- **German translation + completed locales (#47):** added a full German (`de`) translation and
  brought the existing Spanish, Russian, Slovak and Brazilian-Portuguese files back to full
  parity with English (they were missing ~43% of strings, including the whole options flow and
  the Repairs texts). A new CI check now validates every locale against `en.json` (keys +
  `{count}`/`{port}` placeholders) so they can't drift again.
- **Reverse-proxy / SSO detection (#45, #46):** when the WebSocket handshake is intercepted by a
  reverse proxy or SSO portal (e.g. Cloudflare Access), setup now shows a clear
  *"intercepted by a reverse proxy or SSO portal"* message instead of a misleading
  *"invalid API key"* / *"unknown error"*.

### Fixed
- **Orphaned long-term statistics can now be cleaned up (#44):** after an entity-id rename the
  recorder can leave the old `sensor.truenas_*` statistics behind (they show as "no state
  available" in *Developer Tools → Statistics*). The integration now detects these each poll
  and surfaces a **Repairs** issue (Fix → delete, or Ignore) plus a diagnostic
  **"Clean up orphaned statistics"** button that is available whenever orphans exist.
- **Orphan detection now covers custom instance names (#48):** statistics from an instance whose
  name slug merges the domain into a longer token (e.g. `sensor.truenasviacfnoauth_*`) are now
  recognised too, so the cleanup button no longer stays greyed out for them.
- **Host field accepts pasted URLs (#45, #46):** a leading `https://`, a path or a trailing slash
  in the *Host* field are now stripped automatically instead of failing the setup.

### Documentation
- **Reverse proxies & required permissions (#45):** README now documents that the integration
  must reach the TrueNAS host directly (LAN/VPN) — an auth gateway in front of it cannot be
  bypassed — and that the API key's user needs the appropriate role. The Translation section was
  updated to reflect that translations are maintained directly in this repository.

## [1.9.0] — Run buttons, action descriptions & robustness

### Added
- **Run buttons (new `button` platform):** one-tap **Run** buttons for snapshot, rsync,
  replication and cloudsync tasks appear on each task's device page — no need to call an
  action from Developer Tools or build a button card.
- **`snapshottask_run` action:** run a periodic snapshot task on demand (target the
  snapshot task sensor), mirroring `rsync_run` / `replication_run`.
- **Instant run feedback:** triggering a snapshot / rsync / replication / cloudsync run
  (via button or action) now optimistically sets the sensor to `RUNNING` right away, so a
  fast task that finishes between two polls still shows the trigger worked; the next regular
  poll re-syncs to the real TrueNAS state.

### Fixed
- **Action descriptions now show up in Home Assistant:** the descriptions lived in
  `actions.yaml`, which Home Assistant does not read — it reads `services.yaml` (which was
  empty since the 1.4.1 rename). All action names, descriptions and fields are now defined in
  `services.yaml`, so they appear in *Developer Tools → Actions*. Dead `jail_*` entries were
  dropped and `dataset_snapshot` got a clearer display name ("Create dataset snapshot").
- **Clear error for unsupported actions:** targeting an action at an entity type that does not
  support it (e.g. `service_restart` on an app) now raises a descriptive error instead of a
  bare "Unknown error".
- **No more `KeyError` crashes on a transient API hiccup:** when a query times out / the
  WebSocket changes mid-query and a data group is briefly emptied, entities now degrade to an
  unknown state instead of raising `KeyError` while writing their state.

### Documentation
- New **Actions** reference table in the README. Added notes that a fast replication/snapshot
  run may finish within the poll interval and therefore not surface the transient `RUNNING`
  state (the persistent state always matches the WebUI).

## [1.8.1] — Multi-instance unique-ID fix

### Fixed
- **Unique-ID error spam with multiple TrueNAS instances (#33):** With more than one
  TrueNAS config entry, the global entity-discovery dispatcher signal made every
  instance's platform also try to create the *other* instance's entities, flooding the
  log with `Platform truenas does not generate unique IDs … already exists` (endlessly,
  since the rejected entities never enter the platform and are retried each refresh).
  Each platform now ignores refreshes coming from other config entries.
  Single-instance setups were unaffected.

## [1.8.0] — Directory Services

### Added
- **Directory Services (#22):** Monitor the TrueNAS Directory Services connection
  (Active Directory / LDAP / IPA) via the unified `directoryservices.*` API
  (TrueNAS 25.04+). A connectivity binary sensor reports whether the service is
  healthy, and a companion status sensor exposes the raw state (`HEALTHY`,
  `FAULTED`, …). Domain, Kerberos realm, site, account-cache and DNS-update
  settings are exposed as attributes. The entity only appears when a directory
  service is actually configured and enabled. New monitored group
  **Directory Services** (enabled by default).

---

## [1.7.0] — TrueNAS Containers + Restart Actions

### Added
- **Containers (#26):** Each TrueNAS Container (Incus instance) is a binary sensor
  (running on/off) with type, status, CPU, memory, autostart, image and IP address
  attributes, grouped under their own device.
- **Start / Stop / Restart** actions for containers (`container_start/stop/restart`,
  `virt.instance.*`); the live state is checked before start/stop.
- **`vm_restart`** action — VMs and containers now share the same start/stop/restart trio.

### Changed
- Robust entity discovery: the "seen" set is derived from the platform's live
  entities (recreate on startup, no re-add spam, runtime-removed objects reappear).
- Monitored-group checks use shared constants; container CPU normalized to a number;
  virt stop options centralized; mis-shaped API responses are logged.

## [1.6.1] — Stability: Entity Spam, Blocking Call & Replication State

### Fixed
- Entities no longer stuck `unavailable` on startup (late fix to the #33 discovery rework).
- No more "non-unique ID" log spam (#33): discovery adds only genuinely new entities.
- No blocking call in the event loop (#33): the WebSocket SSL context is built lazily.
- Replication task state (#34): read from the task's persistent `state` object
  (matching the WebUI), with the last job's state as a fallback.

## [1.6.0] — Options Flow, Live Interface Values & Masked Credentials

### Added
- **Options flow (#14):** Configure under *Settings → Devices & Services → TrueNAS →
  Configure*, applied immediately via reload — poll interval (5/10/30/60/120/300 s),
  monitored groups, behaviour toggles (skip disabled cronjobs, hide RX/TX for
  disconnected NICs) and the GB/GiB data-size unit.

### Changed
- Live interface throughput averaged over a window matching the poll interval.
- Empty devices are cleaned up when a group/interface is removed.
- Disabling a group skips its API query entirely.

### Security
- API key field is now a masked password input (setup + reconfigure).

## [1.5.5] — Hotfix: Phantom App Image Update

### Fixed
- Phantom "Update available" for catalog apps (#31): the `image_updates_available`
  fallback is now correctly gated on `custom_app`, so catalog apps rely solely on
  `upgrade_available` (matching TrueNAS' own state).

## [1.5.4] — Network Group, Boot-Pool & Task Actions

### Added
- Dedicated **"TrueNAS Network"** device for per-interface RX/TX sensors (#25).
- Per-interface link connectivity binary sensor (up/down), even for down interfaces.
- Boot-pool exposed as a regular pool via `boot.get_state` (#23).
- Status sensors for each rsync task in a dedicated **"Rsync tasks"** group (#16).
- `rsync_run` and `replication_run` on-demand actions, guarded against running jobs (#16).

### Changed
- Automatic orphan cleanup of entities whose TrueNAS object no longer exists
  (transient empty fetches never wipe a group; skipped unless the last update succeeded).
- `get_systeminfo` runs before the concurrent jobs, so the first poll has correct values.
- All GitHub Actions pinned to commit SHAs, least-privilege permissions, off Node.js 20.

### Notes
- Closed as not feasible: UPS power/energy + full NUT variables (#17) and SMART test
  results (#15) are not exposed by the TrueNAS JSON-RPC API.

## [1.5.3] — ARC & raidz Fixes, Live Entity Discovery

### Added
- Live entity discovery: new objects appear automatically without a reload.

### Fixed
- ARC sensor no longer stuck at 0; corrected size/allocated for raidz pools.
- Traffic sensors hidden for interfaces whose link is down; null-safe pool totals.

## [1.5.2] — Pool Capacity, UPS Sensors & Auto-Scaled Units

### Added
- Pool capacity sensors (free / size / allocated).
- UPS monitoring: charge, runtime, load, voltage, current, frequency, temperature.
- Auto-scaled data-size units (MB/GB/TB/PB or MiB/GiB/TiB/PiB) per GB/GiB preference.

### Changed
- Pool figures derived from the root dataset, matching the UI for raidz layouts.
- Modern SSL context defaults; generic default host (removed hardcoded IP).
- `system_uptime` uses the `UPTIME` device class; CI moved to Node.js 24.

## [1.5.1] — Cloudsync Control, Disk Health & Stability

### Added
- Cloudsync start/stop switch entities.
- Per-disk health sensor.

### Changed
- Hardened WebSocket layer; fixed leaked connections; more defensive API parsing.

## [1.5.0] — Massive Core Overhaul & New Features

### Added
- TrueNAS Alerts diagnostic sensor (messages + severity).
- SMB connections diagnostic sensor.
- Setup auto-discovery of the TrueNAS IP via local DNS.

### Changed
- Migrated to the modern TrueNAS DDP WebSocket protocol (`auth.login_with_api_key`).
- Pre-flight TCP port check (IPv6-ready) and smarter handshake/query timeouts.
- Dual-lock thread-safety (`_lock` + `_io_lock`); exception-type-based error handling.

### Fixed
- Service controls use modern `service.start/stop/restart/reload`.
- Robust version parsing; reduced stat-graph log spam; entity naming via
  `_attr_has_entity_name`; redundant read-only service binary sensors disabled by default.

### Notes
- Minimum TrueNAS version raised to **25.04** (modernized WebSocket API).

## [1.4.2] — Logic Fixes & API Stability

### Fixed
- RPC errors now preserve detailed backend context in the logs.
- Snapshot fallback (`pool.snapshot.create` → `zfs.snapshot.create`) triggers correctly.
- `cronjob_skip_disabled` is respected during updates.
- Fixed a mutable default-argument bug in the API query method.

## [1.4.1] — TrueNAS SCALE 25.10 & HA 2024.8+ Compatibility

### Changed
- Migrated `services.yaml` → `actions.yaml` (HA "Services" → "Actions").
- Minimum Home Assistant version: **2024.8.0**.
- Replaced Flake8/Black with **Ruff**; native Bandit security checks; cleaned CI.

### Fixed
- Handle JSON-RPC parsing errors to prevent crashes on unexpected API formats.
- Modern type hints and `.get()` fallbacks to avoid `KeyError` crashes.

[2.5.1]: https://github.com/kayl-codes/homeassistant-truenas/releases/tag/v2.5.1
[2.5.0]: https://github.com/kayl-codes/homeassistant-truenas/releases/tag/v2.5.0
[2.4.1]: https://github.com/kayl-codes/homeassistant-truenas/releases/tag/v2.4.1
[2.4.0]: https://github.com/kayl-codes/homeassistant-truenas/releases/tag/v2.4.0
[2.3.0]: https://github.com/kayl-codes/homeassistant-truenas/releases/tag/v2.3.0
[2.2.0]: https://github.com/kayl-codes/homeassistant-truenas/releases/tag/v2.2.0
[2.1.0]: https://github.com/kayl-codes/homeassistant-truenas/releases/tag/v2.1.0
[2.0.0]: https://github.com/kayl-codes/homeassistant-truenas/releases/tag/2.0.0
[1.9.1]: https://github.com/kayl-codes/homeassistant-truenas/releases/tag/1.9.1
[1.9.0]: https://github.com/kayl-codes/homeassistant-truenas/releases/tag/1.9.0
[1.8.1]: https://github.com/kayl-codes/homeassistant-truenas/releases/tag/1.8.1
[1.8.0]: https://github.com/kayl-codes/homeassistant-truenas/releases/tag/1.8.0
[1.7.0]: https://github.com/kayl-codes/homeassistant-truenas/releases/tag/1.7.0
[1.6.1]: https://github.com/kayl-codes/homeassistant-truenas/releases/tag/1.6.1
[1.6.0]: https://github.com/kayl-codes/homeassistant-truenas/releases/tag/1.6.0
[1.5.5]: https://github.com/kayl-codes/homeassistant-truenas/releases/tag/1.5.5
[1.5.4]: https://github.com/kayl-codes/homeassistant-truenas/releases/tag/1.5.4
[1.5.3]: https://github.com/kayl-codes/homeassistant-truenas/releases/tag/1.5.3
[1.5.2]: https://github.com/kayl-codes/homeassistant-truenas/releases/tag/1.5.2
[1.5.1]: https://github.com/kayl-codes/homeassistant-truenas/releases/tag/1.5.1
[1.5.0]: https://github.com/kayl-codes/homeassistant-truenas/releases/tag/1.5.0
[1.4.2]: https://github.com/kayl-codes/homeassistant-truenas/releases/tag/1.4.2
[1.4.1]: https://github.com/kayl-codes/homeassistant-truenas/releases/tag/1.4.1
