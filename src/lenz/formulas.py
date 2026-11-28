from __future__ import annotations

import ast
import json
import math
import re
from dataclasses import asdict, dataclass, replace
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence
from uuid import uuid4

from .config import PROJECT_ROOT, user_config_path
from .models import TagIdentity


PLOT_STYLE_LINE = "line"
PLOT_STYLE_POINTS = "points"
PLOT_STYLE_VERTICAL = "vertical"
PLOT_STYLES = (PLOT_STYLE_LINE, PLOT_STYLE_POINTS, PLOT_STYLE_VERTICAL)
PLOT_STYLE_LABELS = {
    PLOT_STYLE_LINE: "Line",
    PLOT_STYLE_POINTS: "Points only",
    PLOT_STYLE_VERTICAL: "Vertical marker at each point",
}
HEAT_CAPACITY_PATH = PROJECT_ROOT / "config" / "heat_capacities.json"
HEAT_EXCHANGER_AREA_PATH = (
    PROJECT_ROOT / "config" / "heat_exchanger_areas.json"
)
SAVED_EQUATION_LIBRARY_FORMAT = "lenz-equation-library"
SAVED_EQUATION_LIBRARY_VERSION = 1
MAX_SAVED_EQUATIONS = 500


def saved_equation_library_path() -> Path:
    """Resolve the equation library inside an optional isolated user workspace."""
    return user_config_path("saved_equations.json")


@dataclass(frozen=True)
class FormulaVariable:
    symbol: str
    identity: TagIdentity


@dataclass(frozen=True)
class SeriesStyle:
    identity: TagIdentity
    style: str = PLOT_STYLE_LINE


@dataclass(frozen=True)
class FormulaDefinition:
    formula_id: str
    name: str
    expression: str
    units: str
    variables: tuple[FormulaVariable, ...]
    plot_style: str = PLOT_STYLE_LINE

    @property
    def identity(self) -> TagIdentity:
        return TagIdentity(
            tag=self.name,
            server="CALCULATED",
            map_name=self.formula_id,
            area="Calculated",
            description=f"Formula: {self.expression}",
            units=self.units,
            source_kind="formula",
            import_id=self.formula_id,
            numeric=True,
        )


@dataclass(frozen=True)
class HeatCapacity:
    name: str
    value: float
    units: str = "Btu/lbm-°F"
    note: str = ""


@dataclass(frozen=True)
class HeatExchangerArea:
    equipment_number: str
    area_ft2: float
    service: str = ""
    note: str = ""


DEFAULT_HEAT_CAPACITIES = (
    HeatCapacity("Water (liquid, ~77 °F)", 1.000, note="Approximate reference value"),
    HeatCapacity("Steam (~392 °F)", 0.497, note="Approximate reference value"),
    HeatCapacity("Air (~77 °F)", 0.240, note="Approximate reference value"),
    HeatCapacity("Nitrogen (~77 °F)", 0.248, note="Approximate reference value"),
    HeatCapacity("Carbon dioxide (~77 °F)", 0.202, note="Approximate reference value"),
    HeatCapacity("Stainless steel 304 (~77 °F)", 0.119, note="Approximate reference value"),
    HeatCapacity("Carbon steel (~77 °F)", 0.117, note="Approximate reference value"),
    HeatCapacity("Aluminum (~77 °F)", 0.214, note="Approximate reference value"),
)


def new_formula(
    name: str,
    expression: str,
    units: str,
    variables: Iterable[FormulaVariable],
    *,
    plot_style: str = PLOT_STYLE_LINE,
) -> FormulaDefinition:
    return FormulaDefinition(
        formula_id=uuid4().hex[:12],
        name=name.strip(),
        expression=expression.strip(),
        units=units.strip(),
        variables=tuple(variables),
        plot_style=normalize_plot_style(plot_style),
    )


def normalize_plot_style(value: str) -> str:
    return value if value in PLOT_STYLES else PLOT_STYLE_LINE


def lmtd(delta_t_1: float, delta_t_2: float) -> float:
    """Log-mean temperature difference; equal endpoints use their common value."""
    first = float(delta_t_1)
    second = float(delta_t_2)
    if first <= 0 or second <= 0:
        raise ValueError("LMTD temperature differences must be positive.")
    if math.isclose(first, second, rel_tol=1e-12, abs_tol=1e-12):
        return (first + second) / 2.0
    return (first - second) / math.log(first / second)


def u_value(heat_duty: float, area: float, delta_t: float) -> float:
    """Overall heat-transfer coefficient U = Q / (A * delta-T)."""
    area_value = float(area)
    delta_value = float(delta_t)
    if area_value == 0 or delta_value == 0:
        raise ValueError("U-value area and temperature difference must be non-zero.")
    return float(heat_duty) / (area_value * delta_value)


_FUNCTIONS = {
    "abs": abs,
    "exp": math.exp,
    "ln": math.log,
    "log": math.log,
    "log10": math.log10,
    "sqrt": math.sqrt,
    "min": min,
    "max": max,
    "pow": pow,
    "lmtd": lmtd,
    "u_value": u_value,
}
_CONSTANTS = {"pi": math.pi, "e": math.e}
_ALLOWED_BINARY = (ast.Add, ast.Sub, ast.Mult, ast.Div, ast.Pow, ast.Mod)
_ALLOWED_UNARY = (ast.UAdd, ast.USub)


class _FormulaValidator(ast.NodeVisitor):
    def __init__(self, symbols: set[str]):
        self.symbols = symbols

    def generic_visit(self, node):
        allowed = (
            ast.Expression,
            ast.Load,
            ast.Constant,
            ast.Name,
            ast.Call,
            ast.BinOp,
            ast.UnaryOp,
        )
        if not isinstance(node, allowed):
            raise ValueError(f"Formula item {type(node).__name__} is not allowed.")
        super().generic_visit(node)

    def visit_BinOp(self, node: ast.BinOp):
        if not isinstance(node.op, _ALLOWED_BINARY):
            raise ValueError("That formula operator is not supported.")
        self.visit(node.left)
        self.visit(node.right)

    def visit_UnaryOp(self, node: ast.UnaryOp):
        if not isinstance(node.op, _ALLOWED_UNARY):
            raise ValueError("That unary formula operator is not supported.")
        self.visit(node.operand)

    def visit_Name(self, node: ast.Name):
        if node.id not in self.symbols | _FUNCTIONS.keys() | _CONSTANTS.keys():
            raise ValueError(f"Unknown formula name {node.id!r}.")

    def visit_Call(self, node: ast.Call):
        if not isinstance(node.func, ast.Name) or node.func.id not in _FUNCTIONS:
            raise ValueError("Only the listed LENZ formula functions are allowed.")
        if node.keywords:
            raise ValueError("Named formula arguments are not supported.")
        for argument in node.args:
            self.visit(argument)


def normalize_expression(expression: str) -> str:
    # Engineers commonly type ^ for exponentiation.
    return re.sub(r"(?<!\*)\^(?!\*)", "**", expression.strip())


def compile_formula(definition: FormulaDefinition):
    if not definition.name.strip():
        raise ValueError("Enter a calculated-series name.")
    expression = normalize_expression(definition.expression)
    if not expression:
        raise ValueError("Enter a formula.")
    symbols = [variable.symbol for variable in definition.variables]
    if len(symbols) != len(set(symbols)):
        raise ValueError("Formula variable symbols must be unique.")
    for symbol in symbols:
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", symbol):
            raise ValueError(f"Formula symbol {symbol!r} is not valid.")
        if symbol in _FUNCTIONS or symbol in _CONSTANTS:
            raise ValueError(f"Formula symbol {symbol!r} is reserved.")
    tree = ast.parse(expression, mode="eval")
    _FormulaValidator(set(symbols)).visit(tree)
    return compile(tree, f"<LENZ formula {definition.name}>", "eval")


def validate_formula_definitions(
    definitions: Sequence[FormulaDefinition],
    available_inputs: Iterable[TagIdentity] | None = None,
) -> tuple[FormulaDefinition, ...]:
    """Validate dependencies and return formulas in evaluation order."""
    ordered_input = tuple(definitions)
    names = [definition.name.casefold() for definition in ordered_input]
    if len(names) != len(set(names)):
        raise ValueError("Calculated-series names must be unique.")
    formula_ids = [definition.formula_id for definition in ordered_input]
    if len(formula_ids) != len(set(formula_ids)):
        raise ValueError("Calculated-series identifiers must be unique.")
    by_formula_id = {
        definition.formula_id: definition
        for definition in ordered_input
    }
    canonical_input: list[FormulaDefinition] = []
    for definition in ordered_input:
        variables = tuple(
            FormulaVariable(
                variable.symbol,
                by_formula_id[
                    variable.identity.import_id
                    or variable.identity.map_name
                ].identity,
            )
            if (
                variable.identity.source_kind == "formula"
                and (
                    variable.identity.import_id
                    or variable.identity.map_name
                )
                in by_formula_id
            )
            else variable
            for variable in definition.variables
        )
        canonical_input.append(replace(definition, variables=variables))
    ordered_input = tuple(canonical_input)
    for definition in ordered_input:
        compile_formula(definition)

    by_key = {definition.identity.key: definition for definition in ordered_input}
    available_keys = (
        None
        if available_inputs is None
        else {
            identity.key
            for identity in available_inputs
            if identity.source_kind != "formula"
        }
    )
    dependencies: dict[
        tuple[str, str, str],
        set[tuple[str, str, str]],
    ] = {}
    for definition in ordered_input:
        definition_key = definition.identity.key
        required: set[tuple[str, str, str]] = set()
        for variable in definition.variables:
            key = variable.identity.key
            if key == definition_key:
                raise ValueError(
                    f"Calculated value {definition.name!r} cannot use itself."
                )
            if key in by_key:
                required.add(key)
                continue
            if variable.identity.source_kind == "formula":
                raise ValueError(
                    f"Calculated value {definition.name!r} uses a calculated "
                    f"input {variable.identity.tag!r} that no longer exists."
                )
            if available_keys is not None and key not in available_keys:
                raise ValueError(
                    f"Calculated value {definition.name!r} uses unavailable "
                    f"input {variable.identity.tag!r}. Re-add the input or edit "
                    "the formula."
                )
        dependencies[definition_key] = required

    result: list[FormulaDefinition] = []
    resolved: set[tuple[str, str, str]] = set()
    pending = list(ordered_input)
    while pending:
        ready = [
            definition
            for definition in pending
            if dependencies[definition.identity.key] <= resolved
        ]
        if not ready:
            cycle_names = ", ".join(definition.name for definition in pending)
            raise ValueError(
                "Calculated values contain a circular dependency: " + cycle_names
            )
        for definition in ready:
            result.append(definition)
            resolved.add(definition.identity.key)
            pending.remove(definition)
    return tuple(result)


def evaluate_formula(definition: FormulaDefinition, values: Mapping[str, float]) -> float:
    code = compile_formula(definition)
    environment = {**_FUNCTIONS, **_CONSTANTS}
    for variable in definition.variables:
        if variable.symbol not in values:
            raise ValueError(f"Missing value for {variable.symbol}.")
        environment[variable.symbol] = float(values[variable.symbol])
    result = float(eval(code, {"__builtins__": {}}, environment))
    if not math.isfinite(result):
        raise ValueError("Formula result is not finite.")
    return result


def calculate_formula_rows(
    definitions: Sequence[FormulaDefinition],
    rows: Sequence[Sequence[object]],
) -> tuple[tuple[object, ...], ...]:
    """Evaluate formulas at timestamps where every bound source value exists."""
    if not definitions:
        return ()
    by_timestamp: dict[datetime, dict[tuple[str, str, str], float]] = {}
    for row in rows:
        if len(row) < 8 or not isinstance(row[0], datetime):
            continue
        try:
            value = float(str(row[2]).replace(",", ""))
        except (TypeError, ValueError):
            continue
        if not math.isfinite(value):
            continue
        key = (str(row[6]), str(row[7]), str(row[1]))
        by_timestamp.setdefault(row[0], {})[key] = value

    ordered_definitions = validate_formula_definitions(definitions)
    compiled = [
        (definition, compile_formula(definition))
        for definition in ordered_definitions
    ]
    output: list[tuple[object, ...]] = []
    for timestamp in sorted(by_timestamp):
        source_values = by_timestamp[timestamp]
        for definition, code in compiled:
            environment = {**_FUNCTIONS, **_CONSTANTS}
            missing = False
            for variable in definition.variables:
                value = source_values.get(variable.identity.key)
                if value is None:
                    missing = True
                    break
                environment[variable.symbol] = value
            if missing:
                continue
            try:
                result = float(eval(code, {"__builtins__": {}}, environment))
            except (ArithmeticError, ValueError, OverflowError):
                continue
            if not math.isfinite(result):
                continue
            identity = definition.identity
            output.append(
                (
                    timestamp,
                    identity.tag,
                    result,
                    identity.units,
                    identity.area,
                    identity.description,
                    identity.server,
                    identity.map_name,
                    timestamp,
                )
            )
            # A later definition can bind an earlier calculated identity.
            source_values[identity.key] = result
    return tuple(output)


def formula_to_dict(definition: FormulaDefinition) -> dict[str, Any]:
    return {
        "formula_id": definition.formula_id,
        "name": definition.name,
        "expression": definition.expression,
        "units": definition.units,
        "plot_style": definition.plot_style,
        "variables": [
            {"symbol": item.symbol, "identity": asdict(item.identity)}
            for item in definition.variables
        ],
    }


def formula_from_dict(payload: Any) -> FormulaDefinition:
    if not isinstance(payload, dict):
        raise ValueError("A saved formula is not valid.")
    variables = []
    for item in payload.get("variables", ()):
        if not isinstance(item, dict) or not isinstance(item.get("identity"), dict):
            raise ValueError("A saved formula variable is not valid.")
        variables.append(
            FormulaVariable(
                str(item.get("symbol", "")).strip(),
                TagIdentity(**item["identity"]),
            )
        )
    definition = FormulaDefinition(
        formula_id=str(payload.get("formula_id", "")).strip() or uuid4().hex[:12],
        name=str(payload.get("name", "")).strip(),
        expression=str(payload.get("expression", "")).strip(),
        units=str(payload.get("units", "")).strip(),
        variables=tuple(variables),
        plot_style=normalize_plot_style(str(payload.get("plot_style", ""))),
    )
    compile_formula(definition)
    return definition


def _validate_saved_equations(
    definitions: Sequence[FormulaDefinition],
) -> list[FormulaDefinition]:
    if len(definitions) > MAX_SAVED_EQUATIONS:
        raise ValueError(
            f"The saved-equation library supports up to {MAX_SAVED_EQUATIONS} equations."
        )
    cleaned: list[FormulaDefinition] = []
    names: set[str] = set()
    formula_ids: set[str] = set()
    for definition in definitions:
        normalized = replace(
            definition,
            name=definition.name.strip(),
            expression=definition.expression.strip(),
            units=definition.units.strip(),
            plot_style=normalize_plot_style(definition.plot_style),
        )
        compile_formula(normalized)
        name_key = normalized.name.casefold()
        if name_key in names:
            raise ValueError(f"Duplicate saved equation name {normalized.name!r}.")
        if normalized.formula_id in formula_ids:
            raise ValueError(
                f"Duplicate saved equation identifier {normalized.formula_id!r}."
            )
        names.add(name_key)
        formula_ids.add(normalized.formula_id)
        cleaned.append(normalized)
    cleaned.sort(key=lambda item: item.name.casefold())
    return cleaned


def load_saved_equations(
    path: Path | None = None,
) -> list[FormulaDefinition]:
    path = saved_equation_library_path() if path is None else path
    if not path.exists():
        return []
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(payload, dict):
            raise ValueError("The equation-library file is not an object.")
        if payload.get("format") != SAVED_EQUATION_LIBRARY_FORMAT:
            raise ValueError("The equation-library format is not recognized.")
        if int(payload.get("version", 0)) != SAVED_EQUATION_LIBRARY_VERSION:
            raise ValueError("The equation-library version is not supported.")
        formula_payloads = payload.get("equations", ())
        if not isinstance(formula_payloads, list):
            raise ValueError("The saved equations are not a list.")
        definitions = [formula_from_dict(item) for item in formula_payloads]
        return _validate_saved_equations(definitions)
    except (OSError, TypeError, ValueError, json.JSONDecodeError) as exc:
        raise ValueError(f"Could not read the saved-equation library: {exc}") from exc


def save_saved_equations(
    definitions: Sequence[FormulaDefinition],
    path: Path | None = None,
) -> Path:
    path = saved_equation_library_path() if path is None else path
    cleaned = _validate_saved_equations(definitions)
    payload = {
        "format": SAVED_EQUATION_LIBRARY_FORMAT,
        "version": SAVED_EQUATION_LIBRARY_VERSION,
        "saved_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "equations": [formula_to_dict(item) for item in cleaned],
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.tmp")
    temporary.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    temporary.replace(path)
    return path


def load_heat_capacities(path: Path | None = None) -> list[HeatCapacity]:
    if path is None:
        override = user_config_path("heat_capacities.json")
        path = override if override.exists() else HEAT_CAPACITY_PATH
    if not path.exists():
        return list(DEFAULT_HEAT_CAPACITIES)
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
        result = [
            HeatCapacity(
                name=str(item["name"]).strip(),
                value=float(item["value"]),
                units=str(item.get("units", "Btu/lbm-°F")).strip(),
                note=str(item.get("note", "")).strip(),
            )
            for item in payload
        ]
    except (OSError, ValueError, TypeError, KeyError, json.JSONDecodeError) as exc:
        raise ValueError(f"Could not read saved heat capacities: {exc}") from exc
    if any(
        not item.name or not math.isfinite(item.value) or item.value <= 0
        for item in result
    ):
        raise ValueError("A saved heat-capacity entry is invalid.")
    return result


def save_heat_capacities(
    values: Sequence[HeatCapacity],
    path: Path | None = None,
) -> Path:
    path = path if path is not None else user_config_path("heat_capacities.json")
    cleaned: list[HeatCapacity] = []
    names: set[str] = set()
    for item in values:
        name = item.name.strip()
        if not name:
            raise ValueError("Every heat-capacity entry needs a name.")
        if name.casefold() in names:
            raise ValueError(f"Duplicate material name {name!r}.")
        if not math.isfinite(float(item.value)) or float(item.value) <= 0:
            raise ValueError(
                f"Heat capacity for {name!r} must be a positive finite value."
            )
        names.add(name.casefold())
        cleaned.append(
            HeatCapacity(name, float(item.value), item.units.strip(), item.note.strip())
        )
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.tmp")
    temporary.write_text(
        json.dumps([asdict(item) for item in cleaned], indent=2),
        encoding="utf-8",
    )
    temporary.replace(path)
    return path


def load_heat_exchanger_areas(path: Path | None = None) -> list[HeatExchangerArea]:
    if path is None:
        override = user_config_path("heat_exchanger_areas.json")
        path = override if override.exists() else HEAT_EXCHANGER_AREA_PATH
    if not path.exists():
        return []
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
        result = [
            HeatExchangerArea(
                equipment_number=str(item["equipment_number"]).strip().upper(),
                area_ft2=float(item["area_ft2"]),
                service=str(item.get("service", "")).strip(),
                note=str(item.get("note", "")).strip(),
            )
            for item in payload
        ]
    except (OSError, ValueError, TypeError, KeyError, json.JSONDecodeError) as exc:
        raise ValueError(f"Could not read saved heat-exchanger areas: {exc}") from exc
    if any(
        not item.equipment_number
        or not math.isfinite(item.area_ft2)
        or item.area_ft2 <= 0
        for item in result
    ):
        raise ValueError("A saved heat-exchanger area entry is invalid.")
    return sorted(result, key=lambda item: item.equipment_number.casefold())


def save_heat_exchanger_areas(
    values: Sequence[HeatExchangerArea],
    path: Path | None = None,
) -> Path:
    path = path if path is not None else user_config_path("heat_exchanger_areas.json")
    cleaned: list[HeatExchangerArea] = []
    equipment_numbers: set[str] = set()
    for item in values:
        equipment_number = item.equipment_number.strip().upper()
        if not equipment_number:
            raise ValueError("Every heat exchanger needs an equipment number.")
        if equipment_number.casefold() in equipment_numbers:
            raise ValueError(
                f"Duplicate heat-exchanger equipment number {equipment_number!r}."
            )
        area = float(item.area_ft2)
        if not math.isfinite(area) or area <= 0:
            raise ValueError(
                f"Area for {equipment_number!r} must be a positive finite value."
            )
        equipment_numbers.add(equipment_number.casefold())
        cleaned.append(
            HeatExchangerArea(
                equipment_number,
                area,
                item.service.strip(),
                item.note.strip(),
            )
        )
    cleaned.sort(key=lambda item: item.equipment_number.casefold())
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.tmp")
    temporary.write_text(
        json.dumps([asdict(item) for item in cleaned], indent=2),
        encoding="utf-8",
    )
    temporary.replace(path)
    return path
