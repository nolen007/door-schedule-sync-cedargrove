"""HTTPS fake UniFi Access developer API, for demos without door hardware.

Wraps tests.fakes.FakeUnifi in a real TLS server. The developer API is the
same one the app and the pytest suite speak: schedules (list, read, create,
update the weekly grid), read-only access policies, doors. Like a real
controller, a door unlocks during the hours of the schedule assigned to it
as its Unlock Schedule; here that assignment is made on the status page (in
UniFi Access you do it in the app, the API can't).

Extra unauthenticated pages show what the app did: / (each door's lock
state, its unlock schedule and hours, a log of schedule writes, and a flag
for any write that is not a schedule's weekly grid) and /state (JSON).
"""

from __future__ import annotations

import argparse
import html
import ipaddress
import json
import logging
import os
import ssl
import sys
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import httpx
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

# Repo root (…/tools/fake_unifi/server.py)
ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tests.fakes import FakeUnifi  # noqa: E402

log = logging.getLogger("fake-unifi")

DEFAULT_TOKEN = "demo-token"
DEFAULT_PORT = 12445

# Stable, UUID-shaped IDs (the app rejects anything that isn't a valid id).
FRONT_OFFICE = "c0ffee00-0001-4000-8000-000000000001"
FELLOWSHIP = "c0ffee00-0002-4000-8000-000000000002"
YOUTH_ROOM = "c0ffee00-0003-4000-8000-000000000003"
GYM = "c0ffee00-0004-4000-8000-000000000004"

DEMO_DOORS = [
    {"id": FRONT_OFFICE, "name": "Front Office", "full_name": "Main - 1F - Front Office", "is_bind_hub": True},
    {"id": FELLOWSHIP, "name": "Fellowship Hall", "full_name": "Main - 1F - Fellowship Hall", "is_bind_hub": True},
    {"id": YOUTH_ROOM, "name": "Youth Room", "full_name": "Education - 2F - Youth Room", "is_bind_hub": True},
    {"id": GYM, "name": "Gym", "full_name": "Main - 1F - Gym", "is_bind_hub": True},
]

BUILDING_HOURS = {
    day: [{"start_time": "08:00:00", "end_time": "17:00:00"}]
    for day in ("monday", "tuesday", "wednesday", "thursday", "friday")
}

MAX_EVENTS = 50
DAYS = ["sunday", "monday", "tuesday", "wednesday", "thursday", "friday", "saturday"]


def _seed_schedules(unifi: FakeUnifi) -> None:
    unifi.schedules = {}
    unifi.add_schedule("sched-always", "Always Access",
                       {d: [{"start_time": "00:00:00", "end_time": "23:59:59"}] for d in DAYS}, is_default=True)
    unifi.add_schedule("sched-building", "Building Hours", BUILDING_HOURS)
    unifi.add_schedule("sched-front-office-unlock", "Front-Office-Door-Dynamic")
    unifi.add_schedule("sched-gym-unlock", "Gym-Door-Dynamic")
    unifi.policies = [
        {"id": "pol-admin", "name": "Default Admin Policy", "schedule_id": "sched-always", "resources": []},
        {"id": "pol-staff", "name": "Staff Access", "schedule_id": "sched-building", "resources": []},
    ]
    # Two doors already have their own unlock schedule assigned; the other two
    # don't, which shows the "assign it in UniFi Access" step.
    unifi.door_unlock_schedule = {FRONT_OFFICE: "sched-front-office-unlock", GYM: "sched-gym-unlock"}


def demo_controller(token: str = DEFAULT_TOKEN) -> FakeUnifi:
    """A controller with four doors, two empty door unlock schedules, a
    built-in schedule and one schedule used by an access policy."""
    unifi = FakeUnifi(token=token)
    unifi.doors = [dict(d) for d in DEMO_DOORS]
    _seed_schedules(unifi)
    unifi.events = []
    return unifi


def snapshot(unifi: FakeUnifi) -> dict:
    return {
        "token": unifi.token,
        "doors": unifi.doors,
        "schedules": unifi.schedules,
        "policies": unifi.policies,
        "door_unlock_schedule": unifi.door_unlock_schedule,
        "events": getattr(unifi, "events", [])[-MAX_EVENTS:],
    }


def restore(unifi: FakeUnifi, data: dict) -> None:
    unifi.doors = data.get("doors") or [dict(d) for d in DEMO_DOORS]
    if "door_unlock_schedule" in data and data.get("schedules"):
        unifi.schedules = data["schedules"]
        unifi.policies = data.get("policies") or []
        unifi.door_unlock_schedule = data["door_unlock_schedule"]
    else:  # state written by an older version: start the schedules afresh
        _seed_schedules(unifi)
    unifi.events = data.get("events") or []
    if data.get("token"):
        unifi.token = data["token"]


def load_state(unifi: FakeUnifi, path: Path) -> bool:
    if not path.is_file():
        return False
    restore(unifi, json.loads(path.read_text()))
    return True


def save_state(unifi: FakeUnifi, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(snapshot(unifi), indent=2, sort_keys=True))
    tmp.replace(path)


def _hours(week: dict) -> str:
    parts = []
    for day in DAYS:
        slots = (week or {}).get(day) or []
        if slots:
            parts.append(day[:3].title() + " " + ", ".join(f"{x['start_time'][:5]}-{x['end_time'][:5]}" for x in slots))
    return "; ".join(parts) or "no unlock times (locked all week)"


def door_states(unifi: FakeUnifi) -> list[dict]:
    out = []
    for d in unifi.doors:
        sid = unifi.door_unlock_schedule.get(d["id"])
        sched = unifi.schedules.get(sid) if sid else None
        out.append({
            "id": d["id"], "name": d.get("name") or d["id"],
            "lock": "unlocked" if unifi.unlocked(d["id"]) else "locked",
            "unlock_schedule_id": sid if sched else None,
            "unlock_schedule": sched["name"] if sched else None,
            "hours": _hours(sched["weekly"]) if sched else "(no unlock schedule assigned)",
        })
    return out


def _unexpected_writes(unifi: FakeUnifi) -> list:
    return [c for c in unifi.writes()
            if not (c[0] == "PUT" and "/access_policies/schedules/" in c[1])
            and not (c[0] == "POST" and c[1].endswith("/access_policies/schedules"))]


def inventory(unifi: FakeUnifi) -> dict:
    """JSON a browser or curl can use to inspect what the app did."""
    used = {p["schedule_id"] for p in unifi.policies}
    return {
        "doors": door_states(unifi),
        "events": list(reversed(getattr(unifi, "events", [])[-MAX_EVENTS:])),
        "schedules": [{**s, "used_by_access_policy": s["id"] in used} for s in unifi.schedules.values()],
        "access_policies": unifi.policies,
        "unexpected_writes": _unexpected_writes(unifi),
    }


def inspect_html(unifi: FakeUnifi) -> str:
    sched_options = "".join(f"<option value='{html.escape(sid)}'>{html.escape(s['name'])}</option>"
                            for sid, s in unifi.schedules.items() if not s.get("is_default"))
    rows = []
    for st in door_states(unifi):
        css = "unlocked" if st["lock"] == "unlocked" else "locked"
        rows.append(
            f"<tr><th>{html.escape(st['name'])}</th><td class='{css}'>{st['lock'].upper()}</td>"
            f"<td>{html.escape(st['unlock_schedule'] or '-')}</td><td>{html.escape(st['hours'])}</td>"
            f"<td><form method='post' action='/demo/assign'><input type='hidden' name='door' value='{html.escape(st['id'])}'>"
            f"<select name='schedule'>{sched_options}</select> <button>Assign as Unlock Schedule</button></form></td></tr>")
    used = {p["schedule_id"]: p["name"] for p in unifi.policies}
    sched_rows = "".join(
        f"<tr><th>{html.escape(s['name'])}</th><td>{html.escape(_hours(s['weekly']))}</td>"
        f"<td>{'built-in' if s.get('is_default') else ''}{(' used by access policy ' + html.escape(repr(used[sid]))) if sid in used else ''}</td></tr>"
        for sid, s in unifi.schedules.items())
    events = "".join(f"<li>{html.escape(e)}</li>" for e in reversed(getattr(unifi, "events", [])[-MAX_EVENTS:]))
    others = _unexpected_writes(unifi)
    other_html = ("<p class='bad'>Unexpected writes received (this app should only write schedule weekly grids): "
                  + html.escape(", ".join(f"{m} {p}" for m, p, _ in others)) + "</p>") if others else (
        "<p class='muted'>No writes other than door unlock schedules' weekly grids (and newly created schedules) "
        "have been received: no access-policy, user, credential or holiday changes.</p>")
    return f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><meta http-equiv="refresh" content="15"><title>Fake UniFi Access</title>
<style>
body {{ font-family: sans-serif; margin: 1.5rem; color: #222; }}
table {{ border-collapse: collapse; margin: 1rem 0 2rem; }}
th, td {{ border: 1px solid #ccc; padding: .4rem .6rem; text-align: left; font-size: .9rem; }}
.muted {{ color: #666; }} .unlocked {{ background: #fde68a; font-weight: bold; }}
.locked {{ background: #d1fae5; }} .bad {{ color: #b91c1c; font-weight: bold; }}
</style></head><body>
<h1>Fake UniFi Access</h1>
<p class="muted">Demo controller for Door Schedule Sync. This is not a real UniFi device. The developer API is at
<code>/api/v1/developer</code>. This page needs no token and refreshes every 15 seconds. A door is UNLOCKED during
the hours of the schedule assigned to it as its Unlock Schedule (in real UniFi Access you assign it in the app).</p>
<h2>Doors</h2>
<table><thead><tr><th>Door</th><th>Lock</th><th>Unlock schedule</th><th>Its hours</th><th>Assign (demo)</th></tr></thead>
<tbody>{''.join(rows)}</tbody></table>
{other_html}
<h2>Schedules</h2>
<table><thead><tr><th>Name</th><th>Weekly hours</th><th>Notes</th></tr></thead><tbody>{sched_rows}</tbody></table>
<h2>Schedule writes</h2>
<ul>{events or '<li class="muted">none yet</li>'}</ul>
<p class="muted">JSON: <a href="/state">/state</a></p>
</body></html>
"""


def ensure_cert(data_dir: Path, san: list[str]) -> tuple[Path, Path]:
    """Create a persistent self-signed cert in data_dir if one is not there."""
    cert_path, key_path = data_dir / "cert.pem", data_dir / "key.pem"
    if cert_path.is_file() and key_path.is_file():
        return cert_path, key_path
    data_dir.mkdir(parents=True, exist_ok=True)
    names = []
    for item in san:
        item = item.strip()
        if not item:
            continue
        try:
            names.append(x509.IPAddress(ipaddress.ip_address(item)))
        except ValueError:
            names.append(x509.DNSName(item))
    if not names:
        names = [x509.DNSName("localhost"), x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]
    key = ec.generate_private_key(ec.SECP256R1())
    now = datetime.now(timezone.utc)
    cn = "fake-unifi-access"
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, cn)])
    cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(days=1))
        .not_valid_after(now + timedelta(days=3650))
        .add_extension(x509.SubjectAlternativeName(names), critical=False)
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
        .sign(key, hashes.SHA256())
    )
    cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(
        key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                          serialization.NoEncryption())
    )
    log.info("Wrote a new self-signed certificate to %s", cert_path)
    return cert_path, key_path


def _log_write(method: str, path: str, body: dict | None, status: int, unifi: FakeUnifi) -> None:
    stamp = datetime.now().astimezone().strftime("%H:%M:%S")
    result = "ok" if status < 400 else f"rejected ({status})"
    sid = path.rsplit("/", 1)[-1]
    if method == "PUT" and "/access_policies/schedules/" in path and isinstance(body, dict):
        name = (unifi.schedules.get(sid) or {}).get("name", sid)
        line = f"{stamp} {name}: weekly grid set to {_hours(body.get('week_schedule') or {})} - {result}"
    elif method == "POST" and path.endswith("/access_policies/schedules") and isinstance(body, dict):
        line = f"{stamp} created schedule '{body.get('name')}' - {result}"
    else:
        line = f"{stamp} UNEXPECTED {method} {path} - {status}"
    unifi.events = (getattr(unifi, "events", []) + [line])[-MAX_EVENTS:]
    log.info("%s", line)


class _Handler(BaseHTTPRequestHandler):
    def _send(self, status: int, body: bytes, content_type: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _handle(self) -> None:
        path = urlsplit(self.path).path
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b""
        if path in {"/", "/index.html"}:
            page = inspect_html(self.server.unifi).encode()
            return self._send(200, page, "text/html; charset=utf-8")
        if path in {"/state", "/schedules", "/demo/schedules"}:
            body = json.dumps(inventory(self.server.unifi), indent=2).encode()
            return self._send(200, body, "application/json")
        if path == "/demo/assign" and self.command == "POST":
            form = parse_qs(raw.decode(errors="replace"))
            door, sched = (form.get("door") or [""])[0], (form.get("schedule") or [""])[0]
            unifi = self.server.unifi
            if door in {d["id"] for d in unifi.doors} and sched in unifi.schedules:
                unifi.door_unlock_schedule[door] = sched
                save_state(unifi, self.server.state_path)
            self.send_response(303)
            self.send_header("Location", "/")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if path in {"/health", "/livez"}:
            return self._send(200, b'{"status":"ok"}', "application/json")

        url = f"https://fake-unifi-access{self.path}"
        request = httpx.Request(self.command, url, headers=dict(self.headers), content=raw)
        try:
            body_obj = json.loads(raw) if raw else None
        except json.JSONDecodeError:
            body_obj = None
        try:
            response = self.server.unifi.handle(request)
        except httpx.HTTPError as exc:
            log.warning("API error: %s", exc)
            return self._send(502, b'{"code":"CODE_SYSTEM_ERROR","msg":"error"}', "application/json")
        if self.command in {"POST", "PUT", "DELETE", "PATCH"}:
            _log_write(self.command, path, body_obj if isinstance(body_obj, dict) else None,
                       response.status_code, self.server.unifi)
            save_state(self.server.unifi, self.server.state_path)
        content_type = response.headers.get("content-type") or "application/json"
        return self._send(response.status_code, response.content, content_type)

    def do_GET(self):  # noqa: N802
        self._handle()

    def do_POST(self):  # noqa: N802
        self._handle()

    def do_PUT(self):  # noqa: N802
        self._handle()

    def do_DELETE(self):  # noqa: N802
        self._handle()

    def do_PATCH(self):  # noqa: N802
        self._handle()

    def log_message(self, format, *args):  # noqa: A003
        log.info("%s %s", self.address_string(), format % args)


class _QuietHTTPSServer(ThreadingHTTPServer):
    def handle_error(self, request, client_address):
        if isinstance(sys.exc_info()[1], (ConnectionError, ssl.SSLError)):
            return
        super().handle_error(request, client_address)


def serve(host: str, port: int, data_dir: Path, token: str, san: list[str]) -> _QuietHTTPSServer:
    data_dir.mkdir(parents=True, exist_ok=True)
    state_path = data_dir / "state.json"
    unifi = demo_controller(token=token)
    if load_state(unifi, state_path):
        unifi.token = token  # current process token always wins
        log.info("Restored state from %s (%s door(s))", state_path, len(unifi.doors))
    else:
        save_state(unifi, state_path)
        log.info("Seeded demo state (%s door(s))", len(unifi.doors))

    cert_path, key_path = ensure_cert(data_dir, san)
    httpd = _QuietHTTPSServer((host, port), _Handler)
    httpd.unifi = unifi
    httpd.state_path = state_path
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(cert_path, key_path)
    httpd.socket = ctx.wrap_socket(httpd.socket, server_side=True)
    log.info("Fake UniFi Access listening on https://%s:%s", host, port)
    return httpd


def _san_from_env() -> list[str]:
    raw = os.environ.get("FAKE_UNIFI_SAN", "localhost,127.0.0.1,fake-unifi-access")
    return [part.strip() for part in raw.split(",") if part.strip()]


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    parser = argparse.ArgumentParser(description="Fake UniFi Access developer API (HTTPS)")
    parser.add_argument("--host", default=os.environ.get("FAKE_UNIFI_HOST", "0.0.0.0"))
    parser.add_argument("--port", type=int, default=int(os.environ.get("FAKE_UNIFI_PORT", DEFAULT_PORT)))
    parser.add_argument("--data", default=os.environ.get("FAKE_UNIFI_DATA", "/data"))
    parser.add_argument("--token", default=os.environ.get("FAKE_UNIFI_TOKEN", DEFAULT_TOKEN))
    parser.add_argument("--san", default=None, help="Comma-separated DNS names and IPs for the certificate")
    args = parser.parse_args(argv)
    san = [p.strip() for p in args.san.split(",")] if args.san else _san_from_env()
    httpd = serve(args.host, args.port, Path(args.data), args.token, san)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        log.info("Stopped")
    finally:
        httpd.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
