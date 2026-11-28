# LENZ

LENZ is a local desktop workbench for exploring process trends, calculating heat-exchanger performance, and comparing wash events. The default launch uses a fictional historian generated on this machine.

## Run from a local checkout

On Windows, run `setup_lenz.bat`, then `run_lenz.bat` or the LENZ desktop shortcut. On macOS or Linux, use a Python installation with Tk support.

```sh
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -e .
python -m lenz.preflight
python -m lenz
```

The first launch generates 14 days of minute-level data, a saved trend session, and a wash study. Use [Quick start](START_HERE.html) for the three demo workflows.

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

## Review and tests

```sh
python -m pip install pytest
python -m pytest -q
```

Some tests create Tk windows and require a graphical session. This is a local review copy. Redistribution rights and the release license are pending review.
