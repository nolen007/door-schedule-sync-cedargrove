"""Fake UniFi Access developer API + fake calendar endpoints, served via
httpx.MockTransport (every outbound request goes through app.http).

The fake follows the UniFi Access API reference on its own terms, not the
client's: if the client sends something the reference doesn't allow, the
fake rejects it the way a controller would.

  * Doors (7.7, 7.8): GET /doors, GET /doors/:id. door_lock_relay_status is
    derived from the door's unlock schedule (assigned by tests, like an
    admin does in the UniFi Access app) and the fake clock.
  * Schedules (5.13-5.17): GET list, GET one (with "weekly",
    holiday_group_id, holiday_schedule, is_default), POST create, PUT update
    (name / week_schedule / holiday_group_id / holiday_schedule, each
    optional; omitted ones are kept).
  * Access policies (5.1-5.5): GET list (read-only here).

Anything else (policy writes, users, lock rules...) answers CODE_NOT_EXISTS
and is recorded in `calls`, so tests can assert the app never sent it.
"""

import copy
import json
import re
import time
from datetime import datetime
from zoneinfo import ZoneInfo

import httpx

GOOD_TOKEN = "good-token"
UNIFI_HOST = "unifi.test"
UNIFI_URL = f"https://{UNIFI_HOST}:12445"

FRONT = "a1b2c3d4-0000-4000-8000-000000000001"
GYM = "a1b2c3d4-0000-4000-8000-000000000002"
HALL = "a1b2c3d4-0000-4000-8000-000000000003"

PARAMS_INVALID = "CODE_PARAMS_INVALID"
DAYS = ["sunday", "monday", "tuesday", "wednesday", "thursday", "friday", "saturday"]
NO_HOLIDAYS = "hg-no-holidays"
TIME_RE = re.compile(r"^([01]\d|2[0-3]):[0-5]\d:[0-5]\d$")


def _ok(data):
    return httpx.Response(200, json={"code": "SUCCESS", "msg": "success", "data": data})


def _err(status, code, msg):
    return httpx.Response(status, json={"code": code, "msg": msg, "data": None})


class FakeUnifi:
    def __init__(self, token: str = GOOD_TOKEN):
        self.token = token
        self.doors = [
            {"id": FRONT, "name": "Front Entrance", "full_name": "Main - 1F - Front Entrance", "is_bind_hub": True},
            {"id": GYM, "name": "Gym Side", "full_name": "Main - 1F - Gym Side", "is_bind_hub": True},
        ]
        self.schedules: dict[str, dict] = {}
        self.add_schedule("sched-always", "Always Access", {d: [{"start_time": "00:00:00", "end_time": "23:59:59"}]
                                                             for d in DAYS}, is_default=True)
        self.add_schedule("sched-existing", "Office Hours",
                          {"monday": [{"start_time": "08:00:00", "end_time": "16:00:00"}]})
        self.add_schedule("sched-front-unlock", "Front-Door-Dynamic", {})
        self.add_schedule("sched-gym-unlock", "Gym-Door-Dynamic", {})
        self.add_schedule("sched-staff", "Staff Hours",
                          {"tuesday": [{"start_time": "07:00:00", "end_time": "19:00:00"}]})
        self.policies = [
            {"id": "pol-admin", "name": "Default Admin Policy", "schedule_id": "sched-always", "resources": []},
            {"id": "pol-staff", "name": "Staff", "schedule_id": "sched-staff", "resources": []},
        ]
        # door id -> schedule id: the door's Unlock Schedule as set in the
        # UniFi Access app (the API can't set it; tests do).
        self.door_unlock_schedule: dict[str, str] = {}
        self.tz = ZoneInfo("America/Chicago")
        self.clock = time.time  # tests replace this
        self.calls: list[tuple[str, str, dict | None]] = []
        self.down = False
        self._seq = 0
        # Failure knobs.
        self.fail_schedule_put: set[str] = set()
        self.ignore_schedule_put = False      # accept the PUT but change nothing
        self.store_end_as_59 = False          # store end times as HH:MM:59, like UniFi's own app

    # -- helpers for tests -------------------------------------------------
    def puts(self, path_part=""):
        return [c for c in self.calls if c[0] == "PUT" and path_part in c[1]]

    def writes(self, path_part=""):
        return [c for c in self.calls if c[0] in ("PUT", "POST", "DELETE", "PATCH") and path_part in c[1]]

    def add_schedule(self, sid, name, weekly=None, is_default=False):
        self.schedules[sid] = {
            "id": sid, "name": name, "type": "access", "is_default": is_default,
            "weekly": {d: copy.deepcopy((weekly or {}).get(d, [])) for d in DAYS},
            "holiday_group_id": NO_HOLIDAYS,
            "holiday_group": {"id": NO_HOLIDAYS, "name": "No Holidays", "is_default": True, "holidays": []},
            "holiday_schedule": [],
        }

    def weekly(self, sid) -> dict:
        return copy.deepcopy(self.schedules[sid]["weekly"])

    def unlocked(self, door_id, at: float | None = None) -> bool:
        sid = self.door_unlock_schedule.get(door_id)
        if not sid or sid not in self.schedules:
            return False
        local = datetime.fromtimestamp(self.clock() if at is None else at, self.tz)
        day = DAYS[local.isoweekday() % 7]
        hms = local.strftime("%H:%M:%S")
        return any(s["start_time"] <= hms <= s["end_time"] for s in self.schedules[sid]["weekly"][day])

    def _door(self, door_id):
        for d in self.doors:
            if d["id"] == door_id:
                out = copy.deepcopy(d)
                out["door_lock_relay_status"] = "unlock" if self.unlocked(door_id) else "lock"
                out.setdefault("door_position_status", "none")
                return out
        return None

    def _check_week(self, week):
        if not isinstance(week, dict) or set(week) - set(DAYS):
            return "week_schedule must be an object keyed by sunday..saturday"
        for day, slots in week.items():
            if not isinstance(slots, list):
                return f"week_schedule.{day} must be an array"
            for slot in slots:
                if not isinstance(slot, dict) or set(slot) != {"start_time", "end_time"}:
                    return f"week_schedule.{day}[] needs start_time and end_time"
                if not (TIME_RE.match(str(slot["start_time"])) and TIME_RE.match(str(slot["end_time"]))):
                    return f"week_schedule.{day}[]: bad time"
                if slot["end_time"] <= slot["start_time"]:
                    return f"week_schedule.{day}[]: end must be after start"
        return None

    def _store_week(self, week):
        out = {}
        for d in DAYS:
            slots = copy.deepcopy(week.get(d, []))
            if self.store_end_as_59:
                for slot in slots:
                    slot["end_time"] = slot["end_time"][:6] + "59"
            out[d] = slots
        return out

    # -- request handling ----------------------------------------------------
    def handle(self, request: httpx.Request) -> httpx.Response:
        if self.down:
            raise httpx.ConnectError("connection refused", request=request)
        body = json.loads(request.content) if request.content else None
        path = request.url.path
        self.calls.append((request.method, path, body))
        if request.headers.get("authorization") != f"Bearer {self.token}":
            return _err(401, "CODE_UNAUTHORIZED", "unauthorized")
        prefix = "/api/v1/developer"
        if not path.startswith(prefix):
            return httpx.Response(404, text="Not Found")
        p = path[len(prefix):]
        m = request.method

        if p == "/doors" and m == "GET":
            return _ok([self._door(d["id"]) for d in self.doors])
        mm = re.fullmatch(r"/doors/([^/]+)", p)
        if mm and m == "GET":
            door = self._door(mm.group(1))
            if door is None:
                return _err(404, "CODE_RESOURCE_NOT_FOUND", "door not found")
            return _ok(door)

        if p == "/access_policies" and m == "GET":
            return _ok(copy.deepcopy(self.policies))

        if p == "/access_policies/schedules":
            if m == "GET":
                return _ok([{k: s[k] for k in ("id", "name", "type", "is_default")} for s in self.schedules.values()])
            if m == "POST":
                if not isinstance(body, dict) or not body.get("name") or "week_schedule" not in body:
                    return _err(400, PARAMS_INVALID, "name and week_schedule are required")
                if set(body) - {"name", "week_schedule", "holiday_group_id", "holiday_schedule"}:
                    return _err(400, PARAMS_INVALID, "unknown field")
                if any(s["name"] == body["name"] for s in self.schedules.values()):
                    return _err(400, "CODE_ACCESS_POLICY_SCHEDULE_NAME_EXIST", "name exists")
                problem = self._check_week(body["week_schedule"])
                if problem:
                    return _err(400, PARAMS_INVALID, problem)
                self._seq += 1
                sid = f"c0ffee00-5c4e-4000-8000-{self._seq:012d}"
                self.add_schedule(sid, body["name"])
                self.schedules[sid]["weekly"] = self._store_week(body["week_schedule"])
                return _ok({"id": sid, "name": body["name"]})
        mm = re.fullmatch(r"/access_policies/schedules/([^/]+)", p)
        if mm:
            sid = mm.group(1)
            if sid not in self.schedules:
                return _err(404, "CODE_ACCESS_POLICY_SCHEDULE_NOT_FOUND", "schedule not found")
            if m == "GET":
                return _ok(copy.deepcopy(self.schedules[sid]))
            if m == "PUT":
                if sid in self.fail_schedule_put:
                    return _err(500, "CODE_SYSTEM_ERROR", "boom")
                if not isinstance(body, dict) or set(body) - {"name", "week_schedule", "holiday_group_id",
                                                               "holiday_schedule"}:
                    return _err(400, PARAMS_INVALID, "unknown field")
                if "week_schedule" in body:
                    problem = self._check_week(body["week_schedule"])
                    if problem:
                        return _err(400, PARAMS_INVALID, problem)
                if "name" in body and any(s["name"] == body["name"] and s["id"] != sid
                                          for s in self.schedules.values()):
                    return _err(400, "CODE_ACCESS_POLICY_SCHEDULE_NAME_EXIST", "name exists")
                if self.ignore_schedule_put:
                    return _ok({})
                sched = self.schedules[sid]
                if "name" in body:
                    sched["name"] = body["name"]
                if "week_schedule" in body:
                    sched["weekly"] = self._store_week(body["week_schedule"])
                if "holiday_group_id" in body:
                    sched["holiday_group_id"] = body["holiday_group_id"]
                if "holiday_schedule" in body:
                    sched["holiday_schedule"] = copy.deepcopy(body["holiday_schedule"])
                return _ok({})
        return _err(404, "CODE_NOT_EXISTS", "no such endpoint")


class FakeWeb:
    """Routes requests: UniFi host -> FakeUnifi, anything else -> a dict of
    canned responses keyed by URL (without query string)."""

    def __init__(self, unifi: FakeUnifi):
        self.unifi = unifi
        self.routes: dict[str, object] = {}
        self.requests: list[httpx.Request] = []

    def add(self, url: str, body, status: int = 200, content_type: str = "text/calendar", headers=None):
        """body: str/bytes (served fresh on every request) or a
        callable(request) -> httpx.Response."""
        if callable(body):
            self.routes[url] = body
        else:
            data = body.encode() if isinstance(body, str) else body
            hdrs = {"Content-Type": content_type, **(headers or {})}
            self.routes[url] = lambda _req: httpx.Response(status, content=data, headers=hdrs)

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if request.url.host == UNIFI_HOST:
            return self.unifi.handle(request)
        key = str(request.url.copy_with(query=None))
        resp = self.routes.get(key)
        if resp is None:
            raise httpx.ConnectError(f"no route to {key}", request=request)
        return resp(request)
