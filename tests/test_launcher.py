from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch

from lenz.launcher import LENZLauncher
from lenz.models import TagIdentity


class LauncherWarmupTests(unittest.TestCase):
    def test_launcher_offers_the_quick_start_and_wash_study(self) -> None:
        source = (Path(__file__).resolve().parents[1] / "src" / "lenz" / "launcher.py").read_text()
        self.assertIn("Open quick start", source)
        self.assertIn("Run a Wash Event Study", source)

    def test_quick_start_opens_in_the_browser(self) -> None:
        launcher = LENZLauncher.__new__(LENZLauncher)
        guide = Path(__file__).resolve().parents[1] / "docs" / "START_HERE.html"
        with patch("lenz.launcher.webbrowser.open") as open_url:
            launcher._open_guide()
        open_url.assert_called_once_with(guide.as_uri())

    def test_desktop_shortcut_uses_the_lenz_launcher(self) -> None:
        script = (Path(__file__).resolve().parents[1] / "scripts" / "create_desktop_shortcut.ps1").read_text()
        self.assertIn("LENZ.lnk", script)
        self.assertIn("launch_lenz.vbs", script)

    def test_launcher_warmup_reports_shared_catalog_ready(self) -> None:
        launcher = LENZLauncher.__new__(LENZLauncher)
        launcher.after = lambda _delay, callback: callback()
        launcher.live_status_var = SimpleNamespace(set=MagicMock())
        result = SimpleNamespace(
            tags=(
                TagIdentity(
                    "FLOW",
                    "TestHistorian",
                    "IP_ANALOGMAP",
                ),
            ),
            catalog_from_cache=False,
        )

        with patch(
            "lenz.live_ip21.warm_live_ip21",
            return_value=result,
        ):
            launcher._warm_live_worker()

        message = launcher.live_status_var.set.call_args.args[0]
        self.assertIn("Aspen ready for all sections", message)
        self.assertIn("1 tags loaded from live IP.21", message)

    def test_launcher_warmup_failure_remains_nonblocking(self) -> None:
        launcher = LENZLauncher.__new__(LENZLauncher)
        launcher.after = lambda _delay, callback: callback()
        launcher.live_status_var = SimpleNamespace(set=MagicMock())

        with patch(
            "lenz.live_ip21.warm_live_ip21",
            side_effect=RuntimeError("driver offline"),
        ):
            launcher._warm_live_worker()

        message = launcher.live_status_var.set.call_args.args[0]
        self.assertIn("warm-up was deferred", message)
        self.assertIn("driver offline", message)

    def test_launcher_reports_stale_catalog_available_during_refresh(self) -> None:
        launcher = LENZLauncher.__new__(LENZLauncher)
        launcher.after = lambda _delay, callback: callback()
        launcher.live_status_var = SimpleNamespace(set=MagicMock())
        result = SimpleNamespace(
            tags=(
                TagIdentity(
                    "FLOW",
                    "TestHistorian",
                    "IP_ANALOGMAP",
                ),
            ),
            catalog_from_cache=True,
            catalog_stale=True,
            catalog_refresh_requested=True,
        )

        with patch(
            "lenz.live_ip21.warm_live_ip21",
            return_value=result,
        ):
            launcher._warm_live_worker()

        message = launcher.live_status_var.set.call_args.args[0]
        self.assertIn("cached tags available immediately", message)
        self.assertIn("refreshed in the background", message)

    def test_launcher_starts_warmup_on_daemon_thread(self) -> None:
        launcher = LENZLauncher.__new__(LENZLauncher)
        launcher._live_warm_started = False
        launcher._live_warm_after_id = "after-1"
        launcher.live_status_var = SimpleNamespace(set=MagicMock())

        with patch("lenz.launcher.threading.Thread") as thread:
            launcher._start_live_warmup()

        self.assertTrue(launcher._live_warm_started)
        self.assertIsNone(launcher._live_warm_after_id)
        self.assertTrue(thread.call_args.kwargs["daemon"])
        thread.return_value.start.assert_called_once_with()


if __name__ == "__main__":
    unittest.main()
