# Rockcore Solar (RC-C) for Home Assistant

Home Assistant integration for **Rockcore** microinverters — the ones monitored through the
**RC-C** app (Shanghai Rockcore Electronic Technology, `studio.yanxinalircc.com` /
[App Store](https://apps.apple.com/us/app/rc-c/id6572295769)).

It signs in to the same cloud the app uses (`app.rc-ess.com`) and exposes the plant and every
microinverter as Home Assistant devices, ready for the **Energy dashboard**.

> Not affiliated with or endorsed by Rockcore. The cloud API is undocumented and may change.

## What you get

**Per plant** (one device):

| Entity | Unit | Notes |
| --- | --- | --- |
| Power | W | Current AC output of the whole plant |
| Energy today / this month / this year | kWh | `total_increasing` |
| **Total energy** | kWh | Lifetime yield — **use this one in the Energy dashboard** |
| Installed capacity | kW | Diagnostic |
| Efficiency | % | Output relative to installed capacity, diagnostic |
| CO2 avoided | kg | Diagnostic |
| Last update | timestamp | Diagnostic |
| Online | connectivity | Diagnostic |
| Active alarms | count | Open (not yet recovered) alarms across the plant's inverters |
| Latest alarm | text | Most recent alarm; level, device and timestamps in the attributes |
| Inverters with isolated alarms | count | Diagnostic; per-inverter breakdown in the attributes — read below |
| Alarm | problem | On while any alarm is open — read the caveat below |

**Per microinverter** (one device each, linked to the plant):

| Entity | Unit | Notes |
| --- | --- | --- |
| Power | W | |
| Energy today / this month / this year / total | kWh | `total_increasing` |
| Grid voltage | V | |
| Grid frequency | Hz | |
| Temperature | °C | |
| Wi-Fi signal | % | Diagnostic |
| Last update | timestamp | Diagnostic |
| PV *n* power | W | One set per MPPT input (an RC8021 has four) |
| PV *n* voltage / current | V / A | Diagnostic |
| Online | connectivity | Diagnostic |
| Alarm | problem | On while this inverter has an open alarm |

The model, firmware (OTA) version and serial number are filled in on each device.

### About the alarms

The plant's own `isAlarm` flag is **not** used: the cloud leaves it `false` even with alarms open
(measured here: `isAlarm: false` while 15 alarms were unrecovered), so an entity driven by it would
never fire. The alarm entities instead count the alarms the cloud has not marked as recovered.

Two things worth knowing before you automate on them:

- **The cloud never clears some alarms.** On the reference plant the four `Channel N undervoltage`
  alarms have been open since commissioning day and have no recovery event, so the `Alarm` entity
  sits at `on` permanently. **Trigger on the `Active alarms` count changing, or on the
  `active_alarm_levels` attribute, not on the state flipping.**
- **Level 1 is routine.** `Hardware Protection` accounts for 175 of 208 alarms on the reference
  plant and self-recovers in ~183 s (median), typically across several inverters at once — that is
  a grid disturbance, not a failing unit. Levels 2 and 3 are the ones that stick.

Both alarm entities carry `active_alarm_count`, `active_alarm_levels` and the full `active_alarms`
list in their attributes.

### Isolated alarms

Counting alarms tells you about the weather, not about your inverters. Over seven days on the
reference plant (335 alarms, seven inverters) the daily alarm count correlated **-0.45** with the
daily yield: the cloudiest day produced 86 alarms and the sunniest 41. 85% of them hit more than one
inverter within two minutes and 31% hit all seven at once, which is a grid event, not a unit fault.

`Inverters with isolated alarms` applies two filters instead:

1. **Isolated** — the alarm only counts if no other inverter reported the same message within two
   minutes. This is what removes the weather: after filtering, the count correlates **+0.31** with
   the yield, and on the cloudiest day only 9 of the 86 alarms survived.
2. **Recurrent** — the inverter is flagged only if it has isolated alarms on at least two of the
   last three days *and* its seven-day total is above the median of the fleet. The median is the
   control: on a bad day every unit collects a few isolated alarms, so the bar rises with them and
   nobody stands out.

What is left is a per-unit signal. On the reference plant two inverters have never produced a single
isolated alarm while one produced 20 across five days, and the same seven days of data flag two
units and stay quiet about the other five.

The attributes carry `alarms_examined`, `isolated_alarms`, `fleet_median`, `flagged_inverters` and a
`per_inverter` breakdown with `isolated`, `days`, `days_recent` and `flagged` for each unit.

**This is a ranking, not a diagnosis, and it is deliberately not wired to any alert.** The
thresholds were calibrated on a week of data that contains no actual failure, so watch the numbers
for a while before you automate on them. It also does not replace comparing the MPPT inputs against
each other: on the reference plant three dead panel connections produced no alarm at all.

## Installation

### HACS (custom repository)

1. HACS → ⋮ → **Custom repositories**
2. Repository `https://github.com/bobaoapae/ha-rockcore`, type **Integration**
3. Install **Rockcore Solar (RC-C)** and restart Home Assistant

### Manual

Copy `custom_components/rockcore` into your Home Assistant `config/custom_components/` folder and
restart.

## Setup

**Settings → Devices & services → Add integration → Rockcore Solar (RC-C)**, then enter the same
e-mail and password you use in the RC-C app.

> ⚠️ The Rockcore cloud **locks the account after ten consecutive wrong passwords**. The
> integration never retries a rejected password on its own — it raises a re-authentication prompt
> instead — but do double-check the credentials in the app before retrying by hand.

The polling interval (default **60 s**, range 30–900 s) can be changed under the integration's
**Configure** button. Each poll costs `3 + 2 × plants + 2 × inverters` cloud requests — 19 for a
single plant with seven microinverters. The two alarm calls are per account, not per inverter, so
they do not grow with the plant.

## Local data (MQTT proxy)

Since 1.3.0 the readings can come from the plant itself instead of the cloud. Each
microinverter's Wi-Fi module (HF-LPT270) talks plain MQTT 3.1.1 to the Rockcore cloud: every
30 s it publishes the PV inputs, grid voltage and frequency, temperature and Wi-Fi signal, and
every ~10 min the AC power and the lifetime counters. The **rockcore-mqtt-proxy** (folder
[`rockcore-mqtt-proxy`](rockcore-mqtt-proxy), installed as a Home Assistant add-on or with
`install.sh` + Docker Compose) sits between the modules and the cloud, relays every byte so the
RC-C app keeps working, and mirrors each message onto your MQTT broker under the same topic
(`jowoiot/toServer/v2/<client id>`). If the cloud is unreachable the proxy answers the modules
itself, so the data keeps flowing.

**Settings → Devices & services → Rockcore Solar (RC-C) → Configure → Data source**:

| Option | What it does |
| --- | --- |
| **Local (MQTT proxy)** | Readings from MQTT, pushed as they arrive. The default for new entries. Needs the MQTT integration; without it the entry waits in "retrying setup". |
| **Cloud** | Everything polled from the cloud, as before 1.3.0. Entries created before 1.3.0 stay on this until you change it. |

**Point every module at the proxy before switching the source to local.** With a partial
migration the inverters that do not go through the proxy yet keep their energy frozen and their
power unavailable until their first local message (their energy is then re-aligned with the
cloud, see below). Switching to cloud keeps every local total and only forgets the last readings;
back on local, the first reading of each inverter re-anchors and triggers a refinement, so nothing
drops even with the cloud down. An inverter with no stored state and no fresh cloud anchor (cloud
unreachable at setup) starts from its own counter and is still refined once the cloud answers.

### Pointing the modules at the proxy

Three ways, described with examples in the [proxy README](rockcore-mqtt-proxy/README.md#pointing-the-modules-at-the-proxy):

1. **NETP keeper** (proxy option `keep_netp`, or `install.sh --keep-netp`): the proxy rewrites a module's
   `AT+NETP` live when that module has no session and has answered 3 min of consecutive AT probes, and puts
   the old value back if the module does not connect within 10 min. Needs the proxy to reach UDP 48899 of
   the modules.
2. **DNS**: `www.bra-mq.rc-ess.com` rewritten only for the module IPs to an address where the proxy listens on
   1883 (`install.sh --listen-ip <ip>`). Never for every client: the proxy resolves the same name.
3. **NAT on the router**: dst-nat of the modules' `<cloud ip>:1883` to the proxy (the cloud IP can change).

Use the keeper plus one of the diversions: after every boot the inverter may put NETP back to the cloud
(its microcontroller rewrites the module configuration), and the keeper waits for the module to settle
first. Never restart only the Wi-Fi module (`AT+Z`): the inverter stays in a registration loop with no
readings for 5–30 min.

Changing the option reloads the entry. In local mode:

- **The cloud is still used, but only for two things**: the plant and inverter list (names, ids,
  models) at setup, cached so Home Assistant starts without the cloud; and the **alarms**, polled
  every 5 min. If the cloud is down only the alarm entities go unavailable. The polling interval
  option only applies to the cloud mode.
- **The entities are the same** (same unique ids, so the entity ids and their history carry on),
  plus *DC power* (sum of the PV inputs, every 30 s, faster than the AC power), *PV n energy* per
  input and *Last local message* (diagnostic). Every reading carries a `source` attribute
  (`local` or `cloud`).
- Live values turn unavailable 3 min after the last message (the AC power after 20 min, as it
  only arrives every ~10 min). **Power sensors report 0 instead of unavailable while the sun is
  below the horizon**: the modules switch off with the panels at night.

### Energy counters

The modules' lifetime counters cannot be used as they are: they **go back whenever the Wi-Fi
module reboots**, which every unit does every 20–80 s at dusk. So the integration keeps its own
accumulator per inverter, per PV input and per plant (stored in `.storage/rockcore_energy`):
each reading adds only the step from the previous reading, a drop just re-anchors, and a step
larger than the inverter could have produced since the previous reading (nominal power × elapsed
time × 1.5 + 50 Wh) is ignored and logged. Day, month and year are computed from the accumulator
in Home Assistant's local time and survive restarts.

On the first local setup the accumulators start from the cloud's counters (lifetime, day, month,
year), so the *Total energy* sensor used by the Energy dashboard carries on without a jump. About a
minute after each inverter's first local reading the inverter and plant counters are read from the
cloud once more (the proxy relays everything, so the cloud counted the same messages): the total
becomes the larger of the two, never lower, and each of day, month and year takes the cloud's
value, clamped so it never decreases and never grows more than the total did (a stale day from
yesterday just after midnight cannot inflate today). A failed read is retried on the next reading,
three times at most.

Stale power reads **0** rather than unavailable at night, and also in the morning until the
module's first message (the last message predates the most recent sunrise, taken from
`sun.sun`'s `next_rising`). Energy sensors stay available at night:
their value belongs to Home Assistant, not to the module.


**Settings → Dashboards → Energy → Solar panels → Add solar production**, and pick the plant's
**Total energy** sensor — the lifetime counter, not the daily one. (Its entity id follows your
Home Assistant language, e.g. `sensor.<plant>_total_energy` or `sensor.<plant>_energia_total`.)

Statistics start accumulating from the moment the sensor is added; history from before the
integration existed is not backfilled. The Energy dashboard's hourly figures only appear after the
next top-of-the-hour rollup, so the first hour can look empty.

If you already have another solar system in the dashboard, add this one as a **second** solar
source — Home Assistant sums them.

## How it works

The RC-C app is a thin React Native shell around the web app at `https://app.rc-ess.com/login/app/26`,
which talks to a JowoIoT backend under `/jowoiot-proxy/api/project/rc`:

| Endpoint | Purpose |
| --- | --- |
| `POST /auth/login` | `{channelType, content, password, type}` → JWT + numeric owner id |
| `POST /station/overview/searchStation` | All plants with power and energy counters |
| `GET /station/item/show/{id}` | Live summary of one plant |
| `GET /station/item/info/{id}` | Static plant configuration |
| `POST /station/item/page` | Inverters of a plant, with power and daily yield |
| `GET /device/data/{id}` | Energy counters of one inverter |
| `GET /device/detail/{id}` | Grid voltage/frequency, temperature, Wi-Fi and the MPPT inputs |
| `POST /alarm-notice-set/pageByAreaId` | Open alarms — the only variant that filters `recovered` server-side |
| `POST /alarm-notice-set/page` | Alarm history; `orderByField` only accepts `0` (time) |

Header quirks, all of them load-bearing:

- `POST /auth/login` needs an `oem: rc` header to pick the tenant. Without it the login fails with
  `code 500 / "Not a null user"` — which looks like a credentials error but is not.
- Every authenticated request needs **both** `Authorization: Bearer <jwt>` and an `OwnerId` header;
  without the latter the backend answers `400 / "Ownerid in http header can't be null"`.
- A rejected password comes back as **HTTP 200 with `code: 500`**, while an expired token gives a
  bare **401**. The two are handled differently: 401 triggers a silent re-login and one retry,
  a rejected password never does.

Energy counters arrive in whole watt-hours and are converted to kWh here.

## License

MIT
