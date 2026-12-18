"""Stage 1.3 tests: KML, Google Maps CSV, RFC 5545 ICS, and offline HTML guidebook exports."""
from __future__ import annotations

from copy import deepcopy
import csv
from datetime import datetime, timezone
from io import StringIO
import unittest
import xml.etree.ElementTree as ET

from core.pilot import load_pilot
from core.trip import empty_plan, new_requirements, stop_spec
from core.trip_export import (
    export_trip_google_csv,
    export_trip_html,
    export_trip_ics,
    export_trip_kml,
)


class Stage1ExportsTests(unittest.TestCase):
    def _sample_catalog_and_trips(self) -> tuple[dict, dict, dict]:
        catalog = deepcopy(load_pilot())
        valid = [p for p in catalog["locations"] if not p.get("withdrawn")]
        loc1, loc2 = valid[0], valid[1]
        # Inject one withdrawn place to verify blocked stops never leak navigable coordinates/URLs
        blocked_loc = deepcopy(valid[2])
        blocked_loc["id"] = "loc-withdrawn-test"
        blocked_loc["name"] = "已撤下测试旧址 <script>alert(1)</script>"
        blocked_loc["withdrawn"] = True
        catalog["locations"].append(blocked_loc)

        # 1) Walk trip with confirmed place anchor -> arrival_min & departure_min are estimated ints
        walk_req = new_requirements(
            "2026-12-21",
            1,
            anime_ids=loc1["anime_ids"][:1],
            title="下北泽步行路书 <XSS>&测试,分号;",
        )
        walk_req["mode"] = "walk"
        walk_plan = empty_plan(walk_req)
        walk_plan["days"][0]["start"] = {
            "location_id": loc1["id"],
            "name": loc1["name"],
            "lat": None,
            "lon": None,
            "confirmed": True,
        }
        walk_plan["days"][0]["end"] = deepcopy(walk_plan["days"][0]["start"])
        walk_plan["days"][0]["stops"] = [
            stop_spec(loc2["id"], required=True),
            stop_spec(blocked_loc["id"], required=False),
        ]
        walk_archive = {
            "id": "trip-walk-1",
            "revision": 2,
            "state": "draft",
            "plan": walk_plan,
            "events": [],
        }

        # 2) Transit trip -> unverified rail keeps arrival_min=None ('unknown' boundary)
        transit_req = new_requirements(
            "2026-12-22",
            1,
            anime_ids=loc2["anime_ids"][:1],
            title="东京跨区电车草案",
        )
        transit_req["mode"] = "transit"
        transit_plan = empty_plan(transit_req)
        transit_plan["days"][0]["stops"] = [stop_spec(loc1["id"]), stop_spec(loc2["id"])]
        transit_archive = {
            "id": "trip-transit-1",
            "revision": 1,
            "state": "on_trip",
            "plan": transit_plan,
            "events": [],
        }
        return catalog, walk_archive, transit_archive

    def test_kml_is_well_formed_xml_and_omits_blocked_stop_pins(self) -> None:
        catalog, walk_archive, _ = self._sample_catalog_and_trips()
        kml = export_trip_kml(walk_archive, catalog)
        root = ET.fromstring(kml)  # noqa: S314
        ns = {"kml": "http://www.opengis.net/kml/2.2"}
        placemarks = root.findall(".//kml:Placemark", ns)
        # Only 1 navigable Placemark (the withdrawn stop must be excluded from pins)
        self.assertEqual(len(placemarks), 1)
        coords_el = placemarks[0].find(".//kml:coordinates", ns)
        self.assertIsNotNone(coords_el)
        assert coords_el is not None and coords_el.text is not None
        lon_str, lat_str, alt_str = coords_el.text.strip().split(",")
        self.assertEqual(alt_str, "0")
        self.assertTrue(139.3 <= float(lon_str) <= 139.95)
        self.assertTrue(35.4 <= float(lat_str) <= 35.9)
        doc_desc = root.find(".//kml:Document/kml:description", ns)
        self.assertIsNotNone(doc_desc)
        assert doc_desc is not None and doc_desc.text is not None
        self.assertIn("未生成导航坐标点", doc_desc.text)

    def test_google_csv_preserves_columns_and_blanks_blocked_coordinates(self) -> None:
        catalog, walk_archive, _ = self._sample_catalog_and_trips()
        raw_csv = export_trip_google_csv(walk_archive, catalog)
        rows = list(csv.DictReader(StringIO(raw_csv)))
        self.assertEqual(len(rows), 2)
        self.assertNotEqual(rows[0]["Latitude"], "")
        self.assertIn("https://www.google.com/maps/dir/", rows[0]["URL"])
        # Second row is withdrawn: coordinates and URL must be empty
        self.assertEqual(rows[1]["Latitude"], "")
        self.assertEqual(rows[1]["Longitude"], "")
        self.assertEqual(rows[1]["URL"], "")
        self.assertIn("不宜访问", rows[1]["Note"])

    def test_ics_conforms_to_rfc5545_folding_and_never_fabricates_unknown_transit_times(self) -> None:
        catalog, walk_archive, transit_archive = self._sample_catalog_and_trips()
        fixed_stamp = datetime(2026, 12, 18, 8, 0, 0, tzinfo=timezone.utc)

        walk_ics = export_trip_ics(walk_archive, catalog, dtstamp_utc=fixed_stamp)
        self.assertTrue(walk_ics.startswith("BEGIN:VCALENDAR\r\n"))
        self.assertTrue(walk_ics.endswith("END:VCALENDAR\r\n"))
        # Every physical CRLF line must be <= 75 UTF-8 octets per RFC 5545
        for physical_line in walk_ics.split("\r\n"):
            self.assertLessEqual(len(physical_line.encode("utf-8")), 75)

        unfolded_walk = walk_ics.replace("\r\n ", "")
        self.assertIn("TZID:Asia/Tokyo", unfolded_walk)
        # First stop in walk trip has known estimated arrival/departure -> timed Asia/Tokyo event
        self.assertIn("DTSTART;TZID=Asia/Tokyo:20261221T", unfolded_walk)
        self.assertIn("[巡礼草案·估算]", unfolded_walk)
        # Special characters in title (, and ;) must be escaped in SUMMARY / X-WR-CALNAME
        self.assertIn("\\,分号\\;", unfolded_walk)

        # Transit trip has unverified rail -> NO timed stop DTSTART;TZID=Asia/Tokyo! Must stay VALUE=DATE!
        transit_ics = export_trip_ics(transit_archive, catalog, dtstamp_utc=fixed_stamp)
        unfolded_transit = transit_ics.replace("\r\n ", "")
        self.assertNotIn("DTSTART;TZID=Asia/Tokyo:", unfolded_transit)
        self.assertIn("[时刻待核查]", unfolded_transit)
        self.assertIn("DTSTART;VALUE=DATE:20261222", unfolded_transit)

    def test_offline_html_guidebook_is_self_contained_xss_safe_and_preserves_unknowns(self) -> None:
        catalog, walk_archive, transit_archive = self._sample_catalog_and_trips()
        html_walk = export_trip_html(walk_archive, catalog)
        self.assertIn("<!doctype html>", html_walk)
        self.assertIn("@media print", html_walk)
        # XSS payloads in title and blocked location name must be HTML-escaped
        self.assertNotIn("<script>alert(1)</script>", html_walk)
        self.assertNotIn("<XSS>", html_walk)
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", html_walk)
        # Self-contained offline check: no external stylesheet, script src, or image src
        self.assertNotIn("<script src=", html_walk)
        self.assertNotIn('<link rel="stylesheet"', html_walk)
        self.assertNotIn("<img ", html_walk)

        html_transit = export_trip_html(transit_archive, catalog)
        self.assertIn("抵达/离开时刻待核查", html_transit)
        self.assertIn("交通费用 待核查", html_transit)


if __name__ == "__main__":
    unittest.main()
