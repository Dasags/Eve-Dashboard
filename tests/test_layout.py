import atexit
import os
import shutil
import tempfile
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

os.environ.setdefault("SESSION_SECRET", "test-session-secret")
os.environ.setdefault("COOKIE_SECURE", "false")
if "DATA_DIR" not in os.environ:
    test_data_dir = tempfile.mkdtemp(prefix="eve-dashboard-layout-tests-")
    os.environ["DATA_DIR"] = test_data_dir
    atexit.register(shutil.rmtree, test_data_dir, ignore_errors=True)

from app import main


async def no_kills(**_):
    return []


class LayoutTests(unittest.TestCase):
    def setUp(self):
        self.client = TestClient(main.app)

    def test_static_assets_are_served(self):
        css = self.client.get("/static/style.css")
        self.assertEqual(css.status_code, 200)
        self.assertIn("--accent-rgb", css.text)
        self.assertEqual(self.client.get("/static/favicon.svg").status_code, 200)

    def test_sidebar_for_anonymous_visitor(self):
        with patch.object(main, "get_kills", no_kills):
            response = self.client.get("/")
        self.assertEqual(response.status_code, 200)
        self.assertIn('href="/static/style.css"', response.text)
        self.assertIn('class="sidebar"', response.text)
        self.assertIn('data-accent="pilot"', response.text)
        self.assertIn('href="/map"', response.text)
        self.assertIn("Mit EVE anmelden", response.text)
        self.assertNotIn("Abmelden", response.text)

    def test_map_uses_universe_accent(self):
        response = self.client.get("/map")
        self.assertEqual(response.status_code, 200)
        self.assertIn('data-accent="universe"', response.text)


if __name__ == "__main__":
    unittest.main()
