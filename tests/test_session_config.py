from __future__ import annotations

import json
import shutil
import unittest
from unittest.mock import patch
from datetime import datetime, timedelta
from pathlib import Path

from lenz.imports import build_manual_import, load_transient_import
from lenz.models import CONDITION_MATCH_ANY, Condition, TagIdentity
from lenz.session_config import (
    SESSION_FORMAT,
    SESSION_VERSION,
    SavedIdentityResolver,
    SessionConfig,
    load_session_config,
    resolve_saved_identities,
    safe_session_filename,
    save_session_config,
)
from lenz.tag_analysis.analysis import PreprocessCondition
from lenz.synthetic_data import write_demo_trend_session


class SessionConfigTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(__file__).parent / "_runtime_sessions"
        self.root.mkdir(exist_ok=True)

    def tearDown(self) -> None:
        shutil.rmtree(self.root, ignore_errors=True)

    def test_generated_demo_session_uses_current_demo_identifiers_and_dates(self) -> None:
        end = datetime(2030, 1, 15, 12)
        with patch.dict("os.environ", {"LENZ_USER_CONFIG_DIR": str(self.root)}):
            session = load_session_config(write_demo_trend_session(end))
        self.assertEqual(session.name, "DEMO-HX-101 temperature trends")
        self.assertEqual(datetime.fromisoformat(session.end_text), end)
        self.assertEqual(datetime.fromisoformat(session.start_text), end - timedelta(hours=12))
        self.assertEqual(len(session.selected_tags), 2)
        self.assertTrue(all(tag.server == "LENZ-DEMO" for tag in session.selected_tags))
        self.assertTrue(all(tag.tag.startswith("DEMO-HX-101-") for tag in session.selected_tags))

    def test_round_trip_embeds_imported_and_manual_values(self) -> None:
        imported_path = self.root / "operator readings.csv"
        imported_path.write_text(
            "Date,Lab Result,Operator Note\n"
            "2026-07-27 07:35:42,18.4,Checked\n",
            encoding="utf-8",
        )
        imported = load_transient_import(imported_path, "data")
        manual = build_manual_import(
            [
                ("2026-07-27 07:36:05", "Target", "19.1"),
                ("2026-07-27 07:37:10", "Comment", "Adjusted"),
            ],
            name="Shift notes",
        )
        live = TagIdentity(
            "FLOW-1",
            "TestHistorian",
            "IP_ANALOGMAP",
            units="lb/h",
        )
        target = next(tag for tag in manual.tags if tag.tag == "Manual: Target")
        session = SessionConfig(
            name="Startup review",
            source_label="Live Aspen IP.21 (read-only)",
            start_text="2026-07-27 07:30:00",
            end_text="2026-07-27 08:00:00",
            selected_tags=(live, imported.tags[0], target),
            conditions=(Condition(target, ">=", 18.0),),
            preprocess_conditions=(
                PreprocessCondition(
                    Condition(target, ">=", 18.0),
                    timedelta(minutes=17),
                ),
            ),
            imports=(imported, manual),
            sample_seconds=7 * 60,
            u_value_equipment_ids=("TEST-HX-013",),
            condition_match_mode=CONDITION_MATCH_ANY,
        )
        config_path = self.root / "startup.json"

        save_session_config(config_path, session)
        imported_path.unlink()
        loaded = load_session_config(config_path)

        self.assertEqual(loaded.name, session.name)
        self.assertEqual(loaded.start_text, session.start_text)
        self.assertEqual(loaded.end_text, session.end_text)
        self.assertEqual(
            [tag.key for tag in loaded.selected_tags],
            [tag.key for tag in session.selected_tags],
        )
        self.assertEqual(len(loaded.imports), 2)
        self.assertEqual(
            [row.value_text for row in loaded.imports[0].rows],
            ["18.4", "Checked"],
        )
        self.assertEqual(
            [row.source_time.second for row in loaded.imports[1].rows],
            [5, 10],
        )
        self.assertEqual(loaded.conditions[0].identity.key, target.key)
        self.assertEqual(loaded.conditions[0].operator, ">=")
        self.assertEqual(
            loaded.preprocess_conditions,
            session.preprocess_conditions,
        )
        self.assertEqual(loaded.u_value_equipment_ids, ("TEST-HX-013",))
        self.assertEqual(loaded.sample_seconds, 7 * 60)
        self.assertEqual(loaded.condition_match_mode, CONDITION_MATCH_ANY)

        legacy_payload = json.loads(config_path.read_text(encoding="utf-8"))
        legacy_payload["version"] = 3
        legacy_payload.pop("condition_match_mode")
        config_path.write_text(json.dumps(legacy_payload), encoding="utf-8")
        self.assertEqual(load_session_config(config_path).condition_match_mode, "all")

    def test_saved_json_does_not_keep_full_source_path(self) -> None:
        source = self.root / "sensitive facility folder" / "measurements.csv"
        source.parent.mkdir()
        source.write_text(
            "Date,Value\n2026-07-27 07:35:42,18.4\n",
            encoding="utf-8",
        )
        imported = load_transient_import(source, "data")
        path = self.root / "config.json"
        save_session_config(
            path,
            SessionConfig(
                name="Local",
                source_label="Live",
                start_text="2026-07-27",
                end_text="2026-07-28",
                selected_tags=imported.tags,
                conditions=(),
                imports=(imported,),
            ),
        )

        text = path.read_text(encoding="utf-8")

        self.assertNotIn(str(source.parent), text)
        self.assertIn(source.name, text)

    def test_negative_import_tag_index_is_rejected(self) -> None:
        manual = build_manual_import(
            [
                ("2026-07-27 07:36:05", "First", "19.1"),
                ("2026-07-27 07:37:10", "Second", "20.2"),
            ],
            name="Shift notes",
        )
        path = self.root / "negative-index.json"
        save_session_config(
            path,
            SessionConfig(
                name="Negative index",
                source_label="Live",
                start_text="2026-07-27",
                end_text="2026-07-28",
                selected_tags=manual.tags,
                conditions=(),
                imports=(manual,),
            ),
        )
        payload = json.loads(path.read_text(encoding="utf-8"))
        payload["imports"][0]["rows"][0]["tag_index"] = -1
        path.write_text(json.dumps(payload), encoding="utf-8")

        with self.assertRaisesRegex(ValueError, "unavailable field"):
            load_session_config(path)

    def test_saved_configuration_rejects_duplicate_imports(self) -> None:
        item = build_manual_import(
            [("2026-07-27 07:35", "Reading", "1")],
            name="Duplicate",
        )
        path = self.root / "duplicate.json"
        save_session_config(
            path,
            SessionConfig(
                name="Duplicate",
                source_label="Live",
                start_text="2026-07-27",
                end_text="2026-07-28",
                selected_tags=item.tags,
                conditions=(),
                imports=(item, item),
            ),
        )

        with self.assertRaisesRegex(ValueError, "duplicate data identifiers"):
            load_session_config(path)

    def test_resolve_saved_identities_uses_current_metadata_and_reports_missing(self) -> None:
        saved = TagIdentity("FLOW-1", "Server", "Map", description="Old")
        current = TagIdentity("FLOW-1", "Server", "Map", description="Current")
        missing = TagIdentity("TEMP-1", "Server", "Map")

        resolved, unavailable = resolve_saved_identities(
            (saved, missing),
            (current,),
        )

        self.assertEqual(resolved, [current])
        self.assertEqual(unavailable, [missing])

    def test_resolve_saved_identities_accepts_case_variants(self) -> None:
        saved_controller = TagIdentity(
            "TEST-TIC-006",
            "TESTHISTORIAN",
            "UNIQ_ANALOGPVMAP",
        )
        saved_temperature = TagIdentity(
            "TEST-TI-005",
            "TestHistorian",
            "IP_AnalogMap",
        )
        current_controller = TagIdentity(
            "TEST-TIC-006",
            "TestHistorian",
            "UNIQ_ANALOGPVMAP",
            description="Current controller metadata",
        )
        current_temperature = TagIdentity(
            "TEST-TI-005",
            "TestHistorian",
            "IP_ANALOGMAP",
            description="Current temperature metadata",
        )

        resolved, unavailable = resolve_saved_identities(
            (saved_controller, saved_temperature),
            (current_controller, current_temperature),
        )

        self.assertEqual(
            resolved,
            [current_controller, current_temperature],
        )
        self.assertEqual(unavailable, [])

    def test_saved_identity_resolver_matches_the_same_server(self) -> None:
        saved = TagIdentity("VALVE", "TestHistorian", "IP_AnalogMap")
        same_server = TagIdentity("VALVE", "TestHistorian", "IP_ANALOGMAP")
        alias_server = TagIdentity("VALVE", "TEST-ALIAS", "IP_ANALOGMAP")

        resolver = SavedIdentityResolver((alias_server, same_server))

        self.assertEqual(resolver.resolve(saved), same_server)

    def test_saved_identity_resolver_does_not_guess_ambiguous_case_variants(self) -> None:
        saved = TagIdentity("TEMP", "testhistorian", "IP_AnalogMap")
        duplicate_case_variants = (
            TagIdentity("TEMP", "TestHistorian", "IP_ANALOGMAP"),
            TagIdentity("TEMP", "TESTHISTORIAN", "IP_ANALOGMAP"),
        )
        wrong_map = TagIdentity("TEMP", "TestHistorian", "OTHER_MAP")

        resolver = SavedIdentityResolver((*duplicate_case_variants, wrong_map))

        self.assertIsNone(resolver.resolve(saved))
        self.assertIsNone(
            SavedIdentityResolver((wrong_map,)).resolve(saved)
        )

    def test_filename_is_safe_and_version_is_checked(self) -> None:
        self.assertEqual(
            safe_session_filename("Unit 12: startup / review"),
            "Unit 12_ startup _ review.json",
        )
        path = self.root / "bad.json"
        path.write_text(
            json.dumps(
                {
                    "format": SESSION_FORMAT,
                    "version": 99,
                }
            ),
            encoding="utf-8",
        )
        with self.assertRaisesRegex(ValueError, f"supports {SESSION_VERSION}"):
            load_session_config(path)


if __name__ == "__main__":
    unittest.main()
