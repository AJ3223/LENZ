from __future__ import annotations

import unittest

from lenz.models import TagIdentity
from lenz.tag_input import parse_tag_identity_lines, resolve_tag_import


class TagInputTests(unittest.TestCase):
    def setUp(self):
        self.tag = TagIdentity(
            tag="TEST-FIC-008",
            server="TestHistorian",
            map_name="UNIQ_ANALOGPVMAP",
            units="LBS/HR",
        )

    def test_parses_tab_delimited_identity(self):
        parsed, malformed = parse_tag_identity_lines(
            "TEST-FIC-008\tTestHistorian\tUNIQ_ANALOGPVMAP"
        )
        self.assertEqual(parsed, [("TEST-FIC-008", "TestHistorian", "UNIQ_ANALOGPVMAP")])
        self.assertEqual(malformed, [])

    def test_resolves_case_insensitively(self):
        result = resolve_tag_import(
            "test-fic-008\ttesthistorian\tuniq_analogpvmap",
            [self.tag],
        )
        self.assertEqual(result.additions, (self.tag,))

    def test_multiple_lines_report_duplicate_and_missing(self):
        text = "\n".join(
            [
                "TEST-FIC-008\tTestHistorian\tUNIQ_ANALOGPVMAP",
                "TEST-FIC-008\tTestHistorian\tUNIQ_ANALOGPVMAP",
                "BAD-TAG\tTestHistorian\tUNIQ_ANALOGPVMAP",
            ]
        )
        result = resolve_tag_import(text, [self.tag])
        self.assertEqual(result.additions, (self.tag,))
        self.assertEqual(len(result.duplicates), 1)
        self.assertEqual(len(result.not_found), 1)

    def test_malformed_line_is_reported(self):
        result = resolve_tag_import("only-one-field", [self.tag])
        self.assertEqual(result.additions, ())
        self.assertEqual(result.malformed, ("only-one-field",))


if __name__ == "__main__":
    unittest.main()
