# solardashboard

[![CI](https://github.com/riccstick/solardashboard/actions/workflows/ci.yml/badge.svg?branch=main&event=push)](https://github.com/riccstick/solardashboard/actions/workflows/ci.yml?query=branch%3Amain+event%3Apush)

Dashboard for solar data from the Fronius API.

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
FRONIUS_IP=192.168.50.10
ELECTRICITY_PRICE_PER_KWH=0.30
FEED_IN_TARIFF_PER_KWH=0.08
CURRENCY_SYMBOL=€
WATTPILOT_IP=192.168.50.11
WATTPILOT_PASSWORD=your-device-password
DATABASE_PATH=instance/solar_dashboard.db
POLESTAR_EMAIL=your-polestar-id-email
POLESTAR_PASSWORD=your-polestar-id-password
POLESTAR_VIN=your-vehicle-identification-number
POLESTAR_PREHEAT_ENABLED=true
VIESSMANN_CLIENT_ID=your-viessmann-developer-client-id
VIESSMANN_REDIRECT_URI=http://localhost:8000/viessmann/callback
SIMULATION_MODE=false
SIMULATION_DATABASE_PATH=instance/simulation.db
```

The optional Wattpilot IP and password enable live charging data over a local
WebSocket. Give the Wattpilot a fixed DHCP lease so its address does not change.

In **Devices**, select **Eco** (`E`) or **Standard** (`S`) to switch modes immediately.
Eco uses the charger's configured PV surplus or flexible tariff rules.
Standard can draw grid power at the configured current. The highlight follows
the mode reported by the charger. Next Trip stays read-only.

Mode changes require `uv run python app.py` with `HOST=127.0.0.1`. Open the
dashboard through `localhost` or `127.0.0.1`, directly or through the SSH
tunnel below. Simulation and remote views are read-only.

**Night charging · Preview only** compares the current Wattpilot state with
an assumed daily 00:00–04:00 minimum battery charge of 3.75 kW in site time.
Expand the panel to try examples without changing live readings. Neither the
preview nor the examples send commands or change the Fronius schedule.

- While the car charges overnight, the preview proposes blocking both home
  battery charging and discharging. When idle, it leaves the schedule in place.
- From 04:00, it proposes blocking discharge only for a continuing overnight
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

**Preheat** or **H** starts a five-second countdown. Click
**Cancel** or press **Esc** to cancel before the command is sent. Leaving
the tab cancels the countdown. The button stays disabled while preheat starts
or runs. The dashboard only sends a start after confirming parking climate
is idle. It checks status about every 30 seconds during a run and clears the
message when the car reports idle. If a command's reply is lost, the dashboard
checks status without resending and keeps the button disabled while the server
handles the request. A failed status check before dispatch does not start the
one-minute cooldown. Repeated climate readings do not extend the 32-minute
tracking window. If status stays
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
├── pyproject.toml
├── README.md
├── scripts
│   └── configure.py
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
