# solardashboard

[![CI](https://github.com/riccstick/solardashboard/actions/workflows/ci.yml/badge.svg?branch=main&event=push)](https://github.com/riccstick/solardashboard/actions/workflows/ci.yml?query=branch%3Amain+event%3Apush)

Home energy dashboard with a Fronius inverter integration and a hardware-free simulator.

This is an independent community project. It is not affiliated with, endorsed
by, or sponsored by Fronius, Wattpilot, Polestar, or Volvo Cars. Product names
are used only to identify compatible equipment.

## Setup

```bash
uv sync
cp .env.example .env
```

## Configuration

Run the guided setup wizard:

```bash
uv run python scripts/configure.py
```

On macOS, the same wizard can be opened by double-clicking
`app_mode/macos/Configure Solar Dashboard.command`. It explains each setting,
validates entries, hides passwords while typing, preserves current values, and
backs up an existing `.env` before replacing it.

Alternatively, copy `.env.example` to `.env` and edit it manually.

```bash
INVERTER_PROVIDER=fronius
FRONIUS_IP=192.168.50.10
ELECTRICITY_PRICE_PER_KWH=0.30
FEED_IN_TARIFF_PER_KWH=0.08
CURRENCY_SYMBOL=€
NIGHT_CHARGING_START=00:00
NIGHT_CHARGING_END=04:00
NIGHT_CHARGING_MIN_W=3750
CHARGER_PROVIDER=wattpilot
WATTPILOT_IP=192.168.50.11
WATTPILOT_PASSWORD=your-device-password
DATABASE_PATH=instance/solar_dashboard.db
VEHICLE_PROVIDER=polestar
POLESTAR_EMAIL=your-polestar-id-email
POLESTAR_PASSWORD=your-polestar-id-password
POLESTAR_VIN=your-vehicle-identification-number
POLESTAR_PREHEAT_ENABLED=true
HEATING_PROVIDER=viessmann
VIESSMANN_CLIENT_ID=your-viessmann-developer-client-id
VIESSMANN_REDIRECT_URI=http://localhost:8000/viessmann/callback
SIMULATION_MODE=false
SIMULATION_DATABASE_PATH=instance/simulation.db
```

`INVERTER_PROVIDER` defaults to `fronius` for existing installations.
Set it to `simulation` to simulate the entire site, including optional devices.
`SIMULATION_MODE=true` also forces simulation regardless of the configured provider.
To return to live data, use `INVERTER_PROVIDER=fronius` and `SIMULATION_MODE=false`.
Unknown live providers stop startup rather than silently selecting hardware.

Existing installations need no new settings. Each optional device defaults to
the integration shown above. Set any optional provider to `none` to skip that
device even when its credentials remain in the environment. Restart the server
after changing providers. Open dashboards reload on the next poll after a
restart. Simulation uses its own device fixtures.

The House tile shows a dash if the inverter reports no usable load and the
power balance is incomplete. Missing solar, grid or battery power is not evidence
of zero flow. Energy totals pause across failed polls or missing solar, load or
grid readings. Other device readings remain visible.

The optional Wattpilot IP and password enable live charging data over a local
WebSocket. Give the Wattpilot a fixed DHCP lease so its address does not change.

In **Devices**, select **Eco** (`E`) or **Standard** (`S`) to switch modes immediately.
Eco uses the charger's configured PV surplus or flexible tariff rules.
Standard can draw grid power at the configured current. The highlight follows
the mode reported by the charger. Next Trip stays read-only.

Mode changes require `uv run python app.py` with `HOST=127.0.0.1`. Open the
dashboard through `localhost` or `127.0.0.1`, directly or through the SSH
tunnel below. Simulation and remote views are read-only.

**Night charging · Preview only** compares charger activity with an assumed
daily home battery schedule. The default is 00:00–04:00 at 3.75 kW in site time.
Expand the panel to try examples without changing live readings. Neither the
preview nor the examples send commands or change the Fronius schedule.

Set `NIGHT_CHARGING_START` and `NIGHT_CHARGING_END` in the wizard or `.env`
using 24-hour `HH:MM` site time. Restart the server after editing. The window
includes the start and excludes the end. For example, `22:30` to `05:15`
crosses midnight. The times must differ. Set `NIGHT_CHARGING_MIN_W` to the
positive integer wattage scheduled on the inverter. This value labels the
preview only. The window drives the recommendations and recorded decisions,
not the electricity price estimates, which still use flat rates.

- While the car charges overnight, the preview proposes blocking both home
  battery charging and discharging. When idle, it leaves the schedule in place.
- After the window ends, it proposes blocking discharge only for a continuing overnight
  session. New daytime sessions leave the inverter in normal operation.
- Only incoming Wattpilot power measurements refresh the ten-second freshness
  window. Missing or conflicting readings give no recommendation. An overnight
  session can resume within ten seconds of the last confirmed charge. Confirmed
  idle, a disconnect or a restart ends continuity. The preview does not enforce
  a grid limit.

With Wattpilot configured, the live server records a five-day trial automatically.
Expand **Night charging** to check that **Last sample** advances every minute.
The browser can stay closed. Simulation and example scenarios never write samples.
The trial runs for 120 hours from the first recorded minute. Restarting the
server does not reset the window, fill gaps or delete the recorded data.
During SQLite write failures, the server queues the original minute samples in
memory and retries them together. Restarting before recovery loses pending samples.

SQLite table `night_charging_samples` stores one snapshot per minute, all day:
`sample_at` (Unix seconds, UTC minute), `grid_import_w` (zero during export),
`battery_w` (positive discharging, negative charging), `home_soc` (%), `car_w`,
`car_status`, and the proposed `action` and `reason`. Missing readings are NULL.
Use integrated energy intervals, not point samples, to calculate average demand.

Daily solar totals and Wattpilot charging sessions are stored in the SQLite
database at `instance/solar_dashboard.db`. Collection runs in the background as
long as the application is running; the browser does not need to remain open.
The optional `DATABASE_PATH` setting can place the database elsewhere.
Solar and heat pump history uses the server's time zone for display. Set
`SITE_TIMEZONE` to an IANA name, such as `Europe/Vienna`, if it differs from the
server's zone. Set it before first opening a database copied from a different
time zone. On first startup after upgrading, the dashboard converts legacy
solar and Viessmann timestamps to UTC using this zone. Keep a SQLite backup from
before upgrading if you need to roll back. Earlier timestamps in
the repeated fall-back hour cannot be separated retroactively.

Wattpilot energy delivered to the car is integrated from live charging power
into five-minute UTC buckets. The dashboard shows today's total, the last
seven site calendar days, and live car power only while charging is active.
During SQLite write failures, the dashboard holds unsaved energy buckets and
session changes in memory and retries them on the next Wattpilot reading.
Restarting before the database recovers loses those pending writes.

On upgrade, legacy Wattpilot energy timestamps are converted from the recording
server's time zone, which defaults to the current server's zone. If you copied
the database from a server in a different zone, set `WATTPILOT_LEGACY_TIMEZONE`
to its original IANA zone before the first start. Keep a backup before upgrading.

The overview separates the live power diagram from device status. Compact tiles
show each reading, with static lines connecting them to the hub. Moving dots
show the direction of active flows and grow with power. The dots are hidden when readings are
stale or reduced motion is enabled.
The Energy totals table shows recorded solar production, usage, grid import
and export, direct solar, and self-sufficiency as columns. It has one row each
for the last 24 hours, 7 calendar days, and 30 calendar days.
The longer ranges include today in the configured site time zone.

Select **24 h history** in Live power to open `/history/power`. The two charts
share a cursor: hover, touch or use the arrow keys to compare power and battery
charge. Select legend items to hide or restore lines. Refresh for new intervals.
The charts run locally without a chart service or additional API calls.

The page shows the last 288 completed five-minute intervals in site time.
Solar, total load (including the car), grid import/export and car charging are
average kW calculated from recorded Wh. Partial coverage can understate power.
Wattpilot only stores energy while charging. Export and home battery charging
appear below zero; import and battery discharge appear above zero.
Home battery power and charge are sampled once per minute, and Polestar charge
uses the existing vehicle polls. Battery history starts when the updated server
runs; earlier charge levels cannot be reconstructed from energy totals.

Polestar settings are optional. When configured, the dashboard fetches the
vehicle battery level, charge limit and estimated range every ten minutes through the
`unofficial-polestar-api` package. Battery polling is read-only and short-lived;
`POLESTAR_VIN` is optional when the account contains only one vehicle.
If the dashboard asks for verification, sign in at polestar.com with the same
Polestar ID and complete the prompt. Login retries slow to once an hour until
the dashboard reconnects. Restart the dashboard after verification to retry
sooner.

**Charge limit** buttons below the Polestar battery percentage set the car's
Custom target from 50% to 100% in 10% steps. Press `5` through `9` for 50% through
90%, or `0` for 100%. Like clicking a button, the shortcut sends the change
immediately. Selecting a new value replaces
Daily or Long Trip mode. The highlighted button shows the car's reported target.
After a change, the dashboard checks for confirmation for up to one
minute. If the limit remains unconfirmed, check the Polestar app. A dash means
the target is unavailable. The same local access rules as Preheat apply.

**Preheat** needs no separate password. Start the dashboard with
`uv run python app.py` and `HOST=127.0.0.1`. Open it through `localhost` or
`127.0.0.1`, directly or through the SSH tunnel below. Set
`POLESTAR_PREHEAT_ENABLED=false` to turn the feature off.

Click **Preheat** or press **H** to start parking climate. When the car reports
that parking climate is running, the button changes to **Stop** and **H** also
requests a stop. Both actions wait five seconds. Click **Cancel**, press **Esc**
or leave the tab to cancel. A change from running to idle or vice versa cancels
the countdown instead of reversing the command. A queued stop also cancels
if the selected car or the reported preheat session changes.

The dashboard checks the selected car's climate again before sending a command.
It only starts idle climate and only stops confirmed running climate. The
button stays disabled while starting or stopping. The dashboard checks status
about every 30 seconds during a run and clears the
message when the car reports idle. If a command's reply is lost, the dashboard
checks status without resending and keeps the button disabled while the server
handles the request. A failed status check before dispatch does not start the
one-minute cooldown. Repeated climate readings do not extend the 32-minute
tracking window. A stop request keeps its own 90-second confirmation window
even if the original tracking window ends sooner. If status stays
stale, check the Polestar app. The current client does not expose measured cabin
temperature. The car manages the run; the dashboard does not schedule, extend,
or retry it. Simulation and direct LAN access cannot send commands. Do not
reverse-proxy the passwordless dashboard. A proxy that hides its forwarding
information can appear to be a local client.
If the account has several cars, set `POLESTAR_VIN` to select one.
If a start is not confirmed, check the Polestar app before retrying.

### Viessmann heating

1. Sign in to the [Viessmann Developer Portal](https://app.developer.viessmann-climatesolutions.com/)
   with your ViCare account and create a client. Register the exact redirect URI
   `http://localhost:8000/viessmann/callback`. If the dashboard uses a different
   port, register and configure the matching URI instead.
2. Run the configuration wizard, enable Viessmann, and enter the client ID and
   registered redirect URI. Restart the dashboard.
3. Open the dashboard on the computer running it and select **Connect Viessmann**.
   Sign in through Viessmann in the browser. The dashboard does not need your
   ViCare password. Its OAuth tokens are kept in `instance/viessmann_tokens.json`.

On a headless Pi, run this on your laptop and keep the SSH session open:

```bash
ssh -N -o ExitOnForwardFailure=yes -L 127.0.0.1:8000:127.0.0.1:8000 user@raspberrypi
```

Open `http://localhost:8000` on your laptop and select **Connect Viessmann**.
The dashboard must be listening on the Pi's loopback address. Replace the SSH
user and host with yours. The local port and hostname in the browser must match
the registered redirect URI, and the destination port must match the Pi's
dashboard. You can close the tunnel after authorization.

The integration reads the first heating device and polls every five minutes.
The dashboard header shows the outside temperature when available. The heat
pump card shows hot-water temperature, the normal target, the next configured
window in the site time zone, and the last reported activity. A scheduled
window does not guarantee that the heat pump will start.
“Likely heating the house” means the compressor was running and the hot-water
cycle was off. The API does not directly confirm space heating, and cloud
readings may be delayed.

Open **Heating history** from Devices, even without Viessmann credentials, for hourly comparisons of heat pump
activity, solar, grid import and export, and Wattpilot charging. A same-hour
match does not prove that the devices ran at the same moment. Activity counts
are polls, not runtime or electrical watts. The detail page shows compressor
counters and ranks typical export windows only when all 12 five-minute meter
buckets are present. Legacy charging buckets from an ambiguous fall-back hour
stay in the energy totals but are excluded from the hourly comparison.

The `/history/viessmann` endpoint returns hourly data and a weekly profile for
analysis. Heat pump draw stays in House on Live power. Some Vitocal 300-G
gateways [do not expose electrical consumption](https://community.viessmann.de/t5/The-Viessmann-API/Energy-consumption-for-Viessmann-heat-pump-300G/td-p/289425).
The integration never changes heating settings.

## Local simulation

Run the complete dashboard without contacting an inverter, Wattpilot, or
Polestar account:

```bash
SIMULATION_MODE=true uv run python app.py
```

Then open `http://localhost:8000`. The port can be changed with the optional
`PORT` environment variable.

Simulation mode cycles through solar surplus, battery charging and discharge,
grid import and export, Smart Meter outage/backup mode, and active Polestar charging.
It also shows simulated outside temperature and heat pump activity.
It uses `instance/simulation.db` by default so test data cannot modify the live
dashboard database. A badge in the header identifies the active scenario.

## Adding an inverter

1. Implement `read() -> InverterReading` from [core/inverter.py](core/inverter.py)
   in a new module under [integrations/inverters](integrations/inverters).
   Keep network calls and manufacturer-specific conversions inside the adapter.
2. Report watts: positive solar production, positive total site consumption
   (including the charger), positive grid import and positive battery discharge.
   Export and battery charging are negative. Use `None` for missing optional
   readings, not zero. Omit load only when the power balance can estimate it.
   Raise an exception if the primary reading fails.
3. Register the factory in `LIVE_INVERTERS` and add its configuration to
   `.env.example` and `scripts/configure.py`. Test sign conventions, unavailable
   sensors and backup operation as in [tests/test_inverters.py](tests/test_inverters.py).

The shared snapshot format keeps the existing dashboard, energy history and
night preview independent of the inverter API. The inverter interface is read-only.

## Adding a vehicle, charger or heating integration

Implement [Device](core/devices.py) in the appropriate directory under
`integrations/`. A monitor's `snapshot()` returns cached `configured` and
`connected` flags plus readings. Do not fetch device data during HTTP requests.
Register a `Provider` in [integrations/devices.py](integrations/devices.py).
Its factory receives settings, history hooks and the instance directory.
If the device starts background work, provide a `close()` method that stops it
and waits for the worker to exit. If the factory fails before returning a
device, it must clean up its own resources.
Add any new settings to the wizard and `.env.example`.

| Role | Example snapshot fields | Optional controls |
| --- | --- | --- |
| Vehicle | `soc`, `range_km`, `charging_status`, `charge_limit` | `request_charge_limit(level)`, `request_preheat()`, `request_stop_preheat(run_id)` |
| Charger | `status`, `power_w`, `mode`, `energy_today_kwh` | `request_mode(mode)` |
| Heating | `hot_water_temp_c`, `outside_temp_c`, `compressor_active` | Read-only |

Controls default to off. Declare supported `charge_limits`, `preheat`, `stop_preheat` and `modes`
only when the device implements those commands. Commands return a message and
HTTP status. Preheat also needs versioned state feedback like the Polestar
adapter. Night preview is disabled for new providers by default. To opt in,
set `night_preview=True`, expose cached `telemetry()`, and call
`context.on_charger_sample(previous, reading, observed_at)` when available.
Use the measurement time in the site timezone, not the dashboard poll time.
The shared rule adds overnight session markers to the reading. Return them
in both `telemetry()` and `snapshot()`.

`/data` exposes `vehicle`, `charger` and `heating`. The current integrations also
retain their original keys and command routes for older clients. New clients
use `/vehicle/charge-limit`, `/vehicle/preheat`, `/vehicle/preheat/stop` and `/charger/mode`. Both route
sets enforce the same local-only, same-origin restrictions. All command POSTs
require `X-Dashboard-Config` with the `dashboard_version` from the displayed
dashboard. The version changes on every restart. For Stop, capture the opaque
`vehicle.preheat_run_id` from `/data` when the countdown starts and send it
in `X-Preheat-Run`. Cancel if the ID changes. Refresh stale readings before
issuing a new command; never automatically replay an old command. Switching providers
does not migrate or erase SQLite history; historical data is grouped by role.

## Optional app mode

The core project is a browser-based solar dashboard. Optional PWA installation,
offline behavior, app icons, and clickable macOS launchers are isolated in
[`app_mode/`](app_mode/README.md). These conveniences do not change solar-data
collection or calculations.

Stored history is available as JSON at `/history/daily` and
`/history/charging`.

The electricity price is used for solar energy consumed locally, and the
feed-in tariff is used for energy exported to the grid. Adjust both values to
match your contract so the dashboard's estimated daily value is meaningful.

## Structure

Importing `app.py` does not read `.env`, open SQLite, or start monitors.
`create_app()` reads the repository's `.env` with process environment variables
taking precedence, including during variable expansion. Set
`PYTHON_DOTENV_DISABLED=1` to skip the file. The factory selects providers
and connects them to Flask. Each app owns
its monitors and database handle. Use separate instance directories and database
paths for independent sites. To run an isolated simulation with no live settings:

```python
from app import create_app

demo = create_app({"SIMULATION_MODE": "true"}, instance_path="instance/demo")
```

An explicit settings mapping replaces the normal configuration sources.
For live use, run one process per site without a reloader to avoid duplicate
device connections and history writes. The normal launcher remains
`uv run python app.py`. External WSGI servers should call `app:create_app()`
instead of importing a global Flask app. Vehicle and charger controls remain
disabled under external WSGI servers. The launcher stops monitors when the
server exits. Embedded applications and external servers should call
`app.extensions["solar_dashboard"].close()` at server shutdown, not after
each request. Failed startup automatically closes previously started monitors.

`core/monitor.py` polls the inverter, updates energy totals, and records battery
and night samples independently of browser requests. For isolated tests, create
`SolarMonitor` with `start_thread=False` and call `poll_once()` for each reading.

`dashboard/views.py` registers read-only pages and JSON endpoints using
functions that return cached readings and history. These views can run without
device credentials or a database. `dashboard/controls.py` separately registers
vehicle and charger commands. It checks local access, request origin and
provider capabilities before calling a device. Simulation stays read-only.

`storage/database.py` owns SQLite initialization, migrations, and history
access. `core/energy.py` integrates power samples into energy totals. Importing
these modules does not start the dashboard. The database path and schema are
unchanged. If history cannot be read, the history pages show an unavailable
message and the JSON history endpoints return HTTP 503 rather than empty data.

```text
.
├── .env.example
├── .python-version
├── app_mode
│   ├── macos
│   │   ├── Configure Solar Dashboard.command
│   │   ├── Start Solar Dashboard.command
│   │   └── Start Solar Dashboard Simulation.command
│   ├── pwa
│   │   ├── icons
│   │   ├── manifest.webmanifest
│   │   ├── offline.html
│   │   ├── pwa.css
│   │   ├── pwa.js
│   │   └── service-worker.js
│   └── README.md
├── app.py
├── core
│   ├── devices.py
│   ├── energy.py
│   ├── inverter.py
│   ├── monitor.py
│   └── tariff.py
├── dashboard
│   ├── controls.py
│   ├── heating.py
│   └── views.py
├── integrations
│   ├── chargers
│   ├── devices.py
│   ├── heating
│   ├── inverters
│   ├── simulation.py
│   └── vehicles
├── night_charging.py
├── power_history.py
├── pyproject.toml
├── README.md
├── scripts
│   └── configure.py
├── storage
│   └── database.py
├── static
│   ├── css
│   │   └── dashboard.css
│   └── js
│       └── dashboard.js
└── templates
	└── index.html
```

## Run

```bash
uv run python app.py
```

## Development

Common `uv` maintenance commands:

```bash
# Recreate the virtual environment from the lockfile
rm -rf .venv
uv sync

# Upgrade dependencies and refresh the lockfile
uv lock --upgrade
uv sync
```

Run the unit tests without requiring live solar hardware:

```bash
uv run python -m unittest discover -v
node --test tests/test_dashboard.cjs
```

Open [tests/power_layout.html](tests/power_layout.html) in a browser to check
the rendered card spacing and bounds around the narrow-layout breakpoint.

Lint the Python source and tests:

```bash
uv run ruff check .
```

## Python Version

This project is pinned to Python 3.12 via `.python-version` because the maintained
Wattpilot client requires Python 3.12 or newer.

## License and third-party software

The project source is available under the [MIT License](LICENSE). Dependencies,
icons, product names, and unofficial API clients remain subject to their own
licenses and terms; see [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md) and
[TRADEMARKS.md](TRADEMARKS.md). Never commit `.env` or Polestar credentials.
