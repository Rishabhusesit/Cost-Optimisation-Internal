"""CloudTrail lookup — provenance rung 8.

Deliberately near the bottom of the ladder, and deliberately narrow.

CloudTrail Event history is always on and free in every account, but it holds
only 90 days of management events, and `LookupEvents` is throttled to 2 requests
per second per account per region with 50 results per page. That combination
fails exactly where attribution matters most: the resources most likely to be
unowned are the ones nobody has touched in years, and their creation events
expired long ago.

So we never bulk-scan. We query only for resources that

  1. failed every cheaper rung, and
  2. were first billed inside the lookup window

which is a small set, and which also keeps us far below the throttle. That
narrowness is the design, not a limitation we are working around: for the case
this *does* serve well — sandbox and dev accounts where people provision freely
— the events are recent and the coverage is complete.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

# CloudTrail event history retention. Not configurable — this is the service.
LOOKUP_WINDOW_DAYS = 90

# Documented quota: 2 requests/second, per account, per region.
MAX_REQUESTS_PER_SECOND = 2.0

# Creation-shaped events, best-effort across services.
_CREATE_PREFIXES = ("Create", "Run", "Launch", "Allocate", "Provision", "Start")


@dataclass(frozen=True)
class CreationEvent:
    resource_id: str
    event_name: str
    event_time: datetime
    principal: str | None
    principal_type: str | None
    source_ip: str | None = None

    @property
    def description(self) -> str:
        who = self.principal or "an unknown principal"
        return (
            f"{self.event_name} by {who} on "
            f"{self.event_time:%Y-%m-%d}"
        )


class _Throttle:
    """Simple spacing so we never trip the documented 2 TPS quota."""

    def __init__(self, per_second: float = MAX_REQUESTS_PER_SECOND):
        self._interval = 1.0 / per_second
        self._last = 0.0

    def wait(self) -> None:
        elapsed = time.monotonic() - self._last
        if elapsed < self._interval:
            time.sleep(self._interval - elapsed)
        self._last = time.monotonic()


def within_lookup_window(first_seen: datetime | None, *, now: datetime | None = None) -> bool:
    """Whether CloudTrail could still hold this resource's creation event."""
    if first_seen is None:
        return False
    now = now or datetime.now(timezone.utc)
    if first_seen.tzinfo is None:
        first_seen = first_seen.replace(tzinfo=timezone.utc)
    return (now - first_seen) <= timedelta(days=LOOKUP_WINDOW_DAYS)


def find_creator(
    client,
    resource_id: str,
    *,
    throttle: _Throttle | None = None,
) -> CreationEvent | None:
    """Look up who created one resource. One targeted call, never a scan."""
    throttle = throttle or _Throttle()
    throttle.wait()

    try:
        response = client.lookup_events(
            LookupAttributes=[
                {"AttributeKey": "ResourceName", "AttributeValue": resource_id}
            ],
            MaxResults=50,
        )
    except Exception:
        # A missing permission or a throttle must degrade to "unknown", never
        # abort the run: this rung is a bonus, not a dependency.
        return None

    events = response.get("Events") or []
    creations = [e for e in events if _looks_like_creation(e.get("EventName", ""))]
    chosen = min(
        creations or events,
        key=lambda e: e.get("EventTime", datetime.max.replace(tzinfo=timezone.utc)),
        default=None,
    )
    if chosen is None:
        return None

    principal, principal_type = _principal(chosen)
    return CreationEvent(
        resource_id=resource_id,
        event_name=chosen.get("EventName", "unknown"),
        event_time=chosen.get("EventTime"),
        principal=principal,
        principal_type=principal_type,
    )


def _looks_like_creation(event_name: str) -> bool:
    return event_name.startswith(_CREATE_PREFIXES)


def _principal(event: dict) -> tuple[str | None, str | None]:
    """Pull a human-meaningful identity out of the event.

    `Username` is what the API surfaces directly; for assumed roles it is the
    session name, which is usually more useful than the role ARN because it
    often carries the person or pipeline that assumed it.
    """
    username = event.get("Username")

    identity_type = None
    raw = event.get("CloudTrailEvent")
    if isinstance(raw, str) and raw:
        import json

        try:
            identity = json.loads(raw).get("userIdentity") or {}
        except json.JSONDecodeError:
            identity = {}
        identity_type = identity.get("type")
        username = username or identity.get("arn") or identity.get("userName")

    return username or None, identity_type
