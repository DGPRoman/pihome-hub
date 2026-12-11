# Architecture

How the pieces fit, in what order they are built, and which of them is allowed to know
about the others. The reasoning behind individual choices is in the README's design
notes; this describes the shape.

## Shape

```mermaid
flowchart TB
    phone["Phone / web app<br/>session"]
    script["Script or camera service<br/>relay key"]
    firmware["ESP32 sensor<br/>sensor key"]
    device["HTTP device<br/>device key"]

    subgraph http["api/ — the only layer that knows about HTTP"]
        system["system.py<br/>/health"]
        android["android.py<br/>/app — the Android app"]
        relayroutes["v1/relays.py"]
        sensorroutes["v1/sensors.py"]
        ruleroutes["v1/automation.py"]
        deviceroutes["v1/devices.py"]
        planroutes["v1/plan.py"]
    end

    guard["security.py + ratelimit.py<br/>three keys, and sessions with a role"]

    subgraph core["domain — no FastAPI, no request objects"]
        relayservice["relays/service.py<br/>logical on/off"]
        store["sensors/store.py<br/>latest reading per device"]
        engine["automation/engine.py<br/>rules and hold timers"]
        registry["devices/registry.py<br/>address and last answer"]
        poller["devices/poller.py<br/>asks, on an interval"]
        planstore["plan/store.py<br/>areas, places, revision"]
    end

    seam["relays/backend.py<br/><b>RelayBackend</b> protocol"]
    mock["mock.py<br/>in memory"]
    real["gpio.py<br/>gpiozero → /dev/gpiochip0"]

    phone --> relayroutes
    script --> relayroutes
    firmware --> sensorroutes
    device --> deviceroutes
    relayroutes -.->|depends on| guard
    sensorroutes -.->|depends on| guard
    ruleroutes -.->|depends on| guard
    deviceroutes -.->|depends on| guard
    planroutes -.->|depends on| guard
    relayroutes --> relayservice
    ruleroutes --> engine
    sensorroutes --> store
    sensorroutes --> engine
    deviceroutes --> registry
    planroutes --> planstore
    poller --> registry
    poller -->|GET, with that device's key| device
    engine --> relayservice
    relayservice --> seam
    seam --> mock
    seam --> real
```

The arrow from `poller` back out to the device is the only one in this diagram that
leaves the process. Everything else here answers a request; that one makes one, which
is why the rules about what an address may be live in the domain and not in a route.

`/health` is outside the guard: it takes no key, which is what makes it useful for saying
whether the service is up without handing out a credential. The only other routes outside it
are `/app/pihome.apk` and `/app/android.json`, which offer the Android app to a phone that is
joining by invitation and so has no session yet. They answer `404` until an operator installs
an APK, so a hub that offers none looks as it did before.

## Layering, and the direction of every dependency

Three rules, each of which holds today and is asserted by
[`tests/test_layering.py`](../tests/test_layering.py):

1. **No domain package imports FastAPI, Starlette, uvicorn, or `pihome_hub.api`.** Every
   one of them — `relays`, `sensors`, `automation`, `storage`, `accounts`, `devices`,
   `plan` — is plain Python. That is why the whole of the automation engine can be tested by
   calling it, with no client and no event loop ceremony beyond `asyncio`. `devices`
   makes outbound HTTP requests, which is not the same thing: it holds an HTTP client,
   never a request object, and it would work the same if nothing ever called in.
2. **`relays` and `sensors` know nothing of each other, and nothing of `automation`.**
   The dependency runs one way: automation reaches into both, because a rule is by
   definition a statement about a sensor and a relay. Neither of them needs a rule to
   exist. Neither `storage` nor `accounts` imports any of the three: which table a
   domain keeps its state in is that domain's business, and who may log in is not a
   statement about any particular relay. `accounts` imports `storage`, and that is the
   only edge between the two — rows in one direction, never relays in the other.
   `devices` imports `storage` and nothing else: a device is polled and reported, and
   anything that let one switch a circuit would be `automation`'s to say. `automation`
   imports `storage` as well, for one table: the relays a person has turned automation
   off for, which is an instruction that has to outlast the process. `plan` imports
   `storage` and nothing else: it holds ids, never relays or sensors, so a place whose
   relay left the configuration is kept and simply not drawn.
3. **Only `app.py` chooses a backend.** The route modules never import `mock` or `gpio`;
   they receive a `RelayService` that already has one.

The point of rule 1 is not tidiness. It is that the layer holding the mains wiring has no
opinion about HTTP, so nothing about a request — a header, a status code, a JSON shape —
can reach the code that closes a circuit.

## Two kinds of configuration

| Source | Holds | Read by | Shape |
| --- | --- | --- | --- |
| `PIHOME_*` environment / `.env` | secrets and process settings: keys, bind address, log level, which backend | `config.py`, as pydantic-settings | flat, one process |
| YAML files | the house: relay wiring, sensor devices, automation rules | a `config.py` in each of the three domain packages | nested, per installation |
| SQLite | accounts, the house plan, and what the service itself writes | `storage/` | rows, mutable at runtime |

The third is the only one the service writes to, and the only one an operator does not
edit by hand. It also decides where: `ProtectSystem=strict` leaves the filesystem
read-only, so the unit declares `StateDirectory=pihome-hub` and systemd creates
`/var/lib/pihome-hub` owned by the service account at mode `0700`. The database path
defaults to the `STATE_DIRECTORY` systemd exports from that declaration, so the unit
stays the one place the location is written down.

The split is not stylistic. A relay's pin, polarity and startup behaviour describe a
building and belong in a file that gets edited when someone rewires something; a bind
address and an API key describe a process and belong in the environment, where systemd
can hand them over without the service account ever reading them.

Both are fully validated before the port is bound — see below.

## Startup

`__main__.main()` runs in this order, and each step can only fail in one way:

1. **`get_settings()`** — pydantic validates the environment. A failure is rendered by
   `render_configuration_error` into one block naming each offending variable, then
   `SystemExit(2)`.
2. **`build_relay_service(settings)`** — loads `relays.yaml`, chooses the backend, and
   claims every pin. Catching `RelayError` here rather than a narrower subclass is
   deliberate: gpiozero raises its own exception types, and letting one escape gave a
   traceback with an exit code the unit retries.
3. **`check_configuration(settings, relays)`** — loads `sensors.yaml` and
   `automation.yaml` and builds an engine, purely to prove every rule names something
   real. The engine is discarded; the lifespan builds the one the service runs on, inside
   the loop that owns its timers.
4. **`prepare_database(settings.database_path)`** — opens SQLite and applies any
   migration the file has not seen. A state directory the service cannot write to, or a
   schema written by a newer build, stops here.
5. **`uvicorn.run(create_app(...))`** — the port is bound only now. Everything above has
   already been read from disk, so a misconfiguration cannot surface as a traceback from
   inside a running event loop.

Exit code 2 means "everything above step 5 failed", and the unit refuses to restart on
it. Anything the process cannot foresee — a bound port — exits 3, which is retried.

Steps 3 and 4 run inside one try/finally that starts at step 2, because step 2 is where
the pins are claimed and each relay is driven to its `initial_state`. Everything after it
has to give them back, including the paths that never reach step 5. Without that, a rule
naming a relay that does not exist exited 2 with the circuit held closed and
`shutdown_state` never applied — and since a typo does not heal itself, every restart
did it again.

Step 3 and step 4 also have a catch-all beneath the errors they name. Naming the
exceptions you expect is right, and is also how two of them got out: a bare `ValueError`
from `SunClock` on an unknown timezone, and a `PermissionError` from the `chmod` at the
end of `prepare_database`. Both are fixed where they are raised. The catch-all is there
because that list is incomplete on purpose and the cost of being wrong about it is a
crash loop with the pins held. It covers startup only — a failure once uvicorn is
serving is not the operator's configuration and is not reported as one.

One subtlety worth knowing if you touch step 4: `sqlite3.connect()` opens nothing. It
returns a handle and defers the real work, so a directory the service cannot write to
raises on the *first statement*, not on the call. The pragmas therefore run inside the
same block that translates errors — outside it, that arrived as a raw `OperationalError`
and an exit code the unit retries forever.

## Ownership, and who closes what

Ownership follows construction, because the alternative is a service whose GPIO pins get
released underneath something still holding a reference to it.

`RelayService.close()` is idempotent, and has to be: three callers release a service —
`__main__`'s `finally`, the lifespan's `owned` branch, and the self-call that unwinds a
part-way startup — and only their current ordering kept the second one from writing to a
pin that had already been given back. That came back as `failed to drive relay to its
shutdown state`, which reads as a hardware fault during shutdown when nothing is wrong.

A write to a closed service raises `RelayServiceClosedError` rather than a hardware
error: the pins are gone, the wiring is fine, and the difference decides whether somebody
spends the evening with a multimeter. `status()` keeps answering, because shutdown
logging runs at exactly that moment; after `close()` it is a record of what this process
last drove, not a reading, and `closed` is how a caller knows which it is holding.

- `__main__` builds the `RelayService`, passes it to `create_app`, and closes it in a
  `finally`.
- The lifespan checks whether it was handed one. If it was, it does not close it; if it
  built one itself, it does. That is the `owned` flag in `_lifespan`.
- The `AutomationEngine` is always built by the lifespan, because it holds asyncio tasks,
  and is always closed by it. Holds are cancelled **before** the relay service closes: a
  revert firing against a closed service would be a confusing traceback on the way out.

Both halves of that contract are pinned by `TestRelayServiceOwnership` in
[`tests/test_review_fixes.py`](../tests/test_review_fixes.py): a supplied service survives
the lifespan and stays usable, one the lifespan built is closed and cleared from
`app.state`, and an app can be started twice over the same supplied service.

## Three paths through the service

**Reading relay state.** `GET /v1/relays` → the relay-key dependency → `RelayService`,
which answers from the state it recorded when it last wrote a pin. It does not read the
pin back: the level on a pin is not the logical state of a relay once polarity is in play,
and the service is the thing that knows the mapping.

**A sensor reporting.** `POST /v1/sensors/{id}/readings` with the **sensor** key →
`SensorStore.record` → the same call hands the reading to `AutomationEngine.handle_reading`,
which returns the ids of the rules that fired. Those ids go into the journal line, which
is what makes "the reading arrived and matched nothing" a visible state rather than a
guess.

**A rule firing.** The engine turns the relay on or off through `RelayService` — the same
path the HTTP route uses, not a private one — and, if the rule declares `hold_seconds`,
schedules an asyncio task to revert. One pending revert per relay, keyed by relay id: a
second trigger replaces the first one's timer instead of racing it, so continued motion
keeps a light on rather than queueing a queue of reverts.

**Whose intent wins.** A rule fires on a transition, never on a repeat. The store reports
what a reading replaced, because by the time the engine sees the reading the store has
already overwritten it; a value that has not moved restarts the countdown and leaves the
relay alone. That distinction is the whole difference between a house that assists and one
that argues: a sensor reporting every few seconds would otherwise re-issue its command
every few seconds, and no manual switch could outlive one heartbeat.

The same question arises the other way round. A hold is a decision the rule made about a
state it set; once the relay is somewhere else, reverting means applying the inverse of
something no longer in force. So a write through `/v1/relays` releases any hold on that
relay before it touches the hardware, and the revert re-checks the relay before acting.
Both are needed: the release covers an operator who re-applies the value the rule chose,
the check covers a change that reached the relay some other way.

The writer need not be a person. A program holding the relay key — a camera service that
decides for itself when a light goes on and off — goes through the same routes and gets
the same treatment: its write releases the hold, and from then on the relay is the
program's until something else writes to it. The hub does not arbitrate between a rule and
a program aimed at one relay, because it cannot tell an intent from a schedule; the two
would keep cancelling each other's timing. One owner per relay is the configuration that
works, and the program's own courtesy — reading a relay before switching it, and leaving
one that is already on to whoever switched it — is the program's to keep, not the hub's to
enforce.

**Automation off.** A person can also take a relay away from the rules altogether, with
`PUT /v1/relays/{id}/automatic`. That is not a hold, and the two words are kept apart on
purpose: a hold is a rule's own countdown to undo itself, while automation off is somebody
standing under a light telling the house to leave it alone. Turning it off releases any
hold, switches the relay off if it is on, and stores the choice in the `automation_off`
table; the engine keeps a copy in memory, read back by the lifespan at startup, and
consults it at the moment a rule writes. A rule that finds its relay's automation off
leaves the relay alone in both directions and is not reported as fired. The rule's check
and its write happen under one lock, and turning automation off takes the same lock, so a
rule cannot check, lose the race to a person, and switch the light back on regardless.

The hub keeps its own rules to that, and can do no more. A program holding the relay key
writes through the same routes a person's script does, and nothing in a request says which
it is — so a camera service reading `automatic` before switching a relay on, and leaving
it alone while it is `false`, is the program's to keep, like its other courtesies above.

`release_hold` and `set_automatic` are the methods on the engine reachable from outside the
event loop — the relay routes are sync `def`, so Starlette runs them in a worker thread.
`Task.cancel` may only be called on the loop that owns the task, so each hold records its
loop and the cancellation goes through `call_soon_threadsafe`.

Traffic goes the other way too, and for a while it went the wrong way. Everything below
`RelayService` is synchronous and blocking: a `threading.RLock`, and then a write to a GPIO
pin. The routes are sync `def` and already run in the threadpool, so they pay for that on a
worker. Ingestion does not — `POST /v1/sensors/{id}/readings` is `async def` and awaits its
way down to the same write, which put the lock and the bus on the thread serving every
other connection. One relay write stalled the loop for 105 ms in a test that measures it.
The engine now drives relays through `anyio.to_thread.run_sync`. Nothing about the mutual
exclusion was wrong; the question was only ever which thread paid for it.

## The hardware seam

`RelayBackend` is a `Protocol` with four methods: `read_level`, `setup_output`, `write`,
`close`. Two implementations satisfy it. The mock keeps a dict; the gpiozero one holds an
`OutputDevice` per pin.

Everything above the seam speaks in logical states — "the porch light is on". Only the
backend and the `active_low` flag know that this might mean a LOW signal on the pin. The
raw level never leaves `gpio.py`, which is why an inverted relay board is a
one-line configuration change rather than a bug hunt.

The mock is not a testing convenience bolted on afterwards; it is the default. Driving
real pins requires `PIHOME_GPIO_BACKEND=gpiozero` and the `rpi` extra, so a host that
cannot load the GPIO library fails loudly instead of quietly pretending to switch things.

## Authentication

Three keys, three scopes, compared with `secrets.compare_digest`. The relay key reads and
controls; the sensor key may only push readings; the device key may only announce where an
HTTP device is and which key to ask it with. None is a superset of another, which is the
point: firmware that reports motion cannot survey the house, a script cannot forge a
motion event to reach a relay through a rule, and neither can aim the hub at an address
of its choosing. The device key is the one that may be absent, and then its scope
authenticates nobody: the route is closed, not open.

`ratelimit.py` counts failures in buckets, and the bucket key is where the care is:

| Bucket | Why it is separate |
| --- | --- |
| `relay:<peer>` | — |
| `sensor:<peer>` | Sharing one bucket would let a caller holding either key clear the other's failure count on every success, so a leaked sensor key would double as a rate-limit eraser |
| `device:<peer>` | The same reason, for the third key: a device announcing with a stale key cannot spend the relay key's allowance, or clear it |
| `probe:<peer>` | For the pre-dependency check below, so buggy firmware cannot exhaust the allowance protecting the relay key |
| `login:<peer>` | Password attempts at `POST /v1/session`. Guessing passwords cannot exhaust the allowance protecting a key, or hide behind one a working device keeps clearing. Keyed on the peer, not the username offered, so nobody can lock an account's owner out by guessing at it |

`<peer>` is the address the request came from, normalised: IPv6 collapses to its `/64`,
because a routed prefix holds ~1.8e19 addresses and counting per address would hand out a
fresh allowance per guess. IPv4 stays per address, since those are scarce and shared behind
NAT. `X-Forwarded-For` is believed only when the connection comes from loopback — a reverse
proxy on the Pi itself — and ignored from anywhere else, where trusting it would let any
caller forge its identity. `__main__` passes uvicorn that rule rather than inheriting its
default, which an environment variable could widen. The same address, before it is
normalised, decides whether reading a session may renew it.

One wrinkle worth knowing about. FastAPI parses a request body **before** solving
dependencies, so a body that is not valid JSON raises before authentication ever runs.
That made a malformed body a route-existence oracle: 422 for a real path that takes a
body, 404 for one that does not — usable with no key and counted by nothing. The
`RequestValidationError` handler in `app.py` therefore re-checks authentication itself,
using `authenticate_any_scope`: a narrower question than the route's, asking only "are you
anonymous?", so it cannot be used to widen a scope.

## Accounts, and the three roles

Three roles, because two would force a choice between "cannot switch anything" and "can
also delete accounts", and a household wants the middle one:

| Role | May |
| --- | --- |
| `admin` | everything, including creating and removing accounts |
| `operator` | switch relays and read everything — the everyday account |
| `viewer` | read only: sees what the house is doing, changes nothing |

The values are constrained twice, in the enum and in the `users` table's `CHECK`, so a
role neither one knows cannot reach a row.

**How a role is enforced.** `require_role(minimum)` builds a route dependency; each `/v1`
router carries `ViewerRequired`, and every route that changes the house adds
`OperatorRequired` of its own. Both run and the stricter one decides. Roles are compared
by rank rather than by membership of a set, so `admin` satisfies a requirement for
`operator` without either having to know about the other, and adding a role between two
existing ones is one line.

Two kinds of caller arrive, and the difference is the whole substance of the dependency. A
**session** is a person and their account has a role — that is what gets compared, and a
role below the requirement is `403`. An **API key** is not a person: one shared secret in
firmware and scripts, no account behind it, nobody to hold one. It carries no role and
cannot be given one without inventing a user that nothing logs in to, so a valid relay key
is admitted exactly as it always has been. SECURITY.md records what that costs.

**The account routes are the exception, and they do not use `require_role`.** Their
dependency, `require_admin_session`, takes a session and never reads the key, because
admitting the relay key there would let firmware decide who may log in. They also stop
short of the console: an admin account is not a target over HTTP and no account is raised
to `admin`, so the last-admin guard below is never reached from a browser, and a session
taken over there cannot make another admin or lock the real one out.

**An account made over HTTP has no password, and an invitation is the way in.** It stores
a real scrypt hash of a random secret that is discarded at once, not an empty or sentinel
value: `verify_password` refuses anything that is not a scrypt record as a corrupt row, so a
sentinel would turn a password attempt on that name into a 500, and that would mark the
account from outside. The invitation is a one-time token kept as its SHA-256, like a session.
Redeeming finds the row and deletes it inside one immediate transaction, which is what makes
it single use under concurrency, and re-reads the account at that moment, so one that was
disabled or made an admin in the fifteen minutes since is refused. It is presented at
`POST /v1/session` rather than at a route of its own, so the routes reachable without
authentication are still the two that `tests/test_security.py` names.

The session is checked first, which is not merely an ordering. A logged-in caller then
never reaches the failure limiter, so arriving without a header they do not need cannot
spend an allowance that exists to slow down key guessing.

A cookie-authenticated write must also carry `X-Pihome-CSRF`. Presence is the whole check
and the value is never read: a page on another origin cannot set a header like that
without a CORS preflight, and this service answers no CORS headers, so the request is
never sent. A token would need somewhere to live, and a store that can fall out of step
with its session is a new way to be wrong about who is asking. Key-authenticated writes
are exempt — a browser will not attach a key to a request another page made, so there is
nothing there to borrow.

`UserStore` is the only thing that reads the `password_hash` column. A `User` has no such
field, which means no route can serialise one by accident — not a rule to remember, a
value nothing outside the store is ever handed.

**The last enabled admin cannot be deleted, disabled or demoted.** Not paternalism: none
of the three is undoable through any interface this service offers, and the fix would be
editing SQLite by hand over SSH. Refusing costs one deliberate second admin, which
someone who genuinely means it would create anyway. A *disabled* admin does not count as
cover — an account that cannot log in cannot administer anything.

That guard is why writes use `BEGIN IMMEDIATE` rather than the deferred transaction
sqlite3 starts at the first write. Every one of them reads a count and then writes based
on what it read; deferred, the write lock is taken only at the write, by which point two
callers can both have seen "there are two admins" and each removed a different one.
`tests/accounts/test_store.py` runs exactly that race.

## Sessions

A session is a token in a cookie and a row in `sessions`. The row holds the token's
SHA-256, never the token — a stolen database therefore yields verifiers, not
credentials, and the value a lookup compares is already public if the file is lost.

SHA-256 rather than the scrypt one table over, and the difference is the input. A
password is chosen by a person, so it is guessable and hashing it has to be slow on
purpose. A token is 256 bits out of `secrets`, so there is nothing to guess — and a
slow hash would spend 16 MiB and a few hundred milliseconds on *every* authenticated
request rather than once per login.

**Expiry is fixed, and renewed at most once a day from home.** A session ends 30 days
after it was opened or last renewed. Sliding expiry on every request would be friendlier
still, and it costs a database write on every authenticated request; on a card with
finite write cycles that is the wrong trade. But an account joined by invitation has no
password, so without renewal a phone would need a new invitation every month. The middle
way is one read: `GET /v1/session`, which a client makes when it starts and when it comes
back to the foreground, renews the session to a full lifetime when the request comes from
`PIHOME_SESSION_RENEWAL_NETWORKS` and the last renewal was a day or more ago. That is one
write per device per day. The token stays the same, so a client has nothing to replace,
and `sessions.renewed_at` keeps the day honest across restarts.

Nothing else on the read path writes, and tests assert that by refusing the write
transaction rather than by watching the file — in WAL mode a write lands in `hub.db-wal`
and the database's own mtime does not move, so watching it would pass with a write added.

Expired rows are swept when a session is opened. That is already a write, it is rare,
and it bounds the table without a timer that some component has to own.

Resolving a session re-reads the account rather than trusting what was true at login,
which decides three behaviours for free:

| Change to an account | Effect on its live sessions |
| --- | --- |
| Disabled | They stop working at once, and work again if it is re-enabled |
| Role changed | The new role applies to the next request |
| Deleted | The rows go with it — `ON DELETE CASCADE`, which is a rule only because `src/pihome_hub/storage/database.py` switches foreign keys on for every connection |

A password change is the one that does *not* follow, because the row a session points
at has not changed. `pihome-hub-admin passwd` therefore ends that account's sessions
explicitly and says how many it closed.

One thing worth knowing if you add a query here: these timestamps are compared as
text by SQLite, and text order matches time order only while every row carries the
same UTC offset. `_timestamp()` converts before writing for that reason.

### The routes, and the one exemption they needed

`POST /v1/session` is the only path under `/v1` that takes no credential — requiring
one of the way in would leave the door reachable only by callers already through it.
Two things follow from that, and neither is obvious.

The route-coverage guard in `tests/test_security.py` asserts every `/v1` route refuses
an anonymous caller. It now carries a mapping of exemptions to the reason each is
allowed, checked against the routes that exist so one cannot go stale. There are two:
the login route, and `DELETE` on the same path. The second is worth spelling out — the
cookie is `HttpOnly`, so the server is the only thing that can clear it, and answering
`401` to an expired session would strand it in the browser until its max-age ran out.
It reads nothing and, with no cookie to act on, changes nothing.

The `RequestValidationError` handler is the other. It answers `401` before `422` for
anything under `/v1`, because a malformed body would otherwise be a route-existence
oracle. Applied to the login route that would demand an API key to explain a typo in a
login form, so the login path is exempt by exact match. Exact, not by prefix — widening
it to one fails a test in `tests/test_api_session.py`, because a prefix would exempt
every route under `/v1` from the check that closed the oracle.

## How a password is stored

Not a key this time but something a person chooses, which changes the requirements:
guessable, reused elsewhere, and worth protecting even after the file is stolen.

`src/pihome_hub/accounts/passwords.py` uses `hashlib.scrypt` — OpenSSL's, already present
wherever Python is. Deliberately no dependency: this is the piece that must not fall
behind on a Pi that is provisioned once and then left alone for months.

A stored hash is one self-describing string:

```
scrypt$n=16384,r=8,p=1$<salt, base64>$<key, base64>
```

Recording the parameters is what makes them changeable. Verification uses the ones in the
string rather than the ones in the code, so raising the work factor does not lock every
account out at once; `needs_rehash()` reports the difference, and an account is upgraded
at its next login — the one moment the plaintext is briefly in hand.

Two decisions worth the words:

- **The work factor is chosen against memory, not time.** scrypt holds `128 · r · n`
  bytes — 16 MiB here — for the whole of one hash, and the board has 512 MB for the
  entire system. It costs about 30 ms on a development machine and a few hundred on a Pi
  Zero 2 W.
- **Concurrency is capped in the module, at four.** scrypt releases the GIL, so hashes
  really do run in parallel; unbounded, a burst of logins is uvicorn's forty threadpool
  workers holding 640 MiB on a 512 MB board, and the kernel decides which process dies.
  Callers queue instead. The cap lives with the memory cost rather than at the call site,
  because a caller that has to remember to limit itself will not.

Passwords are normalised to NFC before hashing, per RFC 8265: the same visible password
can arrive as different bytes from different keyboards, and unnormalised those are two
different passwords. Free to do now, impossible to add once accounts exist.

A stored hash that does not parse raises rather than answering "wrong password". That is a
corrupt row or a hand-edited database, and reporting it as a typo would send the operator
looking in the wrong place.

## What is deliberately absent

- **No readings in the database.** There is a SQLite file now, and it holds accounts,
  where devices announced themselves, which relays have automation off, and the house
  plan. Sensor readings stay the latest per device, in memory: a restart forgets
  them and every device reports as never-having-reported until it pushes again, which is
  a truthful thing to say rather than a gap.
- **No history.** Trends need retention and a pruning story on a card with finite write
  cycles; that does not earn its place for switching yard lights.
- **No pin read-back.** See "Reading relay state" above.
- **No TLS, no LAN bind by default, and `X-Forwarded-For` only from a proxy on the Pi
  itself.** Reaching the service from
  elsewhere is a VPN or a reverse proxy's job — see [SECURITY.md](../SECURITY.md).
