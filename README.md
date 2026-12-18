# LENZ

LENZ is a local desktop workbench for exploring process trends, calculating heat-exchanger performance, and comparing wash events. The default launch uses a fictional historian generated on this machine.

I originally built LENZ for Aspen IP.21 as a heat-exchanger performance visualizer. It also supports data imports and custom equations. I hope you enjoy using it.

The [ProcessLens screenshot showcase](https://github.com/AJ3223/ProcessLens_Public) follows a fictional shutdown case using historian, lab, maintenance, and inspection evidence.

## Run the demo

### Windows

1. Install [Python 3.10 or newer](https://www.python.org/downloads/) if needed.
2. On GitHub, select **Code → Download ZIP** and extract it.
3. Double-click [`setup_lenz.bat`](setup_lenz.bat). It installs dependencies and opens the fictional demo.

On later runs, double-click [`run_lenz.bat`](run_lenz.bat) or use the LENZ desktop shortcut if setup created one.

Setup uses pip to download dependencies listed in [`pyproject.toml`](pyproject.toml) into `.venv/` inside the extracted folder. It runs as your current user and attempts to add a desktop shortcut. The demo generates fictional data locally and needs no historian, plant data, or credentials.

### macOS and Linux

Use a Python 3.10+ installation with Tk support. From the extracted folder or a checkout, run:

```sh
python3 -m venv .venv
source .venv/bin/activate
export MPLCONFIGDIR="${MPLCONFIGDIR:-$PWD/.tmp/matplotlib}"
python -m pip install --cache-dir "$PWD/.tmp/pip-cache" -e .
python -m lenz.preflight
python -m lenz
```

## Uninstall LENZ

1. Close all LENZ windows. Copy any saved sessions, historian settings, workbooks, or exports you want to keep out of the LENZ folder.
2. Delete the extracted LENZ folder. It contains the app, its Python environment, generated demo data, default saved settings, and setup and plotting caches.
3. On Windows, delete the **LENZ** desktop shortcut if it points to the folder you removed.

You can keep Python installed for other apps. If you configured LENZ to use files or settings outside the folder, those remain where you put them.

## Synthetic demo

The first launch generates 14 days of minute-level data, a saved trend session, and a wash study. Use **Open quick start** in LENZ for the three demo workflows.

![LENZ report chart for the fictional DEMO-HX-404 exchanger](docs/lenz-wash-recovery.png)

The chart compares pre-wash temperature change with next-cycle recovery for the fictional DEMO-HX-404 exchanger. Each point is a wash recovery observation from LENZ’s generated demo data. The dashed line marks the 19 °F cleaning candidate in this illustrative study.

| Fictional equipment | What to try |
| --- | --- |
| `DEMO-HX-101` | Two-sided U-value calculation and temperature trends |
| `DEMO-HX-202` | Cold-side duty with no hot-flow measurement |
| `DEMO-HX-303` | Hot-side duty with no cold-flow measurement |
| `DEMO-HX-404` | Compare seven synthetic wash events and the simulated performance recovery |
| `DEMO-HX-505` | Convert cold-side GPM to mass flow with an illustrative density |

## Data and integration

The [catalog](config/u_value_equipment.seed.json), [property inputs](config/heat_capacities.json), and [mixture table](config/u_value_fluid_profiles.json) are illustrative. Use verified inputs for engineering decisions. LENZ generates the workbook template from **Save import template** in the U-value workspace. It opens compatible workbooks for import without running macros.

Regenerate the demo with `python -m lenz.synthetic_data --force`. The generated database is in `data/` and saved analysis settings are in `.lenz/`. Both locations are excluded from Git.

To use a compatible local DuckDB file, set `LENZ_USE_SNAPSHOT=1` and `LENZ_SNAPSHOT_DB` to its path before launching. The optional read-only Aspen IP.21 connector requires Windows, the appropriate local client and driver, a populated local `config/ip21.env`, and `LENZ_USE_LIVE_IP21=1`. See the [placeholder settings](config/ip21.env.example). Local connection settings are excluded from Git.

To return to the demo from Windows Command Prompt, run `run_lenz.bat --demo` in the LENZ folder. On macOS or Linux, run `LENZ_USE_SYNTHETIC_DATA=1 LENZ_SNAPSHOT_DB= python -m lenz` in the activated environment. These commands select the fictional source for that launch.

## Agent prompt for historian setup

Open this checkout in your coding agent and paste the prompt below.

```text
Help me connect this LENZ checkout to my historian for read-only analysis. Inspect
README.md, config/ip21.env.example, src/lenz/config.py, src/lenz/preflight.py,
and the relevant historian reader before changing anything.

Ask me for the historian vendor and version, OS, approved access method, and
whether I have a local export. For a live test, confirm I have permission. Have
me supply one approved numeric tag's exact name, server alias, map, source time
zone, and a short window with known data through an approved local input. Have
me enter any credentials locally through my approved process. Keep endpoint
details, credentials, tag names, and plant data in local ignored files or
outside the checkout. Keep them out of chat, logs, and Git. Preserve any
existing local configuration.

For live Aspen IP.21 on Windows, check for the approved Aspen client, ODBC
driver, and 32-bit PowerShell. Use config/ip21.env.example as the starting point
for the ignored config/ip21.env file. Set LENZ_IP21_ENABLED=1 there and
LENZ_USE_LIVE_IP21=1 in the launch shell after setup. Clear other LENZ source
modes in that shell. Run python -m lenz.preflight using LENZ's Python
environment. Treat preflight as a setup check. Compare the source time zone
against LENZ's current live timestamp handling before interpreting results.

Prove the connection with a direct, read-only history request for the one
approved tag and time window. Verify row count, timestamps, and units against
the approved source. Treat an empty window as inconclusive. The live launcher
can browse and cache the tag catalog and run its own validation read, so launch
it only if that wider access is approved. Do not change historian settings,
control systems, or production records.

For a local export, check the DuckDB snapshot schema in the reader, use
LENZ_USE_SNAPSHOT=1 and LENZ_SNAPSHOT_DB with a compatible file, and validate a
small sample read-only. For other historian vendors, assess a local export or
conversion first. Ask before adding a live connector.

Report which mode was tested, what passed, any remaining blocker, and how to
return to the fictional demo. Keep real source values and identifiers out of
the report. Leave tracked demo files unchanged.
```

## Review and tests

```sh
python -m pip install pytest
python -m pytest -q
```

Some tests create Tk windows and require a graphical session.
