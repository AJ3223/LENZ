from __future__ import annotations

from datetime import datetime
import json
from pathlib import Path
import unittest

from lenz.models import Condition, TagIdentity
from lenz.u_value.calculation import UValueSample
from lenz.u_value.learning import (
    DATE_PRECISION_DATE_ONLY,
    DATE_PRECISION_EXACT_TIME,
    ELIGIBILITY_INSUFFICIENT,
    ELIGIBILITY_NO_IMPROVEMENT,
    ELIGIBILITY_PROVISIONAL,
    ELIGIBILITY_VALID,
    LearningStore,
    candidate_eligibility,
    condition_signature,
    evidence_fingerprint,
    evidence_statistics,
    event_date_precision,
)


def _sample(value: float, mismatch: float | None = None) -> UValueSample:
    return UValueSample(
        timestamp=datetime(2026, 7, 1),
        u_value=value,
        raw_u_value=value,
        lmtd=10.0,
        corrected_lmtd=10.0,
        heat_duty_btu_hr=100.0,
        hot_duty_btu_hr=100.0,
        cold_duty_btu_hr=100.0,
        energy_balance_pct=mismatch,
        hot_cp=0.5,
        cold_cp=0.5,
        glycerine_percent=None,
    )


class UValueLearningTests(unittest.TestCase):
    def setUp(self) -> None:
        self.path = Path(__file__).with_name("_runtime_u_value_learning.json")
        self.path.unlink(missing_ok=True)
        self.identity = TagIdentity("RUN", "S", "M")

    def tearDown(self) -> None:
        self.path.unlink(missing_ok=True)
        self.path.with_name(f".{self.path.name}.tmp").unlink(missing_ok=True)

    def test_condition_signature_is_order_independent_and_exact(self):
        first = Condition(self.identity, ">=", 10.0)
        second = Condition(TagIdentity("MODE", "S", "M"), "=", 1.0)
        self.assertEqual(
            condition_signature((first, second)),
            condition_signature((second, first)),
        )
        self.assertNotEqual(
            condition_signature((first,)),
            condition_signature((Condition(self.identity, ">=", 11.0),)),
        )

    def test_evidence_fingerprint_changes_with_data_interval(self):
        equipment = {"id": "HX-1", "area_ft2": 100.0}
        ranges = {
            "dirty_start": "2026-07-01 00:00:00",
            "dirty_end": "2026-07-02 00:00:00",
            "clean_start": "2026-07-03 00:00:00",
            "clean_end": "2026-07-04 00:00:00",
        }

        one_minute = evidence_fingerprint(
            equipment,
            (),
            ranges,
            sample_seconds=60,
        )
        seven_minutes = evidence_fingerprint(
            equipment,
            (),
            ranges,
            sample_seconds=420,
        )

        self.assertNotEqual(one_minute, seven_minutes)

    def test_learning_store_keeps_timestamp_and_archives_event(self):
        store = LearningStore(self.path)
        event = store.save_event(
            "HX-1",
            occurred_at="2026-07-29 13:45:00",
            cleaning_type="Water wash",
            notes="Scheduled",
        )
        loaded = LearningStore(self.path)
        self.assertEqual(
            loaded.events("HX-1")[0]["occurred_at"],
            "2026-07-29 13:45:00",
        )
        self.assertEqual(
            loaded.events("HX-1")[0]["date_precision"],
            DATE_PRECISION_EXACT_TIME,
        )
        loaded.archive_event("HX-1", event["event_id"])
        self.assertEqual(loaded.events("HX-1"), [])
        self.assertEqual(len(loaded.events("HX-1", include_archived=True)), 1)

    def test_date_only_event_is_normalized_and_legacy_event_remains_exact(self):
        store = LearningStore(self.path)
        date_only = store.save_event(
            "HX-1",
            occurred_at="2025-01-24 13:45:00",
            date_precision=DATE_PRECISION_DATE_ONLY,
        )
        self.assertEqual(date_only["occurred_at"], "2025-01-24 00:00:00")
        self.assertEqual(event_date_precision(date_only), DATE_PRECISION_DATE_ONLY)

        stored = store.payload["equipment"]["HX-1"]["cleaning_events"]
        stored[date_only["event_id"]].pop("date_precision")
        store.save()
        legacy = LearningStore(self.path).events("HX-1")[0]
        self.assertNotIn("date_precision", legacy)
        self.assertEqual(event_date_precision(legacy), DATE_PRECISION_EXACT_TIME)

    def test_evidence_statistics_are_auditable(self):
        stats = evidence_statistics(
            (_sample(10.0, 5.0), _sample(12.0, 7.0), _sample(100.0, None))
        )
        self.assertEqual(stats["count"], 3)
        self.assertEqual(stats["median"], 12.0)
        self.assertEqual(stats["average"], 122.0 / 3.0)
        self.assertEqual(stats["minimum"], 10.0)
        self.assertEqual(stats["maximum"], 100.0)
        self.assertEqual(stats["mad"], 2.0)
        self.assertEqual(stats["median_duty_mismatch_pct"], 6.0)

    def test_recommendation_uses_median_of_event_medians_and_keeps_history(self):
        store = LearningStore(self.path)
        profile = store.get_or_create_profile("HX-1", ())
        for index, (dirty, clean) in enumerate(((10.0, 20.0), (12.0, 30.0))):
            event = store.save_event(
                "HX-1",
                occurred_at=f"2026-07-{index + 1:02d} 12:00:00",
            )
            store.save_evidence(
                "HX-1",
                profile["profile_id"],
                event["event_id"],
                {
                    "included": True,
                    "dirty_stats": {"count": 10, "median": dirty},
                    "clean_stats": {"count": 10, "median": clean},
                },
            )
            revision = store.recalculate(
                "HX-1",
                profile["profile_id"],
                trigger=event["event_id"],
            )
            if index == 0:
                self.assertEqual(
                    revision["eligibility"],
                    ELIGIBILITY_PROVISIONAL,
                )
                self.assertFalse(revision["eligible"])
        self.assertEqual(revision["dirty_u"], 11.0)
        self.assertEqual(revision["clean_u"], 25.0)
        self.assertEqual(revision["eligibility"], ELIGIBILITY_VALID)
        self.assertTrue(revision["eligible"])
        self.assertEqual(revision["previous_dirty_u"], 10.0)
        self.assertEqual(revision["previous_clean_u"], 20.0)
        self.assertEqual(revision["dirty_change"], 1.0)
        self.assertEqual(revision["clean_change"], 5.0)
        self.assertEqual(
            len(store.profile("HX-1", ())["recommendation_history"]),
            2,
        )

    def test_profiles_and_applied_values_are_isolated(self):
        store = LearningStore(self.path)
        low = (Condition(self.identity, "<", 50.0),)
        high = (Condition(self.identity, ">=", 50.0),)
        low_profile = store.get_or_create_profile("HX-1", low)
        high_profile = store.get_or_create_profile("HX-1", high)
        for profile_index, (profile, dirty, clean) in enumerate((
            (low_profile, 10.0, 20.0),
            (high_profile, 30.0, 40.0),
        )):
            for event_index in range(2):
                event = store.save_event(
                    "HX-1",
                    occurred_at=(
                        f"2026-07-{profile_index * 2 + event_index + 1:02d} "
                        "12:00:00"
                    ),
                )
                store.save_evidence(
                    "HX-1",
                    profile["profile_id"],
                    event["event_id"],
                    {
                        "included": True,
                        "dirty_stats": {"count": 1, "median": dirty},
                        "clean_stats": {"count": 1, "median": clean},
                    },
                )
                store.recalculate("HX-1", profile["profile_id"], trigger="test")
        store.apply_current("HX-1", low)
        self.assertEqual(store.applied_setpoints("HX-1", low), (20.0, 10.0))
        self.assertIsNone(store.applied_setpoints("HX-1", high))

    def test_implementation_history_contains_only_values_actually_applied(self):
        store = LearningStore(self.path)
        profile = store.get_or_create_profile("HX-1", ())
        events = []
        for index, (dirty, clean) in enumerate(((10.0, 20.0), (12.0, 24.0))):
            event = store.save_event(
                "HX-1",
                occurred_at=f"2026-07-{index + 1:02d} 12:00:00",
            )
            events.append(event)
            store.save_evidence(
                "HX-1",
                profile["profile_id"],
                event["event_id"],
                {
                    "included": True,
                    "dirty_stats": {"count": 10, "median": dirty},
                    "clean_stats": {"count": 10, "median": clean},
                },
            )
            store.recalculate("HX-1", profile["profile_id"], trigger="test")

        self.assertEqual(store.implementation_history("HX-1", ()), ())
        first = store.apply_current("HX-1", ())
        self.assertEqual(
            [
                (row["clean_u"], row["dirty_u"])
                for row in store.implementation_history("HX-1", ())
            ],
            [(22.0, 11.0)],
        )
        legacy_payload = json.loads(self.path.read_text(encoding="utf-8"))
        legacy_profile = legacy_payload["equipment"]["HX-1"]["profiles"][
            profile["profile_id"]
        ]
        legacy_profile.pop("applied_history")
        self.path.write_text(
            json.dumps(legacy_payload),
            encoding="utf-8",
        )
        legacy_store = LearningStore(self.path)
        self.assertEqual(len(legacy_store.implementation_history("HX-1", ())), 1)

        store.save_evidence(
            "HX-1",
            profile["profile_id"],
            events[-1]["event_id"],
            {
                "included": True,
                "dirty_stats": {"count": 10, "median": 16.0},
                "clean_stats": {"count": 10, "median": 30.0},
            },
        )
        store.recalculate("HX-1", profile["profile_id"], trigger="new-data")
        self.assertEqual(len(store.implementation_history("HX-1", ())), 1)

        second = store.apply_current("HX-1", ())
        history = store.implementation_history("HX-1", ())
        self.assertEqual(len(history), 2)
        self.assertEqual(history[0]["revision_id"], first["revision_id"])
        self.assertEqual(history[1]["revision_id"], second["revision_id"])
        store.apply_current("HX-1", ())
        self.assertEqual(len(store.implementation_history("HX-1", ())), 2)

    def test_apply_rejects_inverted_values(self):
        store = LearningStore(self.path)
        profile = store.get_or_create_profile("HX-1", ())
        event = store.save_event("HX-1", occurred_at="2026-07-01 12:00:00")
        store.save_evidence(
            "HX-1",
            profile["profile_id"],
            event["event_id"],
            {
                "included": True,
                "dirty_stats": {"count": 1, "median": 20.0},
                "clean_stats": {"count": 1, "median": 10.0},
            },
        )
        store.recalculate("HX-1", profile["profile_id"], trigger="test")
        current = store.current_recommendation("HX-1", ())
        self.assertEqual(current["eligibility"], ELIGIBILITY_NO_IMPROVEMENT)
        with self.assertRaisesRegex(ValueError, "No measurable improvement"):
            store.apply_current("HX-1", ())

    def test_provisional_and_insufficient_calculations_are_kept_but_not_applied(self):
        store = LearningStore(self.path)
        profile = store.get_or_create_profile("HX-1", ())

        insufficient = store.recalculate(
            "HX-1",
            profile["profile_id"],
            trigger="no-evidence",
        )
        self.assertEqual(insufficient["eligibility"], ELIGIBILITY_INSUFFICIENT)
        self.assertFalse(insufficient["eligible"])

        event = store.save_event("HX-1", occurred_at="2026-07-01 12:00:00")
        store.save_evidence(
            "HX-1",
            profile["profile_id"],
            event["event_id"],
            {
                "included": True,
                "dirty_stats": {"count": 1, "median": 10.0},
                "clean_stats": {"count": 1, "median": 20.0},
            },
        )
        provisional = store.recalculate(
            "HX-1",
            profile["profile_id"],
            trigger="one-event",
        )
        self.assertEqual(provisional["eligibility"], ELIGIBILITY_PROVISIONAL)
        self.assertFalse(candidate_eligibility(provisional)["eligible"])
        self.assertEqual(
            len(store.profile("HX-1", ())["recommendation_history"]),
            2,
        )
        with self.assertRaisesRegex(ValueError, "only one cleaning event"):
            store.apply_current("HX-1", ())


if __name__ == "__main__":
    unittest.main()
