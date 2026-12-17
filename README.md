# Gate Alert

Reads car and bike number plates from the In and Out gate cameras, records each movement with a
photo, and sends an SMS and/or email to the registered owner. Everything runs on your own computer.

## What you need
- A Windows, Linux or Mac computer that stays on, with Python 3.10 or newer (python.org; on Windows tick "Add to PATH")
- A USB webcam or an IP/CCTV camera with an RTSP address, for each gate
- Internet on the first start (to download the recognition models) and for sending messages

## Start
1. Unzip the folder. Windows: double-click `run.bat`. Linux/Mac: `./run.sh`.
2. The window shows a **login password** once. Write it down.
3. Open http://localhost:8080 and log in.
4. Go to **Test photo** and upload a photo of a vehicle to check the reading.
5. Go to **Vehicles** and add vehicle number, owner, mobile and email (or import a CSV).

Forgot the password: stop the program, run `run.bat --reset-password`, then start it again.

## Start with Docker (instead of steps 1-3)
1. Install Docker Desktop (Windows/Mac) or Docker Engine with Compose (Linux).
2. Windows: double-click `docker-start.bat`. It starts Docker, builds the program the first time, shows the
   password and opens the page. Others: create a file `.env` with `POSTGRES_PASSWORD=long-random-letters`, then run `docker compose up -d --build`.
   After replacing program files, run `docker-start.bat rebuild`.
3. See the login password: `docker compose logs gate`
4. Open http://localhost:8080, or http://COMPUTER-IP:8080 from a phone on the same Wi-Fi.

Settings are in `gate-data/config.yaml`; after editing, run `docker compose restart gate`.
Photos are in `gate-data/data/photos`. Vehicles and the log are in PostgreSQL (Docker volume `pgdata`).

### Database
- On its first start, the PostgreSQL version copies everything from an earlier `gate-data/data/gate.db`.
- Look inside with pgAdmin or DBeaver: host `localhost`, port `5433`, database `gate`, user `gate`, password from `.env`.
- Back up: `docker-backup.bat`. Keep the `backups` and `gate-data` folders and `.env` somewhere safe.
- Restore: `docker compose stop gate`, then
  `docker compose exec -T db pg_restore -U gate -d gate --clean --if-exists /backups/FILE.dump`, then `docker compose start gate`
- Do not change or lose `.env` after the first start; it must match the password inside the database.
- Never run `docker compose down -v`; the `-v` deletes the database.
- Without Docker (`run.bat`) the program uses a separate SQLite file instead.

### Other commands
- New password: `docker compose exec gate python app.py --reset-password`
- Stop: `docker compose down` (your data stays)
- Leave `web.port` at 8080. To use another port, change the first number in `docker-compose.yml`, e.g. `"9000:8080"`.
- USB webcams work in Docker only on Linux (see the note in `docker-compose.yml`). CCTV and phone cameras work everywhere.

## Test with a phone
- **Photo:** open the page on the phone, go to Test photo, and take a picture of a plate.
- **Phone as gate camera (Android):** install the "IP Webcam" app, press Start server, and use the address it
  shows as the source: `source: "http://PHONE-IP:8080/video"`. Phone and computer must be on the same Wi-Fi.

## Laptop camera with Docker on Windows
Double-click `laptop-camera.bat` and keep its window open (`laptop-camera.bat 1` for a second camera). Camera setting:
`source: "http://host.docker.internal:8099/video"`

## Cameras
The first start creates `config.yaml`. Open it in Notepad, edit `cameras`, save, and restart.
Common RTSP addresses (check your camera's manual):
- Hikvision: `rtsp://USER:PASS@IP:554/Streaming/Channels/101`
- Dahua / CP Plus: `rtsp://USER:PASS@IP:554/cam/realmonitor?channel=1&subtype=0`

If the password contains `@`, write it as `%40`. With only one gate, use one camera and `direction: AUTO`.

Placement decides accuracy: 2-5 m from where vehicles slow down, angle under 30 degrees, plate at
least 150 pixels wide, and a light on the plate at night. Many bikes have no readable front plate,
so point the bike camera at the **rear** of the vehicle.

## Email
Open the **Alerts** page, enter your Gmail address and App Password, and press the button. It sends a test email and
turns alerts on without a restart. These settings then replace the `email` part of `config.yaml`.

Or edit the file: Set `email.enabled: true` and your SMTP details. Gmail needs 2-Step Verification and an App Password.

## SMS (India)
Business SMS needs DLT registration of your organisation, sender ID and message template.
1. Open an account with Fast2SMS or MSG91 and complete DLT registration with their help.
2. Get this template approved:
   `Vehicle {#var#} went {#var#} at {#var#} on {#var#}.` (plate, IN/OUT, site, time)
3. Fill in the `sms` section of `config.yaml`.

Fast2SMS `route: "q"` (Quick SMS) sends without your own template and is useful for testing.

## How it decides
- A plate is accepted only when 3 frames agree and it fits the Indian format.
- One visit gives one message. A vehicle must be out of view for 60 seconds before it counts again.
- Only an exact match alerts an owner. A one-character difference is shown in the log as "Similar to ...".
- Failed messages are retried 3 times, and dropped after 30 minutes.

## Privacy and security
- Register owners with their consent, and put up a camera notice at the gate.
- Photos and log entries are deleted after `keep_days` (30).
- `config.yaml` holds your keys. Never upload it to GitHub (`.gitignore` already excludes it).
- To open the pages from a phone on the same Wi-Fi, set `web.host: "0.0.0.0"`. Do not expose the port to the internet.
- This tells you about movements. Do not use it alone to open a barrier; plates can be copied.

## Built on
- [fast-alpr](https://github.com/ankandrew/fast-alpr) (MIT): plate detection and reading
- [fast-plate-ocr](https://github.com/ankandrew/fast-plate-ocr): the text-reading models

Tests: `python -m unittest discover tests`
