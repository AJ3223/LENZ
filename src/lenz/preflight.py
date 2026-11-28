from __future__ import annotations

import importlib
import json
from pathlib import Path
import tempfile
from zoneinfo import ZoneInfo

from .config import IP21_ENV_PATH, PROJECT_ROOT, SOURCES


REQUIRED_MODULES = (
    "duckdb",
    "openpyxl",
    "dateutil",
    "xlrd",
    "tkinterdnd2",
    "matplotlib",
    "tkinter",
)

REQUIRED_PROJECT_FILES = (
    Path("requirements.txt"),
    Path("config") / "heat_capacities.json",
    Path("config") / "heat_exchanger_areas.json",
    Path("config") / "u_value_equipment.seed.json",
    Path("config") / "u_value_fluid_profiles.json",
    Path("START_HERE.html"),
)

JSON_PROJECT_FILES = (
    Path("config") / "heat_capacities.json",
    Path("config") / "heat_exchanger_areas.json",
    Path("config") / "u_value_equipment.seed.json",
    Path("config") / "u_value_fluid_profiles.json",
)


def validate_runtime() -> None:
    failures: list[str] = []
    for module_name in REQUIRED_MODULES:
        try:
            importlib.import_module(module_name)
        except Exception as exc:  # noqa: BLE001
            failures.append(f"{module_name}: {exc}")
    try:
        ZoneInfo("America/Chicago")
    except Exception as exc:  # noqa: BLE001
        failures.append(f"America/Chicago timezone data: {exc}")
    for relative_path in REQUIRED_PROJECT_FILES:
        path = PROJECT_ROOT / relative_path
        if not path.is_file():
            failures.append(f"required project file is missing: {path}")
    for relative_path in JSON_PROJECT_FILES:
        path = PROJECT_ROOT / relative_path
        if not path.is_file():
            continue
        try:
            with path.open("r", encoding="utf-8") as source:
                json.load(source)
        except (OSError, json.JSONDecodeError) as exc:
            failures.append(f"invalid project configuration {path}: {exc}")
    if SOURCES["live"].kind == "live-ip21":
        if not IP21_ENV_PATH.is_file():
            failures.append(f"live IP.21 configuration is missing: {IP21_ENV_PATH}")
        else:
            try:
                settings = {}
                for raw_line in IP21_ENV_PATH.read_text(
                    encoding="utf-8-sig"
                ).splitlines():
                    line = raw_line.strip()
                    if not line or line.startswith("#") or "=" not in line:
                        continue
                    key, value = line.split("=", 1)
                    settings[key.strip()] = value.strip()
                if not settings.get("LENZ_IP21_CONNECTION_STRING"):
                    failures.append(
                        "live IP.21 connection settings are incomplete"
                    )
                powershell = Path(
                    settings.get(
                        "LENZ_IP21_POWERSHELL32",
                        r"C:\Windows\SysWOW64\WindowsPowerShell\v1.0\powershell.exe",
                    )
                ).expanduser()
                if not powershell.is_file():
                    failures.append(
                        f"configured 32-bit PowerShell was not found: {powershell}"
                    )
            except OSError as exc:
                failures.append(f"could not read {IP21_ENV_PATH}: {exc}")
    runtime_directory = PROJECT_ROOT / ".tmp"
    try:
        runtime_directory.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            prefix="lenz-preflight-",
            suffix=".tmp",
            dir=runtime_directory,
            delete=True,
        ) as probe:
            probe.write("ready")
            probe.flush()
    except OSError as exc:
        failures.append(
            f"runtime directory is not writable ({runtime_directory}): {exc}"
        )
    if failures:
        raise RuntimeError(
            "The local LENZ environment is incomplete:\n- "
            + "\n- ".join(failures)
        )


def main() -> None:
    try:
        validate_runtime()
    except RuntimeError as exc:
        print(exc)
        raise SystemExit(1) from exc


if __name__ == "__main__":
    main()
