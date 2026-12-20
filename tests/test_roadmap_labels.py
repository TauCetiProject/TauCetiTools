"""Roadmap label names fit GitHub's 50-character limit and readers map them back."""

import unittest

from tauceti_tools.roadmap_labels import area_label, label_areas, label_description, label_key
from tauceti_tools.survey_facts import in_scope, roadmap_focuses

LONG = "PadicHodgeParametersInLocallyAnalyticRepresentations"
LONG_LABEL = "roadmap/PadicHodgeParametersInLocallyAnal-bfc80791"


class LabelNames(unittest.TestCase):
    def test_names_that_fit_keep_their_label(self):
        for name in ("PDE", "A" * 42):
            self.assertEqual(area_label(name), "roadmap/" + name)

    def test_long_names_are_shortened_deterministically_within_the_limit(self):
        self.assertEqual(area_label(LONG), LONG_LABEL)
        self.assertEqual(len(area_label("A" * 43)), 50)
        self.assertEqual(len(area_label("A" * 200)), 50)
        # Two names with the same first 33 characters still get different labels.
        self.assertNotEqual(area_label(LONG + "PartII"), area_label(LONG))

    def test_a_lone_surrogate_hashes_instead_of_failing(self):
        self.assertEqual(len(label_key("\ud800" * 50)), 42)
        self.assertEqual(label_key("\ud800" * 50)[33:], label_key("\ufffd" * 50)[33:])

    def test_labels_map_back_and_collisions_are_refused(self):
        self.assertEqual(label_areas({LONG, "PDE"}), {LONG_LABEL: LONG, "roadmap/PDE": "PDE"})
        with self.assertRaises(ValueError):
            label_areas({"Widgets", "widgets"})
        with self.assertRaises(ValueError):
            label_areas({"none"})

    def test_descriptions_fit_and_name_the_area(self):
        self.assertEqual(label_description("PDE"), "PR declares the PDE roadmap as its primary association")
        for name in (LONG, "A" * 120):
            self.assertLessEqual(len(label_description(name)), 100)
        self.assertIn(LONG, label_description(LONG))


class SurveyScope(unittest.TestCase):
    def test_a_shortened_label_is_in_its_roadmaps_scope(self):
        self.assertEqual(roadmap_focuses([LONG_LABEL]), {label_key(LONG)})
        self.assertTrue(in_scope([LONG_LABEL], roadmap=LONG))
        self.assertFalse(in_scope([LONG_LABEL], roadmap="PDE"))
        self.assertFalse(in_scope([LONG_LABEL], skip=[LONG]))
        self.assertTrue(in_scope([LONG_LABEL, "roadmap/PDE"], skip=[LONG]))

    def test_a_target_focus_matches_the_same_way_as_its_label(self):
        self.assertEqual(roadmap_focuses([], [LONG]), roadmap_focuses([LONG_LABEL]))
        self.assertTrue(in_scope([], [LONG], roadmap=LONG))
        self.assertFalse(in_scope([], [LONG], skip=[LONG]))


if __name__ == "__main__":
    unittest.main()
