"""Shares this computer's camera with Gate Alert in Docker.

Only this computer can open the stream. Start it with laptop-camera.bat. Press Ctrl+C to stop.
"""
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import cv2

PORT = 8099
HOSTS = {"host.docker.internal", "localhost", "127.0.0.1"}
cond = threading.Condition()
latest, count = None, 0


def capture(source):
    global latest, count
    said = None
    while True:
        if isinstance(source, int) and sys.platform == "win32":
            cap = cv2.VideoCapture(source, cv2.CAP_DSHOW)
        else:
            cap = cv2.VideoCapture(source)
        cap.set(cv2.CAP_PROP_FRAME_WIDTH, 1280)
        cap.set(cv2.CAP_PROP_FRAME_HEIGHT, 720)
        while cap.isOpened():
            ok, frame = cap.read()
            if not ok:
                break
            if said != "on":
                said = "on"
                print(f"Camera is on ({frame.shape[1]}x{frame.shape[0]}). Keep this window open.", flush=True)
            ok, jpg = cv2.imencode(".jpg", frame, [cv2.IMWRITE_JPEG_QUALITY, 88])
            if ok:
                with cond:
                    latest, count = jpg.tobytes(), count + 1
                    cond.notify_all()
            time.sleep(0.06)
        cap.release()
        if said != "off":
            said = "off"
            print("The camera could not be opened. Close Teams, Zoom or the Camera app, and check\n"
                  "Windows Settings > Privacy & security > Camera > 'Let desktop apps access your camera'.\n"
                  "Trying again every 5 seconds...", flush=True)
        time.sleep(5)


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):
        if self.headers.get("Host", "").split(":")[0] not in HOSTS or self.path != "/video":
            return self.send_error(404)
        self.send_response(200)
        self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=frame")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        seen = 0
        try:
            while True:
                with cond:
                    if not cond.wait_for(lambda: count != seen, timeout=10):
                        return          # camera stopped; Gate Alert reconnects by itself
                    jpg, seen = latest, count
                self.wfile.write(b"--frame\r\nContent-Type: image/jpeg\r\nContent-Length: %d\r\n\r\n" % len(jpg)
                                 + jpg + b"\r\n")
        except OSError:
            pass


if __name__ == "__main__":
    arg = sys.argv[1] if len(sys.argv) > 1 else "0"
    try:
        server = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    except OSError:
        sys.exit("The laptop camera helper is already running in another window.")
    server.daemon_threads = True
    threading.Thread(target=capture, args=(int(arg) if arg.isdigit() else arg,), daemon=True).start()
    print(f"Check the picture at http://localhost:{PORT}/video", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
