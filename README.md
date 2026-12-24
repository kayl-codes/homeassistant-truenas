# TrueNAS Integration
[![GitHub release (latest by date)](https://img.shields.io/github/v/release/kayl-codes/homeassistant-truenas?style=plastic)](https://github.com/kayl-codes/homeassistant-truenas/releases)
[![hacs_badge](https://img.shields.io/badge/HACS-Default-41BDF5.svg?style=plastic)](https://github.com/hacs/integration)
[![Project Stage](https://img.shields.io/badge/project%20stage-active-brightgreen.svg?style=plastic)](#)
[![GitHub all releases](https://img.shields.io/github/downloads/kayl-codes/homeassistant-truenas/total?style=plastic)](https://github.com/kayl-codes/homeassistant-truenas/releases)

[![GitHub commits since latest release](https://img.shields.io/github/commits-since/kayl-codes/homeassistant-truenas/latest?style=plastic)](https://github.com/kayl-codes/homeassistant-truenas/commits/master)
[![GitHub commit activity](https://img.shields.io/github/commit-activity/m/kayl-codes/homeassistant-truenas?style=plastic)](https://github.com/kayl-codes/homeassistant-truenas/graphs/commit-activity)
[![GitHub Workflow Status](https://img.shields.io/github/actions/workflow/status/kayl-codes/homeassistant-truenas/ci.yml?style=plastic)](https://github.com/kayl-codes/homeassistant-truenas/actions)

![English](https://raw.githubusercontent.com/kayl-codes/homeassistant-truenas/master/docs/assets/images/flags/us.png)

![TrueNAS Community Edition](https://raw.githubusercontent.com/kayl-codes/homeassistant-truenas/master/docs/assets/images/ui/header-ce.png)

> **Note:** This is an independent integration, originally forked from the
> [TrueNAS integration by tomaae](https://github.com/tomaae/homeassistant-truenas)
> and now maintained as a standalone project. See the **[Changelog](CHANGELOG.md)**
> for a summary of everything that has changed per version.

> ### ⚠️ Version 2.0.0 — breaking change & independent project
> The Home Assistant **domain changed from `truenas` to `truenas_ce`** as this
> project became independent. Your data is safe: after updating, add **“TrueNAS CE”**
> once — host, API key, options, **entities, history and long-term statistics are
> migrated automatically** (one-click config takeover, with a Repairs-based rollback
> while the old integration is still installed). Full guide:
> **[docs/migration.md](docs/migration.md)**.

Monitor and control your TrueNAS device from Home Assistant.
 * **Live push updates** (event-driven) for Alerts, Services, Pools, Cloudsync, Replication,
   Rsync Tasks, VMs, Containers and Apps — near-instant instead of waiting for the next poll,
   with automatic fallback to polling
 * Monitor System (CPU, Load, Memory, Temperature, **ARC Hit Ratio**, Uptime)
 * Monitor Network interfaces in a dedicated device group (RX/TX traffic + link connectivity per NIC)
 * Monitor Disks
 * Monitor Pools (including the boot-pool, with a usage % sensor)
 * Monitor Datasets
 * Monitor and run Replication Tasks
 * Monitor and run Rsync Tasks
 * Monitor Snapshot Tasks
 * Control and Monitor Services
 * Control and Monitor Virtual Machines (start / stop / restart)
 * Control and Monitor Containers (Incus instances on TrueNAS 25.x, LXC containers on TrueNAS 26+: start / stop / restart)
 * **Monitor Apps** (CPU, RAM, Network RX/TX, Block I/O — live event-based statistics per running app)
 * Control and Monitor Cloudsync
 * Monitor Directory Services (Active Directory / LDAP / IPA status)
 * **Monitor Certificate Expiry** (expiration time, days remaining, expired status)
 * **Monitor, dismiss and restore Active Alerts** (all seven TrueNAS alert levels, list all alerts, dismiss by UUID, restore dismissed)
 * Create a Dataset Snapshot
 * Lock / unlock encrypted Datasets and store passphrases for automated unlock
 * **Refresh coordinator data on demand** (System Refresh action)
 * Update Sensor for TrueNAS (with **release notes**) and apps, including **live progress**, optional host-path snapshots, and automatic recovery when an app update fails
 * Reboot and Shutdown TrueNAS system
 * Configurable poll interval, data unit, behaviour and per-group sensor toggles (Options)


# Features
## Pools
Monitor status for each TrueNAS pool.

![Pools Health](https://raw.githubusercontent.com/kayl-codes/homeassistant-truenas/master/docs/assets/images/ui/pool_healthy.png)
![Pools Free Space](https://raw.githubusercontent.com/kayl-codes/homeassistant-truenas/master/docs/assets/images/ui/pool_free.png)

Each pool has a **Usage** sensor that shows how full the pool is, in percent, with long-term
statistics. It shows `unknown` when TrueNAS reports no capacity, for example for a faulted pool.

Each pool also exposes **scrub controls** (start, pause, resume, stop) as buttons
and **scrub diagnostics** (state, progress, start/end timestamps, errors) as sensors.

The scrub buttons belong to the pool's scrub task, so a pool without one gets none. **Run scrub**,
**Pause**, **Resume** and **Stop** read the pool again first and only act when the scrub is in a
matching state (Run scrub refuses while a scrub runs or is paused, Resume needs a paused scrub);
otherwise Home Assistant shows an error and nothing is sent to TrueNAS. After the action is sent,
the button follows the TrueNAS job of that action: if the job fails, the button shows TrueNAS's
reason as an error. If TrueNAS accepted the action but the job could not be looked up, the
button shows an error that the result is unknown instead of success; check the scrub state before
pressing again. A change made elsewhere (for example in the TrueNAS web UI) between
that check and the action cannot be caught: if the scrub was stopped there in that moment, Resume
starts a new scrub. The
**Scrub state** sensor shows `PAUSED` for a paused scrub (TrueNAS itself keeps reporting
`SCANNING`), and **Scrub progress** shows the percentage, 100 % once finished and the last value
for a canceled scrub. A pool keeps a single scan record, so while it holds a resilver instead of
a scrub, **Scrub state**, **Scrub progress**, **Scrub started** and **Scrub finished** show
`unknown`, and the pool's `scrub_*` attributes are left out.
The read-only **Scrub time remaining** sensor shows TrueNAS's
estimate, or `unknown` when the scrub is paused, not running, or has no positive estimate.

The scrub buttons use `zpool.scrub.run` on TrueNAS 27 and later, where `pool.scrub.scrub` is
deprecated, and `pool.scrub.scrub` on earlier versions or when the version is unknown. The
buttons behave the same either way.

Each pool has five read-only resilvering sensors: start time, end time, state, progress, and time
remaining. They read the pool's current scan record and show `unknown` if there is no resilver
record, including when a scrub replaces it. The end time is `unknown` until TrueNAS reports one.
Progress shows the percentage to one decimal place, 100 % while the record reports `FINISHED`,
and the last reported percentage if canceled.

The **Resilvering time remaining** sensor shows `unknown` when no resilver is
running or TrueNAS has not reported a positive estimate. Like UPS runtime, both remaining-time
sensors report numeric durations in seconds and let Home Assistant handle display and unit conversion.

![Pool Controls](https://raw.githubusercontent.com/kayl-codes/homeassistant-truenas/master/docs/assets/images/ui/pool_controls.png)
![Pool Diagnostics](https://raw.githubusercontent.com/kayl-codes/homeassistant-truenas/master/docs/assets/images/ui/pool_diag.png)

## Datasets
Monitor usage and attributes for each TrueNAS dataset.

![Datasets](https://raw.githubusercontent.com/kayl-codes/homeassistant-truenas/master/docs/assets/images/ui/dataset.png)

> **Datasets** is a monitored group (enabled by default). You can disable it under
> *Settings → Devices & Services → TrueNAS → Configure → Monitored groups*.

## Disks
Monitor temperature and attributes for each TrueNAS disk.
Disk icons reflect the storage medium at a glance: a platter icon for **HDDs**,
a chip icon for **SSDs / SEDs** and a PCIe card icon for **NVMe** drives.

![Disks](https://raw.githubusercontent.com/kayl-codes/homeassistant-truenas/master/docs/assets/images/ui/disk.png)

## Network
Each network interface is grouped under its own dedicated device. The integration
exposes RX/TX traffic sensors and a link connectivity binary sensor per interface.
Traffic sensors are created for active interfaces; the link sensor is always
available so disconnected interfaces can be monitored too. Sensors for interfaces
that no longer exist are cleaned up automatically on startup.

![Network](https://raw.githubusercontent.com/kayl-codes/homeassistant-truenas/master/docs/assets/images/ui/network.png)

## Virtual Machines
Control and monitor status and attributes for each TrueNAS virtual machine.
Start, stop and restart are available through the `vm_start`, `vm_stop` and `vm_restart` actions.

![Virtual Machines](https://raw.githubusercontent.com/kayl-codes/homeassistant-truenas/master/docs/assets/images/ui/vm.png)

> **Virtual Machines** is a monitored group (enabled by default). You can disable it under
> *Settings → Devices & Services → TrueNAS → Configure → Monitored groups*.

## Containers
Monitor each TrueNAS **Container** as a binary sensor, with type, status, CPU, autostart
and (on TrueNAS 25.x) memory, image and IP address as attributes. Start, stop and restart
are available through the `container_start`, `container_stop` and `container_restart`
actions (target the container's binary sensor).

> TrueNAS 26.0 replaced the Incus-based `virt.*` API with a new `container.*` API
> (LXC/libvirt). The integration detects the running TrueNAS version and switches
> automatically — no configuration needed. On TrueNAS 26.0+ the `memory`, `image` and
> `ip_address` attributes are not available from the new API and read `0` / description /
> `unknown`.

> **Containers** is a monitored group (enabled by default). You can disable it under
> *Settings → Devices & Services → TrueNAS → Configure → Monitored groups*.
> On an existing install, enable **Containers** once after upgrading.
>
> Note: a restart is a background job; its brief down-state is usually caught live via
> [event push](#live-push-updates), and the steady state is always reported correctly regardless.

## Apps
Monitor each running TrueNAS **app** (Kubernetes workload) with live, event-based statistics:
- **CPU usage** (%)
- **Memory** (bytes)
- **Network RX/TX** per interface (bytes/sec)
- **Block I/O Read/Write** (bytes)

Sensors are created and removed automatically as apps are deployed or removed. Each app
gets its own device, and network metrics are exposed per network interface. Stats are
updated via TrueNAS `app.stats` event subscriptions rather than polling, so they reflect
the current state without waiting for the next poll interval.

> When an app is stopped, its per-interface network sensors are kept (rather than deleted
> and re-created on the next start) and simply become `unavailable` — this preserves their
> history and any customisations (name, area, hidden state) across stop/start cycles.

Each app also has a **switch** that starts and stops it. It is on while the app is running
or deploying, and off while it is stopped, stopping or crashed. Turning it on starts a
stopped or crashed app. The switch waits for the TrueNAS job (up to 5 minutes) and shows an
error if TrueNAS could not start or stop the app.

The switch and the app's binary sensor have a **Status** attribute: `running`, `deploying`
(shown as *Starting*), `stopping`, `stopped` or `crashed` (`unknown` if TrueNAS reports no
state). When you start or stop an app from Home Assistant, the attribute changes at once
and stays until TrueNAS has finished the job.

### App watchdog

Apps can be watched under [Options](#options). A watched app that stops or crashes is handled in one of two ways:

* **Report only** (every app, by default): the integration raises a repair with a *Start app* fix and sends a push to the notify services you choose. The push has a *Start app* button.
* **Start automatically**: the integration starts the app again, up to three times, one minute apart. If it still does not run, the repair changes to *could not be started* and an urgent push is sent. The integration tries again only after the app has run by itself.

The watchdog does not act while an app update, the restart after a failed update, or a start or stop from Home Assistant is running. An app in the start-automatically list that is stopped by hand is started again, so remove it from that list to stop it for good. The repair and the push are not kept across a Home Assistant restart: an app that is still stopped is reported again after the restart.

Each app's **Update** entity supports Home Assistant's install-progress feature: after
starting an update, it reports the live `update_percentage` and a short status description
while the TrueNAS upgrade job runs, and surfaces a failed/aborted job as an error instead of
finishing silently.

The update dialog also supports Home Assistant's **Backup** option. Enabling it passes
`snapshot_hostpaths: true` to `app.upgrade`, so TrueNAS snapshots the app's host-path
datasets immediately before upgrading. This is not a full application backup: it does not
include the app configuration, database, or ix-volume data unless those locations are
configured as host paths. The option has no effect for apps without host-path volumes.
The snapshots are named `<dataset>@ix-app-upgrade-<app>-<old version>`. As far as observed,
TrueNAS does not remove them afterwards, and they grow as the data changes. By default the
integration keeps them too: delete them under *Datasets → Snapshots* (filter `ix-app-upgrade`)
once you no longer need the rollback point, or set **Delete app upgrade snapshots after
(days)** under [Options](#options) to have the integration delete the older ones for you.

The dialog also shows the app's **release notes**: the installed and the new *human version*
(the application version plus the TrueNAS catalog version, e.g. `10.6.109_2.1.24` →
`10.6.109_2.1.26`) and, when TrueNAS provides one, the changelog text. The notes are fetched
from TrueNAS (`app.upgrade_summary`) only when the dialog is opened. A link to the
application's changelog is shown as well if the app's catalog entry has one. Custom apps
with only an image update have no notes.

If an update fails, TrueNAS can leave the app stopped. The integration then starts the app
again and shows a persistent notification with the TrueNAS reason. If starting it fails too
(for example because of the registry's pull rate limit), the integration tries again every
15 minutes, four times in total, and the notification says what happens next. After that you
have to start the app yourself. It stops trying earlier as soon as the app runs again,
somebody changed it or aborted the start in TrueNAS. These attempts are lost when Home
Assistant or the integration is restarted. A later successful update dismisses the
notification. Updates that are still running when Home Assistant restarts are picked up
again; in that case a failure is still reported, but the app is not restarted, because its
state before the update is unknown.

> Apps are a core group: they are always monitored and are not listed under *Monitored
> groups*.

## Cloudsync
Control and monitor status and attributes for each TrueNAS cloudsync task.
Cloudsync control is available through actions.
Entity names come from the task's TrueNAS description (first non-blank line, capped at 60
characters), or from the task ID if the description is blank. The full text is available in the
sensor's `description` attribute.

![Cloudsync](https://raw.githubusercontent.com/kayl-codes/homeassistant-truenas/master/docs/assets/images/ui/cloudsync.png)

> **Cloudsync** is a monitored group (enabled by default). You can disable it under
> *Settings → Devices & Services → TrueNAS → Configure → Monitored groups*.

## Replication Tasks
Monitor status and attributes for each TrueNAS replication task.
Replication tasks can be started on demand through the `replication_run` action.

![Replication Tasks](https://raw.githubusercontent.com/kayl-codes/homeassistant-truenas/master/docs/assets/images/ui/replication.png)

> **Replication** is a monitored group (enabled by default). You can disable it under
> *Settings → Devices & Services → TrueNAS → Configure → Monitored groups*.
>
> Note: triggering a run on demand (the **Run** button or `replication_run`) shows
> `RUNNING` immediately and re-syncs to the real state on the next poll. A **scheduled**
> run is usually caught live via [event push](#live-push-updates); on the rare miss it's
> only sampled in its final state (e.g. `FINISHED`) — the persistent state always matches
> the TrueNAS WebUI.

## Rsync Tasks
Monitor status and attributes for each TrueNAS rsync task.
Rsync tasks can be started on demand through the `rsync_run` action.

> **Rsync Tasks** is a monitored group (enabled by default). You can disable it under
> *Settings → Devices & Services → TrueNAS → Configure → Monitored groups*.

## Snapshot Tasks
Monitor status and attributes for each TrueNAS snapshot task.
Periodic snapshot tasks can be started on demand through the `snapshottask_run` action
(target the snapshot task sensor).

![Snapshot Tasks](https://raw.githubusercontent.com/kayl-codes/homeassistant-truenas/master/docs/assets/images/ui/snapshottask.png)

> **Snapshot Tasks** is a monitored group (enabled by default). You can disable it under
> *Settings → Devices & Services → TrueNAS → Configure → Monitored groups*.
>
> Note: triggering a run on demand (the **Run** button or `snapshottask_run`) shows
> `RUNNING` immediately and re-syncs to the real state on the next poll. A **scheduled**
> run that finishes between two polls may only be sampled in its final `state` (e.g.
> `FINISHED`); the task's `datetime` / last snapshot is the reliable run evidence —
> TrueNAS itself shows no live "running" feedback for these tasks either.

## Cron Jobs
Monitor and control each TrueNAS cron job. Each job is exposed as a dedicated device with two entities:
- **Enabled switch** — enable or disable the job on TrueNAS directly from HA
- **Run button** — trigger the job immediately on demand, independent of its schedule

Entity names come from the job's TrueNAS description, or from its command when no description
is set (otherwise `Cronjob <id>`). Only the first non-blank line is used, capped at 60
characters. The full description is available in the switch's `description` attribute.

> **Cron Jobs** is a monitored group (enabled by default). You can disable it under
> *Settings → Devices & Services → TrueNAS → Configure → Monitored groups*.
> On an existing install, add **Cron Jobs** once after upgrading.

## Dataset Snapshot
Create an **on-demand** ZFS snapshot of a dataset through the `dataset_snapshot` action
(target a dataset sensor) — taken immediately, independent of any periodic snapshot task.
The snapshot name is generated automatically in ISO datetime format with microseconds and
a `custom-` prefix.

![Snapshot UI](https://raw.githubusercontent.com/kayl-codes/homeassistant-truenas/master/docs/assets/images/ui/snapshot_ui.png)
![Snapshot YAML](https://raw.githubusercontent.com/kayl-codes/homeassistant-truenas/master/docs/assets/images/ui/snapshot_yaml.png)

## Stored Dataset Passphrases
Passphrases for encrypted datasets can be stored securely inside the HA config entry so
that `dataset_unlock` works without prompting for a passphrase every time.

**How to store a passphrase:**
Go to *Settings → Devices & Services → TrueNAS → Configure* and enter one or more
`DatasetName#Passphrase` pairs in the **Add/update dataset passphrases** field (one per
line). Example:

```
tank/encrypted#MySecret
tank/backup#AnotherSecret
```

- Stored passphrases survive HA restarts and integration reloads.
- The dataset name must match the full path as reported by TrueNAS (e.g. `tank/encrypted`).
- To remove a stored passphrase, call the `passphrase_remove` domain action with the
  dataset path — no need to re-open the config flow.
- Passphrases are stored in the HA `.storage` entry for this integration (encrypted at rest
  by HA's config-entry storage).

## Services
Control and monitor status and attributes for each TrueNAS service.
Service control is available through actions.

![Services](https://raw.githubusercontent.com/kayl-codes/homeassistant-truenas/master/docs/assets/images/ui/service_1.png)
![Services Control](https://raw.githubusercontent.com/kayl-codes/homeassistant-truenas/master/docs/assets/images/ui/service_2.png)

## Directory Services
Monitor the TrueNAS **Directory Services** connection (Active Directory, LDAP or IPA;
TrueNAS 25.04+ unified API). A connectivity binary sensor reports whether the directory
service is **healthy**, and a companion status sensor exposes the raw state
(`HEALTHY`, `FAULTED`, …). Domain, Kerberos realm, site, account-cache and DNS-update
settings are available as attributes.

The entity only appears when a directory service is actually configured and enabled,
so systems without AD/LDAP get no entity.

> **Directory Services** is a monitored group (enabled by default). You can disable it under
> *Settings → Devices & Services → TrueNAS → Configure → Monitored groups*.

## Certificates
Monitor **TrueNAS certificate expiry** and status. Each certificate is exposed as:
- **Expiration time sensor** — Timestamp when the certificate expires
- **Time until expiry sensor** — Days remaining until the certificate expires (switches to **years** automatically when 365+ days remain, so long-lived self-signed certificates are readable at a glance)
- **Expired status binary sensor** — Problem-class indicator when a certificate is already expired or no longer valid

Use these sensors in automations to send notifications before certificates expire, or to trigger renewal workflows.

## System Refresh
Force an immediate refresh of all TrueNAS data without waiting for the regular poll interval (default: 60 seconds).
Available through:
- **`system_refresh` action** — Target the System uptime sensor to trigger a refresh from an automation
- **Diagnostic "Refresh data" button** — One-tap refresh on the TrueNAS device page

Useful when you run an action (e.g., dataset lock/unlock, service restart) and need to capture the updated state immediately in an automation.

## Alerts
Dismiss and restore TrueNAS alerts, or list all active alerts with customizable properties.

The alerts sensor counts the active alerts. Its attributes cover all seven TrueNAS alert levels:
- `highest_level` — the most severe active level (e.g. `CRITICAL`), empty without active alerts
- `levels` — one level per alert, in the same order as `messages` and `uuids`
- counters `emergency`, `alert`, `critical`, `error`, `warning`, `notice`, `info` and `unknown`
  (an unrecognized level); together they add up to the sensor state

All alert actions are **domain-level services** (no target entity needed) and include an optional `config_entry` selector when multiple TrueNAS instances are configured.

**Available actions:**
- **`alert_list`** — List all active TrueNAS alerts with selectable properties (response shown in *Developer Tools → Actions* response panel)
  - Optional `config_entry` — Select which TrueNAS instance (defaults to the only/first instance if not specified)
  - Optional `properties` — Comma-separated list of properties to include (e.g., `uuid,formatted,level`), or `*` for all properties. Default: `uuid,formatted`
- **`alert_dismiss`** — Dismiss a TrueNAS alert by UUID
  - Optional `config_entry` — Select which TrueNAS instance
  - Required `uuid` — UUID of the alert (visible in `alert_list` response or as state attributes)
- **`alert_restore`** — Restore (un-dismiss) a previously dismissed TrueNAS alert by UUID
  - Optional `config_entry` — Select which TrueNAS instance
  - Required `uuid` — UUID of the alert

Example:
```yaml
# List all active alerts with all properties
action: truenas_ce.alert_list
data:
  properties: "*"
```

## Live Push Updates
Several core groups — **Alerts, Services, Pools, Cloudsync, Replication Tasks, Rsync Tasks,
Virtual Machines, Containers and Apps** — subscribe to TrueNAS's event stream on top of the
regular poll. A state change (an alert firing, a task finishing, a VM stopping, …) usually shows
up in Home Assistant within a second or two instead of waiting for the next poll interval.

Polling never stops — it keeps running unconditionally as a safety net, so nothing depends on the
push subscription actually working. A shared circuit breaker automatically drops a source back to
plain polling (with cooldown and retry) if its subscription turns out to be too noisy or drops
unexpectedly. No configuration is needed, and there's no user-visible change beyond faster updates
when it works.

App CPU/RAM/network/block-I/O statistics (see [Apps](#apps)) already worked this way before; this
extends the same mechanism to whole-object state across the groups above.

> **Snapshot Tasks** have no discrete TrueNAS subscribe target and remain poll-only — see
> [Known Limitations](#known-limitations).

## Diagnostics
Monitor overall system health and active alerts directly from the device page. The integration provides a dedicated diagnostic sensor that automatically detects any disk or pool issues.

![Diagnostics](https://raw.githubusercontent.com/kayl-codes/homeassistant-truenas/master/docs/assets/images/ui/diagnostics.png)

## Orphaned statistics
After an entity ID rename, the Home Assistant recorder can keep long-term statistics under the old
`sensor.…` ID. The integration looks for such leftovers of its own device (the `recorder`
integration must be loaded) and raises a **Repairs** issue, where you can delete them or ignore the
notice. The diagnostic button **Clean up orphaned statistics** deletes them on demand and is
available only while such leftovers exist. Deleting cannot be undone.

While [Spook](https://github.com/frenck/spook) is loaded, the integration does not raise this
Repairs issue, because Spook offers its own repair for it. The button keeps working.

## System Update
The **Update** entity of the TrueNAS system shows the installed version and the version TrueNAS
offers. Starting the update installs the latest available version, reports the live progress and
reboots TrueNAS afterwards.

The update dialog also shows the **release notes** of the pending version. They are read from the
official TrueNAS documentation (the `truenas/documentation` repository on GitHub) only when the
dialog is opened, and the entity links to the matching section of the version notes page. This
works for TrueNAS 25.10 and later. If the notes cannot be fetched or there is none for the
version (older releases, nightlies), the dialog shows "No update data available." and the reason
is written to the log. Home Assistant needs internet access for this: without it, no additional
information about the update can be retrieved.

## Reboot and Shutdown
Reboot or shut down a TrueNAS system.
Power control is available through actions.
Target system uptime sensor.

![image](https://user-images.githubusercontent.com/36953052/221521930-f8f789e6-deec-4cc2-b11e-740caa056e44.png)

## Actions
All actions are prefixed with `truenas_ce.` and **target a specific entity** (the one whose
TrueNAS object they act on). Each action has a name and description in
*Developer Tools → Actions*.

| Action | Target entity | What it does |
| --- | --- | --- |
| `vm_start` · `vm_stop` · `vm_restart` | VM binary sensor | Start / stop / restart a virtual machine (`vm_start` has an optional `overcommit` field; `vm_stop` has an optional `force` field, default `false` for a graceful ACPI shutdown) |
| `container_start` · `container_stop` · `container_restart` | Container binary sensor | Start / stop / restart a container (Incus instance) |
| `app_start` · `app_stop` | App binary sensor | Start / stop an app |
| `service_start` · `service_stop` · `service_restart` · `service_reload` | Service binary sensor | Control a TrueNAS service |
| `cloudsync_run` · `cloudsync_abort` | Cloudsync sensor | Start / abort a cloudsync job |
| `replication_run` | Replication sensor | Start a replication task on demand |
| `rsync_run` | Rsync task sensor | Start an rsync task on demand |
| `snapshottask_run` | Snapshot task sensor | Run a periodic snapshot task now |
| `dataset_snapshot` | Dataset sensor | Create an immediate `custom-<timestamp>` snapshot of a dataset |
| `dataset_lock` | Dataset sensor | Lock an encrypted dataset |
| `dataset_unlock` | Dataset sensor | Unlock an encrypted dataset (uses stored passphrase if available, otherwise requires a `passphrase` field) |
| `passphrase_remove` | *(domain-level)* | Remove a stored passphrase by its dataset path (no target entity needed) |
| `system_reboot` · `system_shutdown` | Uptime sensor | Reboot / shut down the TrueNAS system |
| `system_refresh` | Uptime sensor | Force an immediate re-poll so automations can act on current data without waiting for the next poll |

Example:
```yaml
action: truenas_ce.dataset_snapshot
target:
  entity_id: sensor.truenas_<host>_<dataset>
```

> **Run buttons:** snapshot, rsync, replication and cloudsync tasks also expose a one-tap
> **Run** button on their device page, so you can trigger them without calling an action.
>
> **Refresh data button:** the TrueNAS device also has a diagnostic **Refresh data** button
> that triggers `system_refresh` (an immediate re-poll) with one tap, no action call needed.

# Install using HACS or the Home Assistant Marketplace (recommended)

<!-- ha-marketplace:exclude-start -->

[![Open your Home Assistant instance and open this repository inside the Home Assistant Community Store.](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=kayl-codes&repository=homeassistant-truenas&category=integration)

**Home Assistant 2026.10 and older (HACS):**

1. Click the **My Home Assistant** button above — it opens HACS on your own instance directly on this
   repository. (TrueNAS CE is part of the official HACS default store, so you can also just open
   **HACS → search for "TrueNAS CE"** instead.)
2. Click **Download** to install the integration.

**Home Assistant 2026.11 and newer:** HACS is built into Home Assistant as the **Marketplace**, and the separate HACS installer is no longer available. Open the Marketplace, search for **TrueNAS CE** and install it from there.
<!-- ha-marketplace:exclude-end -->

After installing, on every Home Assistant version:

1. Restart Home Assistant (full restart, not quick reload).
2. Navigate to **Settings → Devices & services → Add Integration** and search for **TrueNAS CE**.


Minimum requirements:
* TrueNAS 25.04 or later (tested with 25.10.7 and 26.0)
* Home Assistant 2025.8.0

## Using TrueNAS development branch
If you are using development branch for TrueNAS, some features may stop working.

## Setup integration
1. Create an API key for Home Assistant on your TrueNAS system.

![Setup step 1](https://raw.githubusercontent.com/kayl-codes/homeassistant-truenas/master/docs/assets/images/ui/setup_1.png)
![Setup step 2](https://raw.githubusercontent.com/kayl-codes/homeassistant-truenas/master/docs/assets/images/ui/setup_2.png)
![Setup step 3](https://raw.githubusercontent.com/kayl-codes/homeassistant-truenas/master/docs/assets/images/ui/setup_3.png)

> **⚠️ Required permissions.** On TrueNAS 25.04+ an API key is [tied to a user account](https://www.truenas.com/docs/scale/toptoolbar/managingapikeys/) and inherits that user's privileges, so the integration can only do what the user's role allows. This integration needs **administrative** access: besides reading system/pool/dataset/app data it also performs control actions (reboot/shutdown, start/stop VMs, apps and services, run tasks), which require write privileges across the API. The key's user therefore needs **TrueNAS Access** enabled with the **Full Admin** role (`FULL_ADMIN` grants unrestricted access to every API method). A key whose user has TrueNAS Access disabled, or only a restricted role, will fail to log in **even though the key itself is valid** (this is the usual cause of a *"Login failed, invalid API key"* error with a brand-new key). If you want to scope the key down instead, the [Role-Based Access Control reference](https://api.truenas.com/v25.10/rbac.html) — in particular its *Predefined Group Roles* table — documents exactly what each role can do. The screenshot below shows a dedicated `HomeAssistant` user with Full Admin access.
>
> **Monitoring only with a read-only key.** Users report that a key whose user has the **Read-only Admin** role (`READONLY_ADMIN`) works for the sensors; control actions (buttons, switches, actions) then fail. The **SMB connections** sensor is the exception: on TrueNAS 25.10 `smb.status` is a private method that only a Full Admin may call, so with a read-only key the sensor gets no data and stays unavailable. After the first refused call the integration stops asking until the next reload or restart. To skip even that one call, disable the **SMB connections** sensor in Home Assistant; while it is disabled, the integration does not call `smb.status` at all.

![Setup step 4 – required user access](https://raw.githubusercontent.com/kayl-codes/homeassistant-truenas/master/docs/assets/images/ui/setup_4.png)

2. Setup this integration for your TrueNAS device in Home Assistant via `Configuration -> Integrations -> Add -> TrueNAS`.
You can add this integration several times for different devices.
A TrueNAS on your local network is usually discovered automatically (zeroconf); Home Assistant
then offers it under *Settings → Devices & Services → Discovered*. The host is already filled in,
so you only need to enter the API key. A TrueNAS that is already set up is not offered again
when it announces itself under its configured host or one of that host's addresses. While its
entry is loaded and connected, this also covers the other addresses the TrueNAS reports (for
example its IPv6 address).
When you add the integration manually, the host field is pre-filled with a best guess; the guess
takes at most 3 seconds and falls back to `truenas.local`, so the form opens quickly even with a
slow DNS server.

NOTES:
- If you dont see "TrueNAS" integration, clear your browser cache.

![Add Integration](https://raw.githubusercontent.com/kayl-codes/homeassistant-truenas/master/docs/assets/images/ui/setup_integration.png)
* "Name of the integration" - Friendly name for this router
* "Host" - The TrueNAS hostname or IP address. Best is a bare host such as `192.168.100.100` (a non-standard port may be appended with a colon, e.g. `192.168.100.100:8888`). If you paste a full URL, any scheme (`https://`) and path are stripped automatically. A user name in front of the host (`user@nas`) or a space inside it is not accepted.
* "API key" - TrueNAS API key for Home Assistant (see the required permissions note above)
* "Username" - The TrueNAS user that owns the API key (listed next to the key under *Credentials → API Keys*). Optional: when left blank, the integration looks the user up from the key and stores it, so it logs in with TrueNAS's `auth.login_ex` method from then on. TrueNAS 27 is planned to drop the older `auth.login_with_api_key` login this lookup relies on, so enter the username if your TrueNAS no longer accepts the blank form. Existing entries pick the username up on their own at the next connection. If the lookup fails, a notice under **Settings → Repairs** asks you to enter the name via *Reconfigure*; it disappears once the username is known.
* "Data size unit" - Choose how storage sizes are displayed. You can select between **GB** (Gigabytes, base 1000) and **GiB** (Gibibytes, base 1024). This will automatically adjust all dataset, pool, and memory sensors.

### Remote access, reverse proxies & Cloudflare

The integration talks to TrueNAS over its modern JSON-RPC 2.0 **WebSocket** API (`wss://<host>/api/current`), which has a few consequences for how you can reach TrueNAS:

* **Use the local IP (or local DNS name) — this works best and is recommended.** Home Assistant and TrueNAS usually sit on the same network, so a local address keeps the traffic entirely local: it does *not* leave to the internet and come back in through a proxy/CDN, which means lower latency, no external dependency and nothing for an auth gateway to intercept. A **VPN** (e.g. WireGuard/Tailscale) achieves the same when HA runs off-site. Of the two, a **plain IP address is the safest choice**, because it removes name resolution from the equation — intermittent DNS/hostname-lookup failures do happen and have been observed in the HA log, and an IP simply cannot hit them.
* **A plain reverse proxy works** (TLS termination only, no authentication) as long as it forwards the WebSocket upgrade and the `/api/current` path untouched. Use a certificate valid for the hostname and keep **Verify SSL certificate** enabled.
* **An authentication gateway in front of TrueNAS does _not_ work** — for example **Cloudflare Access / Zero Trust**, Authelia, or HTTP basic-auth. These intercept the WebSocket handshake and redirect it to a login page (HTTP 302) or reject it (401/403) *before it ever reaches TrueNAS*, so the API key never gets a chance to authenticate. A headless integration cannot complete an interactive SSO login, so this is a hard limitation, not a bug. The integration detects this and reports it clearly instead of a generic error.
  * If you must reach TrueNAS through such a gateway, add a **bypass / service-token policy for the `/api/current` endpoint** so that path skips the interactive login — or simply use the LAN/VPN address instead.

## Reauthentication

If the stored API key stops working (revoked, deleted, or its user's account is disabled on
TrueNAS), Home Assistant raises a **Repairs** issue instead of silently leaving every entity
"unavailable". Open **Settings → Devices & Services** (or **Settings → Repairs**), click the
TrueNAS notification and enter a new API key (and, if asked, the username that owns it) — the
integration reconnects immediately and existing entities, history and statistics are preserved.
No need to remove and re-add the integration.

## Entity Availability

As of 2.11.0, entities also go `unavailable` when TrueNAS silently keeps serving stale data
instead of outright failing a request — previously invisible from Home Assistant's side. This
applies to Pools, Datasets, Directory Services, Alerts, SMB, UPS, Scrub, Network Interfaces,
Services, Virtual Machines and System Info. App-stats entities become unavailable separately, when
their `app.stats` event subscription cannot be established or re-established. This is in addition
to (not a replacement for) the pre-existing behavior of going unavailable when a background job
outright fails. No action is needed — this makes an existing "stuck on last-known-good value"
failure mode visible instead of introducing a new one.

### A NAS that is not always on
If your TrueNAS is only powered up when needed (for example for a nightly backup run), the
integration reconnects as soon as the NAS announces itself on the network (since 2.13.0). If
Home Assistant cannot see those announcements, for example across VLANs, a small automation does
the same. Both are explained, with ready-to-use automations, in the wiki:
[A NAS That Is Not Always On](https://github.com/kayl-codes/homeassistant-truenas/wiki/On-Demand-NAS).

## Options

After setup you can fine-tune the integration via **Settings → Devices & Services → TrueNAS → Configure**. Saving the options reloads the integration so changes take effect immediately.

* **Poll interval** - How often TrueNAS is queried: `5`, `10`, `30`, `60` (default), `120` or `300` seconds. Lower values give near-live network throughput; higher values reduce load on TrueNAS. Interface RX/TX is averaged over the selected interval.
* **Data size unit** - `GB` (base 1000) or `GiB` (base 1024); applied to all dataset, pool and memory sensors. A unit you choose for a single sensor under *Settings → Entities* is kept and not overwritten by this option, with two exceptions: a choice made before the integration first records its ownership of the sensor is overwritten once, and a choice that equals the automatic unit cannot be told apart from the automatic setting and is changed along with it.
* **Behaviour**
  * *Skip disabled cronjobs* - hide cronjobs that are disabled in TrueNAS (on by default).
  * *Hide RX/TX sensors for disconnected NICs* - when enabled, traffic sensors are only created for connected interfaces; when disabled (default), every interface gets RX/TX sensors.
* **Monitored groups** - Enable or disable whole sensor groups: **UPS**, **Virtual Machines**, **Containers**, **Cloudsync**, **Replication**, **Rsync Tasks**, **Snapshot Tasks**, **Datasets** and **Directory Services**. Disabling a group skips its API query entirely (saving resources) and removes its entities and device from Home Assistant on the next reload. Core groups (system, network, pools, disks, apps, services, alerts) are always monitored.
* **App watchdog** - Two app lists: apps to only report when they stop (all apps by default) and apps to start again automatically (none by default). An app can be in one list at most. You can also pick the mobile notify services that receive the push. See [App watchdog](#app-watchdog).
* **Delete app upgrade snapshots after (days)** - Off (`0`) by default. When set to a number of days, the integration deletes the `ix-app-upgrade-*` snapshots that TrueNAS creates when you update an app with the **Backup** switch turned on, once they are older than that. The check runs once every 24 hours while Home Assistant is running, and again right after a restart, a reload or saving the options. Only snapshots whose name after the `@` starts with `ix-app-upgrade-` are touched (a snapshot you created yourself with that prefix is deleted too); snapshots with a hold are skipped. Each deletion is logged at info level. At most 20 snapshots are deleted per run, and no further deletion is started once the run (listing included) has taken 30 seconds (the first one of a run always is), the connection is lost or this option is changed, so a large backlog is worked off hourly. If TrueNAS cannot list the snapshots (for example because the API key's user lacks snapshot roles), one warning is logged and the check is retried hourly. A snapshot that cannot be deleted is logged as a warning and retried on the next full run. Deleted snapshots cannot be restored, so choose a period that leaves you enough time to notice a broken upgrade.

## Known Limitations

* **Authentication gateways in front of TrueNAS are not supported.** Cloudflare Access, Authelia,
  HTTP basic auth and similar SSO/auth proxies intercept the WebSocket handshake before it reaches
  TrueNAS, so the API key never gets a chance to authenticate. See
  [Remote access, reverse proxies & Cloudflare](#remote-access-reverse-proxies--cloudflare) for
  supported alternatives (local IP/VPN, or a plain TLS-terminating reverse proxy).
* **TrueNAS development/nightly builds are not officially supported.** The integration is tested
  against stable TrueNAS releases (currently 25.04–25.10.7); features may break without notice on a
  development branch. **As of 2.10.0, TrueNAS 26 is fully supported** — ahead of a stable 26.0
  release, verified live against both a 26.0.0 beta build and 25.10.7. This covers the `container.*`
  API (replacing the removed Incus `virt.*` API), `service.control` (replacing the removed
  `service.start`/`stop`/`restart`/`reload` methods), and further hardening in the underlying
  `aiotruenas` library (1.5.0+) around container attribute normalization and version-string parsing.
* **Run buttons don't show a "running" spinner state.** The Cron Job, Pool Scrub and Snapshot Task
  **Run** buttons trigger their action immediately, but a Home Assistant `ButtonEntity` has no
  persistent "active" state of its own — this is a standard HA UX limitation, not a bug. The
  sensors show the change right away: the **Scrub state** sensor reads the pool again
  after every scrub button press and shows the real TrueNAS state, while the Snapshot Task sensor
  shows an optimistic `RUNNING` state that re-syncs to TrueNAS on the next poll. Cron Jobs have no
  state sensor.
* **A background job that starts and finishes between two polls may only be sampled in its final
  state.** Since v2.8.0, VM/Container restarts and Replication/Rsync task runs are also pushed via
  TrueNAS event subscriptions (see [Live Push Updates](#live-push-updates)) and usually caught live,
  so this mainly still applies to **Snapshot Tasks** running on a *TrueNAS schedule* — TrueNAS has
  no discrete subscribe target for them, so they remain poll-only and a transient "running" state
  can be missed if it starts and ends inside one poll interval. The persistent end state always
  matches TrueNAS's own WebUI; only interim progress can be missed if it's fast enough. Lowering the
  poll interval (see [Options](#options)) reduces the chance of missing it.
* **A scrub action's job is followed for at most 10 seconds.** A job still running after that counts
  as accepted, and a later failure of that job is not reported. On TrueNAS 27.0.1 the scrub jobs
  finished within seconds; how long `pool.scrub.scrub` jobs run on TrueNAS 25.x and 26.x is not yet
  verified, and on large pools on mechanical disks they can take longer than 10 seconds.
* **The on-demand pool-scrub button has no threshold guard.** Pressing it starts a scrub immediately
  regardless of how recently the pool was last scrubbed — TrueNAS's own scheduled-scrub frequency
  setting is not checked. Use it deliberately, not as a substitute for a properly scheduled scrub.
  On TrueNAS 27 and later the button sends a threshold of 0 for the same reason: TrueNAS would
  otherwise skip the scrub when the last one is newer than 35 days.
* **Container action targets aren't scoped to containers only.** `container_start` /
  `container_stop` / `container_restart` target any `binary_sensor` entity from this integration (a
  Home Assistant action-target limitation — actions can only scope by domain, not by a custom
  sub-type), so VMs, apps, pool-health and network-link sensors also show up as pickable targets in
  the UI even though only container sensors are actually supported. Picking a non-container target
  fails at call time with a clear error.
* **A UPS can have all its entities go `unavailable` together if a single netdata graph gets
  permanently stuck failing after once succeeding** (e.g. a UPS/NUT driver that never reports one
  particular metric). `aiotruenas` folds per-graph UPS staleness into the same signal the
  [Entity Availability](#entity-availability) detection relies on, so this is a known, accepted
  side effect rather than a bug.

## Removing the integration

To completely remove the integration from Home Assistant:

1. Go to **Settings → Devices & Services → TrueNAS**, open the entry menu (⋮) and select **Delete**. This removes the config entry together with all its devices and entities (including any stored dataset passphrases).
2. To also remove the code, open the **Marketplace** (**HACS** on Home Assistant 2026.10 and older), search for **TrueNAS CE**, open its menu (⋮) and select **Remove**, then restart Home Assistant.
3. Optionally revoke the API key that was created for the integration in the TrueNAS UI (**Credentials → Users → API Keys**), since it is no longer needed.

Long-term statistics recorded for the sensors stay in Home Assistant's recorder: the recorder purge settings only trim the state history and the short-term statistics, never the long-term ones. After the entities are gone these statistics are orphaned. If you do not want to keep them, delete them under **Developer tools → Statistics**.

# Development

## Translation
Translations live directly in this repository under [`custom_components/truenas_ce/translations/`](custom_components/truenas_ce/translations/), with `en.json` (mirrored from `strings.json`) as the source language. Currently shipped: English, German, Spanish, Russian, Slovak and Brazilian Portuguese.

> **Note:** The Lokalise project referenced by the upstream integration is **not wired up for this fork**, so translations are currently maintained by hand in this repository rather than synced through Lokalise.

To fix or improve a translation, edit the matching `<lang>.json` next to `en.json` (keep it in key-parity with `en.json`) and open a pull request. To request a language that is not listed yet, please [open a feature request](https://github.com/kayl-codes/homeassistant-truenas/issues/new?labels=enhancement&title=%5BTranslation%5D%20Add%20new%20language).

## Enabling debug
To enable debug for TrueNAS integration, add following to your configuration.yaml:
```
logger:
  default: info
  logs:
    custom_components.truenas_ce: debug
```


## 🤝 Contributing
Pull Requests are highly welcome! If you find bugs or have feature requests, please create an issue in the GitHub repository.


## ❤️ Support
This integration is actively maintained and updated in my spare time.

If it has helped you, consider supporting ongoing development, bug fixes, compatibility updates, and future enhancements:

- ❤️ GitHub Sponsors: https://github.com/sponsors/kayl-codes
- ☕ Buy Me a Coffee: https://buymeacoffee.com/kayl74

Every contribution is greatly appreciated. Thank you for your support!
