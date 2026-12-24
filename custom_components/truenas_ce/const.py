"""Constants used by the TrueNAS integration."""

import voluptuous as vol
from homeassistant.const import Platform
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.typing import VolDictType

PLATFORMS = [
    Platform.SENSOR,
    Platform.BINARY_SENSOR,
    Platform.BUTTON,
    Platform.UPDATE,
    Platform.SWITCH,
]

DOMAIN = "truenas_ce"
# Domain of the original (pre-rename) integration. While DOMAIN equals
# LEGACY_DOMAIN the Community-Edition migration is inert; once DOMAIN is renamed
# to "truenas_ce" the migration adopts the entities/history left behind by the
# old "truenas" integration. See migration.py.
LEGACY_DOMAIN = "truenas"
DEFAULT_NAME = "root"
ATTRIBUTION = "Data provided by TrueNAS CE integration"

# Dispatcher signal used to (re)discover entities on each coordinator refresh.
# Namespaced to avoid colliding with another integration's dispatcher signal
# (dispatcher signals share a single hass-wide namespace).
SIGNAL_UPDATE_SENSORS = f"{DOMAIN}_update_sensors"

# TrueNAS interface link states (from interface.query -> state/link_state).
LINK_STATE_DOWN = "LINK_STATE_DOWN"

DEFAULT_HOST = "truenas.local"

# Default per-query timeout in seconds
QUERY_TIMEOUT: float = 30.0

# Error constants
# TrueNAS job states in which an app upgrade job is still active.
APP_UPDATE_JOB_ACTIVE_STATES: frozenset[str] = frozenset({"WAITING", "RUNNING"})
# How often the app update entity polls its upgrade job while installing (s).
APP_UPDATE_JOB_POLL_INTERVAL = 2
# Give up on entity-side job tracking after this long; the coordinator's
# regular poll keeps mirroring the job state afterwards.
APP_UPDATE_JOB_TIMEOUT = 30 * 60
# Stop the background watch for a late upgrade outcome after this long (s);
# the coordinator keeps mirroring the job and still logs a failure.
APP_UPDATE_LATE_WATCH_TIMEOUT = 24 * 60 * 60
# Wait this long for an app start/stop job before reporting it as unknown (s).
APP_ACTION_JOB_TIMEOUT = 5 * 60
# Pauses before an app that would not start after a failed upgrade is started
# again (s): four attempts, 15 minutes apart, then the user has to step in.
APP_RESTART_RETRY_DELAYS: tuple[int, ...] = (15 * 60,) * 4
# App states in which the app switch is on: there is nothing left to start.
APP_ON_STATES: frozenset[str] = frozenset({"RUNNING", "DEPLOYING"})
# App states in which there is nothing left to stop. A crashed app is in neither
# set, so it shows as off and can still be both started and stopped.
APP_OFF_STATES: frozenset[str] = frozenset({"STOPPED", "STOPPING"})

# App watchdog: an app is either only reported when it stops, or started again.
CONF_WATCHDOG_MONITOR_APPS = "watchdog_monitor_apps"
CONF_WATCHDOG_AUTO_START_APPS = "watchdog_auto_start_apps"
CONF_WATCHDOG_NOTIFY = "watchdog_notify"
# Auto-start attempts in a row before giving up, and the pause between them.
WATCHDOG_MAX_STARTS = 3
WATCHDOG_RETRY_INTERVAL_SEC = 60
# An app that stops again within this time after a start did not hold.
WATCHDOG_RESTOP_WINDOW_SEC = 600
# No auto start within this time after setup: TrueNAS may still start its apps.
WATCHDOG_BOOT_GRACE_SEC = 300
WATCHDOG_START_ACTION_PREFIX = "TRUENAS_START_APP_"
# A push that fails is sent again on later polls, this many times in all.
WATCHDOG_PUSH_MAX_ATTEMPTS = 3
ISSUE_APP_STOPPED = "app_stopped"
ISSUE_APP_START_FAILED = "app_start_failed"

ERR_CERT_VERIFY_FAILED = "certificate_verify_failed"
ERR_HTTP_USED = "http_used"
ERR_TLS_NOT_SUPPORTED = "tlsv1_not_supported"
ERR_WS_NOT_SUPPORTED = "websocket_not_supported"
ERR_UNKNOWN_HOSTNAME = "unknown_hostname"
ERR_CONNECTION_REFUSED = "connection_refused"
ERR_INVALID_HOSTNAME = "invalid_hostname"
ERR_HANDSHAKE_TIMEOUT = "handshake_timeout"
ERR_INVALID_KEY = "invalid_key"
ERR_API_KEY_REQUIRED = "api_key_required"
ERR_PROXY_INTERCEPTED = "proxy_intercepted"
ERR_API_NOT_FOUND = "api_not_found"
ERR_TIMEOUT = "timeout"
ERR_MALFORMED_RESULT = "malformed_result"
ERR_LOST_LOGIN = "connection_lost_mid_login"
ERR_LOST_QUERY = "connection_lost_mid_query"
ERR_PERMISSION_DENIED = "permission_denied"
ERR_UNKNOWN = "unknown_error"

# need for ha ip dns validation, to avoid false positives
KNOWN_DOMAINS = [
    "fritz.box",
    "local",
    "lan",
    "home",
    "speedport.ip",
    "tplinkwifi.net",
    "home.arpa",
    "mshome.net",
    "internal",
]

DEFAULT_DEVICE_NAME = "TrueNAS"
DEFAULT_SSL_VERIFY = False
DEFAULT_CRONJOB_SKIP_DISABLED = True
DEFAULT_DATA_UNIT = "GiB"
ALLOWED_DATA_UNITS = ["GB", "GiB"]

TO_REDACT = {
    "password",
    "passphrase",
    "encryption_password",
    "encryption_salt",
    "host",
    "api_key",
    "username",
    "serial",
    "system_serial",
    "ip4_addr",
    "ip6_addr",
    "account",
    "key",
    "certificate",
    "privatekey",
    "dataset_passphrases",
    # Cloud credential providers (cloudsync.query ``credentials/provider``)
    # and keychain SSH key pairs (replication/rsync ``ssh_credentials``), per
    # the TrueNAS 25.10 API schema. Raw query/event payloads carrying them
    # reach the api.py debug log.
    "access_key_id",
    "secret_access_key",
    "client_secret",
    "token",
    # OAuth providers nest these inside the ``token`` JSON string today;
    # listed in case a provider or a later schema exposes them as keys.
    "access_token",
    "refresh_token",
    "auth_token",
    "pass",
    "service_account_credentials",
    "application_credential_secret",
    "private_key",
    "encryption_key",
    # Free-text shell code (cloudsync.query ``pre_script``/``post_script``,
    # cronjob.query ``command``) often embeds credentials; never displayed,
    # so mask it whole in raw payload debug logs.
    "pre_script",
    "post_script",
    "command",
}

# Config-entry data key for the per-dataset stored passphrases dict.
CONF_DATASET_PASSPHRASES = "dataset_passphrases"  # nosec B105 # NOSONAR

SERVICE_CLOUDSYNC_RUN = "cloudsync_run"
SCHEMA_SERVICE_CLOUDSYNC_RUN: VolDictType = {}

SERVICE_CLOUDSYNC_ABORT = "cloudsync_abort"
SCHEMA_SERVICE_CLOUDSYNC_ABORT: VolDictType = {}

SERVICE_RSYNC_RUN = "rsync_run"
SCHEMA_SERVICE_RSYNC_RUN: VolDictType = {}

SERVICE_REPLICATION_RUN = "replication_run"
SCHEMA_SERVICE_REPLICATION_RUN: VolDictType = {}

SERVICE_DATASET_SNAPSHOT = "dataset_snapshot"
SCHEMA_SERVICE_DATASET_SNAPSHOT: VolDictType = {}

SERVICE_DATASET_LOCK = "dataset_lock"
SERVICE_DATASET_UNLOCK = "dataset_unlock"
# B105 false positive: this is the service *field name*, not a hardcoded secret.
SERVICE_DATASET_UNLOCK_PASSPHRASE = "passphrase"  # nosec B105
SERVICE_DATASET_LOCK_FORCE_UMOUNT = "force_umount"
SERVICE_DATASET_UNLOCK_RECURSIVE = "recursive"
SERVICE_DATASET_UNLOCK_FORCE = "force"
SCHEMA_SERVICE_DATASET_LOCK = {
    vol.Required(SERVICE_DATASET_LOCK_FORCE_UMOUNT, default=False): cv.boolean,
}
SCHEMA_SERVICE_DATASET_UNLOCK = {
    vol.Optional(SERVICE_DATASET_UNLOCK_PASSPHRASE): cv.string,
    vol.Required(SERVICE_DATASET_UNLOCK_RECURSIVE, default=False): cv.boolean,
    vol.Required(SERVICE_DATASET_UNLOCK_FORCE, default=False): cv.boolean,
}

# Shared field name used in service call.data to select a specific config entry.
SERVICE_CONFIG_ENTRY = "config_entry"

# B105/S2068 false positive: these are service *name* strings, not hardcoded secrets.
SERVICE_PASSPHRASE_SET = "passphrase_set"  # nosec B105 # NOSONAR
SERVICE_PASSPHRASE_REMOVE = "passphrase_remove"  # nosec B105 # NOSONAR
SERVICE_PASSPHRASE_DATASET_PATH = "dataset_path"  # nosec B105 # NOSONAR
SCHEMA_SERVICE_PASSPHRASE_SET = {
    vol.Required(SERVICE_DATASET_UNLOCK_PASSPHRASE): cv.string,
}
SCHEMA_SERVICE_PASSPHRASE_REMOVE = vol.Schema(
    {
        vol.Optional(SERVICE_CONFIG_ENTRY): cv.string,
        vol.Required(SERVICE_PASSPHRASE_DATASET_PATH): cv.string,
    }
)
SERVICE_PASSPHRASE_LIST = "passphrase_list"  # nosec B105 # NOSONAR
SCHEMA_SERVICE_PASSPHRASE_LIST = vol.Schema(
    {
        vol.Optional(SERVICE_CONFIG_ENTRY): cv.string,
    }
)

SERVICE_SNAPSHOTTASK_RUN = "snapshottask_run"
SCHEMA_SERVICE_SNAPSHOTTASK_RUN: VolDictType = {}

# JSON-RPC methods for on-demand "run" triggers, shared by the run buttons
# (button_types.py) and the *_run sensor actions (sensor.py) so the method name
# is defined once.
API_CLOUDSYNC_SYNC = "cloudsync.sync"
API_CRONJOB_RUN = "cronjob.run"
API_RSYNCTASK_RUN = "rsynctask.run"
API_REPLICATION_RUN = "replication.run"
API_SNAPSHOTTASK_RUN = "pool.snapshottask.run"
API_POOL_SCRUB_SCRUB = "pool.scrub.scrub"
# TrueNAS 27 deprecated pool.scrub.scrub; zpool.scrub.run replaces it (#268).
API_ZPOOL_SCRUB_RUN = "zpool.scrub.run"
# pool.scrub.scrub actions; resuming a paused scrub is START again.
SCRUB_ACTION_START = "START"
SCRUB_ACTION_PAUSE = "PAUSE"
SCRUB_ACTION_STOP = "STOP"
# zpool.scrub.run has no STOP; it cancels the scrub instead.
SCRUB_ACTION_CANCEL = "CANCEL"
# Seconds a scrub button waits for the job of its action. zpool.scrub.run jobs
# end within seconds; a job still active after that is accepted, not an error.
SCRUB_JOB_TIMEOUT = 10
# Scan functions as reported in pool.query's scan.function.
SCAN_FUNCTION_RESILVER = "RESILVER"
SCAN_FUNCTION_SCRUB = "SCRUB"
# Pool scan states as reported in pool.query's scan.state.
SCRUB_STATE_SCANNING = "SCANNING"
SCRUB_STATE_FINISHED = "FINISHED"
SCRUB_STATE_CANCELED = "CANCELED"
# Not a TrueNAS state: TrueNAS keeps a paused scrub at SCANNING and only sets
# scan.pause, so the integration derives PAUSED from the two.
SCRUB_STATE_PAUSED = "PAUSED"

SERVICE_SYSTEM_REBOOT = "system_reboot"
SCHEMA_SERVICE_SYSTEM_REBOOT: VolDictType = {}

SERVICE_SYSTEM_SHUTDOWN = "system_shutdown"
SCHEMA_SERVICE_SYSTEM_SHUTDOWN: VolDictType = {}

SERVICE_SYSTEM_REFRESH = "system_refresh"
SCHEMA_SERVICE_SYSTEM_REFRESH: VolDictType = {}

SERVICE_ALERT_DISMISS = "alert_dismiss"
SERVICE_ALERT_RESTORE = "alert_restore"
SERVICE_ALERT_LIST = "alert_list"
SERVICE_ALERT_UUID = "uuid"
SERVICE_ALERT_CONFIG_ENTRY = "config_entry"
SERVICE_ALERT_PROPERTIES = "properties"
DEFAULT_ALERT_PROPERTIES = "uuid,formatted"
SCHEMA_SERVICE_ALERT_DISMISS = vol.Schema(
    {
        vol.Optional(SERVICE_ALERT_CONFIG_ENTRY): cv.string,
        vol.Required(SERVICE_ALERT_UUID): cv.string,
    }
)
SCHEMA_SERVICE_ALERT_RESTORE = vol.Schema(
    {
        vol.Optional(SERVICE_ALERT_CONFIG_ENTRY): cv.string,
        vol.Required(SERVICE_ALERT_UUID): cv.string,
    }
)
SCHEMA_SERVICE_ALERT_LIST = vol.Schema(
    {
        vol.Optional(SERVICE_ALERT_CONFIG_ENTRY): cv.string,
        vol.Optional(
            SERVICE_ALERT_PROPERTIES, default=DEFAULT_ALERT_PROPERTIES
        ): cv.string,
    }
)

CONF_CRONJOB_SKIP_DISABLED = "cronjob_skip_disabled"
CONF_DATA_UNIT = "data_unit"

# Stable per-installation identifier (``system.global.id``, a 128-bit UUID),
# recorded on every successful connection test. Lets a later zeroconf
# rediscovery of the same physical box under a new IP be told apart from an
# unrelated device, without needing any pre-authentication probe for it.
CONF_SYSTEM_ID = "system_id"

# Orphaned long-term statistics cleanup (Repairs issue + diagnostic button).
CONF_STATISTICS_CLEANUP_IGNORED = "statistics_cleanup_ignored"
ISSUE_STATISTICS_ORPHANED = "statistics_orphaned"
BUTTON_STATISTICS_CLEANUP = "statistics_cleanup"
# Spook (frenck/spook) offers the same orphaned-statistics repair. While it is
# loaded, the integration's own Repairs issue stays silent so the user sees one.
SPOOK_DOMAIN = "spook"

# Diagnostic button that forces an immediate coordinator re-poll (same effect as
# the system_refresh action), so the data can be refreshed on demand from the UI.
BUTTON_SYSTEM_REFRESH = "system_refresh"

# Community-Edition migration rollback. A diagnostic button (safe: it only opens a
# Repairs confirm dialog, it never rolls back directly) raises a fixable Repairs
# issue on demand — the issue is NOT shown automatically after the migration.
# Dismissing it just closes it; pressing the button again re-raises it.
BUTTON_MIGRATION_ROLLBACK = "migration_rollback"
ISSUE_MIGRATION_ROLLBACK = "migration_rollback_available"
# Raised if the fire-and-forget rollback task (see repairs.py) fails after the
# issue above was already dismissed, so the failure stays visible in Repairs.
ISSUE_MIGRATION_ROLLBACK_FAILED = "migration_rollback_failed"
# Raised automatically while the disabled legacy entry outlives the old
# integration's files (uninstalled in HACS only, #201); its fix flow removes it.
ISSUE_LEGACY_ENTRY_ORPHANED = "legacy_entry_orphaned"

# Raised while the entry has no username because the login could not look up
# the API key's owner; cleared by the first login that has one.
ISSUE_USERNAME_UNKNOWN = "username_unknown"

# Community-Edition migration state, persisted on the (new) config entry's data.
# MIGRATION_DONE is the idempotency flag; MIGRATION_RECORDS holds the reverse map
# (unique_id -> old entity_id + registry overrides) so the adoption can be rolled
# back; MIGRATION_LEGACY_ENTRY_ID/_CONFIG remember the disabled legacy entry and
# a snapshot of its data+options for a clean rollback; MIGRATION_BACKUP_KEY is the
# .storage key of the standalone safety snapshot. See migration.py.
MIGRATION_DONE = "ce_migration_done"
MIGRATION_RECORDS = "ce_migration_records"
MIGRATION_LEGACY_ENTRY_ID = "ce_migration_legacy_entry_id"
MIGRATION_LEGACY_CONFIG = "ce_migration_legacy_config"
MIGRATION_BACKUP_KEY = "ce_migration_backup_key"

# Options-Flow
CONF_POLL_INTERVAL = "poll_interval"
DEFAULT_POLL_INTERVAL = 60
ALLOWED_POLL_INTERVALS = ["5", "10", "30", "60", "120", "300"]

# Optional clean-up of the ZFS snapshots that app.upgrade creates when the update
# dialog's Backup switch is on (snapshot_hostpaths). TrueNAS names them
# "<dataset>@ix-app-upgrade-<app>-<old version>" and, as far as observed, never
# removes them itself. 0 = off (the default): deleting a snapshot cannot be undone.
CONF_SNAPSHOT_RETENTION_DAYS = "app_snapshot_retention_days"
DEFAULT_SNAPSHOT_RETENTION_DAYS = 0
MAX_SNAPSHOT_RETENTION_DAYS = 365
APP_UPGRADE_SNAPSHOT_PREFIX = "ix-app-upgrade-"

CONF_BEHAVIORS = "behaviors"
BEHAVIOR_SKIP_DISABLED_CRONJOBS = "skip_disabled_cronjobs"
BEHAVIOR_REMOVE_INACTIVE_NIC = "remove_inactive_nic"
DEFAULT_BEHAVIORS = [BEHAVIOR_SKIP_DISABLED_CRONJOBS]

CONF_MONITORED_GROUPS = "monitored_groups"
MONITOR_GROUP_UPS = "ups"
MONITOR_GROUP_VMS = "vms"
MONITOR_GROUP_CONTAINERS = "containers"
MONITOR_GROUP_CLOUDSYNC = "cloudsync"
MONITOR_GROUP_REPLICATION = "replication"
MONITOR_GROUP_RSYNC = "rsync"
MONITOR_GROUP_SNAPSHOTS = "snapshots"
MONITOR_GROUP_CRONJOBS = "cronjobs"
MONITOR_GROUP_DATASETS = "datasets"
MONITOR_GROUP_DIRECTORY_SERVICES = "directory_services"
DEFAULT_MONITORED_GROUPS = [
    MONITOR_GROUP_UPS,
    MONITOR_GROUP_VMS,
    MONITOR_GROUP_CONTAINERS,
    MONITOR_GROUP_CLOUDSYNC,
    MONITOR_GROUP_REPLICATION,
    MONITOR_GROUP_RSYNC,
    MONITOR_GROUP_SNAPSHOTS,
    MONITOR_GROUP_CRONJOBS,
    MONITOR_GROUP_DATASETS,
    MONITOR_GROUP_DIRECTORY_SERVICES,
]

# Maps each monitored-group option key to the coordinator ds data_path(s) it owns.
# Used by the orphan-cleanup to force-remove entities when a group is disabled.
GROUP_DATA_PATHS: dict[str, set[str]] = {
    MONITOR_GROUP_UPS: {"ups"},
    MONITOR_GROUP_VMS: {"vm"},
    MONITOR_GROUP_CONTAINERS: {"container"},
    MONITOR_GROUP_CLOUDSYNC: {"cloudsync"},
    MONITOR_GROUP_REPLICATION: {"replication"},
    MONITOR_GROUP_RSYNC: {"rsynctask"},
    MONITOR_GROUP_SNAPSHOTS: {"snapshottask"},
    MONITOR_GROUP_CRONJOBS: {"cronjob"},
    MONITOR_GROUP_DATASETS: {"dataset"},
    MONITOR_GROUP_DIRECTORY_SERVICES: {"directoryservices"},
}

SERVICE_SERVICE_START = "service_start"
SCHEMA_SERVICE_SERVICE_START: VolDictType = {}
SERVICE_SERVICE_STOP = "service_stop"
SCHEMA_SERVICE_SERVICE_STOP: VolDictType = {}
SERVICE_SERVICE_RESTART = "service_restart"
SCHEMA_SERVICE_SERVICE_RESTART: VolDictType = {}
SERVICE_SERVICE_RELOAD = "service_reload"
SCHEMA_SERVICE_SERVICE_RELOAD: VolDictType = {}

SERVICE_VM_START = "vm_start"
SERVICE_VM_START_OVERCOMMIT = "overcommit"
SCHEMA_SERVICE_VM_START = {
    vol.Optional(SERVICE_VM_START_OVERCOMMIT, default=False): cv.boolean
}
SERVICE_VM_STOP = "vm_stop"
SERVICE_VM_STOP_FORCE = "force"
SCHEMA_SERVICE_VM_STOP = {
    vol.Optional(SERVICE_VM_STOP_FORCE, default=False): cv.boolean
}
SERVICE_VM_RESTART = "vm_restart"
SCHEMA_SERVICE_VM_RESTART: VolDictType = {}

SERVICE_CONTAINER_START = "container_start"
SCHEMA_SERVICE_CONTAINER_START: VolDictType = {}
SERVICE_CONTAINER_STOP = "container_stop"
SCHEMA_SERVICE_CONTAINER_STOP: VolDictType = {}
SERVICE_CONTAINER_RESTART = "container_restart"
SCHEMA_SERVICE_CONTAINER_RESTART: VolDictType = {}

# Options passed to virt.instance.stop / virt.instance.restart: force a hard
# stop (force=True) with no graceful-shutdown wait (timeout=-1). Kept here so the
# TrueNAS stop semantics are easy to adjust in one place.
VIRT_INSTANCE_STOP_OPTIONS = {"force": True, "timeout": -1}
# Options passed to container.stop on TrueNAS 26+ (LXC containers under the
# container.* namespace): shut down gracefully, kill after shutdown_timeout.
CONTAINER_STOP_OPTIONS = {"force": False, "force_after_timeout": True}

SERVICE_APP_START = "app_start"
SCHEMA_SERVICE_APP_START: VolDictType = {}
SERVICE_APP_STOP = "app_stop"
SCHEMA_SERVICE_APP_STOP: VolDictType = {}

ERROR_API_FORMAT = "TrueNAS %s API error calling %s: %s"
