# pihome-hub

HTTP control plane for a Raspberry Pi wired to relay-switched circuits.

It exposes relays as a small REST API, accepts readings pushed by ESP32 sensors, and
runs declarative automation rules — the sort that turns on outdoor lights when a motion
sensor fires, but only after dark. It runs on a Raspberry Pi Zero 2 W that stays powered
around the clock, and it is deliberately small enough to read in one sitting. People use
it from a browser, with [`pihome-hub-web`](https://github.com/DGPRoman/pihome-hub-web),
or from an Android phone, with [`pihome-android`](https://github.com/DGPRoman/pihome-android);
both log in with an account.

> **Status: functional and deployable.** Relay control, sensor ingestion, automation
> and polling of HTTP devices all work and are covered by tests, and two files
> provision a Raspberry Pi. See [Deployment](#deployment),
> [Architecture](docs/architecture.md), [HTTP devices](docs/devices.md),
> [Troubleshooting](docs/troubleshooting.md) and [Moving to another
> Pi](docs/migration.md).

## Why this exists

I wanted the lights in my yard on a switch that lives in my pocket. Off-the-shelf home
automation platforms solve that, and a great deal more that I do not need, on hardware
that has more memory than a Pi Zero. This is the smallest thing that does the job
properly: pinned dependencies, a mock hardware backend so it is testable on a laptop,
secure defaults, and enough documentation to move it to a new Pi without remembering
anything.

## Design notes

**Hardware access sits behind a backend interface.** One implementation drives real GPIO
pins; another is a mock. The service, its tests and its CI run identically against the
mock, so nothing about developing this requires a Raspberry Pi.

**Relay polarity is configuration, not code.** Active-low relay boards are the norm and
the inversion is easy to get subtly wrong. Each relay declares its own `active_low`, and
the raw pin level never escapes the backend — the API speaks only in logical states.

**Startup and shutdown behaviour is declared, not emergent.** Each relay says what should
happen to it when the process starts (`initial_state`) and as it stops (`shutdown_state`).
A service restart is not, by itself, a reason for the lights to go out.

With one honest caveat, documented rather than glossed over: while the service is not
running it does not own the pins. Releasing a GPIO pin returns it to an input with no
pull, so a stopped service leaves each relay following its board's idle level. That is a
property of the hardware, not something software can override — so `shutdown_state`
governs the window before release, and `preserve` is only as trustworthy as the board's
idle pull. [`config/relays.example.yaml`](config/relays.example.yaml) explains what to
set if you have not measured yours.

**Secure by default.** Loopback bind address, no OpenAPI schema, no `Server` header, two
independent API keys, and startup validation that rejects a key still carrying the
example value. See [SECURITY.md](SECURITY.md).

## Quick start (development)

No Raspberry Pi required.

```bash
git clone https://github.com/DGPRoman/pihome-hub.git
cd pihome-hub

python3 -m venv .venv
source .venv/bin/activate
pip install --require-hashes -r requirements/dev.txt
pip install -e . --no-deps

cp .env.example .env
# Generate the two keys the service needs:
python -c "import secrets; print(secrets.token_urlsafe(48))"
# ...then paste them into .env

PIHOME_DOCS_ENABLED=true pihome-hub
```

Then `curl http://127.0.0.1:5002/health`, and open <http://127.0.0.1:5002/docs> for the
API browser.

On a Raspberry Pi, use `requirements/rpi.txt` instead — same two commands, the
hardware backend included.

Dependencies come from `requirements/`, not from resolving `pyproject.toml` afresh:
the direct pins there leave transitive versions floating, so two installs a month
apart can differ, and on a Pi rebuilt rarely that difference arrives as a deployment
behaving unlike CI. See [CONTRIBUTING.md](CONTRIBUTING.md#dependencies) to change one.

## Development

```bash
ruff format .          # format
ruff check .           # lint
mypy                   # type-check (strict)
pytest                 # test
```

CI runs all four on Python 3.11–3.13. The Pi Zero 2 W runs Raspberry Pi OS, whose system
Python is 3.11 — that is the floor the project supports. It also checks the two files in
[`deploy/`](deploy/), which Python tooling does not read: `systemd-analyze verify` over the
unit, because systemd ignores a directive it cannot spell, and `shellcheck` over the
install script.

## Configuration

Everything is read from environment variables prefixed `PIHOME_`, or from a `.env` file
beside the project. [`.env.example`](.env.example) documents each one.

| Variable | Default | Purpose |
| --- | --- | --- |
| `PIHOME_RELAY_API_KEY` | *required* | Authenticates scripts and programs that control relays. People log in instead |
| `PIHOME_SENSOR_API_KEY` | *required* | Authenticates sensor devices pushing readings |
| `PIHOME_DEVICE_API_KEY` | *unset* | Authenticates HTTP devices announcing their address. Unset refuses every announcement; required once a device is declared |
| `PIHOME_HOST` | `127.0.0.1` | Bind address |
| `PIHOME_PORT` | `5002` | Bind port |
| `PIHOME_LOG_LEVEL` | `INFO` | Root log level |
| `PIHOME_LOG_JSON` | `false` | One JSON object per log record |
| `PIHOME_ACCESS_LOG` | `false` | Log every HTTP request |
| `PIHOME_DOCS_ENABLED` | `false` | Serve Swagger UI and the OpenAPI schema. Refused unless bound to loopback |
| `PIHOME_WEB_ROOT` | *unset* | Directory holding the built web client, served at `/`. Unset serves the API alone |
| `PIHOME_GPIO_BACKEND` | `mock` | `mock` or `gpiozero` — driving real pins is explicit |
| `PIHOME_RELAY_CONFIG_PATH` | `config/relays.yaml` | Relay wiring |
| `PIHOME_SENSOR_CONFIG_PATH` | `config/sensors.yaml` | Sensor devices (optional) |
| `PIHOME_AUTOMATION_CONFIG_PATH` | `config/automation.yaml` | Automation rules (optional) |
| `PIHOME_DEVICE_CONFIG_PATH` | `config/devices.yaml` | HTTP devices this hub polls (optional) |
| `PIHOME_DEVICE_POLL_SECONDS` | `30.0` | How often each announced device is asked for its status |
| `PIHOME_DEVICE_POLL_TIMEOUT_SECONDS` | `5.0` | How long one device has to answer before it is recorded unreachable |
| `PIHOME_DATABASE_PATH` | `$STATE_DIRECTORY/hub.db` | Accounts. Follows the unit's `StateDirectory=`; falls back to `var/hub.db` off systemd |
| `PIHOME_ANDROID_APP_PATH` | `$STATE_DIRECTORY/pihome.apk` | The Android app offered to phones joining by invitation — see [The Android app](#the-android-app) |
| `PIHOME_SENSOR_FIRMWARE_PATH` | `$STATE_DIRECTORY/sensor-firmware.bin` | The firmware offered to sensors updating over the air — see [Sensor firmware](#sensor-firmware) |
| `PIHOME_SESSION_LIFETIME_SECONDS` | `2592000` | How long a login lasts (30 days) from when it was opened or last renewed — see [Accounts](#accounts) |
| `PIHOME_SESSION_COOKIE_SECURE` | `false` | `Secure` on the session cookie. Only true behind a TLS proxy — over plain HTTP the browser would never send it |
| `PIHOME_SESSION_RENEWAL_NETWORKS` | private IPv4 ranges and `fc00::/7` | Where reading a session may renew it, as a JSON list of CIDR blocks, e.g. `["192.168.1.0/24"]`. Loopback and VPN ranges are not in the default; `[]` turns renewal off |
| `PIHOME_AUTH_MAX_FAILURES` | `10` | Failed auth attempts per client before 429 |
| `PIHOME_AUTH_FAILURE_WINDOW_SECONDS` | `300` | Window those failures are counted over |

Relay wiring lives in its own file, because it describes a house rather than a
process. Copy [`config/relays.example.yaml`](config/relays.example.yaml) to
`config/relays.yaml` — the real file is git-ignored.

## Accounts

Accounts live in the SQLite file the unit's `StateDirectory=` decides. The first admin is
created with `pihome-hub-admin` at a terminal on the Pi — it cannot be created through an
API that requires an admin. After that, an admin can add the `operator` and `viewer`
accounts from a browser, and invite people to them without a password; see
[From a browser](#from-a-browser).

```bash
pihome-hub-admin create roman --role admin   # prompts for the password, twice
pihome-hub-admin list
pihome-hub-admin passwd roman                # also ends that account's open sessions
pihome-hub-admin role anna operator
pihome-hub-admin disable guest               # its sessions stop at once; the password is kept
pihome-hub-admin delete guest
```

| Role | May |
| --- | --- |
| `admin` | everything, including creating and removing accounts |
| `operator` | switch relays, edit the house plan, and read everything — the everyday account |
| `viewer` | read only: sees what the house is doing, changes nothing |

On a Pi the database belongs to the service account, so run the tool as that account:

```bash
sudo -u pihome pihome-hub-admin list
```

`deploy/install.sh` puts it on the `PATH` as a short wrapper in `/usr/local/sbin`, which
also tells it where the database is: systemd tells the service, and nothing tells a shell.
Plain `sudo pihome-hub-admin` works too, and switches to the service account itself.

As root it would leave behind a root-owned database that the service cannot write, and
systemd does not repair that — so it refuses, and names the account to use instead.

Three things it will not do. It will not take a password as an argument: a command line is
visible in `ps` to every account on the machine and lands in shell history. Passwords are
read from the terminal, or from stdin when there is no terminal, which is what a
provisioning script wants:

```bash
echo "$PASSWORD" | pihome-hub-admin create anna --role operator
```

It will not accept a password under 12 characters. And it will not delete, disable or
demote the last enabled admin — none of the three is undoable through any interface this
service offers, and the fix would be editing SQLite by hand over SSH.

Sessions last 30 days from the moment of login rather than from the last request, which
keeps the read path free of database writes — a Pi runs on an SD card. The one exception is
renewal, at most once a day and only from the home network; see
[From a browser](#from-a-browser). Disabling, demoting
or deleting an account takes effect on its next request, because resolving a session
re-reads the account rather than trusting what was true when it was opened. A password
change is the one that has to be said out loud, which is why `passwd` ends the sessions
itself.

**A session opens the rest of `/v1`, and the role decides how far.** Every read route
takes any account; every route that changes the house takes `operator` or `admin`. A
session below that is refused `403` rather than `401`, which is a different answer to a
different question: one says log in, the other says this is not yours to do, and a client
that cannot tell them apart shows a login form to somebody already logged in.

A write authenticated by the cookie must also carry an `X-Pihome-CSRF` header — any value;
its presence is the whole check. A page on another origin cannot set one without a CORS
preflight this service will not answer, which is what stops a request the browser makes on
another site's behalf from switching a circuit. See SECURITY.md.

**The API key still carries no role.** It is one shared secret with no account behind it,
so a caller presenting it reaches every relay route as before. The web client does not use
it — the browser logs in for itself and the dev proxy attaches nothing — so for a person
using that client, the role on their account is what decides.

### From a browser

An admin session can list the accounts, move one between `operator` and `viewer`, disable
it, re-enable it, and delete it — the `/v1/users` routes in [the API table](#api). Changes
take effect on that account's next request, as they do from the console.

**Adding somebody is an invitation, not a password.** The admin names the account and
picks its role, which makes an account with no password anybody holds, and then issues an
invitation for it: a one-time token, valid for fifteen minutes, which a client shows as a
link and a QR code. The person opens it and is logged in. A new phone, or a session that ran
out, is another invitation to the same account, so an account made this way never needs a
password at all. Issuing one replaces any the account already had, and the admin can revoke
it.

**A session in use at home does not run out.** Reading the session — `GET /v1/session`,
which a client does when it starts and when it comes back to the foreground, as the web
client does — renews it to a full lifetime again, when two things hold: the request
comes from the home network, `PIHOME_SESSION_RENEWAL_NETWORKS`, and the session has not been
renewed in the last day. So a phone opened every day stays signed in for as long as it is
used, and costs the SD card one write a day rather than one per request. A token copied off
it cannot be kept alive from anywhere else; it ends a lifetime after it was last renewed at
home. To cut a lost phone off for good, delete the account and invite the person again:
disabling an account only suspends its sessions, and enabling it brings them back.

```console
$ curl -b admin -X POST -H 'X-Pihome-CSRF: 1' -H 'Content-Type: application/json' \
       -d '{"username":"olya","role":"operator"}' http://127.0.0.1:5002/v1/users
$ curl -b admin -X POST -H 'X-Pihome-CSRF: 1' http://127.0.0.1:5002/v1/users/olya/invitation
{"token":"…","expires_at":"2026-10-05T09:15:00Z"}

$ curl -c olya -X POST -H 'X-Pihome-CSRF: 1' -H 'Content-Type: application/json' \
       -d '{"invitation":"…"}' http://127.0.0.1:5002/v1/session
{"username":"olya","role":"operator","expires_at":"2026-11-04T09:03:12Z"}
```

A client building the link puts the token after `#` — `/join#…` — which a browser never
sends to a server, so it reaches no access log and no `Referer`. And opening the link must
not redeem it: messaging apps fetch links to draw a preview, and the preview would spend the
token before the person ever saw it. Redemption is a button on the page the link opens.

Two limits, both deliberate. **These routes take an admin session and never a key.** The
relay key opens every relay route and none of these: it lives in firmware and scripts, and
none of them has any business deciding who may log in. **And admin accounts are the
console's.** Over HTTP no account is raised to `admin`, and an admin account is not changed,
disabled or deleted. A session taken over in a browser therefore cannot make a second admin
or lock the real one out — that needs a terminal on the Pi, which is where the first admin
came from.

### The Android app

[`pihome-android`](https://github.com/DGPRoman/pihome-android) is the phone's client. A
person given an invitation scans its QR code with the phone's camera, which opens the join
page above; on Android that page hands the invitation to the app, or, when the app is not
installed yet, offers it for download from this hub. No store and no internet are involved.

The hub offers whichever APK the operator installed, and nothing until one is. The
installer sets up a daily timer that fetches the latest release from GitHub, so after
the first run a Pi with internet keeps itself current; the rest is by hand:

```bash
sudo -u pihome pihome-hub-admin app update                     # the latest release, unless it is already here
sudo -u pihome pihome-hub-admin app install pihome-0.2.0.apk   # checks it is an APK, prints its SHA-256
sudo -u pihome pihome-hub-admin app show
sudo -u pihome pihome-hub-admin app remove                     # the join page stops offering it
```

The service account reads the APK, so put it somewhere that account can: a home
directory is not, and `/tmp` is. It is kept beside the database, at
`PIHOME_ANDROID_APP_PATH`, and replaced in one rename, so
a phone downloading at that moment gets the old file or the new one. `/app/pihome.apk` serves
it and `/app/android.json` describes it, both without a session, since the phone has none
yet. A first install over plain `http://` trusts the home network the way the web client
does; the checksum is there to compare against the release. After that Android itself
refuses an update signed by anyone else.

**Keeping it current.** `app update` asks GitHub for the latest release, and when that is
not the version already offered, downloads the APK, checks it against the SHA-256
published beside it, and installs it as `app install` would. It will not put an older
version over a newer one. `pihome-hub-app-update.timer` runs it once a day, at a random
hour, as the hub's account and without the keys in `hub.env`; `journalctl -u
pihome-hub-app-update` shows what it did. The hub reaches out to GitHub and nothing
reaches in. The app reads `/app/android.json` when it opens and offers the newer version
once the hub has one.

### Sensor firmware

[`pihome-sensor-node`](https://github.com/DGPRoman/pihome-sensor-node) updates itself over
the air from the hub. It asks `/v1/sensors/firmware` with the sensor key it already pushes
readings with, and when the version there is not the one it runs, downloads
`/v1/sensors/firmware.bin`, checks the SHA-256 and flashes it. The hub offers nothing until
the operator installs an image, and the same daily timer as the app's keeps it current:

```bash
sudo -u pihome pihome-hub-admin firmware update                 # the latest release, unless it is already here
sudo -u pihome pihome-hub-admin firmware install pihome-sensor-node-0.2.0.bin
sudo -u pihome pihome-hub-admin firmware show
sudo -u pihome pihome-hub-admin firmware remove                 # sensors stop being offered an update
```

Only an ESP32 app image whose app description (`esp_app_desc_t`) names
`pihome-sensor-node` is accepted, and the version offered is the one that description
carries, not the file name. It is kept at `PIHOME_SENSOR_FIRMWARE_PATH` and replaced in one
rename, as the APK is. `firmware update` takes the one `pihome-sensor-node-*.bin` asset of
the latest release, checks it against the `.sha256` beside it, and will not put an older
`MAJOR.MINOR.PATCH` over a newer one. `pihome-hub-app-update.service` runs `app update` and
`firmware update` one after the other, and a failure in one does not stop the other; each
logs its outcome as one line in `journalctl -u pihome-hub-app-update`. Because a failure no
longer fails the unit, look there rather than at `systemctl --failed`. Since the route is
`/v1/sensors/firmware`, no sensor may be declared with the id `firmware`.

## API

Everything under `/v1` requires an `X-API-Key` header or a session cookie, except the login
route — which is what makes it the way in. The account routes take only the cookie, and only
an admin's. Idempotent operations use `PUT`; `toggle` is a `POST`, since
replaying it does not produce the same result twice.

| Method | Path | Purpose |
| --- | --- | --- |
| `GET` | `/health` | Liveness. Unauthenticated |
| `GET` | `/app/android.json` | The SHA-256, size and version of the Android app this hub offers, so the app can tell when it is behind. Unauthenticated; `404` while it offers none |
| `GET` | `/app/pihome.apk` | Download the Android app. Unauthenticated; `404` while it offers none |
| `POST` | `/v1/session` | Log in — body `{"username": …, "password": …}`, or `{"invitation": …}` with `X-Pihome-CSRF`. Sets the session cookie |
| `GET` | `/v1/session` | Who the cookie says you are. `401` if it says nothing usable |
| `DELETE` | `/v1/session` | Log out. `204` either way |
| `GET` | `/v1/users` | Every account, its role, and whether it is disabled — **admin session**, never a key |
| `PATCH` | `/v1/users/{username}` | Change an `operator` or `viewer` account — body `{"role": "viewer"}`, `{"disabled": true}`, or both |
| `POST` | `/v1/users` | Create an `operator` or `viewer` account with no password, to invite somebody to — body `{"username": …, "role": …}` |
| `DELETE` | `/v1/users/{username}` | Delete an `operator` or `viewer` account. `204`; its sessions end with it |
| `POST` | `/v1/users/{username}/invitation` | Issue a one-time token for the account, valid for fifteen minutes |
| `DELETE` | `/v1/users/{username}/invitation` | Withdraw it. `204` either way |
| `GET` | `/v1/relays` | Every relay and its state |
| `PUT` | `/v1/relays` | Set every relay to the same state — body `{"on": true}` |
| `POST` | `/v1/relays/toggle` | Invert every relay independently |
| `GET` | `/v1/relays/{id}` | Read one relay |
| `PUT` | `/v1/relays/{id}` | Set one relay — body `{"on": false}` |
| `POST` | `/v1/relays/{id}/toggle` | Invert one relay |
| `PUT` | `/v1/relays/{id}/automatic` | Turn one relay's [automation](#automation) off — body `{"automatic": false}` — or back on |
| `GET` | `/v1/sensors` | Every sensor, its latest reading, and whether it is stale |
| `GET` | `/v1/sensors/{id}` | Read one sensor |
| `POST` | `/v1/sensors/{id}/readings` | Push a reading — **sensor key**, not the relay key |
| `GET` | `/v1/sensors/firmware` | The [firmware](#sensor-firmware) offered to sensors: `{"version", "project", "sha256", "size"}` — **sensor key**. `404` while it offers none |
| `GET` | `/v1/sensors/firmware.bin` | Download that firmware, as `application/octet-stream` — **sensor key**. `404` while it offers none |
| `GET` | `/v1/events` | [Live changes](#live-changes) to relays and sensors, as server-sent events |
| `GET` | `/v1/automation/rules` | Every configured rule, including the disabled ones |
| `GET` | `/v1/devices` | Every declared HTTP device, where it announced itself, and what it last answered |
| `GET` | `/v1/devices/{id}` | Read one device |
| `POST` | `/v1/devices/{id}/announcements` | A device says where it is — **device key**, not either of the others |
| `GET` | `/v1/plan` | The [house plan](#the-house-plan): its grid, areas, and where each relay and sensor sits |
| `PUT` | `/v1/plan` | Replace the house plan — `409` if somebody saved it since it was read |

```console
$ curl -H "X-API-Key: $KEY" http://127.0.0.1:5002/v1/relays
{"relays":[{"id":"porch-light","label":"Porch light","on":false}]}

$ curl -X POST -H "X-API-Key: $KEY" http://127.0.0.1:5002/v1/relays/porch-light/toggle
{"id":"porch-light","label":"Porch light","on":true}
```

Bodies are validated strictly: `{"on": "yes"}` is a `422`, not a guess. An unknown
relay id is a `404`, a bad or missing key is a `401`, and repeated failures earn a `429`.

### Logging in

```console
$ curl -c jar -X POST -H 'Content-Type: application/json' \
       -d '{"username":"roman","password":"…"}' http://127.0.0.1:5002/v1/session
{"username":"roman","role":"admin","expires_at":"2026-09-16T07:24:26.297982Z"}

$ curl -b jar http://127.0.0.1:5002/v1/session
{"username":"roman","role":"admin","expires_at":"2026-09-16T07:24:26.297982Z"}

$ curl -b jar -X DELETE http://127.0.0.1:5002/v1/session    # 204, cookie cleared
```

The token is in the cookie and nowhere else — not the body, not a header. The cookie is
`HttpOnly`, so a cross-site scripting bug in a web client cannot read a credential that
outlives the page, and `SameSite=Strict`, which is the whole of the cross-site request
forgery defence; see [SECURITY.md](SECURITY.md).

Every kind of wrong answers the same `401` with the same wording: no such account, wrong
password, and disabled account are not distinguished, because which one it was is not the
caller's to learn. Failed attempts are counted in their own bucket, so somebody guessing
at the login form cannot lock out the firmware.

**A session now authenticates the rest of `/v1` too, and its role decides what for.**
Reads take any account; writes take `operator` or `admin`, and a cookie-authenticated
write carries `X-Pihome-CSRF`. The API key is unchanged and still admits its holder to
everything, because it names no account to have a role.

### The keys

Three keys, divided along real boundaries rather than decorative ones. Firmware pushes
readings with the sensor key and can do nothing else — it cannot read the state of the
house, and it cannot drive a relay directly. The relay key, for scripts and programs such as
a camera service, reads and controls, and cannot forge a motion event to reach a relay
through an automation rule. The device key only lets an [HTTP device](#devices) say where
it is, and is optional: a hub with none configured refuses every announcement. A phone needs
none of them: it logs in.

```console
$ curl -X POST -H "X-API-Key: $SENSOR_KEY" -H 'Content-Type: application/json' \
       -d '{"motion": true, "temperature": 21.5}' \
       http://127.0.0.1:5002/v1/sensors/porch-motion/readings
# 202, empty body — the sensor key does not grant reads

$ curl -H "X-API-Key: $RELAY_KEY" http://127.0.0.1:5002/v1/sensors/porch-motion
{"id":"porch-motion","label":"Porch motion","stale":false,"motion":true,...}
```

A sensor carries `last_motion_at` beside `motion`: when motion was last reported as
seen. `motion_updated_at` moves on every report, "no motion" included, so only
`last_motion_at` answers "when did something last move" — and it keeps the answer for a
movement too short for any poll to have caught. It is `null` until the first motion
since the hub started.

### Live changes

`GET /v1/events` keeps the connection open and sends
[server-sent events](https://html.spec.whatwg.org/multipage/server-sent-events.html),
for a client that has the house on screen. Any session or the relay key may open one,
as with any read.

| Event | Data | When |
|---|---|---|
| `relays` | `{"relays": [...]}`, as `GET /v1/relays` | At the start, and after any relay changes state, has its automation switched, or gains or loses a hold |
| `sensors` | `{"sensors": [...]}`, as `GET /v1/sensors` | At the start |
| `sensor` | one sensor, as `GET /v1/sensors/{id}` | After that sensor reports |

The stream opens with the whole house, so a client that reconnects — after the phone
slept, say — is current again without a separate read. Changes that pile up while a
client is slow are merged: it gets the house as it is now, once, not every state it
missed. A `: keep-alive` comment every 15 seconds keeps proxies from closing a quiet
stream. The hub ends each stream after 30 minutes and the client reconnects, which is
when its session is checked again, so signing out or losing a role reaches open
streams too. At most 32 streams are open at once; the next gets `503`.

```console
$ curl -N -H "X-API-Key: $RELAY_KEY" http://127.0.0.1:5002/v1/events
retry: 3000

event: relays
data: {"relays":[{"id":"porch-light","label":"Porch light","on":false,...}]}

event: sensors
data: {"sensors":[{"id":"porch-motion","motion":false,"last_motion_at":null,...}]}

event: sensor
data: {"id":"porch-motion","motion":true,"last_motion_at":"2026-12-09T14:02:11Z",...}
```

### The house plan

Clients can draw the house as a plan, and every phone draws the same one. The plan is a
grid of `columns` × `rows` cells — 16 × 12 until somebody changes it, 4 to 64 each way.
Areas are rectangles of whole cells, drawn in the order listed: a `kind` such as `room`,
`kitchen` or `yard`, which a client draws as `other` if it does not know it, and a
`label`. Places say where each relay and sensor sits, with `x` and `y` fractions of the
plan from the top left. Up to 50 areas and 200 places; areas may overlap.

```console
$ curl -H "X-API-Key: $KEY" http://127.0.0.1:5002/v1/plan
{"revision":3,"columns":16,"rows":12,
 "areas":[{"kind":"room","label":"Kitchen","x":0,"y":0,"width":6,"height":4}],
 "places":[{"kind":"relay","id":"porch-light","x":0.40625,"y":0.25}]}
```

`PUT /v1/plan` takes the whole plan, with every key, and replaces what is stored. It
sends back the `revision` it read; the save answers with the next one. If somebody saved
in between, the answer is `409` and nothing is written, so a client reads the plan again
rather than overwrite theirs. Until the first save the plan is empty at revision 0. It
takes an operator, or the relay key, which can therefore rewrite the plan as well.
Ids are not checked: a place whose relay left the config comes back with it.

Because a `PUT` replaces everything, a field added to the plan later has to be optional,
with absent meaning "leave it as it is" — or a client that predates it erases it.

## Automation

Rules live in [`config/automation.yaml`](config/automation.example.yaml) as data, not code:

```yaml
rules:
  - id: porch-motion-light
    when: {device: porch-motion, motion: true}
    only_after_dark: true
    then: {relay: porch-light, state: on, hold_seconds: 60}
```

Sunrise and sunset come from a `location` block, so the coordinates of a house stay in
its own git-ignored config. Above the Arctic circle and below the Antarctic one there are
dates with neither, and there "after dark" means the whole date: a day the sun never sets
on is never dark, and one it never rises on is dark from midnight to midnight. Holds are
asyncio tasks that are cancelled on shutdown — nothing is left scheduled by a process that
has exited.

A rule answers a *change*. A motion sensor reporting on an interval sends the same value
over and over, and acting on each one would mean nothing you do by hand survives longer
than one reporting period. Continued motion restarts the countdown, so a light stays on
while someone is still there, but it does not re-issue the command — and a write through
`/v1/relays` calls off any hold aimed at that relay, so "stay on" means it. Relays report
`hold_expires_at`, so a client can show that a state has a timer running against it
instead of presenting it as settled.

A person can switch a relay on for a while: `{"on": true, "for_seconds": 600}` on
`PUT /v1/relays/{id}` switches it on and off again ten minutes later. The relay reports
`timer_ends_at` meanwhile. The timer ignores automation, ends if the relay goes off any
other way, and any later write to the relay calls it off. It does not survive a restart.

A relay can also have a limit, for a light somebody forgets: `{"max_on_seconds": 7200}` on
`PUT /v1/relays/{id}/limit` switches it off once it has been on for two hours, however it
went on. `null` removes it. The limit is stored, and every relay reports `max_on_seconds`
and, while on, `limit_ends_at`. A relay already on when the limit is set counts from then.

Somebody standing in the yard for a long while can tell the house to leave one light
alone, rather than have it switched on every time they move. That is turning the relay's
automation off, and every relay reports whether it is on in `automatic` — `true` unless a
person has turned it off:

```console
$ curl -X PUT -H "X-API-Key: $KEY" -H 'Content-Type: application/json' \
       -d '{"automatic": false}' http://127.0.0.1:5002/v1/relays/porch-light/automatic
{"id":"porch-light","label":"Porch light","on":false,"automatic":false,"hold_expires_at":null}
```

Turning it off calls off any hold on the relay and switches it off if it is on; from then
on the hub's rules neither switch it on nor off. `{"automatic": true}` hands it back and
switches nothing — the next change a rule sees is what moves it. It takes an operator, as
switching does. The choice is kept in the database, so it survives a restart, and it has
no timer: it lasts until somebody turns automation back on. A person can still switch the
relay by hand meanwhile, and doing so does not hand it back.

Not every decision has to be a rule here. [pihome-vision](https://github.com/DGPRoman/pihome-vision)
watches a camera, decides for itself when a light goes on and when it goes off, and tells
the hub only that, with `PUT /v1/relays/{id}` and the relay key. Those are writes through
`/v1/relays` like a person's, so they call off any hold a rule has on that relay: give each
light to the hub's rules or to such a program, not to both, or each will cut the other's
timing short. It reads a relay before switching it on and leaves alone one that is on
already, so a light somebody switched on by hand is not switched off under them.

**A client that switches relays on the house's behalf reads `automatic` before switching
one on, and leaves the relay alone while it is `false`.** That goes for a camera service
and for any other program holding the relay key. The hub cannot enforce it: the key
admits a person's script exactly as it admits such a program, and a request does not say
which of the two sent it. A light whose automation is off is one a person has asked the
house to leave to them, and the house includes whatever acts for it.

Every id a rule names is checked at startup: a rule pointing at a relay or device that
does not exist stops the service with a message naming the rule, rather than failing
silently the first time someone walks past the sensor.

## Devices

A **sensor** pushes readings. A **device** is asked for them — the hub makes the
request, on an interval, and keeps the answer. The one this was written for is
[esp32c3-pc-power](https://github.com/DGPRoman/esp32c3-pc-power), a board across a
PC's front-panel header that reports whether the machine is on.

Which devices exist is declared, in the same way sensors and relays are. Where each
one is, and what key to ask it with, is not: DHCP decides the address and the device
generates its own key at first boot, so both arrive in an announcement the device
sends when it boots or moves.

```console
$ curl -X POST -H "X-API-Key: $DEVICE_KEY" -H 'Content-Type: application/json' \
       -d '{"address":"http://10.0.0.5","api_key":"…","firmware":"0.3.0"}' \
       http://127.0.0.1:5002/v1/devices/workshop-pc/announcements
# 204, empty body — the device key does not grant reads

$ curl -H "X-API-Key: $RELAY_KEY" http://127.0.0.1:5002/v1/devices/workshop-pc
{"id":"workshop-pc","address":"http://10.0.0.5","reachable":true,
 "state":{"state":"on","pending":"none","uptime_ms":498210},...}
```

`state` is the device's own status document, passed through as it was served: what
its fields mean is that device's contract to state, not this one's. A device that
stops answering is reported as unreachable with the reason, keeping its last reading
and the time it was taken — a dated reading is more use than none.

An announcement is the one request that hands this hub a credential and an address
it will then call, which is why it takes a third key rather than the sensor key, and
why the address must be a private IP literal over plain `http`. The full contract,
for whoever is writing the firmware half: [HTTP devices](docs/devices.md).

## Deployment

Two files provision a Pi: the unit,
[`deploy/pihome-hub.service`](deploy/pihome-hub.service), and the script that installs it,
[`deploy/install.sh`](deploy/install.sh).

```bash
sudo git clone https://github.com/DGPRoman/pihome-hub.git /opt/pihome-hub
sudo /opt/pihome-hub/deploy/install.sh
```

That creates the service account, builds a virtualenv in the checkout, generates both API
keys, copies the example wiring, and enables the unit. Describe your own wiring, then
start it:

```bash
sudoedit /etc/pihome-hub/relays.yaml
sudo systemctl start pihome-hub.service
sudo grep PIHOME_RELAY_API_KEY /etc/pihome-hub/hub.env
```

Upgrading happens by itself, from releases: see [Updates](#updates). By hand it is
`git -C /opt/pihome-hub pull` and the same script again, which is also how a change to
the units or to the script itself reaches a Pi. It rewrites neither a generated key nor
an edited YAML file, and on a host that is already configured it restarts the service and
waits for `/health` before claiming success. Replacing the Pi rather than upgrading it:
[Moving to another Pi](docs/migration.md).

| Path | Ownership | Holds |
| --- | --- | --- |
| `/opt/pihome-hub` | `root` | the checkout and its `.venv` |
| `/etc/pihome-hub/hub.env` | `root:root`, `600` | both API keys and every `PIHOME_*` setting |
| `/etc/pihome-hub/relays.yaml` | `root:pihome`, `640` | the wiring |
| `/etc/systemd/system/pihome-hub.service` | `root` | the unit |
| `/usr/local/sbin/pihome-hub-admin` | `root`, `755` | the account tool, run as `pihome` against the state directory |
| `/etc/systemd/system/pihome-hub-self-update.{service,timer}` | `root` | the daily update of the hub, below |

**Two permissions, because two different things read them.** `hub.env` is opened by systemd
as PID 1, which passes the values in as environment — so the service account never needs
the secrets and does not get them. The YAML is read by the process itself, so its
directory is group-readable and the file is group-owned by `pihome`.

**The script reads the unit rather than repeating it.** Paths, the service account and the
GPIO group are parsed out of `pihome-hub.service`, so editing the unit is enough and the
two cannot disagree about where anything lives.

**Real pins are opted into by hardware, not by a flag.** The script installs the `rpi`
extra and selects the `gpiozero` backend when `/dev/gpiochip0` is there, and the mock
backend when it is not — so the same command provisions a Pi and a test box. A host with
GPIO chips but no `gpiochip0` (a Pi 5 numbers them differently) is an error rather than a
silent downgrade to the mock.

**A fresh install is enabled but not started.** The example wiring names pins chosen for
somebody else's board, and starting on it would close relays at random. So the first run
stops after `systemctl enable` and says what to edit; the run after that starts the
service.

**A bad configuration stops the service instead of looping.** Every settings variable and
every configuration file is read before the process starts listening, and any of them
being wrong exits 2 — a code the unit refuses to restart on. So the one line naming the
offending variable or rule stays at the end of the journal rather than scrolling past
every five seconds.

**The sandbox is tight, and two options are deliberately missing from it.** The
filesystem is read-only with no writable exception, capabilities are dropped entirely,
syscalls are filtered to `@system-service`, and `/dev` is denied except the one GPIO
character device. `PrivateDevices=` and `ProcSubset=` are absent on purpose: the first
hides `/dev/gpiochip0`, the second hides the `/proc/device-tree` that gpiozero reads to
identify the board. A test asserts neither gets enabled. Review the rest with
`systemd-analyze security pihome-hub`.

**The browser client is served by the hub, or not at all.**
[`pihome-hub-web`](https://github.com/DGPRoman/pihome-hub-web) builds to a directory of
static files with no server of its own. Point `PIHOME_WEB_ROOT` at that directory and the
hub serves it at `/`; leave it unset — as every deployment so far does — and the hub
serves its API and nothing else.

```bash
sudo git clone https://github.com/DGPRoman/pihome-hub-web.git /opt/pihome-hub-web
sudo npm --prefix /opt/pihome-hub-web ci
sudo npm --prefix /opt/pihome-hub-web run build
echo 'PIHOME_WEB_ROOT=/opt/pihome-hub-web/dist' | sudo tee -a /etc/pihome-hub/hub.env
sudo systemctl restart pihome-hub.service
```

Under `/opt` rather than a home directory, because `ProtectHome=yes` means home
directories are not there for the service to read. A path with no `index.html` in it stops
the service with a line saying so, rather than turning into a 404 on the front page.

The mount is last, so the API is tried first, and a request for a path the bundle has no
file for is answered with `index.html` — which is what makes a client-side route survive a
refresh. Two things it will not do that. A request that asks for no HTML is a subresource,
not a route, so a missing `.js` stays a 404 instead of arriving as a document labelled as
JavaScript. And a path whose first segment is one the hub serves itself stays with the
hub, so a mistyped `/v1` call is still a JSON 404 rather than the front page. That list of
segments is read off the router, so a route added later is covered without anyone
remembering to come back here.

Nothing under the bundle is authenticated, deliberately: it is the login form and the code
that draws it, which a browser needs before anyone has a session. What it then asks for
lives under `/v1` and is guarded there.

Two things the unit does not solve. `SupplementaryGroups=gpio` assumes that group exists,
which it does on Raspberry Pi OS and often does not elsewhere. And the service still binds
loopback: reaching it from the LAN means setting `PIHOME_HOST`, and since it speaks plain
HTTP with a static key, that should mean a VPN or a reverse proxy terminating TLS, not an
open port.

### Updates

A release is a `vX.Y.Z` tag on `main`. `pihome-hub-self-update.timer`, which the script
installs and starts, runs `pihome-hub-admin hub update` once a day in the late morning,
while no light is waiting on the hub:

1. fetch `main` and its tags into `/opt/pihome-hub`, and pick the newest tag `main`
   contains. A checkout already at or past it is current, and nothing else happens;
2. copy `.venv` aside, check the tag out, and install it the way `install.sh` does: the
   hashed lockfile, then the package;
3. stop `pihome-hub.service`, copy `hub.db` aside, start it and wait for `/health` to
   answer several times in a row;
4. if it does not, put the old `.venv`, the old commit and the old `hub.db` back and
   restart again: a release may have migrated the database, and an older build refuses a
   newer schema. The unit then exits non-zero, so `systemctl --failed` shows it, and the
   next day's run tries again.

```bash
sudo systemctl start pihome-hub-self-update.service   # now, rather than tomorrow
journalctl -u pihome-hub-self-update                   # what it did
systemctl list-timers pihome-hub-self-update.timer     # when it runs next
```

It will not install over local changes to tracked files, and it does not start a hub that
is stopped: with nothing running there is nothing to judge the new release by. It updates
the code, not the units: a release that changes `deploy/` says so, and is followed by
`sudo /opt/pihome-hub/deploy/install.sh`.
The checkout is left detached at the release tag; `git switch main` takes it back to
following `main` by hand, and the next release detaches it again.

**Tags in the checkout, not a downloaded wheel.** `/opt/pihome-hub` is already a git
checkout and the lockfile lives in it, so fetching a tag brings the code and its pinned
dependencies together, and the checkout never falls behind what is running. git checks
what it fetches more thoroughly than one published `.sha256` would: every object is named
by its hash, the fetch runs with `transfer.fsckObjects`, a tag that moves after it was
fetched is refused rather than followed, and a tag that is not on `main` is never a
release. A checksum served from the same GitHub release, over the same connection, would
add nothing to that. [`release.yml`](.github/workflows/release.yml) checks a pushed tag
is on `main` and builds as its own version, and publishes the release notes.

**Releasing is merging.** The version comes from the tag (hatch-vcs), so nothing in the
tree is bumped for a release. On every push to `main`,
[`auto-release.yml`](.github/workflows/auto-release.yml) reads the commits since the last
tag ([`next-version.sh`](.github/scripts/next-version.sh)): a breaking change raises the
major version, `feat` the minor, `fix` or `perf` the patch. It then tags that version and
starts `release.yml` on it. Docs, CI, refactors and dependency bumps wait for the next
release that has one of those. To release anyway, push a `vX.Y.Z` tag by hand.

**Root, with the rest taken away.** `/opt/pihome-hub` belongs to root so that a hub
compromised as `pihome` cannot rewrite its own code, which leaves root to update it, and
restarting a unit is root's too. The unit keeps that and little else: only the two
capabilities copying the database needs (`CAP_DAC_OVERRIDE`, `CAP_CHOWN`), the whole
filesystem read-only except the checkout, the state directory and its own cache,
`/etc/pihome-hub` not even visible, no devices, `NoNewPrivileges`. Publishing a
release is cutting a tag, so whoever can push tags to `main` can run code on the Pi; that
is the same trust the manual `git pull` gave GitHub.

## Project layout

```
src/pihome_hub/
├── __main__.py        entry point the systemd unit runs
├── admin.py           pihome-hub-admin — accounts, the Android app and sensor firmware, at a terminal
├── android.py         the Android app's APK: checked, installed, described
├── android_release.py fetching the app's latest release from GitHub
├── sensor_firmware.py the sensor-node's firmware image: checked, installed, described
├── sensor_firmware_release.py  fetching the firmware's latest release from GitHub
├── releases.py        what the two release fetches share: lookup, checksum, install
├── offered_file.py    what the APK and the firmware share: atomic replace, cached checksum
├── apk_manifest.py    the version an APK declares, from its binary manifest
├── app.py             ASGI application factory
├── config.py          settings and validation
├── security.py        API-key authentication, three scopes
├── web.py             serving the built web client, when one is configured
├── ratelimit.py       failure counting behind the 429
├── live.py            tells open event streams what changed
├── logging.py         stdout logging, text or JSON
├── api/
│   ├── system.py      /health — unversioned, unauthenticated
│   ├── android.py     /app — the Android app, for a phone joining without a session
│   └── v1/            relay, sensor, automation, device and plan routes (authenticated)
├── relays/
│   ├── backend.py     RelayBackend protocol — the hardware seam
│   ├── mock.py        in-memory backend for development, tests and CI
│   ├── gpio.py        real backend via gpiozero (needs the 'rpi' extra)
│   └── service.py     logical on/off/toggle over configured relays
├── sensors/           declared devices and the latest reading from each, in memory
├── devices/           HTTP devices: where they announced, and the poller that asks
├── automation/        rules, the engine that applies them, sunrise/sunset, and which relays have automation off
├── accounts/          users, roles, and scrypt password hashing
├── plan/              the house plan the clients draw, and its revision
└── storage/           the SQLite file: connection pragmas and schema versioning
config/                *.example.yaml — copy and edit; the real files are ignored
deploy/                pihome-hub.service, the app and hub update timers and install.sh — provisioning a Pi
docs/                  architecture.md, devices.md, troubleshooting.md, migration.md
tests/                 runs without hardware, against the mock backend
```

## Roadmap

| Phase | Scope | Status |
| --- | --- | --- |
| 1 | Project scaffold, configuration, logging, `/health`, CI | ✅ done |
| 2 | Relay backend interface, `gpiozero` and mock implementations, relay service | ✅ done |
| 3 | `/v1` REST API, API-key authentication | ✅ done |
| 4 | Sensor ingestion, declarative automation rules, sun-based conditions | ✅ done |
| 5 | systemd unit, install script, deployment hardening | ✅ done |
| 6 | Architecture, installation, migration and troubleshooting docs | ✅ done |
| 7 | Accounts, roles and sessions | ✅ done |
| 8 | HTTP devices: announcement, registry and status polling | ✅ done |

Phase 7 is what unblocked the [web client's](https://github.com/DGPRoman/pihome-hub-web)
own roadmap, and both halves have landed. Storage, password hashing, the user store,
`pihome-hub-admin`, the session endpoints and role enforcement across `/v1` are on this
side; the browser logs in for itself on the other, and the dev proxy no longer attaches an
API key. That last part is what made the rest count: a key admits its holder to every
route, so while one was attached a role restricted a session and not that client.

Administration over HTTP is here for the accounts that need it. An admin can add `operator`
and `viewer` accounts from a browser, invite people to them with a one-time link instead of
a password, change, disable and delete them. Admin accounts stay the console's, so a session
taken over in a browser cannot hand out the authority to take the rest. Devices are declared in a file and `/v1/devices` only reads, which is
[on purpose](docs/devices.md): declaring rather than discovering is what stops an
announcement aiming the hub at an address nobody chose.

## License

[MIT](LICENSE)
