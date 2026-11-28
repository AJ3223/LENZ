from __future__ import annotations

from dataclasses import replace
from datetime import datetime
import unittest
from uuid import uuid4

from lenz.config import PROJECT_ROOT
from lenz.models import Condition, ImportedRow, TagIdentity, TransientImport
from lenz.session_config import SessionConfig
from lenz.tag_analysis.analysis import AnalysisMarker
from lenz.workspace_integration import (
    cleanup_workspace_directory,
    create_workspace_directory,
    load_workspace_event,
    load_workspace_session,
    prepare_event_workspace,
    update_workspace_from_event,
)


class WorkspaceIntegrationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.first = TagIdentity("FLOW-1", "Server", "Map", units="gpm")
        self.second = TagIdentity("TEMP-2", "Server", "Map", units="degF")
        self.manual = TagIdentity(
            "Lab sample",
            "LENZ",
            "MANUAL",
            source_kind="manual",
            import_id="manual-1",
        )
        self.manual_import = TransientImport(
            import_id="manual-1",
            kind="manual",
            name="Lab data",
            original_path="",
            timestamp_column="Date and time",
            source_rows=1,
            tags=(self.manual,),
            rows=(
                ImportedRow(
                    datetime(2026, 7, 1, 12, 0),
                    self.manual,
                    "5",
                    5.0,
                    datetime(2026, 7, 1, 12, 0),
                ),
            ),
        )

    def _session(self) -> SessionConfig:
        return SessionConfig(
            name="Pump review",
            source_label="Local historian snapshot",
            start_text="2026-07-01 00:00:00",
            end_text="2026-07-02 00:00:00",
            selected_tags=(self.first, self.manual),
            conditions=(
                Condition(self.first, ">=", 10.0),
                Condition(self.manual, ">", 1.0),
            ),
            imports=(self.manual_import,),
            u_value_equipment_ids=("HX-1",),
        )

    def test_switching_views_preserves_shared_and_view_specific_state(self) -> None:
        directory = create_workspace_directory()
        try:
            event = prepare_event_workspace(directory, self._session())

            self.assertEqual(event.selected_tags, (self.first, self.manual))
            self.assertEqual(
                event.conditions,
                (
                    Condition(self.first, ">=", 10.0),
                    Condition(self.manual, ">", 1.0),
                ),
            )
            self.assertEqual(event.u_value_equipment_ids, ("HX-1",))

            marker = AnalysisMarker(
                "Cleaning",
                datetime(2026, 7, 1, 12, 0),
            )
            changed_event = replace(
                event,
                selected_tags=(self.second,),
                conditions=(Condition(self.second, "<", 300.0),),
                markers=(marker,),
                reference_marker_index=0,
                connect_discontinuities=True,
            )
            returned = update_workspace_from_event(directory, changed_event)

            self.assertEqual(returned.selected_tags, (self.second,))
            self.assertEqual(
                returned.conditions,
                (Condition(self.second, "<", 300.0),),
            )
            self.assertEqual(returned.imports, (self.manual_import,))

            reopened = prepare_event_workspace(directory, returned)
            self.assertEqual(reopened.markers, (marker,))
            self.assertEqual(reopened.reference_marker_index, 0)
            self.assertTrue(reopened.connect_discontinuities)
            self.assertEqual(
                replace(load_workspace_event(directory), saved_at=""),
                reopened,
            )
            self.assertEqual(
                replace(load_workspace_session(directory), saved_at=""),
                returned,
            )
        finally:
            cleanup_workspace_directory(directory)

    def test_cleanup_only_removes_a_marked_workspace(self) -> None:
        directory = create_workspace_directory()
        prepare_event_workspace(directory, self._session())

        self.assertTrue(cleanup_workspace_directory(directory))
        self.assertFalse(directory.exists())

    def test_event_workspace_can_open_before_values_are_selected(self) -> None:
        directory = create_workspace_directory()
        try:
            empty_session = replace(
                self._session(),
                selected_tags=(),
                conditions=(),
                imports=(),
                u_value_equipment_ids=(),
            )

            event = prepare_event_workspace(directory, empty_session)

            self.assertEqual(event.selected_tags, ())
            self.assertEqual(event.u_value_equipment_ids, ())
            self.assertEqual(event.formulas, ())
        finally:
            cleanup_workspace_directory(directory)

    def test_cleanup_refuses_an_unmarked_directory(self) -> None:
        test_root = PROJECT_ROOT / ".tmp"
        test_root.mkdir(parents=True, exist_ok=True)
        directory = test_root / f"unmarked-{uuid4().hex}"
        directory.mkdir()
        try:
            (directory / "explore.json").write_text("user data", encoding="utf-8")

            self.assertFalse(cleanup_workspace_directory(directory))
            self.assertTrue((directory / "explore.json").exists())
        finally:
            (directory / "explore.json").unlink(missing_ok=True)
            directory.rmdir()


if __name__ == "__main__":
    unittest.main()
