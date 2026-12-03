import gc
import tempfile
import unittest
from pathlib import Path

import app as module


class AuthTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.old_db = module.DB_PATH
        module.DB_PATH = Path(self.temp.name) / "test.db"
        module.init_db()
        module.app.config["TESTING"] = True
        self.client = module.app.test_client()

    def tearDown(self):
        module.DB_PATH = self.old_db
        gc.collect()
        self.temp.cleanup()

    def test_registration_link_is_only_shown_before_first_account(self):
        login_page = self.client.get("/login")
        self.assertIn(b'href="/registro"', login_page.data)
        self.assertIn(b'data-password-toggle', login_page.data)
        self.assertIn(b"CECY_ASISTE", login_page.data)
        self.assertNotIn(b"ASISTE PRO", login_page.data)

        registration_page = self.client.get("/registro")
        self.assertEqual(registration_page.status_code, 200)
        self.assertIn(b'minlength="9"', registration_page.data)
        self.assertIn(b"CONFIGURACI", registration_page.data)

        created = self.client.post("/registro", data={
            "full_name": "Docente de prueba",
            "email": "docente@example.invalid",
            "password": "password123",
        })
        self.assertEqual(created.status_code, 302)
        self.assertEqual(created.location, "/login")

        login_page = self.client.get("/login")
        self.assertNotIn(b'href="/registro"', login_page.data)
        self.assertEqual(self.client.get("/registro").location, "/login")
