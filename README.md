# Timetable on E-Ink

A runner to display bus departure times on an e-ink display connected to a Raspberry Pi Zero.

- get the departure times for 3 independent bus stations on a schedule (BVG API)
- parse the JSON
- display the departure times on the display
- cycle through the bus stations with a fixed interval
- display the current time at all times on the display as well

Hardware: Waveshare 2.9" e-Paper Module, 296×128, Rev2.1, black/white.
Data: [v6.bvg.transport.rest](https://v6.bvg.transport.rest/api.html) — no API key needed.

```
┌────────────────────────────────────────┐
│ Hermannplatz            ●○○      11:48 │
├────────────────────────────────────────┤
│ M41  U Hallesches Tor      11:50  2 min│
│ M41  Sonnenallee/Baum…     11:53     5 │
│ M29  U Mendelssohn-Ba…     11:53     5 │
│ M29  U Hermannplatz        11:59    11 │
│ M41  S+U Hauptbahnhof      12:00    12 │
└────────────────────────────────────────┘
```

## Quick start (no hardware needed)

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt

# Render one frame from the recorded fixture to preview.png
.venv/bin/python tools/preview.py --scale 3

# Or run the whole application against the live API, writing frames to a PNG
BVG_STATIONS=900078101,900078106,900078105 \
BVG_STATION_LABELS=Hermannplatz,Karl-Marx-Str,Sonnenallee \
EPD_DRIVER=png LOG_LEVEL=DEBUG .venv/bin/python run.py
```

Find stop IDs with:

```bash
curl 'https://v6.bvg.transport.rest/locations?query=Hermannplatz&poi=false&addresses=false'
```

`BVG_STATIONS` also accepts names (`BVG_STATIONS="Hermannplatz,Alexanderplatz"`); they
are resolved to IDs once at startup and the mapping is logged.

## Configuration

Every setting is an environment variable. `BVG_STATIONS` is required; everything else
has a default. See [.env.example](.env.example) for the annotated full list.

| Variable | Default | |
|---|---|---|
| `BVG_STATIONS` | *required* | Comma-separated stop IDs or names |
| `BVG_STATION_LABELS` | derived | Short header labels (API names are too long) |
| `BVG_PRODUCTS` | `bus` | `bus,tram,subway,suburban,regional,express,ferry` |
| `FETCH_INTERVAL` | `60` | Seconds per full round of all stations |
| `CYCLE_INTERVAL` | `20` | Seconds each station stays on screen |
| `MAX_REQ_PER_MIN` | `10` | Hard request ceiling |
| `DEPARTURE_ROWS` | `5` | Rows shown |
| `MIN_DEPARTURE_MIN` | `0` | Hide departures closer than N minutes (walking time) |
| `QUIET_HOURS` | unset | e.g. `01:00-05:00`, sleeps the panel overnight |
| `EPD_DRIVER` | `waveshare` | `png` to run without hardware |

Bad configuration fails at startup with an explanation rather than a blank screen —
including combinations that would breach the request ceiling:

```
Configuration error: This configuration would issue 24.0 requests/min (12 stations
every 30s) which exceeds MAX_REQ_PER_MIN=10. Raise FETCH_INTERVAL or the ceiling.
```

## How it works

**Rate limiting.** The API documents 100 req/min (burst 200), and `/departures`
responses carry `cache-control: max-age=30`, so polling faster than 30s just returns
cached bytes. The default configuration is far more conservative: fetches are
staggered round-robin, one station every `FETCH_INTERVAL / n` seconds, which at the
defaults is **one request every 20s — a steady 3 req/min that never bursts**. A
sliding-window limiter backstops it so retries and backoff cannot breach the ceiling.

**Keeping the clock live without flashing.** A full e-paper refresh inverts the panel
black/white and takes ~2s; doing that every minute would be both ugly and hard on the
hardware. Instead the app writes a baseline frame with `display_Base()`, then pushes
updates through `display_Partial()`, which uses the partial waveform LUT and does not
flash. Partial refreshes accumulate ghosting, so a full refresh is forced every
`FULL_REFRESH_EVERY` (20) updates — roughly every seven minutes at the default cadence.

This is why the app is a long-running service rather than a cron job: a process that
exits cannot hold the partial-refresh baseline, so every clock tick would cost a
full-screen flash.

**Rendering only when something changed.** The app re-renders when the displayed
minute rolls over, the station cycles, or fresh data arrives for the station on
screen — nothing else. Countdowns are recomputed locally from the stored timestamps on
every render, so they tick down accurately between fetches.

**When the network goes away** the last known departures stay on screen, the header
gains an age hint (`(6m alt)`), and that station backs off exponentially (2s → 60s)
while the others keep updating. Delayed departures are marked `!`; cancelled ones are
struck through and marked `X`.

## Running on the Pi

```bash
# python3-pil is not used at runtime — it is installed for its dependencies. Pillow
# on a Pi comes from piwheels, which links against the system image and font
# libraries instead of bundling them the way PyPI's manylinux wheels do. Without
# them `pip install Pillow` succeeds and the import fails at runtime with
# "ImportError: libfreetype.so.6: cannot open shared object file" or similar.
# Installing Debian's own Pillow pulls in the whole closure in one go.
sudo apt install -y python3-pil python3-lgpio \
                    fonts-dejavu-core fonts-dejavu-extra
sudo raspi-config          # Interface Options → SPI → enable   (or: dtparam=spi=on)

sudo install -d /opt/timetable-eink
sudo cp -r . /opt/timetable-eink
cd /opt/timetable-eink

# --system-site-packages is required, not a preference. apt installs python3-lgpio
# and python3-pil into /usr/lib/python3/dist-packages, which a plain venv cannot
# see. Without it gpiozero finds no pin factory, silently falls back to the
# experimental NativeFactory, and the driver dies with "OSError: [Errno 22]".
python3 -m venv --system-site-packages .venv
.venv/bin/pip install -r requirements-pi.txt

sudo cp .env.example /etc/timetable-eink.env && sudo nano /etc/timetable-eink.env

# Install the unit, substituting the real login account. Raspberry Pi OS has not
# shipped a default "pi" user since Bookworm, and a wrong name here fails at spawn
# with status=217/USER before the application gets to run.
U=$(getent passwd 1000 | cut -d: -f1); G=$(id -gn "$U")
sed -e "s/^User=.*/User=$U/" -e "s/^Group=.*/Group=$G/" systemd/timetable-eink.service \
    | sudo tee /etc/systemd/system/timetable-eink.service > /dev/null
sudo chown -R "$U:$G" /opt/timetable-eink

sudo systemctl daemon-reload
sudo systemctl enable --now timetable-eink
journalctl -u timetable-eink -f
```

If it fails with `status=216/GROUP`, the `spi` or `gpio` group does not exist on your
image (`getent group spi gpio` to check). Either create them or drop the line:

```bash
sudo sed -i '/^SupplementaryGroups=/d' /etc/systemd/system/timetable-eink.service
sudo systemctl daemon-reload && sudo systemctl restart timetable-eink
```

Optional cron watchdog, for a process that is alive but wedged (systemd only restarts
on *exit*):

```bash
sudo install -m 755 systemd/healthcheck.sh /usr/local/bin/timetable-eink-healthcheck
echo '*/5 * * * * /usr/local/bin/timetable-eink-healthcheck' | sudo crontab -
```

`systemctl stop` clears the panel and puts it into deep sleep. That matters: leaving an
e-paper panel holding charge without sleeping it can damage it, which is why the unit
allows a generous `TimeoutStopSec`.

## The vendored driver

`vendor/waveshare_epd/` holds a pinned copy of Waveshare's `epd2in9_V2.py` and
`epdconfig.py`.

This is deliberate. Upstream has renamed these methods across revisions, and this model
uses `init_Fast()` / `display_Base()` / `display_Partial()` — **not** the
`displayPartBaseImage()` / `displayPartial()` spelling that most tutorials and older
docs show. Pinning means an upstream rename cannot break a device already in the field.

## Tests

```bash
.venv/bin/python -m pytest
```

36 tests, no network or hardware required. Parsing runs against
`tests/fixtures/departures_sample.json`, a real recorded response. The layout tests
assert the invariant that matters on a fixed panel — nothing is ever drawn outside the
margins, whatever width the font resolves to on a given machine.

## Layout tuning

The destination column is the tightest part of the design (~17 characters). Column
widths are measured from live font metrics at render time rather than hardcoded, so
they adapt to whichever DejaVu variant is installed. To check a change:

```bash
.venv/bin/python tools/preview.py --scale 3 -o preview.png
.venv/bin/python tools/preview.py --live 900078101 --label Hermannplatz
```

If destinations still feel too cramped, `fonts-dejavu-extra` (Condensed) buys about 10%
horizontally and is picked up automatically when present.
