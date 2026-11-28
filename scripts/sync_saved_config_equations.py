from __future__ import annotations

import argparse
import ast
import hashlib
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Iterable, Sequence

from lenz.config import user_config_path
from lenz.formulas import (
    FormulaDefinition,
    FormulaVariable,
    load_saved_equations,
    normalize_expression,
    normalize_plot_style,
    save_saved_equations,
    validate_formula_definitions,
)
from lenz.models import TagIdentity
from lenz.session_config import list_session_configs, load_session_config


@dataclass(frozen=True)
class SyncRecord:
    configuration: str
    original_name: str
    saved_name: str
    status: str


@dataclass(frozen=True)
class SyncResult:
    equations: tuple[FormulaDefinition, ...]
    records: tuple[SyncRecord, ...]

    @property
    def added_count(self) -> int:
        return sum(record.status == "added" for record in self.records)

    @property
    def skipped_count(self) -> int:
        return sum(record.status == "already present" for record in self.records)

    @property
    def renamed_count(self) -> int:
        return sum(
            record.status == "added" and record.original_name != record.saved_name
            for record in self.records
        )


def _identity_signature(identity: TagIdentity) -> tuple[str, ...]:
    source_kind = identity.source_kind.strip().casefold()
    if source_kind == "formula":
        # Formula identifiers may be regenerated when configurations are merged.
        # Names are unique within a configuration and remain the stable dependency.
        return source_kind, identity.tag.strip().casefold()
    server = identity.server.strip().casefold()
    return (
        source_kind,
        server,
        identity.map_name.strip().casefold(),
        identity.tag.strip().casefold(),
        identity.import_id.strip().casefold(),
    )


def equation_signature(definition: FormulaDefinition) -> tuple[object, ...]:
    expression = normalize_expression(definition.expression)
    expression_tree = ast.dump(
        ast.parse(expression, mode="eval"),
        annotate_fields=True,
        include_attributes=False,
    )
    variables = tuple(
        sorted(
            (
                variable.symbol,
                _identity_signature(variable.identity),
            )
            for variable in definition.variables
        )
    )
    return (
        expression_tree,
        definition.units.strip().casefold(),
        normalize_plot_style(definition.plot_style),
        variables,
    )


def _unique_formula_id(
    definition: FormulaDefinition,
    configuration: str,
    used_ids: set[str],
) -> str:
    if definition.formula_id and definition.formula_id not in used_ids:
        return definition.formula_id
    seed = "|".join(
        (
            configuration,
            definition.name,
            normalize_expression(definition.expression),
        )
    )
    counter = 0
    while True:
        suffix = "" if counter == 0 else f"|{counter}"
        candidate = hashlib.sha1(f"{seed}{suffix}".encode()).hexdigest()[:12]
        if candidate not in used_ids:
            return candidate
        counter += 1


def _unique_name(name: str, configuration: str, used_names: set[str]) -> str:
    if name.casefold() not in used_names:
        return name
    base = f"{name} [{configuration}]"
    candidate = base
    counter = 2
    while candidate.casefold() in used_names:
        candidate = f"{base} ({counter})"
        counter += 1
    return candidate


def _remap_formula_dependencies(
    definition: FormulaDefinition,
    dependency_ids: dict[str, str],
    dependency_names: dict[str, str],
) -> FormulaDefinition:
    variables: list[FormulaVariable] = []
    for variable in definition.variables:
        identity = variable.identity
        if identity.source_kind == "formula":
            old_id = identity.import_id or identity.map_name
            new_id = dependency_ids.get(old_id, old_id)
            new_name = dependency_names.get(old_id, identity.tag)
            identity = replace(
                identity,
                tag=new_name,
                map_name=new_id,
                import_id=new_id,
            )
        variables.append(FormulaVariable(variable.symbol, identity))
    return replace(definition, variables=tuple(variables))


def merge_equations(
    existing: Sequence[FormulaDefinition],
    configurations: Iterable[tuple[str, Sequence[FormulaDefinition]]],
) -> SyncResult:
    merged = list(existing)
    signatures = {equation_signature(item): item for item in existing}
    used_names = {item.name.casefold() for item in existing}
    used_ids = {item.formula_id for item in existing}
    records: list[SyncRecord] = []

    for configuration, definitions in configurations:
        dependency_ids: dict[str, str] = {}
        dependency_names: dict[str, str] = {}
        for original in definitions:
            candidate = _remap_formula_dependencies(
                original,
                dependency_ids,
                dependency_names,
            )
            signature = equation_signature(candidate)
            equivalent = signatures.get(signature)
            if equivalent is not None:
                dependency_ids[original.formula_id] = equivalent.formula_id
                dependency_names[original.formula_id] = equivalent.name
                records.append(
                    SyncRecord(
                        configuration,
                        original.name,
                        equivalent.name,
                        "already present",
                    )
                )
                continue

            saved_name = _unique_name(candidate.name, configuration, used_names)
            saved_id = _unique_formula_id(candidate, configuration, used_ids)
            candidate = replace(
                candidate,
                formula_id=saved_id,
                name=saved_name,
            )
            merged.append(candidate)
            signatures[signature] = candidate
            used_names.add(saved_name.casefold())
            used_ids.add(saved_id)
            dependency_ids[original.formula_id] = saved_id
            dependency_names[original.formula_id] = saved_name
            records.append(
                SyncRecord(
                    configuration,
                    original.name,
                    saved_name,
                    "added",
                )
            )

    return SyncResult(tuple(merged), tuple(records))


def _configuration_equations(
    sessions_directory: Path,
) -> tuple[list[tuple[str, tuple[FormulaDefinition, ...]]], int]:
    configurations: list[tuple[str, tuple[FormulaDefinition, ...]]] = []
    paths = list_session_configs(sessions_directory)
    for _label, path in paths.items():
        session = load_session_config(path)
        available_inputs = list(session.selected_tags)
        for imported in session.imports:
            available_inputs.extend(imported.tags)
        ordered = validate_formula_definitions(session.formulas, available_inputs)
        configurations.append((session.name, ordered))
    return configurations, len(paths)


def sync_saved_config_equations(
    sessions_directory: Path,
    library_path: Path,
    *,
    dry_run: bool = False,
) -> tuple[SyncResult, int, int]:
    existing = load_saved_equations(library_path)
    configurations, configuration_count = _configuration_equations(
        sessions_directory
    )
    result = merge_equations(existing, configurations)
    if not dry_run:
        save_saved_equations(result.equations, library_path)
        reloaded = load_saved_equations(library_path)
        if {item.formula_id for item in reloaded} != {
            item.formula_id for item in result.equations
        }:
            raise RuntimeError("The saved-equation library did not reload completely.")
    return result, configuration_count, len(existing)


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Merge formulas from saved configurations into the equation library."
    )
    parser.add_argument(
        "--sessions-dir",
        type=Path,
        default=user_config_path("saved_sessions"),
    )
    parser.add_argument(
        "--library",
        type=Path,
        default=user_config_path("saved_equations.json"),
    )
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    result, configuration_count, existing_count = sync_saved_config_equations(
        args.sessions_dir,
        args.library,
        dry_run=args.dry_run,
    )
    renamed = [
        record
        for record in result.records
        if record.status == "added" and record.original_name != record.saved_name
    ]
    print(
        f"Scanned {configuration_count} configurations and "
        f"{len(result.records)} equations."
    )
    print(
        f"Existing: {existing_count}; added: {result.added_count}; "
        f"already present: {result.skipped_count}; "
        f"library total: {len(result.equations)}."
    )
    for record in renamed:
        print(
            f"Renamed {record.original_name!r} from {record.configuration!r} "
            f"to {record.saved_name!r}."
        )
    print("Dry run only; no file was changed." if args.dry_run else f"Saved {args.library}.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
