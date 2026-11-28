from __future__ import annotations

import tempfile
import unittest
from unittest.mock import patch
from pathlib import Path

from lenz.formulas import (
    HeatCapacity,
    HeatExchangerArea,
    load_heat_capacities,
    load_heat_exchanger_areas,
    save_heat_capacities,
    save_heat_exchanger_areas,
)


class HeatCapacityConfigTests(unittest.TestCase):
    def test_library_has_only_illustrative_material_references(self):
        path = Path(__file__).resolve().parents[1] / "config" / "heat_capacities.json"
        values = load_heat_capacities(path)
        self.assertEqual(
            {item.name: item.value for item in values},
            {
                "Training loop water": 1.0,
                "Illustrative glycol solution": 0.86,
                "Illustrative glycerine solution": 0.72,
            },
        )
        self.assertTrue(all(item.units == "Btu/lbm-°F" for item in values))
        self.assertTrue(all("fictional LENZ demo" in item.note for item in values))

    def test_user_property_edits_do_not_change_bundled_demo_data(self):
        with tempfile.TemporaryDirectory() as directory, patch.dict(
            "os.environ", {"LENZ_USER_CONFIG_DIR": directory}
        ):
            self.assertEqual(len(load_heat_capacities()), 3)
            self.assertEqual(len(load_heat_exchanger_areas()), 4)
            self.assertEqual(
                save_heat_capacities([HeatCapacity("Example solution", 0.9)]),
                Path(directory) / "heat_capacities.json",
            )
            self.assertEqual(
                save_heat_exchanger_areas([HeatExchangerArea("EXAMPLE-HX", 75.0)]),
                Path(directory) / "heat_exchanger_areas.json",
            )
            self.assertEqual(load_heat_capacities()[0].name, "Example solution")
            self.assertEqual(load_heat_exchanger_areas()[0].equipment_number, "EXAMPLE-HX")
