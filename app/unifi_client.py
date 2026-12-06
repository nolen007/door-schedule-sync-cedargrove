"""Client for the UniFi Access developer API (https://<controller>:12445).

Mechanism (the same as the original door-schedule-sync on main): each
managed door's *unlock schedule* is an ordinary UniFi Access schedule
object, chosen by the admin and set as the door's Unlock Schedule in the
UniFi Access app. This app rewrites that schedule's weekly grid. The
controller then unlocks and locks the door by itself.

Endpoints used:

  GET  /api/v1/developer/doors                        list doors
  GET  /api/v1/developer/access_policies/schedules    list schedules
  GET  /api/v1/developer/access_policies/schedules/:id   read one (read-back)
  PUT  /api/v1/developer/access_policies/schedules/:id   {"name", "week_schedule"}
  POST /api/v1/developer/access_policies/schedules    {"name", "week_schedule"} (optional "create new")
  GET  /api/v1/developer/access_policies              read-only: refuse any schedule a policy uses

Badge access is never touched: nothing writes access policies, users,
credentials, holiday groups or door settings. `_request` enforces it: the
only writes it lets through are a schedule PUT to an ID the caller has
explicitly allowed (a managed door's unlock schedule) and a schedule POST,
each with exactly the keys "name" and "week_schedule".

Every response is an envelope {"code": "SUCCESS", "msg": ..., "data": ...};
a non-SUCCESS code is treated as an error even with HTTP 200.
"""


import re
from dataclasses import dataclass
from urllib.parse import urlsplit

import httpx

from . import crypto, http, tls
from .planner import DOW_FIELDS

API = "/api/v1/developer"
NOT_FOUND_CODES = {
    "CODE_ACCESS_POLICY_SCHEDULE_NOT_FOUND",
    "CODE_NOT_EXISTS",
    "CODE_RESOURCE_NOT_FOUND",
    "CODE_NOT_FOUND",
}
NAME_EXISTS_CODES = {"CODE_ACCESS_POLICY_SCHEDULE_NAME_EXIST"}
AUTH_CODES = {"CODE_AUTH_FAILED", "CODE_ACCESS_TOKEN_INVALID", "CODE_UNAUTHORIZED", "CODE_OPERATION_FORBIDDEN"}

# UniFi IDs are UUIDs; test fixtures use short slugs. Either way only
# letters, digits and dashes may go into a URL path.
_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9-]{0,63}$")


class UnifiError(Exception):
    """kind: connect | tls | auth | not_found | http404 | conflict | api | config

    not_found: the controller said so with a recognised code.
    http404:   HTTP 404 without a recognised code (unconfirmed).
    conflict:  e.g. a schedule with that name already exists."""

    def __init__(self, kind: str, message: str, status: int | None = None):
        self.kind = kind
        self.status = status
        super().__init__(message)


def valid_id(value) -> bool:
    return isinstance(value, str) and bool(_ID_RE.fullmatch(value))


def check_id(value, what: str = "ID") -> str:
    if not valid_id(value):
        raise UnifiError("config", f"Invalid UniFi {what}.")
    return value


_SCHEDULE_PATH = re.compile(r"^/access_policies/schedules/([A-Za-z0-9][A-Za-z0-9-]{0,63})$")
_SCHEDULE_KEYS = {"name", "week_schedule"}


def _valid_week(week) -> bool:
    if not isinstance(week, dict) or set(week) != set(DOW_FIELDS):
        return False
    for slots in week.values():
        if not isinstance(slots, list):
            return False
        for slot in slots:
            if not (isinstance(slot, dict) and set(slot) == {"start_time", "end_time"}
                    and all(isinstance(v, str) and re.fullmatch(r"\d\d:\d\d:\d\d", v) for v in slot.values())):
                return False
    return True


def check_write_allowed(method: str, path: str, body, writable_ids=frozenset()) -> None:
    """The only writes this app may send: a door unlock schedule's weekly
    grid (PUT, to an ID in `writable_ids`) or a new schedule (POST). Bodies
    must be exactly {"name", "week_schedule"} -- no holiday fields, no
    policy fields. Anything else is a bug and is refused before it reaches
    the controller."""
    ok = isinstance(body, dict) and set(body) == _SCHEDULE_KEYS and isinstance(body.get("name"), str) \
        and body["name"].strip() != "" and _valid_week(body.get("week_schedule"))
    if ok and method == "PUT":
        m = _SCHEDULE_PATH.fullmatch(path)
        ok = bool(m) and m.group(1) in writable_ids
    elif ok and method == "POST":
        ok = path == "/access_policies/schedules"
    else:
        ok = False
    if not ok:
        raise UnifiError("config", f"Refused to send {method} {path}: this app only writes the weekly grid of a "
                                   "managed door's unlock schedule.")


@dataclass
class UnifiConfig:
    base_url: str
    token: str
    tls_mode: str = "pin"
    cert_sha256: str | None = None
    ca_pem: str | None = None

    @classmethod
    def from_settings(cls, s) -> "UnifiConfig":
        if not s.unifi_base_url or not s.unifi_api_token_enc:
            raise UnifiError("config", "UniFi Access is not configured yet (Settings > UniFi Access).")
        try:
            token = crypto.decrypt(s.unifi_api_token_enc)
        except crypto.SecretUnreadable as exc:
            raise UnifiError("config", str(exc)) from exc
        return cls(
            base_url=s.unifi_base_url,
            token=token,
            tls_mode=s.unifi_tls_mode or "pin",
            cert_sha256=s.unifi_cert_sha256,
            ca_pem=s.unifi_ca_pem,
        )


def normalize_base_url(url: str) -> str:
    url = (url or "").strip()
    if url and "://" not in url:
        url = "https://" + url
    parts = urlsplit(url)
    if (parts.scheme != "https" or not parts.hostname or parts.username is not None
            or parts.path not in ("", "/") or "?" in url or "#" in url
            or any(c.isspace() or ord(c) < 32 for c in url) or "\\" in url):
        raise ValueError("Enter an HTTPS controller origin with only a host and optional port.")
    host = parts.hostname
    if ":" in host:
        host = f"[{host}]"
    port = parts.port if parts.port is not None else 12445
    if not port:
        raise ValueError("Enter a valid controller port.")
    return f"https://{host}:{port}"


class UnifiClient:
    def __init__(self, cfg: UnifiConfig, timeout: float = 20.0):
        try:
            self.base_url = normalize_base_url(cfg.base_url)
            verify = tls.context_for(cfg.tls_mode, cfg.cert_sha256, cfg.ca_pem)
        except (ValueError, OSError) as exc:
            raise UnifiError("config", str(exc)) from exc
        # Schedule IDs this client may PUT to (managed doors' unlock
        # schedules); see allow_schedule_writes().
        self.writable_schedule_ids: set[str] = set()
        self._client = http.make_client(
            base_url=self.base_url,
            verify=verify,
            timeout=timeout,
            headers={"Authorization": f"Bearer {cfg.token}", "Accept": "application/json"},
        )

    @classmethod
    def from_settings(cls, s, timeout: float = 20.0) -> "UnifiClient":
        return cls(UnifiConfig.from_settings(s), timeout=timeout)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def close(self):
        self._client.close()

    def allow_schedule_writes(self, *schedule_ids: str) -> None:
        for sid in schedule_ids:
            self.writable_schedule_ids.add(check_id(sid, "schedule ID"))

    # --- plumbing -----------------------------------------------------

    def _request(self, method: str, path: str, json: dict | None = None):
        if method != "GET":
            check_write_allowed(method, path, json, self.writable_schedule_ids)
        try:
            r = self._client.request(method, f"{API}{path}", json=json)
        except httpx.HTTPError as exc:
            pin = tls.find_pin_error(exc)
            if pin is not None:
                raise UnifiError("tls", str(pin)) from exc
            if isinstance(exc, httpx.ConnectError) and "CERTIFICATE_VERIFY_FAILED" in str(exc):
                raise UnifiError(
                    "tls",
                    "The controller's certificate could not be verified. UniFi controllers use a "
                    "self-signed certificate by default -- use 'Trust this certificate' (pinning) "
                    f"instead of normal verification. Details: {exc}",
                ) from exc
            if isinstance(exc, httpx.TimeoutException):
                raise UnifiError("connect", f"Timed out talking to {self.base_url}.") from exc
            raise UnifiError(
                "connect",
                f"Could not connect to {self.base_url}: {exc}. Check the address, that the "
                "controller is reachable from this server, and that port 12445 is open.",
            ) from exc

        body = None
        try:
            body = r.json()
        except ValueError:
            pass
        code = body.get("code") if isinstance(body, dict) else None
        msg = (body.get("msg") if isinstance(body, dict) else None) or r.text[:200]

        if r.status_code in (401, 403) or code in AUTH_CODES:
            raise UnifiError(
                "auth",
                f"The controller rejected the API token ({r.status_code} {code or ''}: {msg}). Create a "
                "token in UniFi Access > Settings > General > Advanced > API Token with the view:space, "
                "view:policy and edit:policy permissions.",
                r.status_code,
            )
        if code in NOT_FOUND_CODES:
            raise UnifiError("not_found", f"Not found: {method} {API}{path} ({code}: {msg}).", r.status_code)
        if code in NAME_EXISTS_CODES:
            raise UnifiError("conflict", f"UniFi Access: {code}: {msg}", r.status_code)
        if r.status_code == 404:
            raise UnifiError("http404", f"HTTP 404 from {method} {API}{path} ({msg}).", r.status_code)
        if r.status_code >= 400:
            raise UnifiError("api", f"UniFi Access returned HTTP {r.status_code}: {code or ''} {msg}", r.status_code)
        if not isinstance(body, dict):
            raise UnifiError("api", f"Unexpected response from {path} (not JSON). Is this the Access API?")
        if code is not None and code != "SUCCESS":
            raise UnifiError("api", f"UniFi Access error {code}: {msg}", r.status_code)
        return body.get("data")

    # --- doors --------------------------------------------------------

    def list_doors(self) -> list[dict]:
        data = self._request("GET", "/doors") or []
        if not isinstance(data, list):
            raise UnifiError("api", "Unexpected door list from UniFi Access (not a list).")
        return [d for d in data if isinstance(d, dict)]

    # --- schedules ------------------------------------------------------

    def list_schedules(self) -> list[dict]:
        data = self._request("GET", "/access_policies/schedules")
        if not isinstance(data, list) or not all(isinstance(s, dict) and valid_id(s.get("id")) for s in data):
            raise UnifiError("api", "Unexpected schedule list from UniFi Access.")
        return data

    def get_schedule(self, schedule_id: str) -> dict:
        data = self._request("GET", f"/access_policies/schedules/{check_id(schedule_id, 'schedule ID')}")
        if not isinstance(data, dict) or data.get("id") != schedule_id:
            raise UnifiError("api", f"Unexpected response for schedule {schedule_id}.")
        return data

    @staticmethod
    def _schedule_payload(name: str, week: dict) -> dict:
        return {"name": name, "week_schedule": {d: [{"start_time": x["start_time"], "end_time": x["end_time"]}
                                                    for x in week.get(d, [])] for d in DOW_FIELDS}}

    def update_schedule(self, schedule_id: str, name: str, week: dict) -> None:
        """Replace a schedule's weekly grid (as main's update_schedule did:
        name + week_schedule; holiday settings are omitted, so they stay as
        they are)."""
        self._request("PUT", f"/access_policies/schedules/{check_id(schedule_id, 'schedule ID')}",
                      json=self._schedule_payload(name, week))

    def create_schedule(self, name: str, week: dict) -> str:
        data = self._request("POST", "/access_policies/schedules", json=self._schedule_payload(name, week))
        if not isinstance(data, dict) or not valid_id(data.get("id")):
            raise UnifiError("api", "UniFi Access created the schedule but returned no usable id.")
        return data["id"]

    # --- access policies (read-only) --------------------------------------

    def list_policies(self) -> list[dict]:
        data = self._request("GET", "/access_policies")
        if not isinstance(data, list) or not all(isinstance(p, dict) and valid_id(p.get("id")) for p in data):
            raise UnifiError("api", "Unexpected access-policy list from UniFi Access (not a list).")
        return data

    # --- doors ------------------------------------------------------------

    def get_door(self, door_id: str) -> dict:
        data = self._request("GET", f"/doors/{check_id(door_id, 'door ID')}")
        if not isinstance(data, dict):
            raise UnifiError("api", f"Unexpected response for door {door_id}.")
        return data


def normalize_week(week) -> dict[str, list[tuple[str, str]]]:
    """Comparable form of a weekly grid (as sent, or as read back)."""
    out = {}
    for day in DOW_FIELDS:
        slots = (week or {}).get(day) or []
        out[day] = sorted((str(s.get("start_time")), str(s.get("end_time"))) for s in slots if isinstance(s, dict))
    return out


# --- connection test used by the wizard and Settings --------------------


@dataclass
class ProbeResult:
    ok: bool
    message: str
    cert: tls.CertInfo | None = None
    door_count: int | None = None


def probe(
    base_url: str,
    token: str,
    tls_mode: str,
    ca_pem: str | None = None,
    cert_sha256: str | None = None,
) -> ProbeResult:
    """Try GET /doors with the token. In pin mode the connection is pinned
    to `cert_sha256`, which the admin must already have confirmed: this
    never fetches and trusts a certificate by itself."""
    cert = None
    if tls_mode == "pin" and not cert_sha256:
        return ProbeResult(False, "No confirmed certificate fingerprint to pin to.")
    try:
        client = UnifiClient(UnifiConfig(base_url, token, tls_mode, cert_sha256, ca_pem), timeout=10.0)
    except UnifiError as exc:
        return ProbeResult(False, str(exc), cert)
    try:
        doors = client.list_doors()
    except UnifiError as exc:
        if exc.kind in ("not_found", "http404"):
            msg = (
                "The controller answered, but /api/v1/developer/doors was not found (404). Make sure the "
                "URL points at the UniFi Access developer API (usually port 12445) and that UniFi Access "
                "is up to date."
            )
        else:
            msg = str(exc)
        return ProbeResult(False, msg, cert)
    finally:
        client.close()
    return ProbeResult(True, f"Connected. The controller reports {len(doors)} door(s).", cert, len(doors))
