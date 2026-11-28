from __future__ import annotations

from datetime import datetime, timedelta, timezone
import os
from pathlib import Path
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from lenz.ip21_cache import (
    CATALOG_CACHE_PATH_ENV,
    CatalogCacheSnapshot,
    catalog_refresh_lease,
    catalog_refresh_lock_path,
    mark_catalog_validated,
    read_catalog_cache,
    validation_is_fresh,
    write_catalog_cache,
)
from lenz.live_ip21 import (
    ensure_live_connection,
    list_tags,
    warm_live_ip21,
)
from lenz.models import TagIdentity


class IP21CatalogCacheTests(unittest.TestCase):
    def setUp(self) -> None:
        self.path = Path(__file__).with_name("_runtime_ip21_catalog.json")
        self.path.unlink(missing_ok=True)
        self.tag = TagIdentity(
            "TEST-TIC-010",
            "TestHistorian",
            "IP_ANALOGMAP",
            description="Outlet temperature",
            units="DEG. F",
        )
        self.environment = patch.dict(
            "os.environ",
            {
                CATALOG_CACHE_PATH_ENV: str(self.path),
                "LENZ_IP21_SERVER": "TestHistorian",
                "LENZ_IP21_CATALOG_CACHE_SECONDS": "900",
                "LENZ_IP21_CATALOG_REFRESH_WAIT_SECONDS": "2",
                "LENZ_IP21_VALIDATION_CACHE_SECONDS": "300",
            },
        )
        self.environment.start()

    def tearDown(self) -> None:
        self.environment.stop()
        self.path.unlink(missing_ok=True)
        catalog_refresh_lock_path(path=self.path).unlink(missing_ok=True)
        for path in self.path.parent.glob(
            f".{self.path.name}.*.tmp"
        ):
            path.unlink(missing_ok=True)

    def test_catalog_refresh_lease_has_one_owner(self) -> None:
        with catalog_refresh_lease() as first:
            with catalog_refresh_lease() as second:
                self.assertTrue(first)
                self.assertFalse(second)

        self.assertFalse(catalog_refresh_lock_path().exists())

    def test_catalog_refresh_lease_recovers_abandoned_owner(self) -> None:
        lock_path = catalog_refresh_lock_path()
        lock_path.write_text("abandoned", encoding="utf-8")
        old = datetime.now(timezone.utc) - timedelta(minutes=5)
        timestamp = old.timestamp()
        os.utime(lock_path, (timestamp, timestamp))

        with catalog_refresh_lease() as acquired:
            self.assertTrue(acquired)

        self.assertFalse(lock_path.exists())

    def test_round_trip_and_validation_freshness(self) -> None:
        now = datetime(2026, 7, 29, 17, tzinfo=timezone.utc)
        write_catalog_cache(
            (self.tag,),
            now=now,
            validated=False,
        )

        snapshot = read_catalog_cache(
            now=now + timedelta(minutes=2),
        )

        self.assertIsInstance(snapshot, CatalogCacheSnapshot)
        self.assertEqual(snapshot.tags, (self.tag,))
        self.assertFalse(
            validation_is_fresh(now=now + timedelta(minutes=2))
        )
        self.assertTrue(
            mark_catalog_validated(now=now + timedelta(minutes=2))
        )
        self.assertTrue(
            validation_is_fresh(now=now + timedelta(minutes=3))
        )

    def test_stale_catalog_is_not_used_as_fresh(self) -> None:
        now = datetime(2026, 7, 29, 17, tzinfo=timezone.utc)
        write_catalog_cache((self.tag,), now=now)

        fresh = read_catalog_cache(
            now=now + timedelta(minutes=20),
        )
        stale = read_catalog_cache(
            now=now + timedelta(minutes=20),
            require_fresh=False,
        )

        self.assertIsNone(fresh)
        self.assertEqual(stale.tags, (self.tag,))

    def test_server_mismatch_rejects_cache(self) -> None:
        write_catalog_cache((self.tag,))

        self.assertIsNone(
            read_catalog_cache(server="DifferentIP21")
        )

    def test_live_catalog_uses_shared_cache_without_querying_aspen(self) -> None:
        write_catalog_cache((self.tag,))

        with patch(
            "lenz.live_ip21._read_live_catalog"
        ) as live_read:
            tags = list_tags()

        self.assertEqual(tags, [self.tag])
        live_read.assert_not_called()

    def test_stale_catalog_returns_immediately_and_requests_refresh(self) -> None:
        write_catalog_cache(
            (self.tag,),
            now=datetime.now(timezone.utc) - timedelta(minutes=20),
        )

        with (
            patch(
                "lenz.live_ip21._schedule_catalog_refresh",
                return_value=True,
            ) as schedule,
            patch(
                "lenz.live_ip21._read_live_catalog"
            ) as live_read,
        ):
            tags = list_tags()

        self.assertEqual(tags, [self.tag])
        schedule.assert_called_once_with()
        live_read.assert_not_called()

    def test_forced_live_refresh_replaces_shared_cache(self) -> None:
        replacement = TagIdentity(
            "TEST-PIC-009",
            "TestHistorian",
            "IP_ANALOGMAP",
            units="psig",
        )
        write_catalog_cache((self.tag,))

        with patch(
            "lenz.live_ip21._read_live_catalog",
            return_value=[replacement],
        ):
            tags = list_tags(force_refresh=True)

        self.assertEqual(tags, [replacement])
        self.assertEqual(
            read_catalog_cache().tags,
            (replacement,),
        )

    def test_concurrent_forced_refreshes_share_one_live_query(self) -> None:
        replacement = TagIdentity(
            "TEST-PIC-009",
            "TestHistorian",
            "IP_ANALOGMAP",
            units="psig",
        )
        live_read_started = threading.Event()
        finish_live_read = threading.Event()
        results: list[list[TagIdentity]] = []
        errors: list[BaseException] = []

        def slow_live_read() -> list[TagIdentity]:
            live_read_started.set()
            if not finish_live_read.wait(timeout=2):
                raise RuntimeError("The test refresh was not released.")
            return [replacement]

        def refresh() -> None:
            try:
                results.append(list_tags(force_refresh=True))
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)

        with patch(
            "lenz.live_ip21._read_live_catalog",
            side_effect=slow_live_read,
        ) as live_read:
            owner = threading.Thread(target=refresh)
            waiter = threading.Thread(target=refresh)
            owner.start()
            self.assertTrue(live_read_started.wait(timeout=1))
            waiter.start()
            finish_live_read.set()
            owner.join(timeout=3)
            waiter.join(timeout=3)

        self.assertFalse(owner.is_alive())
        self.assertFalse(waiter.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(results, [[replacement], [replacement]])
        live_read.assert_called_once_with()

    def test_warmup_reuses_catalog_and_connection_validation(self) -> None:
        write_catalog_cache((self.tag,), validated=True)
        live_module = SimpleNamespace(
            live_historian_config=lambda: SimpleNamespace(
                transport="historian"
            )
        )

        with (
            patch("lenz.live_ip21.status"),
            patch(
                "lenz.live_ip21._live_module",
                return_value=live_module,
            ),
            patch(
                "lenz.live_ip21._read_live_catalog"
            ) as live_read,
            patch(
                "lenz.live_ip21.validate_history_connection"
            ) as validate,
        ):
            result = warm_live_ip21()

        self.assertEqual(result.tags, (self.tag,))
        self.assertTrue(result.catalog_from_cache)
        self.assertTrue(result.validation_from_cache)
        live_read.assert_not_called()
        validate.assert_not_called()

    def test_warmup_uses_stale_catalog_while_refresh_is_requested(self) -> None:
        write_catalog_cache(
            (self.tag,),
            now=datetime.now(timezone.utc) - timedelta(minutes=20),
        )
        live_module = SimpleNamespace(
            live_historian_config=lambda: SimpleNamespace(
                transport="historian"
            )
        )

        with (
            patch("lenz.live_ip21.status"),
            patch(
                "lenz.live_ip21._live_module",
                return_value=live_module,
            ),
            patch(
                "lenz.live_ip21._schedule_catalog_refresh",
                return_value=True,
            ) as schedule,
            patch(
                "lenz.live_ip21.validate_history_connection"
            ),
        ):
            result = warm_live_ip21()

        self.assertEqual(result.tags, (self.tag,))
        self.assertTrue(result.catalog_from_cache)
        self.assertTrue(result.catalog_stale)
        self.assertTrue(result.catalog_refresh_requested)
        schedule.assert_called_once_with()

    def test_connection_validation_is_shared_with_later_sections(self) -> None:
        write_catalog_cache((self.tag,), validated=False)
        with (
            patch("lenz.live_ip21.status"),
            patch(
                "lenz.live_ip21.validate_history_connection"
            ) as validate,
        ):
            first_reused = ensure_live_connection((self.tag,))
            second_reused = ensure_live_connection((self.tag,))

        self.assertFalse(first_reused)
        self.assertTrue(second_reused)
        validate.assert_called_once_with((self.tag,))


if __name__ == "__main__":
    unittest.main()
