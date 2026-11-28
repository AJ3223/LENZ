from __future__ import annotations

from pathlib import Path
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from lenz import live_ip21
from lenz.aspen_bridge import process_data_sidecar
from lenz.models import TagIdentity


class LiveWarmupTests(unittest.TestCase):
    def test_history_reads_are_batched_by_tag_and_report_progress(self) -> None:
        calls: list[tuple[str, ...]] = []

        class FakeLiveModule:
            @staticmethod
            def live_historian_config():
                return SimpleNamespace(max_tags=500, max_window_minutes=10_080)

            @staticmethod
            def live_historian_history(identities, **kwargs):
                calls.append(tuple(identities))
                return {
                    "available": True,
                    "tags": [
                        {
                            "server": mapping["server"],
                            "map": mapping["map"],
                            "tag": mapping["tag"],
                            "series": [
                                {"ts": kwargs["start"], "value": 1.0}
                            ],
                        }
                        for mapping in kwargs["mappings"]
                    ],
                }

        identities = tuple(
            TagIdentity(
                tag=f"TAG-{index:03d}",
                server="TestHistorian",
                map_name="IP_ANALOGMAP",
            )
            for index in range(95)
        )
        progress: list[tuple[int, int]] = []
        with (
            patch.object(live_ip21, "_live_module", return_value=FakeLiveModule),
            patch.object(live_ip21, "status"),
        ):
            rows = list(
                live_ip21.iter_history(
                    identities,
                    live_ip21.datetime(2026, 8, 1),
                    live_ip21.datetime(2026, 8, 1, 0, 1),
                    progress_callback=lambda block, total: progress.append(
                        (block, total)
                    ),
                )
            )

        self.assertEqual([len(batch) for batch in calls], [40, 40, 15])
        self.assertEqual(progress, [(1, 3), (2, 3), (3, 3)])
        self.assertEqual(len(rows), 95)

    def test_fresh_shared_validation_still_warms_current_process(self) -> None:
        with (
            patch.object(live_ip21, "status") as status,
            patch.object(live_ip21, "validation_is_fresh", return_value=True),
        ):
            cached = live_ip21.ensure_live_connection(())

        self.assertTrue(cached)
        status.assert_called_once_with()

    def test_process_data_warmup_is_idempotent_and_resets_state(self) -> None:
        requested = threading.Event()

        class FakeSidecar:
            def request(self, payload, *, timeout_seconds):
                requested.set()
                return {"warmed": True}

        with process_data_sidecar._LOCK:
            process_data_sidecar._WARMING = False
            process_data_sidecar._WARMED_SERVERS = frozenset()

        with patch.object(
            process_data_sidecar,
            "_process_data_sidecar",
            return_value=FakeSidecar(),
        ) as factory:
            process_data_sidecar.warm_process_data_sidecar(
                powershell=Path("powershell.exe"),
                pool_size=2,
                servers=["TestHistorian"],
                timeout_seconds=5,
            )
            self.assertTrue(requested.wait(timeout=2))
            deadline = time.monotonic() + 2
            while time.monotonic() < deadline:
                with process_data_sidecar._LOCK:
                    if not process_data_sidecar._WARMING:
                        break
                time.sleep(0.01)
            process_data_sidecar.warm_process_data_sidecar(
                powershell=Path("powershell.exe"),
                pool_size=2,
                servers=["TestHistorian"],
                timeout_seconds=5,
            )

        self.assertEqual(factory.call_count, 1)
        with process_data_sidecar._LOCK:
            self.assertFalse(process_data_sidecar._WARMING)
            self.assertIn(
                "testhistorian",
                process_data_sidecar._WARMED_SERVERS,
            )

    def test_process_data_warmup_can_wait_until_workers_are_ready(self) -> None:
        class FakeSidecar:
            def request(self, payload, *, timeout_seconds):
                return {"warmed": True}

        with process_data_sidecar._LOCK:
            process_data_sidecar._WARMING = False
            process_data_sidecar._WARMED_SERVERS = frozenset()
            process_data_sidecar._WARM_COMPLETE.set()

        with patch.object(
            process_data_sidecar,
            "_process_data_sidecar",
            return_value=FakeSidecar(),
        ):
            ready = process_data_sidecar.warm_process_data_sidecar(
                powershell=Path("powershell.exe"),
                pool_size=2,
                servers=["TestHistorian"],
                timeout_seconds=5,
                wait=True,
            )

        self.assertTrue(ready)
        with process_data_sidecar._LOCK:
            self.assertFalse(process_data_sidecar._WARMING)
            self.assertIn(
                "testhistorian",
                process_data_sidecar._WARMED_SERVERS,
            )


if __name__ == "__main__":
    unittest.main()
