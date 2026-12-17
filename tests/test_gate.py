"""Run: python -m unittest discover tests   (no camera, internet or models needed)

Uses SQLite. To test PostgreSQL, set TEST_DATABASE_URL to an EMPTY test database: its tables are dropped.
"""
import os
import re
import sys
import tempfile
import time
import unittest
from unittest import mock

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import app as web
import notify
import plates
from engine import Gate, Voter
from store import Store

IMG, BOX = np.zeros((100, 200, 3), np.uint8), (10, 10, 90, 40)


class Plates(unittest.TestCase):
    def test_formats(self):
        n = plates.normalise
        for p in ("MH12AB1234", "DL8CAF5030", "KL40L5577", "22BH1234AA", "TN873962"):
            self.assertEqual(n(p), p)
        self.assertEqual(n("KAD5NB1786"), "KA05NB1786")
        self.assertEqual(n("TNO1AS9299"), "TN01AS9299")
        self.assertEqual(n("KA 05-NB 1786"), "KA05NB1786")
        for bad in ("MH04JB130", "HH15GL3532", "HR26DD644", "KA05N0", "TN3RBR3036", ""):
            self.assertIsNone(n(bad), bad)
        self.assertEqual(n("H644LX", False), "H644LX")


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.cfg = web.load_config(os.path.join(self.tmp.name, "config.yaml"))
        self.cfg["email"]["enabled"] = True
        self.cfg["sms"]["provider"] = "fast2sms"
        self.url = os.environ.get("TEST_DATABASE_URL")
        if self.url:
            import psycopg
            with psycopg.connect(self.url) as c:
                c.execute("DROP TABLE IF EXISTS vehicles, events, outbox, meta")
        self.store = Store(self.tmp.name, self.url)
        self.n = notify.Notifier(self.cfg, self.store)
        self.gate = Gate(self.cfg, self.store, self.n)
        self.store.run("INSERT INTO vehicles(plate,owner,mobile,email) VALUES('MH12AB1234','Asha','9876543210','a@example.com')")
        self.now = time.time()

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def see(self, plate, d, dt, new=True, cam="c"):
        return self.gate.sighting(plate, d, cam, IMG, BOX, new, self.now + dt)


class Events(Base):
    def test_one_message_per_visit(self):
        self.assertTrue(self.see("MH12AB1234", "IN", 0))
        for s in range(1, 100, 10):                                    # waits at the gate
            self.assertIsNone(self.see("MH12AB1234", "IN", s, False))
        self.assertIsNone(self.see("MH12AB1234", "OUT", 95, cam="o"))  # other camera sees it too
        self.assertTrue(self.see("MH12AB1234", "OUT", 300, cam="o"))
        self.assertEqual(len(self.store.all("SELECT * FROM outbox")), 4)

    def test_cooldown_survives_restart(self):
        self.see("MH12AB1234", "IN", 0)
        self.gate = Gate(self.cfg, self.store, self.n)
        self.assertIsNone(self.see("MH12AB1234", "IN", 20))

    def test_auto_direction(self):
        for i in range(3):
            self.see("MH12AB1234", "AUTO", i * 100)
        self.assertEqual([r["direction"] for r in self.store.all("SELECT direction FROM events ORDER BY id")], ["IN", "OUT", "IN"])

    def test_near_match_is_flagged_not_messaged(self):
        self.see("MH12AB1284", "IN", 0)
        self.assertEqual(self.store.one("SELECT note FROM events")["note"], "Similar to MH12AB1234")
        self.assertEqual(self.store.all("SELECT * FROM outbox"), [])

    def test_voter(self):
        v, got = Voter(3), []
        reads = ["MH12AB1234", "MH12AB1284", "MH12AB1234", "MH12AB1234", "MH12AB1234", "KA05NB1786", "KA05NB1786", "KA05NB1786"]
        for i, p in enumerate(reads):
            got += [x[0] for x in v.update([(BOX, [p, p])], i * .1) if x[2]]
        self.assertEqual(got, ["MH12AB1234", "KA05NB1786"])

    def test_purge(self):
        self.see("MH12AB1234", "IN", -40 * 86400)
        self.store.purge(30)
        self.assertEqual((self.store.all("SELECT * FROM events"), os.listdir(self.store.photos)), ([], []))


class Move(Base):
    def test_sqlite_data_is_copied_once(self):
        if not self.url:
            self.skipTest("needs TEST_DATABASE_URL")
        with tempfile.TemporaryDirectory() as d:
            old = Store(d)
            old.meta("password", "hash")
            old.run("INSERT INTO vehicles(id,plate,owner) VALUES(7,'KA05NB1786','Ravi')")
            old.run("INSERT INTO events(ts,plate,direction,camera,vehicle_id) VALUES(1797489650.739,'KA05NB1786','IN','c',7)")
            for _ in range(2):          # the second start must not copy again
                self.store.close()
                if _ == 0:
                    self.store = Store(self.tmp.name, self.url)
                    self.store.run("DELETE FROM vehicles")
                    self.store.close()
                self.store = Store(d, self.url)
            self.assertEqual(self.store.meta("password"), "hash")
            self.assertEqual(self.store.one("SELECT ts FROM events")["ts"], 1797489650.739)
            self.store.run("INSERT INTO vehicles(plate,owner) VALUES('MH12AB1234','Asha')")
            self.assertEqual([r["id"] for r in self.store.all("SELECT id FROM vehicles ORDER BY id")], [7, 8])


class Sending(Base):
    def post(self, status=200, body=None):
        r = mock.Mock(status_code=status)
        r.json.return_value = body or {}
        return mock.patch("notify.requests.post", return_value=r)

    def statuses(self):
        return {r["channel"]: r["status"] for r in self.store.all("SELECT * FROM outbox")}

    def test_fast2sms_and_retry(self):
        self.see("MH12AB1234", "IN", 0)
        with self.post(200, {"return": True}) as p, mock.patch("notify.smtplib.SMTP", side_effect=OSError("down")):
            self.n.process()
        self.assertEqual(self.statuses(), {"sms": "sent", "email": "pending"})
        self.assertTrue(p.call_args.kwargs["json"]["variables_values"].startswith("MH12AB1234|IN|My Gate|"))

    def test_msg91_error_is_not_success(self):
        self.cfg["sms"]["provider"], self.cfg["email"]["enabled"] = "msg91", False
        self.see("MH12AB1234", "OUT", 0)
        with self.post(200, {"type": "error", "message": "bad key"}) as p:
            self.n.process()
        self.assertEqual(self.statuses(), {"sms": "pending"})
        self.assertEqual(p.call_args.kwargs["json"]["recipients"][0]["mobiles"], "919876543210")

    def test_old_alert_expires(self):
        self.see("MH12AB1234", "IN", -3600)
        self.n.process()
        self.assertEqual(set(self.statuses().values()), {"expired"})


class Web(Base):
    def test_pages(self):
        web.set_password(self.store, "pw")
        c = web.create_app(self.cfg, self.store, self.gate, None, [], self.n).test_client()
        tok = lambda u: re.search(r'name="csrf" value="(\w+)"', c.get(u).text).group(1)
        self.assertEqual(c.get("/vehicles").status_code, 302)
        self.assertEqual(c.post("/login", data={"password": "pw"}).status_code, 400)
        c.post("/login", data={"password": "pw", "csrf": tok("/login")})
        t = tok("/vehicles")
        d = {"plate": "ka 05 nb 1786", "kind": "Bike", "owner": "<b>Ravi</b>", "mobile": "+91 98765 43211", "csrf": t}
        self.assertEqual(c.post("/vehicles", data=d).status_code, 302)
        self.assertIn("10-digit", c.post("/vehicles", data={**d, "mobile": "12"}).text)
        self.assertEqual(self.store.one("SELECT mobile FROM vehicles WHERE plate='KA05NB1786'")["mobile"], "9876543211")
        self.assertNotIn("<b>Ravi", c.get("/vehicles").text)
        self.see("KA05NB1786", "IN", 0)
        a = {"csrf": t, "username": "me@gmail.com", "host": "smtp.gmail.com", "admin_email": "guard@example.com"}
        self.assertIn("16 letters", c.post("/alerts", data={**a, "app_password": "MyNormal@123"}).text)
        with mock.patch("notify.smtplib.SMTP", side_effect=notify.smtplib.SMTPAuthenticationError(535, b"no")):
            self.assertIn("rejected", c.post("/alerts", data={**a, "app_password": "abcd efgh ijkl mnop"}).text)
        self.assertIsNone(self.store.meta("alerts"))
        with mock.patch("notify.smtplib.SMTP") as smtp:
            self.assertEqual(c.post("/alerts", data={**a, "app_password": "abcd efgh ijkl mnop"}).status_code, 302)
        smtp().login.assert_called_with("me@gmail.com", "abcdefghijklmnop")
        self.assertNotIn("abcdefghijklmnop", c.get("/alerts").text)
        self.assertIn("Enter the App Password", c.post("/alerts", data={**a, "host": "evil.example"}).text)
        fresh = web.load_config(os.path.join(self.tmp.name, "config.yaml"))     # a restart keeps the settings
        notify.Notifier(fresh, self.store)
        self.assertEqual((fresh["email"]["enabled"], fresh["email"]["from"], fresh["email"]["attach_photo"], fresh["admin_email"]),
                         (True, "me@gmail.com", True, "guard@example.com"))
        c.post("/alerts", data={"csrf": t, "off": "1"})
        self.assertFalse(self.cfg["email"]["enabled"])
        for u in ("/alerts", "/", "/log?q=KA05", "/log.csv", "/test", "/vehicles?edit=1", "/vehicles?edit=x"):
            self.assertEqual(c.get(u).status_code, 200, u)
        self.assertIn("KA05NB1786", c.get("/log.csv").text)
        vid = self.store.one("SELECT id FROM vehicles WHERE plate='KA05NB1786'")["id"]
        c.post(f"/vehicles/{vid}/delete", data={"csrf": t})
        self.assertIsNone(self.store.one("SELECT id FROM vehicles WHERE id=?", vid))


if __name__ == "__main__":
    unittest.main()
