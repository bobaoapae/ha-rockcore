"""Constants for the Rockcore Solar (RC-C) integration."""

from __future__ import annotations

from datetime import timedelta
from typing import Final

DOMAIN: Final = "rockcore"

MANUFACTURER: Final = "Rockcore"

CONF_SCAN_INTERVAL: Final = "scan_interval"

#: Where the readings come from: the local MQTT proxy or the cloud. Entries
#: created before the option existed have no value and stay on the cloud.
CONF_SOURCE: Final = "source"
SOURCE_LOCAL: Final = "local"
SOURCE_CLOUD: Final = "cloud"
DEFAULT_SOURCE: Final = SOURCE_LOCAL
LEGACY_SOURCE: Final = SOURCE_CLOUD

#: In local mode the cloud is only polled for alarms.
ALARM_SCAN_INTERVAL: Final = timedelta(minutes=5)

#: A live value (sent every 30 s) is stale after this long.
LOCAL_FAST_MAX_AGE: Final = timedelta(minutes=3)
#: The AC power arrives with the energy message, about every 10 min.
LOCAL_SLOW_MAX_AGE: Final = timedelta(minutes=20)
#: How often availability is re-evaluated without a new message.
LOCAL_REFRESH_INTERVAL: Final = timedelta(seconds=30)
#: Delay before the one-off cloud read that refines a cloud energy anchor,
#: so the cloud has processed the message the proxy relayed.
LOCAL_REFINE_DELAY: Final = timedelta(seconds=60)
#: Status published by the MQTT proxy (diagnostic only).
PROXY_STATUS_TOPIC: Final = "rockcore/proxy/status"

ENERGY_STORE_KEY: Final = "rockcore_energy"
ROSTER_STORE_KEY: Final = "rockcore_roster"
STORE_VERSION: Final = 1
STORE_SAVE_DELAY: Final = 30

DEFAULT_SCAN_INTERVAL: Final = timedelta(seconds=60)
MIN_SCAN_INTERVAL: Final = 30
MAX_SCAN_INTERVAL: Final = 900

#: Base URL of the cloud used by the RC-C mobile app (JowoIoT platform, OEM "rc").
API_BASE: Final = "https://app.rc-ess.com/jowoiot-proxy/api/project/rc"

#: The RC-C app identifies itself with these OEM/scope headers. They are not
#: strictly required by the backend, but we mirror the app to stay compatible.
API_OEM: Final = "rc"
API_SCOPE: Final = "yx_test"

REQUEST_TIMEOUT: Final = 30

#: Page size used when listing alarms. The backend rejects anything above 100
#: with ``400 / "request param invalid"``.
ALARM_PAGE_SIZE: Final = 100

#: Safety net so a pathological account cannot spin through endless pages.
ALARM_MAX_PAGES: Final = 5

#: How far back the isolation analysis looks. Long enough for recurrence to
#: mean something, short enough that a unit repaired last week stops counting.
ALARM_HISTORY_DAYS: Final = 7

#: Two alarms of the same kind this close together share a cause. Measured on
#: the reference plant: grid events reach every inverter within a few seconds,
#: so anything wider only makes the filter more conservative.
ALARM_COINCIDENCE_WINDOW: Final = timedelta(seconds=120)

#: A unit has to reoffend in this many of the last ``ALARM_RECENT_DAYS`` days
#: before it is flagged, which is what separates a developing fault from the
#: one-off blip every inverter produces now and then.
ALARM_RECENT_DAYS: Final = 3
ALARM_RECENT_DAYS_MIN: Final = 2
