"""Camera reading, plate recognition, and the IN/OUT decision."""
import logging
import os
import threading
import time
import uuid
from collections import Counter

import cv2

import plates

log = logging.getLogger("engine")


class Reader:
    """Finds plates in an image. Two OCR models each give a vote, so one model's slip is outvoted."""

    def __init__(self, indian_only=True):
        from fast_alpr import ALPR
        from fast_alpr.default_ocr import DefaultOCR
        self.indian_only = indian_only
        self.alpr = ALPR(ocr_model="cct-s-v2-global-model",
                         detector_conf_thresh=0.25)     # weak finds are safe: format check and voting follow
        self.second = DefaultOCR(hub_ocr_model="cct-xs-v2-global-model")

    def read(self, img):
        """-> list of (box, [plate, ...]) ; the plate list is empty when nothing readable."""
        out = []
        h, w = img.shape[:2]
        for d in self.alpr.detector.predict(img):
            b = d.bounding_box
            x1, y1, x2, y2 = max(b.x1, 0), max(b.y1, 0), min(b.x2, w), min(b.y2, h)
            if x2 - x1 < 30 or y2 - y1 < 10:
                continue
            crop = img[y1:y2, x1:x2]
            votes = []
            for ocr in (self.alpr.ocr, self.second):
                r = ocr.predict(crop)
                if not r or not r.text:
                    continue
                conf = r.confidence if isinstance(r.confidence, list) else [r.confidence]
                p = plates.normalise(r.text, self.indian_only)
                if p and sum(conf) / len(conf) >= 0.8:
                    votes.append(p)
            out.append(((x1, y1, x2, y2), votes))
        return out


class Track:
    def __init__(self, box):
        self.box, self.votes, self.seen, self.done = box, Counter(), 0.0, None


class Voter:
    """Follows each plate across frames; reports it once enough frames agree."""
    GAP = 1.5       # seconds without a sighting before a track is closed

    def __init__(self, min_votes):
        self.min_votes, self.tracks = min_votes, []

    def update(self, reads, now):
        """reads -> [(plate, box, is_new)] for every confirmed plate visible in this frame."""
        self.tracks = [t for t in self.tracks if now - t.seen <= self.GAP]
        used, out = set(), []
        for box, votes in reads:
            t = next((t for t in self.tracks if id(t) not in used and self._same(t, box, votes)), None)
            if not t:
                t = Track(box)
                self.tracks.append(t)
            used.add(id(t))
            t.box, t.seen = box, now
            # each frame counts as one vote, shared between the models when they disagree
            for p in votes:
                t.votes[p] += 1 / len(votes)
            if t.done:
                out.append((t.done, box, False))
            elif t.votes:
                p, n = t.votes.most_common(1)[0]
                if n >= self.min_votes - 0.01 and n / sum(t.votes.values()) >= 0.6:
                    t.done = p
                    out.append((p, box, True))
        return out

    @staticmethod
    def _same(t, box, votes):
        cx, cy = (box[0] + box[2]) / 2, (box[1] + box[3]) / 2
        tx, ty = (t.box[0] + t.box[2]) / 2, (t.box[1] + t.box[3]) / 2
        reach = 1.5 * max(box[2] - box[0], t.box[2] - t.box[0])
        if abs(cx - tx) > reach or abs(cy - ty) > reach:
            return False
        if votes and t.votes:       # a clearly different number is a different vehicle
            return plates.distance(votes[0], t.votes.most_common(1)[0][0]) <= 3
        return True


class Gate:
    """Turns confirmed plates into IN/OUT events."""

    def __init__(self, cfg, store, notifier):
        self.cfg, self.store, self.notifier = cfg, store, notifier
        self.lock = threading.Lock()
        self.last = {}

    def sighting(self, plate, direction, camera, frame, box, is_new, now=None, force=False):
        """Returns the event id, or None when this is the same visit as before."""
        now = now or time.time()
        with self.lock:
            prev = self.store.one("SELECT ts, direction FROM events WHERE plate=? ORDER BY id DESC LIMIT 1", plate) if is_new else None
            last = max(self.last.get(plate, 0), prev["ts"] if prev else 0)
            # every sighting on any camera extends the quiet period, so a vehicle waiting at the
            # gate, or seen by both cameras, gives one message
            self.last[plate] = now
            if not is_new or (not force and now - last < self.cfg["recognition"]["cooldown_seconds"]):
                return None
            if len(self.last) > 5000:
                self.last = {p: t for p, t in self.last.items() if now - t < 3600}
            if direction == "AUTO":
                direction = "OUT" if prev and prev["direction"] == "IN" else "IN"
            v = self.store.one("SELECT * FROM vehicles WHERE plate=? AND active=1", plate)
            note = ""
            if not v:
                near = [r["plate"] for r in self.store.all("SELECT plate FROM vehicles WHERE active=1")
                        if plates.distance(plate, r["plate"]) == 1]
                note = "Similar to " + ", ".join(near[:3]) if near else ""
            photo = self._photo(frame, box, plate)
            with self.store.db() as c:
                eid = c.execute("INSERT INTO events(ts,plate,direction,camera,photo,vehicle_id,note) VALUES(?,?,?,?,?,?,?) RETURNING id",
                                (now, plate, direction, camera, photo, v["id"] if v else None, note)).fetchone()["id"]
                self.notifier.queue(c, eid, v)
        self.notifier.wake.set()
        log.info("%s %s at %s (%s)", plate, direction, camera, "registered" if v else "not registered")
        return eid

    def _photo(self, frame, box, plate):
        img = frame.copy()
        cv2.rectangle(img, box[:2], box[2:], (0, 200, 255), max(2, img.shape[1] // 400))
        if img.shape[1] > 1280:
            img = cv2.resize(img, (1280, int(img.shape[0] * 1280 / img.shape[1])), interpolation=cv2.INTER_AREA)
        name = f"{time.strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:8]}.jpg"
        cv2.imwrite(os.path.join(self.store.photos, name), img, [cv2.IMWRITE_JPEG_QUALITY, 85])
        return name


class Camera:
    def __init__(self, c, cfg, reader, gate):
        self.name, self.source, self.direction = c["name"], c["source"], c["direction"]
        self.reader, self.gate = reader, gate
        self.voter = Voter(cfg["recognition"]["min_votes"])
        self.gap = 1 / cfg["recognition"]["max_fps"]
        self.is_file = isinstance(self.source, str) and "://" not in self.source
        self.status, self.frame, self.preview = "Connecting", None, None
        self.note, self.note_until = "", 0.0
        self.cooldown = cfg["recognition"]["cooldown_seconds"]
        self.cond = threading.Condition()

    def message(self):
        """What the Gate page shows under the picture."""
        return self.note if self.status == "Live" and time.time() < self.note_until else self.status

    def start(self):
        if self.is_file:
            threading.Thread(target=self._guard, args=(self._run_file,), daemon=True).start()
        else:
            threading.Thread(target=self._guard, args=(self._grab,), daemon=True).start()
            threading.Thread(target=self._guard, args=(self._work,), daemon=True).start()

    def _guard(self, fn):
        while True:
            try:
                return fn()
            except Exception:
                log.exception("camera %s", self.name)
                self.status = "Error, retrying"
                time.sleep(5)

    def _grab(self):
        """Keep only the newest frame, so recognition never falls behind a live camera."""
        while True:
            cap = cv2.VideoCapture(self.source)
            while cap.isOpened():
                ok, f = cap.read()
                if not ok:
                    break
                self.status = "Live"
                with self.cond:
                    self.frame = f
                    self.cond.notify()
            cap.release()
            self.status = "Not connected, retrying"
            self.preview = None
            time.sleep(5)

    def _work(self):
        while True:
            with self.cond:
                while self.frame is None:
                    self.cond.wait()
                f, self.frame = self.frame, None
            t = time.time()
            self.handle(f, t)
            time.sleep(max(0.0, self.gap - (time.time() - t)))

    def _run_file(self):
        cap = cv2.VideoCapture(self.source)
        if not cap.isOpened():
            self.status = "Video file not found"
            return
        self.status = "Playing file"
        fps = cap.get(cv2.CAP_PROP_FPS) or 25
        step, i, start = max(1, round(fps * self.gap)), 0, time.time()
        while cap.grab():
            if i % step == 0:
                ok, f = cap.retrieve()
                if ok:
                    self.handle(f, start + i / fps)
            i += 1
        cap.release()
        self.status = "File finished"

    def handle(self, frame, now):
        reads = self.reader.read(frame)
        note = ""
        if reads:
            votes = next((v for _, v in reads if v), None)
            note = f"Reading {votes[0]}, hold still" if votes else "Plate seen but not clear. Bring it closer and hold still"
        for plate, box, is_new in self.voter.update(reads, now):
            note = f"{plate} is recorded. It counts again after {self.cooldown} seconds out of view"
            self.gate.sighting(plate, self.direction, self.name, frame, box, is_new, now)
        if note:
            self.note, self.note_until = note, time.time() + 3
        self._show(frame, reads)

    def _show(self, frame, reads):
        s = 640 / frame.shape[1]
        img = cv2.resize(frame, (640, int(frame.shape[0] * s)))
        for box, votes in reads:
            x1, y1, x2, y2 = (int(v * s) for v in box)
            cv2.rectangle(img, (x1, y1), (x2, y2), (0, 200, 255), 2)
            if votes:
                cv2.putText(img, votes[0], (x1, max(16, y1 - 6)), cv2.FONT_HERSHEY_SIMPLEX, .6, (0, 200, 255), 2)
        ok, j = cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, 75])
        if ok:
            self.preview = j.tobytes()
