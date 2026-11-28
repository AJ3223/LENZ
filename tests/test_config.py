from __future__ import annotations

from datetime import datetime, timedelta
import os
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from lenz.config import (
    DEFAULT_SYNTHETIC_DB_PATH,
    LIVE_MODE_ENV,
    SNAPSHOT_DB_PATH_ENV,
    SNAPSHOT_MODE_ENV,
    PROJECT_ROOT,
    USER_CONFIG_DIR_ENV,
    default_source,
    user_config_path,
)
from lenz.live_ip21 import (
    _catalog_script,
    _chunks,
    _is_numeric_map,
    _live_module,
    _numeric,
    iter_history,
    list_tags,
    validate_history_connection,
)
from lenz.models import TagIdentity


class SourceConfigurationTests(unittest.TestCase):
    def test_user_config_path_honors_isolated_workspace(self) -> None:
        root = Path(r"C:\ExampleWorkspace\PL_Tests\QA_Workspace")
        with patch.dict(os.environ, {USER_CONFIG_DIR_ENV: str(root)}):
            path = user_config_path("saved_sessions")

        self.assertEqual(path, root / "saved_sessions")

    def test_user_config_path_preserves_repository_default(self) -> None:
        with patch.dict(os.environ, {USER_CONFIG_DIR_ENV: ""}):
            path = user_config_path("saved_sessions")

        self.assertEqual(path, PROJECT_ROOT / ".lenz" / "saved_sessions")

    def test_default_is_fictional_and_live_requires_opt_in(self) -> None:
        with patch.dict(
            os.environ,
            {
                SNAPSHOT_MODE_ENV: "",
                SNAPSHOT_DB_PATH_ENV: "",
            },
        ):
            source = default_source()

        self.assertEqual(source.kind, "duckdb")
        self.assertEqual(source.path, DEFAULT_SYNTHETIC_DB_PATH)
        with patch.dict(os.environ, {LIVE_MODE_ENV: "1"}):
            live = default_source()
        self.assertEqual(live.kind, "live-ip21")
        self.assertIsNone(live.path)

    def test_live_historian_bridge_is_bundled_with_lenz(self) -> None:
        with (
            patch(
                "lenz.live_ip21._load_private_environment",
                return_value=Path("config/ip21.env"),
            ),
            patch.dict(
                os.environ,
                {"LENZ_IP21_BRIDGE_ROOT": r"Z:\missing-external-bridge"},
                clear=False,
            ),
        ):
            module = _live_module()

        module_path = Path(module.__file__).resolve()
        self.assertEqual(module.__name__, "lenz.aspen_bridge.live_historian")
        self.assertEqual(module_path.parent.name, "aspen_bridge")
        self.assertEqual(module_path.parents[1].name, "lenz")

    def test_bundled_bridge_reads_lenz_settings_directly(self) -> None:
        with (
            patch(
                "lenz.live_ip21._load_private_environment",
                return_value=Path("config/ip21.env"),
            ),
            patch.dict(
                os.environ,
                {
                    "LENZ_IP21_ENABLED": "1",
                    "LENZ_IP21_CONNECTION_STRING": "test connection",
                    "LENZ_IP21_TRANSPORT": "process-data",
                    "LENZ_IP21_MAX_TAGS": "37",
                },
                clear=True,
            ),
        ):
            config = _live_module().live_historian_config()

        self.assertTrue(config.enabled)
        self.assertEqual(config.connection_string, "test connection")
        self.assertEqual(config.transport, "process-data")
        self.assertEqual(config.max_tags, 37)

    def test_opt_in_local_snapshot_source_is_read_only_duckdb_spec(self) -> None:
        path = Path(r"C:\temporary\ip21.duckdb")
        with patch.dict(
            os.environ,
            {
                SNAPSHOT_MODE_ENV: "1",
                SNAPSHOT_DB_PATH_ENV: str(path),
            },
        ):
            source = default_source()

        self.assertEqual(source.kind, "duckdb")
        self.assertEqual(source.path, path)
        self.assertEqual(source.table, "ip21_history_rollup_1min")
        self.assertEqual(source.timestamp_column, "time_stamp")
        self.assertEqual(source.value_column, "value")

    def test_live_catalog_reads_engineering_units_and_descriptions(self) -> None:
        script = _catalog_script()

        self.assertIn("$descriptionIndex = $selectColumns.Count", script)
        self.assertIn("$unitsIndex = $selectColumns.Count", script)
        self.assertIn("description = $description", script)
        self.assertIn("units = $units", script)

    def test_live_chunks_overlap_boundaries_without_data_gaps(self) -> None:
        chunks = list(
            _chunks(
                datetime(2026, 7, 1, 0, 0),
                datetime(2026, 7, 1, 0, 3),
                1,
                sample_seconds=30,
            )
        )

        self.assertEqual(
            [start for start, _end in chunks],
            [
                datetime(2026, 7, 1, 0, 0),
                datetime(2026, 7, 1, 0, 1),
                datetime(2026, 7, 1, 0, 2),
            ],
        )

    def test_live_numeric_values_reject_nan_and_infinity(self) -> None:
        self.assertIsNone(_numeric("nan"))
        self.assertIsNone(_numeric("inf"))
        self.assertEqual(_numeric("1,234.5"), 1234.5)

    def test_text_maps_are_not_offered_as_numeric_variables(self) -> None:
        self.assertFalse(_is_numeric_map("IP_TEXTMAP"))
        self.assertTrue(_is_numeric_map("UNIQ_ANALOGPVMAP"))

    def test_live_history_uses_the_latest_value_in_each_visible_minute(self) -> None:
        tag = TagIdentity("FLOW", "TestHistorian", "UNIQ_ANALOGPVMAP")

        class FakeBridge:
            @staticmethod
            def live_historian_config():
                return SimpleNamespace(max_window_minutes=60)

            @staticmethod
            def live_historian_status():
                return {"available": True}

            @staticmethod
            def live_historian_history(*_args, **_kwargs):
                return {
                    "available": True,
                    "tags": [
                        {
                            "server": tag.server,
                            "map": tag.map_name,
                            "tag": tag.tag,
                            "series": [
                                {
                                    "ts": "2026-07-27T12:35:10+00:00",
                                    "value": 1,
                                },
                                {
                                    "ts": "2026-07-27T12:35:50+00:00",
                                    "value": 2,
                                },
                            ],
                        }
                    ],
                }

        with patch(
            "lenz.live_ip21._live_module",
            return_value=FakeBridge(),
        ):
            rows = list(
                iter_history(
                    [tag],
                    datetime(2026, 7, 27, 7, 35),
                    datetime(2026, 7, 27, 7, 35),
                )
            )

        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0][2], 2.0)
        self.assertEqual(rows[0][8], datetime(2026, 7, 27, 7, 35, 50))

    def test_live_discrete_history_preserves_every_exact_transition(self) -> None:
        tag = TagIdentity("FILTER", "TEST-ALIAS", "IP_DiscreteMap")

        class FakeBridge:
            @staticmethod
            def live_historian_config():
                return SimpleNamespace(max_window_minutes=60)

            @staticmethod
            def live_historian_status():
                return {"available": True}

            @staticmethod
            def live_historian_history(*_args, **_kwargs):
                return {
                    "available": True,
                    "tags": [
                        {
                            "server": tag.server,
                            "map": tag.map_name,
                            "tag": tag.tag,
                            "series": [
                                {
                                    "ts": "2026-07-27T12:35:10+00:00",
                                    "value": 1,
                                },
                                {
                                    "ts": "2026-07-27T12:35:35+00:00",
                                    "value": 2,
                                },
                                {
                                    "ts": "2026-07-27T12:35:50+00:00",
                                    "value": 3,
                                },
                            ],
                        }
                    ],
                }

        with patch(
            "lenz.live_ip21._live_module",
            return_value=FakeBridge(),
        ):
            rows = list(
                iter_history(
                    [tag],
                    datetime(2026, 7, 27, 7, 35),
                    datetime(2026, 7, 27, 7, 35),
                )
            )

        self.assertEqual(len(rows), 3)
        self.assertEqual(
            [row[0] for row in rows],
            [datetime(2026, 7, 27, 7, 35)] * 3,
        )
        self.assertEqual(
            [row[8].second for row in rows],
            [10, 35, 50],
        )
        self.assertEqual([row[2] for row in rows], [1.0, 2.0, 3.0])

    def test_live_catalog_uses_bridge_catalog_when_odbc_browse_fails(self) -> None:
        fallback = [
            TagIdentity(
                "FLOW",
                "TestHistorian",
                "UNIQ_ANALOGPVMAP",
            )
        ]
        failed_process = SimpleNamespace(
            returncode=1,
            stdout="",
            stderr="ODBC driver unavailable",
        )

        with (
            patch("lenz.live_ip21.status", return_value={"available": True}),
            patch(
                "lenz.live_ip21._powershell_path",
                return_value=Path("powershell.exe"),
            ),
            patch(
                "lenz.live_ip21._connection_string",
                return_value="configured",
            ),
            patch(
                "lenz.live_ip21.subprocess.run",
                return_value=failed_process,
            ),
            patch(
                "lenz.live_ip21._bridge_catalog_tags",
                return_value=fallback,
            ),
            patch("lenz.live_ip21.write_catalog_cache"),
        ):
            tags = list_tags(force_refresh=True)

        self.assertEqual(tags, fallback)

    def test_live_connection_validation_performs_a_bounded_history_read(self) -> None:
        tag = TagIdentity("FLOW", "TestHistorian", "IP_ANALOGMAP")
        with patch(
            "lenz.live_ip21.iter_history",
            return_value=iter(()),
        ) as read:
            validate_history_connection([tag])

        read.assert_called_once()
        _tags, start, end = read.call_args.args
        self.assertEqual(_tags, [tag])
        self.assertEqual(end - start, timedelta(minutes=2))
        self.assertGreaterEqual(read.call_args.kwargs["sample_seconds"], 10)


if __name__ == "__main__":
    unittest.main()
