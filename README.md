# Door Schedule Sync

Unlocks your UniFi Access doors when your calendar says something is
happening, by keeping each door's unlock schedule up to date.

You keep booking things the way you already do (a Google calendar, or an
Outlook or Planning Center calendar through its ICS feed link), and Door
Schedule Sync unlocks the chosen doors during those events, during regular
weekly hours and during one-off windows you add by hand. Outside those
windows a door stays locked, with normal badge entry. It runs as a small
Docker container on your own network and has its own login.

**Badges always work.** The app never writes access policies, users or
credentials. The only change it can send to UniFi Access is the weekly hours
of a door's *Unlock Schedule*, and it refuses to touch any schedule an access
policy uses.

Works for churches, schools, offices, clubs: anywhere with UniFi Access doors
and a shared calendar.

![Dashboard with demo data](docs/screenshots/dashboard.png)

*Screenshots use demo data.* The [Doors page](docs/screenshots/doors.png) lists every door UniFi reports and which ones are managed.

## What it does

- **Doors** are read from your UniFi Access controller. You choose which ones
  the app manages.
- **Baseline hours**: regular weekly hours when a door is unlocked.
- **Calendars**: one or more calendars per door, and one calendar can drive
  several doors. Each door-calendar link can have a text filter, e.g. only
  events whose title or location contains "Gym".
- **Lead / lag**: per door, unlock N minutes before events and stay unlocked
  N minutes after.
- **Ad-hoc windows**: one-off unlocks ("delivery Thursday 14:00-15:00") that
  aren't on a calendar.
- **Preview**: see when a door would be unlocked over the next 7 days,
  and where each slot comes from, without sending anything.
- **Dashboard and sync log**: upcoming unlock windows, each door's lock state,
  and the results of calendar reads and door checks.

## Requirements

- **UniFi Access** with the developer API enabled. The API listens on port
  **12445** of the device running UniFi Access (Cloud Key, UDM, UNVR or
  similar), and the server running this app must be able to reach it.
- An **API token** created in UniFi Access (*Settings > General > Advanced >
  API Token*) with the `view:space` permission (doors) and the `view:policy`
  and `edit:policy` permissions (the API keeps schedules under access
  policies).
- One **unlock schedule per door**: an ordinary UniFi Access schedule that you
  set as the door's *Unlock Schedule* in the UniFi Access app (see "How it
  works"). It must not be used by any access policy. The wizard can create an
  empty one for you.
- A machine with **Docker** and Docker Compose (any small Linux box, NAS or
  VM on the same network as the controller). Keep its clock and the
  controller's on NTP.
- For calendar-driven unlocks, a calendar that can publish an **ICS link**, or
  a Google service account (also Workspace door resources). Outlook / Microsoft 365 and Planning
  Center are supported **only through their ICS (iCal) feed links** for now.

## Install

```sh
git clone https://github.com/NolenTechnology/door-schedule-sync.git
cd door-schedule-sync
sudo install -d -o 10001 -g 10001 -m 0700 data
docker compose up -d
```

Then:

1. Open `http://127.0.0.1:8080` on the Docker host, or use the HTTPS URL configured below. You'll be sent to the
   setup wizard.
2. Get the one-time **setup code** from the app's log:

   ```sh
   docker compose logs app | grep "Setup code"
   ```

   This stops anyone else on your network from claiming a fresh install. A
   new code is printed on restart until the first admin account is created.
3. Walk through the wizard:
   1. **Admin account**: setup code, username, password.
   2. **UniFi Access**: controller URL (e.g. `https://192.168.1.10:12445`) and
      API token, then *Test connection*. The app shows the controller's
      certificate fingerprint; check it and click *Trust and continue*
      (see "Certificates" below).
   3. **Time zone** and how often to check calendars.
   4. **Doors**: the doors UniFi reports are listed. Tick the ones to
      manage and optionally give them friendlier names. For each door, choose the
      schedule it uses as its Unlock Schedule (or create a new empty one).
      Choosing only reads the schedule; its hours are written at the first
      sync. Then, in the UniFi Access app, make that schedule the door's
      Unlock Schedule (see below).
   5. **First calendar** (optional): paste an ICS link and choose its doors.

The default database is `/data/app.db`. Set `DATABASE_PATH` to use another path. Back up the full data directory.

To update: `git pull && docker compose up -d --build`. Back up the data directory first.

## Calendars

Supported for now: **ICS (iCal) feed links** from any calendar, and Google
Calendar through a service account. Outlook / Microsoft 365 and Planning
Center work **only through their ICS feed links** -- there is no direct
sign-in to those services yet.

Add calendars on the **Calendars** page. Each calendar has a *Test* button
that shows the events it can see.

### ICS link (recommended)

Any calendar that can publish an `.ics` address:

- **Google Calendar**: calendar settings > *Integrate calendar* > *Secret
  address in iCal format*.
- **Outlook / Microsoft 365**: *Settings > Calendar > Shared calendars >
  Publish a calendar*, then copy the ICS link.
- **Planning Center Calendar**, school and church management systems and
  most booking tools offer an ICS feed too.

Recurring events, exceptions, moved and cancelled instances, time zones,
UTC and floating times are handled. All-day events are ignored (they don't
say when a door should be unlocked). The URL is stored as entered -- treat a
"secret" ICS address like a password.

### Google Calendar service account (Workspace door resources)

Each door is a Google
Workspace **resource**; staff book the door on an event like a room, and the
app reads that resource's calendar (`c_...@resource.calendar.google.com`).
Resource calendars can't be shared with anyone, so the service account needs
**domain-wide delegation** and acts as a Workspace admin.

Everything is in the app: **setup wizard step 5** (*Set up Google Calendar*)
or **Calendars > Google**.

1. In Google Cloud, enable the **Google Calendar API** and the **Admin SDK
   API**, and create a **service account** with a **JSON key**.
2. In the app, **upload the JSON key once** (it is checked, stored encrypted
   in the database with the key in `data/`, and never shown again; the page
   shows only the service account email, client ID and key ID). Enter the
   admin's email under *Act as*. One key serves every door.
3. In the Google Admin console, *Security > API controls > Manage
   domain-wide delegation*, add the **client ID shown in the app** with the
   scopes (also shown, copyable):
   `https://www.googleapis.com/auth/calendar.readonly` and
   `https://www.googleapis.com/auth/admin.directory.resource.calendar.readonly`
   (the second is only for the resource list; typing calendar IDs works
   without it).
4. Click **Test**. It checks the key, the calendar API and the resource
   list, and says what to fix.
5. **Pick from Workspace resources**: a list of your resources with a door
   suggested by name for each (e.g. resource "Back Door" for the door
   "Back Door"). Tick them, adjust the doors, *Add*. One calendar is created
   per resource, all using the same key. You can also type a calendar ID.

For an ordinary calendar you can skip delegation: share it with the service
account's email (*See all event details*), leave *Act as* blank, and add it
as a single Google calendar (*Calendars > Google > add a single calendar*).

**Push notifications** (optional, *Settings > Advanced*, Google calendars only): if the app is
reachable from the internet over HTTPS, set the *Public base URL* and Google
will notify the app as soon as an event changes. Only
`/webhooks/google-calendar` needs to be public; calls must carry this
install's random webhook token. Without it, changes are picked up on the
next regular check.

## How unlocking works

```
calendar events (+ lead/lag) --+
baseline hours               --+--> weekly grid --> the door's Unlock Schedule in UniFi Access
ad-hoc windows               --+                    (UniFi unlocks and locks the door from it)
```

The app rewrites the
weekly grid (Sunday to Saturday, times of day) of an existing UniFi Access
schedule, and the door unlocks and locks by itself according to that schedule.

**The one manual step.** The UniFi Access API can read and change a schedule
but cannot say which schedule a door uses. In the UniFi Access app, open the
door, go to its settings and select the schedule under *Unlock Schedule*
(menu names vary a little between versions). Until then, what this app writes
has no effect on the door. Don't pick a schedule another program also writes.

Endpoints used, all under `/api/v1/developer`:

| Request | Used for |
|---|---|
| `GET /doors` | discovery, door names and ids |
| `GET /access_policies/schedules` and `/:id` | listing, safety check, read-back |
| `PUT /access_policies/schedules/:id` `{"name", "week_schedule"}` | writing the weekly grid (holiday settings are not sent, so they stay as they are) |
| `POST /access_policies/schedules` | only when you choose "create a new empty schedule" |
| `GET /access_policies` | read-only: refuse any schedule a policy uses |

The app's UniFi client refuses every other write, and refuses a schedule write
to any schedule that isn't a managed door's unlock schedule. Before each write
the app reads the schedule and the policy list; a built-in schedule such as
"Always Access", or one an access policy uses, is never written (the door is
flagged instead). Every write is read back and compared to the minute (UniFi
stores end times like `17:00:59`).

- **Calendars** are read every sync interval (*Settings*, 5 minutes by
  default).
- **Door checks** run every 60 seconds with no calendar reads: each door's grid
  is recomputed and written only if it changed (an ad-hoc window started or
  ended, an event ended, a calendar went stale). Cancelling an ad-hoc window
  updates the schedule right away.
- **Look-ahead.** UniFi repeats the grid every week, so a one-off event written
  too early would repeat. Baseline hours are always in the grid; calendar
  events and ad-hoc windows are written only when they start before the end of
  the day after `UNLOCK_LOOKAHEAD_HOURS` (default 24, so through the end of
  tomorrow; up to 168) and are removed at the next check after they end.
- Overlapping and back-to-back slots are merged.
- Doors are identified by their UniFi ID, so renaming a door in UniFi is safe.
- *Copy baseline hours from an existing UniFi schedule* (door page) reads a
  schedule and copies its hours into the app. Choosing an existing schedule
  for a door offers the same, once, if the door has no baseline hours yet.
- Ad-hoc windows can run overnight, with the end on the following day. Times
  inside the spring-forward gap or the repeated fall-back hour are refused.

### If something fails

- **Outage limit, stated plainly.** If this app, its server or the network to
  the controller stops, nothing can change the schedule, and UniFi keeps
  repeating the last grid every week, including any event slots written for
  the next day or so. Monitor
  `/healthz` (below); it turns 503 when a door's schedule hasn't been
  confirmed for a while. A shorter `UNLOCK_LOOKAHEAD_HOURS` reduces what can
  repeat, at the cost of writing events later.
- If the controller can't be reached, nothing is written. Checks are retried
  every minute.
- A calendar that can't be read keeps its last-known events in the schedule only
  for `CALENDAR_GRACE_MINUTES` (default: three sync intervals or 30 minutes,
  whichever is longer). After that its events are removed from the schedule
  until it can be read again. Baseline hours, ad-hoc windows and other
  calendars still apply.
- If a door's schedule was deleted in UniFi, or an access policy now uses it,
  nothing is written and the door shows *Needs attention*.
- A failure on one calendar or door does not stop the others.

### Unmanaging and removing doors

When the app took over a schedule it remembered the hours the schedule had.
*Stop managing* and *Remove from app* write those hours back first (a schedule
you created through the app goes back to empty). If the controller can't be
reached, the request is refused. The *force* option skips UniFi; the schedule
then keeps what the app last wrote, and UniFi repeats it every week.

## Monitoring

`/livez` checks that the process is up and SQLite answers. The Docker health
check uses it.

Point your uptime monitor at `/healthz` and alert on a non-200 response or a
status other than `ok`. It needs no login and returns no door or calendar
names.

| Status | HTTP | Meaning |
|---|---|---|
| `ok` | 200 | nothing below applies |
| `degraded` | 200 | a door's last check failed, or a calendar is past its grace period |
| `stale` | 503 | a managed door's schedule has not been confirmed for `STALE_MINUTES` (default 10, at least three sync intervals) |
| `error` | 503 | the database is unavailable |

| Field | Meaning |
|---|---|
| `managed_doors` | doors the app manages |
| `stale_doors` | doors not checked within `stale_after_minutes` |
| `failing_doors` | doors whose last check failed |
| `calendar_stale_doors` | doors with a calendar past its grace period |
| `lookahead_hours` | the `UNLOCK_LOOKAHEAD_HOURS` in effect |
| `stale_after_minutes` | the `STALE_MINUTES` in effect |
| `oldest_schedule_confirmed_at` | the oldest of the doors' latest read-back times |
| `badge_access_changed_by_app` | always `false` |

Before setup is finished the response holds only `status` and `setup_complete`.

## Certificates

UniFi controllers use a self-signed HTTPS certificate. Instead of switching
verification off, the wizard uses **trust on first use**: it reads the
controller's certificate, shows its SHA-256 fingerprint and subject, and
sends the token only after you confirm, over a connection pinned to that fingerprint. Certificate confirmation expires after ten minutes and belongs to the current session and controller origin. If the certificate changes, door checks fail with a clear error
until you re-test and trust the new one under *Settings > UniFi Access*.

If your controller has a certificate from your own CA, choose *Verify
against a CA certificate* and paste the CA's PEM. If it has a publicly
trusted certificate, choose *Normal verification*.

## Environment settings

Set these in the app's Compose `environment:` block and restart.

| Variable | Default | Effect |
|---|---|---|
| `UNLOCK_LOOKAHEAD_HOURS` | 24 | How far ahead calendar events and ad-hoc windows are written to a door's schedule (0-168, rounded up to midnight). UniFi repeats the schedule weekly, so a smaller value means less can repeat during an outage. |
| `CALENDAR_GRACE_MINUTES` | 3 x sync interval, at least 30 | How long a failing calendar's last-known events stay in the schedule. |
| `STALE_MINUTES` | 10 | Age of a door's last confirmed schedule at which `/healthz` returns `stale` (minimum 2, and never less than three sync intervals). |

### Settings that loosen the defaults

Both are off by default.

| Variable | Effect |
|---|---|
| `ICS_ALLOW_LAN_HTTP=1` | Lets a calendar feed use plain `http://`, but only when it resolves to a private or local address (a feed served on your own network). Public feeds must use HTTPS, and redirects to private addresses are blocked. |
| `ALLOW_PLAIN_HTTP=1` | Lets the sign-in and other forms (which carry your password and UniFi token) be posted over plain HTTP from another machine. Without it those posts are refused. Prefer an HTTPS reverse proxy (see HTTPS); use this only on a network you trust. |

## Internal API

Off by default. To enable a small JSON API under `/internal/v1` for other programs, set `INTERNAL_API_KEY` to a long random string (for example from `openssl rand -hex 32`) in the app's Compose `environment:` block and restart. Each request sends the key in the `X-Internal-Api-Key` header; no login or CSRF token is used. When the variable is unset, these paths return 404. Until setup is finished they return 503.

| Request | Effect |
|---|---|
| `GET /internal/v1/doors` | Lists managed doors. |
| `GET /internal/v1/doors/{door_id}/schedule` | A managed door's baseline hours, last confirmed weekly grid and sync state. |
| `GET /internal/v1/adhoc` | Pending and applied ad-hoc windows that haven't ended. |
| `POST /internal/v1/adhoc` | Adds a window to a managed door. JSON: `door_id`, `date` (`YYYY-MM-DD`), `start_time`, `end_time` (`HH:MM`), optional `label` and `created_by`. |
| `POST /internal/v1/adhoc/{window_id}/cancel` | Cancels a window. Safe to repeat. |

Dates and times are in the time zone set in the app; `created_at` and `last_verified_push_at` are UTC. There is no lock or unlock request, but anyone with the key can add an ad-hoc window, which unlocks a door. These paths accept posts over plain HTTP, so use HTTPS or keep the traffic on this machine; otherwise the key crosses the network unencrypted. Wrong keys are not rate limited.

## Cloudflare Access (optional login)

Off by default. When the app sits behind [Cloudflare Access](https://developers.cloudflare.com/cloudflare-one/policies/access/), it can accept Access's signed login instead of asking for a password. Set both of these in the app's Compose `environment:` block and restart:

| Variable | Effect |
|---|---|
| `CF_ACCESS_TEAM_DOMAIN` | Your Access team domain, e.g. `myteam.cloudflareaccess.com`. |
| `CF_ACCESS_AUD` | The Access application's AUD tag. |
| `CF_ACCESS_ALLOWED_EMAIL_DOMAINS` | Optional, comma-separated. If set, only emails at these domains are accepted. |

The mode is on only when the first two are set. A request with a valid `Cf-Access-Jwt-Assertion` header (RS256, checked against `https://<team domain>/cdn-cgi/access/certs`, with audience, issuer and expiry verified) is signed in as the first user created in setup; the email is logged. Anything else, including a missing, expired or invalid JWT or an unreachable key endpoint, falls back to the normal password login, which stays available. Plain headers such as `Cf-Access-Authenticated-User-Email` are never trusted.

Only enable this when the app is reachable **only** through Cloudflare Access, and keep port 8098 firewalled from untrusted networks. Anyone who can reach the port directly could otherwise skip Access, though without a valid JWT they still need the password.

## Security notes

To report a vulnerability, see [SECURITY.md](SECURITY.md).

- Every page needs a login except `/login`, `/setup` (only until setup is
  finished), `/healthz`, `/livez`, `/static`, the optional Google webhook and,
  if enabled, the [internal API](#internal-api), which requires its key.
- Passwords are hashed with Argon2. Sessions are signed cookies; every form
  has a CSRF token; failed logins are rate limited per IP (5 per 15
  minutes). Logout revokes every existing session for the account. Changing your password signs out all other sessions.
- The UniFi API token, Google key and private ICS links are encrypted at rest with a key
  generated on first start (`data/fernet.key`). They are never shown in a
  form again.

## HTTPS

Compose publishes the app on `127.0.0.1:8080`. For network access, run an HTTPS reverse proxy on the Docker host. For example, a Caddy instance on the host can use this configuration.

```caddyfile
doors.example.org {
    reverse_proxy 127.0.0.1:8080
}
```

Set `COOKIE_SECURE: "1"` under the app's Compose environment. Set `TRUSTED_PROXY` to the source IP the app sees for the proxy, such as the Docker bridge gateway for a host-based proxy. Requests from configured proxy IPs may set `X-Forwarded-For` for per-client rate limiting and `X-Forwarded-Proto` for the request scheme. Keep the HTTP listener on loopback.

## Data and backups

`./data` (mounted at `/data` in the container) contains:

| File          | What                                                     |
|---------------|----------------------------------------------------------|
| `app.db`      | SQLite database: settings, users, doors, calendars, logs |
| `fernet.key`  | encrypts stored secrets -- without it they can't be read |
| `secret_key`  | signs login sessions                                     |

Run **one app instance per data folder**. A second copy pointed at the same `./data` refuses to start; don't work around that (two schedulers controlling the same doors would interfere with each other). For a second site, use a second folder and a second container.

Back up the full directory together while the app is stopped. Treat `/data` backups as secrets because they contain both the decryption key and session signing key. The container runs as user 10001, so `./data` on the host **must be owned by uid 10001** (`sudo install -d -o 10001 -g 10001 -m 0700 data`, or `sudo chown -R 10001:10001 data` for an existing folder). If not, the app stops at startup with an error saying so. Provision the mount and restored files for the container's UID and GID 10001. Startup checks whether the app user can access the state files.

To reset the admin password offline, stop the app and run the reset command with the existing data mount.

```sh
docker compose stop app
docker compose run --rm --no-deps app python -m app.cli reset-password admin
docker compose start app
```

The reset keeps the database and revokes existing sessions. For a native installation, use the same `DATABASE_PATH` as the app and run `python -m app.cli reset-password admin`.

Before uninstalling, stop the app and release all managed doors while the controller is reachable.

```sh
docker compose stop app
docker compose run --rm --no-deps app python -m app.cli release-all
```

This writes each managed door's unlock schedule back to the hours it had before
the app took it over and unmanages the doors. Check the command output. A door
whose schedule could not be restored stays managed: run the command again.

## Not done yet

- Planning Center API, Microsoft 365 / Outlook API and Google OAuth calendar
  providers (the provider registry in `app/calendars/` is ready for them;
  use ICS links meanwhile).
- More than one user role: every user is an admin, and only the first
  user is created (in the wizard). There's no user-management page yet.
- Instant lock/unlock buttons (intentionally left out).
- Email or push alerts when a door check or calendar read fails.

## Tested on real hardware

Running in production on a UniFi Access controller with nine doors, driven by
Google Workspace resource calendars: the schedule writes, the read-back, and
doors unlocking and locking on the written schedule have all been exercised
on real doors. UniFi Access versions and door hardware vary, so try it on a
door you can watch before relying on it.

The pytest suite runs against local fakes (including a fake UniFi Access
server, see "Demo mode with a fake controller").

## Demo mode with a fake controller

UniFi Access will not create a door without an adopted hub or reader. If you
want to walk through the app (wizard or Settings, certificate pin, door
discovery, calendars, preview and door checks) without door hardware, run the
fake controller packaged as its own stack in `tools/fake_unifi/`.

It is **not a real UniFi device**. Do not point anything at it that you would
point at a production controller, other than a test copy of this app.

```sh
cd tools/fake_unifi
sudo install -d -o 10002 -g 10002 -m 0700 data
docker compose up -d --build
```

The fake API listens on `https://<host>:12445`. The first start writes a
persistent self-signed certificate under `data/`. In the app, open
**Settings → Change, re-test or trust a new certificate**, enter that URL,
paste the demo token `demo-token`, test the connection, and confirm the
fingerprint. You do not need to wipe the app's data or re-run the wizard. A
new controller address needs the token entered again (the saved token is only
reused for the same address).

The fake is seeded with four doors (Front Office, Fellowship Hall, Youth Room,
Gym) and these schedules: two empty door unlock schedules (assigned to Front Office
and Gym, not to the other two), a built-in "Always Access", and "Building
Hours", which an access policy uses. It emulates the schedule endpoints the
app uses, read-only access policies, and a door unlocking during the hours of
its assigned Unlock Schedule.

Open `https://<host>:12445/` (you will have to accept the self-signed
certificate) for a read-only page showing each door as LOCKED or UNLOCKED, its
unlock schedule and hours, every schedule, and a log of schedule writes. It
flags any write that is not a schedule's weekly grid. A "demo" form on that page
assigns a schedule to a door, which in real UniFi Access you do in the app.
JSON is at `/state`.

The token, certificate and door state are kept in `data/` across restarts.
`docker compose down` leaves that folder in place;
`docker compose down` and deleting `data/` starts from the seed again.

## Development

```sh
python3 -m venv .venv
.venv/bin/pip install -r requirements-dev.txt
.venv/bin/python -m pytest
DATABASE_PATH=./data/app.db .venv/bin/uvicorn app.main:create_app --factory --reload --port 8080 --no-proxy-headers
```

Layout:

- `app/planner.py` -- pure weekly-grid computation (no I/O).
- `app/sync_service.py` -- reads calendars, plans, runs door checks.
- `app/schedule_ops.py` -- safety checks, write and read-back of a door's unlock schedule.
- `app/calendars/` -- calendar providers (`ics.py`, `google_sa.py`) and
  their registry.
- `app/unifi_client.py`, `app/tls.py` -- UniFi API client and certificate
  pinning.
- `app/migrations.py` -- numbered schema migrations (append, never edit).
- `tests/` -- pytest suite, including a fake UniFi Access server.

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md).

## License

Door Schedule Sync is free software under the
[GNU Affero General Public License v3.0](LICENSE) (AGPL-3.0). You may use,
modify and self-host it for free. If you offer a modified version to others
over a network, you must make your modified source available to them under
the same license.
