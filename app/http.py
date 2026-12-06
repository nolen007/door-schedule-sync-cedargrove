"""One place that builds outbound httpx clients, so tests can route every
request (UniFi controller, ICS feeds, Google) to fakes with
`set_transport(httpx.MockTransport(handler))`."""

import httpx

_transport: httpx.BaseTransport | None = None

USER_AGENT = "door-schedule-sync"


def set_transport(transport: httpx.BaseTransport | None) -> None:
    global _transport
    _transport = transport


def make_client(**kwargs) -> httpx.Client:
    kwargs.setdefault("timeout", 20.0)
    headers = dict(kwargs.pop("headers", {}) or {})
    headers.setdefault("User-Agent", USER_AGENT)
    if _transport is not None:
        kwargs.pop("verify", None)
        kwargs["transport"] = _transport
    return httpx.Client(headers=headers, **kwargs)
