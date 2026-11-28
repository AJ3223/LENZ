from lenz.formulas import FormulaDefinition, FormulaVariable
from lenz.models import TagIdentity
from scripts.sync_saved_config_equations import merge_equations


def _tag(*, server: str = "TestHistorian", map_name: str = "IP_ANALOGMAP"):
    return TagIdentity(
        tag="TEST-TI-004",
        server=server,
        map_name=map_name,
        source_kind="historian",
    )


def _formula(
    formula_id: str,
    name: str,
    expression: str,
    *,
    identity: TagIdentity | None = None,
):
    return FormulaDefinition(
        formula_id=formula_id,
        name=name,
        expression=expression,
        units="degF",
        variables=(FormulaVariable("T", identity or _tag()),),
    )


def test_merge_equations_preserves_existing_and_handles_aliases_and_conflicts():
    existing = _formula("existing-id", "Temperature context", "T + 1")
    alias_duplicate = _formula(
        "duplicate-id",
        "Different duplicate title",
        "T+1",
        identity=_tag(server="TESTHISTORIAN", map_name="IP_AnalogMap"),
    )
    name_and_id_conflict = _formula(
        "existing-id",
        "Temperature context",
        "T + 2",
    )

    result = merge_equations(
        [existing],
        [("HX example", (alias_duplicate, name_and_id_conflict))],
    )

    assert result.equations[0] == existing
    assert result.added_count == 1
    assert result.skipped_count == 1
    assert result.renamed_count == 1
    added = result.equations[1]
    assert added.name == "Temperature context [HX example]"
    assert added.formula_id != existing.formula_id
    assert len({item.formula_id for item in result.equations}) == 2
