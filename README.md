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
VIESSMANN_CLIENT_ID=your-viessmann-developer-client-id
VIESSMANN_REDIRECT_URI=http://localhost:8000/viessmann/callback
SIMULATION_MODE=false
SIMULATION_DATABASE_PATH=instance/simulation.db
```

The Wattpilot settings are optional. When both are present, the dashboard opens
a read-only local WebSocket connection and displays live car-charging data. Give
the Wattpilot a fixed DHCP lease so its address does not change.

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
into five-minute buckets. The dashboard shows today's total, the last seven
calendar days, and live car power only while charging is active.

The overview separates the live power diagram from device status. Compact tiles
show each reading, with static lines connecting them to the hub. Moving dots
show the direction of active flows and grow with power. The dots are hidden when readings are
stale or reduced motion is enabled.
The Energy totals table shows recorded solar production, usage, grid import
and export, direct solar, and self-sufficiency as columns. It has one row each
for the last 24 hours, 7 calendar days, and 30 calendar days.
The longer ranges include today in the configured site time zone.

Polestar settings are optional. When configured, the dashboard fetches the
vehicle battery level and estimated range every ten minutes through the
`unofficial-polestar-api` package. It uses read-only, short-lived cloud polls;
`POLESTAR_VIN` is optional when the account contains only one vehicle.
If the dashboard asks for verification, sign in at polestar.com with the same
Polestar ID and complete the prompt. Login retries slow to once an hour until
the dashboard reconnects. Restart the dashboard after verification to retry
sooner.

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
pump card shows the hot-water temperature and the last reported activity.
“Likely heating the house” means the compressor was running and the hot-water
cycle was off. The API does not directly confirm space heating, and cloud
readings may be delayed.

Live power adds a Heat pump tile when Viessmann reports activity. It shows a separate
flow only with a recent electrical power reading that fits within the remaining
inverter load after car charging. This assumes the heat pump is on the inverter's
site meter; the split is approximate because Viessmann updates less often. A dash
means no usable power reading. Compressor activity alone is not used to estimate watts.

History collection continues. The `/history/viessmann` endpoint still returns
hourly solar, export, and heat pump data for analysis. Activity counts are
polls, not measured runtime. Some Vitocal 300-G gateways [do not expose electrical consumption](https://community.viessmann.de/t5/The-Viessmann-API/Energy-consumption-for-Viessmann-heat-pump-300G/td-p/289425).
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
```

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
