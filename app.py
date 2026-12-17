"""Gate Alert: reads number plates at the In/Out gates and messages the registered owner."""
import csv
import hmac
import io
import logging
import os
import re
import secrets
import shutil
import sys
import threading
import time

import yaml
from flask import (Flask, Response, abort, flash, redirect, render_template, request,
                   send_from_directory, session, url_for)
from werkzeug.security import check_password_hash, generate_password_hash

import plates
from notify import Notifier, when
from store import Store

BASE = os.path.dirname(os.path.abspath(__file__))
HOME = os.environ.get("GATE_HOME", BASE)        # where config.yaml and data/ live (Docker: /gate)
KINDS = ["Car", "Bike", "Other"]


def load_config(path):
    with open(os.path.join(BASE, "config.example.yaml"), encoding="utf-8") as f:
        cfg = yaml.safe_load(f)
    if not os.path.exists(path):
        shutil.copy(os.path.join(BASE, "config.example.yaml"), path)
    with open(path, encoding="utf-8") as f:
        user = yaml.safe_load(f) or {}

    def merge(a, b):
        for k, v in b.items():
            if isinstance(v, dict) and isinstance(a.get(k), dict):
                merge(a[k], v)
            else:
                a[k] = v
    merge(cfg, user)
    for c in cfg["cameras"] or []:
        c["direction"] = str(c.get("direction", "")).upper()
        if c["direction"] not in ("IN", "OUT", "AUTO"):
            sys.exit(f"config.yaml: camera '{c.get('name')}' needs direction IN, OUT or AUTO")
    return cfg


MAIL = re.compile(r"[^@\s,;<>]+@[^@\s,;<>]+\.[^@\s,;<>]+")


def check_email_form(form, old):
    """-> (email settings, unregistered-vehicle address, test address, error text)"""
    get = lambda k: (form.get(k) or "").strip()
    user, host, pw = get("username"), get("host").lower() or "smtp.gmail.com", form.get("app_password") or ""
    admin, dest = get("admin_email"), get("test_to") or get("username")
    gmail = host == "smtp.gmail.com"
    if gmail:
        pw = re.sub(r"\s", "", pw)        # Google shows it in four groups
    err = None
    if not MAIL.fullmatch(user) or not MAIL.fullmatch(dest) or (admin and not MAIL.fullmatch(admin)):
        err = "Enter a valid email address."
    elif get("port") not in ("", "587", "465"):
        err = "The port must be 587 or 465."
    elif not pw and (not old["password"] or user != old["username"] or host != old["host"]):
        err = "Enter the App Password."
    elif pw and gmail and not re.fullmatch(r"[A-Za-z]{16}", pw):
        err = "That is not a Gmail App Password. It has 16 letters. Your normal Gmail password will not work."
    return ({"enabled": True, "host": host, "port": int(get("port") or 587), "username": user, "from": user,
             "password": pw or old["password"]} if not err else None), admin, dest, err


def check_vehicle(form):
    """-> (row tuple, error text)"""
    plate = plates.clean(form.get("plate"))
    kind = (form.get("kind") or "Car").strip().title()
    owner = (form.get("owner") or "").replace("\0", "").strip()[:80]
    mobile = re.sub(r"\D", "", form.get("mobile") or "")
    email = (form.get("email") or "").strip()
    if len(mobile) == 12 and mobile.startswith("91"):
        mobile = mobile[2:]
    elif len(mobile) == 11 and mobile.startswith("0"):
        mobile = mobile[1:]
    if not 4 <= len(plate) <= 10:
        return None, "Enter the full vehicle number, for example MH12AB1234."
    if not owner:
        return None, "Enter the owner's name."
    if mobile and not re.fullmatch(r"[6-9]\d{9}", mobile):
        return None, "Enter a 10-digit Indian mobile number."
    if email and not re.fullmatch(r"[^@\s,;]+@[^@\s,;]+\.[^@\s,;]+", email):
        return None, "Enter a valid email address."
    if not mobile and not email:
        return None, "Enter a mobile number or an email address, so alerts can be sent."
    return (plate, kind if kind in KINDS else "Other", owner, mobile, email), None


def create_app(cfg, store, gate, reader, cameras, notifier):
    app = Flask(__name__)
    app.secret_key = store.meta("secret") or store.meta("secret", secrets.token_hex(32))
    app.config.update(MAX_CONTENT_LENGTH=15 * 1024 * 1024, SESSION_COOKIE_HTTPONLY=True,
                      SESSION_COOKIE_SAMESITE="Lax")
    app.jinja_env.filters["when"] = when
    app.jinja_env.globals.update(site=cfg["site_name"], KINDS=KINDS)
    fails = []

    @app.context_processor
    def token():
        return {"csrf": session.setdefault("csrf", secrets.token_hex(16))}

    @app.before_request
    def guard():
        if request.method == "POST" and not hmac.compare_digest(
                session.get("csrf", "").encode(), request.form.get("csrf", "-").encode()):
            abort(400, "This page expired. Go back, reload it and try again.")
        if request.endpoint not in ("login", "static") and not session.get("ok"):
            return redirect(url_for("login"))

    @app.route("/login", methods=["GET", "POST"])
    def login():
        if request.method == "POST":
            now = time.time()
            fails[:] = [t for t in fails if now - t < 300]
            if len(fails) >= 8:
                flash("Too many wrong attempts. Wait 5 minutes and try again.")
            elif check_password_hash(store.meta("password"), request.form.get("password", "")):
                session.clear()
                session["ok"] = True
                return redirect(url_for("home"))
            else:
                fails.append(now)
                flash("Wrong password.")
        return render_template("login.html")

    @app.post("/logout")
    def logout():
        session.clear()
        return redirect(url_for("login"))

    EV = ("SELECT e.*, v.owner, v.kind, (SELECT " + store.joined("channel||' '||status") + " FROM outbox o "
          "WHERE o.event_id=e.id) AS sent, (SELECT max(error) FROM outbox o WHERE o.event_id=e.id) AS error "
          "FROM events e LEFT JOIN vehicles v ON v.id=e.vehicle_id ")

    def find(limit):
        q, d = plates.clean(request.args.get("q")), request.args.get("dir", "")
        sql, a = EV + "WHERE e.plate LIKE ?", [f"%{q}%"]
        if d in ("IN", "OUT"):
            sql, a = sql + " AND e.direction=?", a + [d]
        return store.all(sql + " ORDER BY e.id DESC LIMIT ?", *a, limit), q, d

    @app.get("/")
    def home():
        midnight = time.mktime(time.strptime(time.strftime("%Y-%m-%d"), "%Y-%m-%d"))
        n = {d: store.one("SELECT count(*) n FROM events WHERE ts>=? AND direction=?", midnight, d)["n"] for d in ("IN", "OUT")}
        inside = store.one("SELECT count(*) n FROM events WHERE direction='IN' AND id IN (SELECT max(id) FROM events GROUP BY plate)")["n"]
        return render_template("home.html", events=store.all(EV + "ORDER BY e.id DESC LIMIT 8"), n=n,
                               inside=inside, cameras=cameras, alerts=cfg["email"]["enabled"] or cfg["sms"]["provider"] != "none")

    @app.get("/log")
    def log_page():
        rows, q, d = find(200)
        return render_template("log.html", events=rows, q=q, d=d)

    @app.get("/log.csv")
    def log_csv():
        rows, _, _ = find(100000)
        f = io.StringIO()
        w = csv.writer(f)
        w.writerow(["Time", "Plate", "Direction", "Camera", "Owner", "Type", "Alerts"])
        safe = lambda s: "'" + s if s and s[0] in "=+-@\t\r" else s or ""
        for r in rows:
            w.writerow([when(r["ts"]), r["plate"], r["direction"], safe(r["camera"]), safe(r["owner"]), r["kind"] or "", r["sent"] or ""])
        return Response("\ufeff" + f.getvalue(), mimetype="text/csv",
                        headers={"Content-Disposition": "attachment; filename=gate-log.csv"})

    SAVE = "INSERT INTO vehicles(plate,kind,owner,mobile,email) VALUES(?,?,?,?,?) "
    UPSERT = ("ON CONFLICT(plate) DO UPDATE SET kind=excluded.kind, owner=excluded.owner, "
              "mobile=excluded.mobile, email=excluded.email, active=1")

    @app.route("/vehicles", methods=["GET", "POST"])
    def vehicles():
        form = {"plate": request.args.get("plate", "")}
        if request.method == "POST":
            form = request.form
            row, err = check_vehicle(form)
            if err:
                flash(err)
            else:
                store.run(SAVE + UPSERT, *row)
                flash(f"Saved {row[0]}.")
                return redirect(url_for("vehicles"))
        elif request.args.get("edit"):
            r = store.one("SELECT * FROM vehicles WHERE id=? AND active=1", request.args.get("edit", 0, type=int))
            form = dict(r) if r else form
        return render_template("vehicles.html", form=form,
                               rows=store.all("SELECT * FROM vehicles WHERE active=1 ORDER BY plate"))

    @app.post("/vehicles/<int:vid>/delete")
    def remove(vid):
        with store.db() as c:       # contact details go; the gate log stays
            c.execute("DELETE FROM outbox WHERE status='pending' AND event_id IN (SELECT id FROM events WHERE vehicle_id=?)", (vid,))
            c.execute("UPDATE events SET vehicle_id=NULL WHERE vehicle_id=?", (vid,))
            c.execute("DELETE FROM vehicles WHERE id=?", (vid,))
        flash("Vehicle removed.")
        return redirect(url_for("vehicles"))

    @app.post("/vehicles/import")
    def import_csv():
        f = request.files.get("file")
        try:
            rows = list(csv.DictReader(io.StringIO(f.read().decode("utf-8-sig"))))
        except (AttributeError, UnicodeDecodeError, csv.Error):
            flash("That file could not be read. Save it from Excel as 'CSV UTF-8'.")
            return redirect(url_for("vehicles"))
        good, bad = [], []
        for i, r in enumerate(rows, 2):
            row, err = check_vehicle({(k or "").strip().lower(): v for k, v in r.items() if isinstance(v, str)})
            good.append(row) if row else bad.append(f"row {i}: {err}")
        with store.db() as c:
            c.executemany(SAVE + UPSERT, good)
        flash(f"Imported {len(good)} vehicles." + (f" Skipped {len(bad)}: " + " ".join(bad[:5]) if bad else ""))
        return redirect(url_for("vehicles"))

    @app.route("/test", methods=["GET", "POST"])
    def test():
        results = None
        if request.method == "POST":
            import cv2
            import numpy as np
            f = request.files.get("photo")
            data = np.frombuffer(f.read() if f else b"", np.uint8)
            img = cv2.imdecode(data, cv2.IMREAD_COLOR) if data.size else None
            if img is None:
                flash("Choose a JPG or PNG photo.")
            else:
                results = []
                d = request.form.get("direction")
                for box, votes in reader.read(img):
                    if votes and d in ("IN", "OUT"):
                        gate.sighting(votes[0], d, "Photo test", img, box, True, force=True)
                    results.append(sorted(set(votes), key=votes.index))
        return render_template("test.html", results=results)

    @app.route("/alerts", methods=["GET", "POST"])
    def alerts():
        old = cfg["email"]
        form = {"username": "" if old["username"] == "you@gmail.com" else old["username"], "host": old["host"],
                "port": old["port"], "admin_email": cfg["admin_email"], "test_to": ""}
        if request.method == "POST" and request.form.get("off"):
            notifier.save({**old, "enabled": False}, cfg["admin_email"])
            flash("Email alerts are off.")
            return redirect(url_for("alerts"))
        if request.method == "POST":
            form = request.form
            new, admin, dest, err = check_email_form(form, old)
            err = err or notifier.test_email(new, dest)
            if err:
                flash(f"Not saved. {err}")
            else:
                notifier.save(new, admin)
                flash(f"Email alerts are on. A test email was sent to {dest}.")
                return redirect(url_for("alerts"))
        return render_template("alerts.html", form=form, on=old["enabled"], has_password=bool(old["password"]),
                               sms=cfg["sms"]["provider"])

    @app.get("/photo/<name>")
    def photo(name):
        return send_from_directory(store.photos, name)

    @app.get("/live/status")
    def live_status():
        return {"cameras": [c.message() for c in cameras]}

    @app.get("/live/<int:i>.jpg")
    def live(i):
        if i >= len(cameras) or not cameras[i].preview:
            abort(404)
        return Response(cameras[i].preview, mimetype="image/jpeg", headers={"Cache-Control": "no-store"})

    return app


def set_password(store, pw=None):
    pw = pw or secrets.token_urlsafe(9)
    store.meta("password", generate_password_hash(pw))
    print(f"\n  Login password: {pw}\n  (write it down; run 'python app.py --reset-password' for a new one)\n", flush=True)


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s: %(message)s")
    cfg = load_config(os.path.join(HOME, "config.yaml"))
    store = Store(os.path.join(HOME, "data"), os.environ.get("DATABASE_URL"))
    if "--reset-password" in sys.argv:
        return set_password(store)
    if not store.meta("password"):
        set_password(store)

    from engine import Camera, Gate, Reader
    print("Loading recognition models (the first run downloads them)...", flush=True)
    reader = Reader(cfg["recognition"]["indian_plates_only"])
    notifier = Notifier(cfg, store)
    gate = Gate(cfg, store, notifier)
    cams = [Camera(c, cfg, reader, gate) for c in cfg["cameras"] or [] if c.get("enabled", True)]
    app = create_app(cfg, store, gate, reader, cams, notifier)
    notifier.start()
    for c in cams:
        c.start()

    def cleanup():
        while True:
            try:
                store.purge(cfg["keep_days"])
            except Exception:
                logging.exception("cleanup")
            time.sleep(6 * 3600)
    threading.Thread(target=cleanup, daemon=True).start()

    from waitress import serve
    print(f"Open http://localhost:{cfg['web']['port']} in your browser. Press Ctrl+C to stop.", flush=True)
    serve(app, host=os.environ.get("GATE_HOST", cfg["web"]["host"]), port=cfg["web"]["port"], threads=8)


if __name__ == "__main__":
    main()
