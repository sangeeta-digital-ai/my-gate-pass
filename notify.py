"""Email and SMS sending, through a queue that survives restarts and retries failures."""
import json
import logging
import os
import smtplib
import ssl
import threading
import time
from email.message import EmailMessage

import requests

log = logging.getLogger("notify")
RETRY = [30, 120, 600]          # seconds to wait after each failure
EXPIRE = 1800                   # an alert older than 30 minutes is no longer useful


def when(ts):
    return time.strftime("%d-%b-%Y %I:%M %p", time.localtime(ts))


class Notifier:
    def __init__(self, cfg, store):
        self.cfg, self.store = cfg, store
        self.wake = threading.Event()
        saved = store.meta("alerts")        # entered on the Alerts page; replaces config.yaml's email part
        if saved:
            self._apply(json.loads(saved))

    def start(self):
        threading.Thread(target=self._loop, daemon=True, name="notify").start()

    def _apply(self, a):
        self.cfg["email"] = {**self.cfg["email"], **a["email"]}
        self.cfg["admin_email"] = a["admin_email"]

    def save(self, email, admin_email):
        a = {"email": email, "admin_email": admin_email}
        self.store.meta("alerts", json.dumps(a))
        self._apply(a)

    def test_email(self, c, dest):
        """Send a test with settings that are not saved yet. Returns an error text, or None."""
        m = EmailMessage()
        m["From"], m["To"], m["Subject"] = c["from"], dest, f"Test from Gate Alert - {self.cfg['site_name']}"
        m.set_content("Email alerts are working. Registered owners will get a message when their vehicle goes IN or OUT.")
        try:
            self._deliver(c, m)
        except smtplib.SMTPAuthenticationError:
            return "The mail server rejected the address or password. For Gmail, use a new App Password, not your normal password."
        except smtplib.SMTPRecipientsRefused:
            return "The test address was refused. Check it for a spelling mistake."
        except Exception as e:
            return f"The mail server could not be reached or refused the email ({type(e).__name__}: {e})."[:250]

    def queue(self, c, event_id, vehicle):
        """Add this event's messages using the caller's open transaction."""
        jobs = []
        if vehicle:
            if vehicle["mobile"] and self.cfg["sms"]["provider"] != "none":
                jobs.append(("sms", vehicle["mobile"]))
            if vehicle["email"] and self.cfg["email"]["enabled"]:
                jobs.append(("email", vehicle["email"]))
        elif self.cfg["admin_email"] and self.cfg["email"]["enabled"]:
            jobs.append(("email", self.cfg["admin_email"]))
        c.executemany("INSERT INTO outbox(event_id,channel,dest) VALUES(?,?,?)",
                      [(event_id, *j) for j in jobs])

    def _loop(self):
        while True:
            try:
                self.process()
            except Exception:
                log.exception("queue error")
            self.wake.wait(5)
            self.wake.clear()

    def process(self):
        now = time.time()
        rows = self.store.all(
            "SELECT o.*, e.ts, e.plate, e.direction, e.photo, e.camera, v.owner, v.kind FROM outbox o "
            "JOIN events e ON e.id=o.event_id LEFT JOIN vehicles v ON v.id=e.vehicle_id "
            "WHERE o.status='pending' AND o.next_try<=? ORDER BY o.id", now)
        for r in rows:
            if now - r["ts"] > EXPIRE:
                self._mark(r, "expired", r["error"])
                continue
            try:
                (self._sms if r["channel"] == "sms" else self._email)(r)
                self._mark(r, "sent", "")
                log.info("%s sent for %s", r["channel"], r["plate"])
            except Exception as e:
                # requests errors can contain the URL; the type and a short text are enough here
                msg = f"{type(e).__name__}: {e}"[:200]
                n = r["attempts"]
                log.warning("%s failed for %s: %s", r["channel"], r["plate"], msg)
                self._mark(r, "pending" if n < len(RETRY) else "failed", msg,
                           now + RETRY[n] if n < len(RETRY) else 0)

    def _mark(self, r, status, error, next_try=0):
        self.store.run("UPDATE outbox SET status=?, error=?, next_try=?, attempts=attempts+1 WHERE id=?",
                       status, error, next_try, r["id"])

    def text(self, r):
        return (f"Vehicle {r['plate']} went {r['direction']} at {self.cfg['site_name']} "
                f"on {when(r['ts'])}.")

    def _email(self, r):
        c = self.cfg["email"]
        m = EmailMessage()
        m["From"], m["To"] = c["from"], r["dest"]
        known = r["owner"] is not None
        m["Subject"] = f"{'' if known else 'Unregistered vehicle: '}{r['plate']} {r['direction']} - {self.cfg['site_name']}"
        hello = f"Hello {r['owner']},\n\n" if known else ""
        m.set_content(f"{hello}{self.text(r)}\nCamera: {r['camera']}\n\nThis is an automatic message.")
        if c["attach_photo"] and r["photo"]:
            p = os.path.join(self.store.photos, r["photo"])
            if os.path.exists(p):
                with open(p, "rb") as f:
                    m.add_attachment(f.read(), maintype="image", subtype="jpeg", filename=f"{r['plate']}.jpg")
        self._deliver(c, m)

    @staticmethod
    def _deliver(c, m):
        if int(c["port"]) == 465:
            s = smtplib.SMTP_SSL(c["host"], 465, timeout=20, context=ssl.create_default_context())
        else:
            s = smtplib.SMTP(c["host"], int(c["port"]), timeout=20)
        with s:
            if int(c["port"]) != 465 and (c["password"] or int(c["port"]) == 587):   # never log in unencrypted
                s.starttls(context=ssl.create_default_context())
            if c["username"] and c["password"]:
                s.login(c["username"], c["password"])
            s.send_message(m)

    def _sms(self, r):
        c = self.cfg["sms"]
        t = when(r["ts"])
        if c["provider"] == "fast2sms":
            f = c["fast2sms"]
            body = {"route": f["route"], "numbers": r["dest"]}
            if f["route"] == "dlt":
                body.update(sender_id=f["sender_id"], message=f["message_id"],
                            variables_values="|".join([r["plate"], r["direction"], self.cfg["site_name"], t]))
            else:
                body["message"] = self.text(r)
            resp = requests.post("https://www.fast2sms.com/dev/bulkV2", json=body, timeout=20,
                                 headers={"Authorization": f["api_key"]})
            ok = lambda j: j.get("return") is True
        elif c["provider"] == "msg91":
            f = c["msg91"]
            resp = requests.post("https://control.msg91.com/api/v5/flow", timeout=20,
                                 headers={"authkey": f["auth_key"], "accept": "application/json"},
                                 json={"template_id": f["template_id"], "recipients": [
                                     {"mobiles": "91" + r["dest"], "plate": r["plate"],
                                      "direction": r["direction"], "site": self.cfg["site_name"], "time": t}]})
            ok = lambda j: j.get("type") == "success"
        else:
            raise ValueError("sms.provider must be none, fast2sms or msg91")
        try:
            j = resp.json()
        except ValueError:
            j = {}
        if resp.status_code != 200 or not ok(j):
            raise RuntimeError(f"HTTP {resp.status_code} {j.get('message', '')}")
