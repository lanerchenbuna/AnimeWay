"""Exercise handbook links after the parent navigation radio has rendered."""
import os
import tempfile
import unittest
from unittest.mock import patch

from streamlit.testing.v1 import AppTest

from core.pilot import load_pilot


class HandbookNavigationTests(unittest.TestCase):
    def test_work_place_and_back_keep_explore_selection(self):
        with tempfile.TemporaryDirectory() as directory, patch.dict(
            os.environ, {"ANIMEWAY_DATA_DIR": directory}
        ):
            app = AppTest.from_file("app.py", default_timeout=30).run()
            app.session_state["aw_pending_tab"] = "explore"
            app.session_state["aw_explore_view"] = "手册与地点"
            app.run()
            work = load_pilot()["anime"][0]
            app.button(key=f"aw_work_{work['id']}").click().run()
            self.assertEqual(len(app.exception), 0)
            self.assertEqual(app.session_state["aw_page"], "anime")
            self.assertEqual(app.session_state["aw_selected_anime"], work["id"])
            self.assertEqual(app.radio(key="aw_explore_view").value, "手册与地点")
            app.button(key="aw_back").click().run()
            self.assertEqual(len(app.exception), 0)
            self.assertEqual(app.session_state["aw_page"], "discover")
            app.button(key="aw_open_selected_discover").click().run()
            self.assertEqual(len(app.exception), 0)
            self.assertEqual(app.session_state["aw_page"], "location")
            app.button(key="aw_back").click().run()
            self.assertEqual(len(app.exception), 0)
            self.assertEqual(app.session_state["aw_page"], "discover")

    def test_place_can_switch_to_map_after_explore_radio_renders(self):
        with tempfile.TemporaryDirectory() as directory, patch.dict(
            os.environ, {"ANIMEWAY_DATA_DIR": directory, "ANIMEWAY_MAP_ENABLED": "1"}
        ):
            app = AppTest.from_file("app.py", default_timeout=30).run()
            app.session_state["aw_pending_tab"] = "explore"
            app.session_state["aw_explore_view"] = "手册与地点"
            app.run()
            app.button(key="aw_open_selected_discover").click().run()
            self.assertEqual(len(app.exception), 0)
            location_id = app.session_state["aw_selected_location"]
            app.button(key="aw_location_map_trip").click().run()
            self.assertEqual(len(app.exception), 0)
            self.assertEqual(app.radio(key="aw_explore_view").value, "地图探索")
            self.assertEqual(app.session_state["awmap_state"]["selected_id"], location_id)
