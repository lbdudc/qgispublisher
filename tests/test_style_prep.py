"""Unit tests for the QGIS-free helpers of core.style_prep:

    python -m unittest discover -s tests

The renderer/labelling rewriting itself needs real QGIS layers and is exercised by
rendering a project with every kind of symbology (see the e2e notes in WORKLOG.md).
"""

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core import shapefile_io, style_prep  # noqa: E402


class NegatedSiblingsTests(unittest.TestCase):
    def test_else_is_none_of_the_sibling_filters(self):
        self.assertEqual(
            style_prep.negated_siblings(['"a" = 1', '"b" > 2']),
            'NOT (("a" = 1) OR ("b" > 2))',
        )

    def test_blank_and_else_siblings_are_ignored(self):
        self.assertEqual(style_prep.negated_siblings(["", None, "ELSE", '"a" = 1']), 'NOT (("a" = 1))')

    def test_nothing_to_negate_gives_none(self):
        self.assertIsNone(style_prep.negated_siblings(["", None]))


class LabelExpressionTests(unittest.TestCase):
    """Labels that need computing become one QGIS expression, evaluated per feature at export."""

    def test_quote_field(self):
        self.assertEqual(style_prep.quote_field("name"), '"name"')
        self.assertEqual(style_prep.quote_field('a"b'), '"a""b"')

    def test_first_matching_rule_wins_and_an_unfiltered_rule_is_the_fallback(self):
        rules = [('"pop" > 100', '"name"'), ('"pop" > 10', '"code"'), ("", '"id"'), ('"x" = 1', '"never"')]
        self.assertEqual(
            style_prep.label_case_expression(rules),
            'CASE WHEN ("pop" > 100) THEN ("name") WHEN ("pop" > 10) THEN ("code") ELSE ("id") END',
        )

    def test_else_rule_is_the_fallback_too(self):
        self.assertEqual(
            style_prep.label_case_expression([('"a" = 1', '"x"'), ("ELSE", '"y"')]),
            'CASE WHEN ("a" = 1) THEN ("x") ELSE ("y") END',
        )

    def test_a_single_unfiltered_rule_is_just_its_text(self):
        self.assertEqual(style_prep.label_case_expression([("", "concat(\"a\", \"b\")")]), 'concat("a", "b")')
        self.assertEqual(style_prep.label_case_expression([("  ", '"a"')]), '"a"')

    def test_no_rules(self):
        self.assertIsNone(style_prep.label_case_expression([]))

    def test_rules_without_a_fallback_label_nothing_else(self):
        self.assertEqual(
            style_prep.label_case_expression([('"a" = 1', '"x"')]), 'CASE WHEN ("a" = 1) THEN ("x") END'
        )

    def test_nested_rule_needs_its_parents_filter_too(self):
        self.assertEqual(style_prep.combine_filters('"a" = 1', '"b" = 2'), '("a" = 1) AND ("b" = 2)')
        self.assertEqual(style_prep.combine_filters("", '"b" = 2'), '"b" = 2')
        self.assertEqual(style_prep.combine_filters('"a" = 1', ""), '"a" = 1')
        self.assertEqual(style_prep.combine_filters("", ""), "")

    def test_the_label_column_is_a_valid_shapefile_field_name(self):
        self.assertLessEqual(len(style_prep.LABEL_FIELD), 10)
        self.assertEqual(style_prep.LABEL_FIELD, style_prep.LABEL_FIELD.lower())
        self.assertTrue(style_prep.LABEL_FIELD.replace("_", "").isalnum())


class MixColorTests(unittest.TestCase):
    def test_midpoint_of_two_colors(self):
        self.assertEqual(style_prep.mix_hex((255, 255, 178, 255), (189, 0, 38, 255)), (222, 128, 108, 255))



class HeatmapSldTests(unittest.TestCase):
    STOPS = [(0.0, (255, 255, 255, 0)), (0.5, (240, 120, 120, 128)), (1.0, (215, 25, 28, 255))]

    def test_it_is_a_well_formed_heatmap_transformation(self):
        import xml.etree.ElementTree as ET

        text = style_prep.heatmap_sld_text("crimes", 40, self.STOPS)
        ET.fromstring(text)
        self.assertIn('name="vec:Heatmap"', text)
        self.assertIn("<ogc:Literal>40</ogc:Literal>", text)

    def test_the_ramp_becomes_the_color_map(self):
        text = style_prep.heatmap_sld_text("crimes", 40, self.STOPS)
        self.assertIn('color="#ffffff" quantity="0" opacity="0"', text)
        self.assertIn('color="#d7191c" quantity="1" opacity="1"', text)

    def test_a_weight_field_is_passed_on(self):
        text = style_prep.heatmap_sld_text("crimes", 40, self.STOPS, weight="count")
        self.assertIn("weightAttr", text)
        self.assertIn("<ogc:Literal>count</ogc:Literal>", text)
        self.assertNotIn("weightAttr", style_prep.heatmap_sld_text("crimes", 40, self.STOPS))

    def test_names_are_escaped(self):
        text = style_prep.heatmap_sld_text("a<b&c", 40, self.STOPS)
        self.assertIn("a&lt;b&amp;c", text)

    def test_it_is_sld_1_0_so_geoserver_reads_the_transformation(self):
        text = style_prep.heatmap_sld_text("crimes", 40, self.STOPS)
        self.assertIn('version="1.0.0"', text)
        self.assertNotIn("xmlns:se", text)


class ExportableSymbolLayerTests(unittest.TestCase):
    def test_a_raster_marker_of_the_project_is_not_exported_as_it_is(self):
        self.assertNotIn("RasterMarker", style_prep._EXPORTABLE_SYMBOL_LAYERS)



class SymbolLayerNoteTests(unittest.TestCase):
    def test_pattern_fills_and_marker_lines_are_noted(self):
        self.assertEqual(style_prep.symbol_layer_note("PointPatternFill"), style_prep.NOTE_POINT_PATTERN)
        self.assertEqual(style_prep.symbol_layer_note("MarkerLine"), style_prep.NOTE_MARKER_LINE)
        self.assertEqual(style_prep.symbol_layer_note("LinePatternFill"), style_prep.NOTE_LINE_PATTERN)

    def test_plain_symbol_layers_are_not_noted(self):
        for kind in ("SimpleFill", "SimpleLine", "CentroidFill"):
            self.assertIsNone(style_prep.symbol_layer_note(kind), kind)

    def test_triangle_and_star_markers_are_noted_with_their_mark(self):
        self.assertIn("triangle markers", style_prep.symbol_layer_note("SimpleMarker", "triangle"))
        self.assertIn("GeoServer's star mark", style_prep.symbol_layer_note("SimpleMarker", "star"))

    def test_a_replaced_mark_names_what_it_becomes(self):
        self.assertEqual(
            style_prep.symbol_layer_note("SimpleMarker", "equilateral_triangle"),
            "equilateral triangle markers are drawn as GeoServer's triangle mark",
        )
        self.assertIn("square mark", style_prep.marker_shape_note("diamond"))
        self.assertIn("circle mark", style_prep.marker_shape_note("hexagon"))

    def test_marks_geoserver_draws_the_same_are_not_noted(self):
        for shape in ("circle", "square", "cross", "cross2", "cross_fill", "line", None, ""):
            self.assertIsNone(style_prep.marker_shape_note(shape), shape)

    def test_every_replaced_marker_shape_is_noted_unless_it_looks_the_same(self):
        quiet = {"cross2", "cross_fill"}
        for name, mark in shapefile_io.QGIS_ONLY_MARK_NAMES.items():
            if mark.startswith("shape://") or name in quiet:
                continue
            self.assertIsNotNone(style_prep.marker_shape_note(name), name)

if __name__ == "__main__":
    unittest.main()
