"""Home Assistant API client - fetches state and history for Grid Power entity."""

from datetime import datetime, timedelta, timezone
from typing import Any

import httpx

from app.config import settings


def _headers() -> dict[str, str]:
    return {
        "Authorization": f"Bearer {settings.ha_token}",
        "Content-Type": "application/json",
    }


MAX_HISTORY_HOURS = 168  # keep in sync with the largest option in main.py's `hours` whitelist


def get_current_state() -> dict[str, Any]:
    """Fetch current state of the grid entity from Home Assistant."""
    url = f"{settings.ha_base_url.rstrip('/')}/api/states/{settings.grid_entity_id}"
    with httpx.Client(timeout=10.0) as client:
        resp = client.get(url, headers=_headers())
        resp.raise_for_status()
        return resp.json()


def _fetch_history_period(start: datetime, end: datetime, entity_id: str | None = None) -> list[dict[str, Any]]:
    """Fetch raw state-change history for an entity (default: the grid one) between start and end (both tz-aware)."""
    url = f"{settings.ha_base_url.rstrip('/')}/api/history/period/{start.isoformat()}"
    params = {
        "filter_entity_id": entity_id or settings.grid_entity_id,
        "minimal_response": "true",
        "end_time": end.isoformat(),
        "no_attributes": "true",
    }
    with httpx.Client(timeout=15.0) as client:
        resp = client.get(url, headers=_headers(), params=params)
        resp.raise_for_status()
        data = resp.json()
    # API returns list of lists (one list per entity); we have one entity
    if not data or not data[0]:
        return []
    return data[0]


def get_history(start: datetime, end: datetime) -> list[dict[str, Any]]:
    """Fetch state history for the grid entity between start and end (both tz-aware)."""
    # We do NOT filter the result by start_ts because HA returns the "initial state"
    # as the first element, with its timestamp clamped to start_ts. We need this!
    return _fetch_history_period(start, end)


def _parse_ts(iso_str: str) -> float:
    try:
        return datetime.fromisoformat(iso_str.replace("Z", "+00:00")).timestamp()
    except Exception:
        return 0.0


KNOWN_STATES = ("on", "off")


def get_last_change() -> dict[str, Any] | None:
    """Get the most recent real on/off change and the period before it.

    'unavailable'/'unknown' readings are ignored, so off -> unavailable -> off is one continuous
    'off' period (same rule as the history chart). HA's own last_changed resets on every such
    blip, so it's only used as a fallback.
    """
    state = get_current_state()
    last_changed = state.get("last_changed") or state.get("last_updated")
    if not last_changed:
        return None

    result = {
        "state": state.get("state", "unknown"),
        "last_changed": last_changed,
        "friendly_name": state.get("attributes", {}).get("friendly_name"),
    }

    # Look back twice the longest chart range (MAX_HISTORY_HOURS), so the previous period is
    # still found when the current one has lasted up to that long.
    try:
        end = datetime.now(timezone.utc)
        history_list = _fetch_history_period(end - timedelta(hours=2 * MAX_HISTORY_HOURS), end)
        items = [(h.get("state"), h.get("last_changed") or h.get("last_updated")) for h in history_list]
        # The current state may be newer than the history snapshot
        if not items or _parse_ts(last_changed) > _parse_ts(items[-1][1] or ""):
            items.append((state.get("state"), last_changed))

        # Collapse into runs of consecutive known states: [(state, run start)]
        runs: list[tuple[str, str]] = []
        for item_state, ts in items:
            if item_state not in KNOWN_STATES or not ts:
                continue
            if not runs or runs[-1][0] != item_state:
                runs.append((item_state, ts))

        if runs:
            result["state"], result["last_changed"] = runs[-1]
        if len(runs) >= 2:
            prev_state, prev_ts = runs[-2]
            result["previous_state"] = prev_state
            result["previous_duration_sec"] = _parse_ts(runs[-1][1]) - _parse_ts(prev_ts)
    except Exception:
        # Fall back to HA's raw current state; the previous period is optional
        pass

    return result


# DTEK Monitor's sensors for one address, as suffixes of the configured "_outage_status" entity
ADDRESS_STATUS_SUFFIX = "_outage_status"
ADDRESS_SENSORS = ("outage_status", "outage_description", "outage_start", "outage_end", "dtek_connection")


def get_outage_calendar(start: datetime, end: datetime) -> dict[str, Any] | None:
    """DTEK Monitor's planned outage calendar for the address (calendar.dtek_krem_<id>_outage_schedule,
    derived from the configured status sensor): {"attributes": …, "events": [...]} for start..end.
    None if not configured or the calendar doesn't exist."""
    entity_id = settings.address_entity_id
    if not entity_id:
        return None
    calendar = "calendar." + entity_id.removeprefix("sensor.").removesuffix(ADDRESS_STATUS_SUFFIX) + "_outage_schedule"
    base_url = settings.ha_base_url.rstrip("/")
    with httpx.Client(timeout=10.0) as client:
        resp = client.get(f"{base_url}/api/states/{calendar}", headers=_headers())
        if resp.status_code == 404:
            return None
        resp.raise_for_status()
        attributes = resp.json().get("attributes") or {}
        resp = client.get(
            f"{base_url}/api/calendars/{calendar}",
            headers=_headers(),
            params={"start": start.isoformat(), "end": end.isoformat()},
        )
        resp.raise_for_status()
        return {"attributes": attributes, "events": resp.json()}


def get_address_status() -> dict[str, Any] | None:
    """What DTEK reports for the address (an emergency/planned/stabilization outage, or "ok"),
    from the DTEK Monitor integration. None if not configured."""
    entity_id = settings.address_entity_id
    if not entity_id:
        return None
    base = entity_id.removesuffix(ADDRESS_STATUS_SUFFIX)
    states: dict[str, dict[str, Any]] = {}
    with httpx.Client(timeout=10.0) as client:
        for name in ADDRESS_SENSORS:
            resp = client.get(f"{settings.ha_base_url.rstrip('/')}/api/states/{base}_{name}", headers=_headers())
            if resp.status_code == 404:
                continue
            resp.raise_for_status()
            states[name] = resp.json()

    def value(name: str) -> str | None:
        state = states.get(name, {}).get("state")
        return None if state in (None, "unknown", "unavailable", "") else state

    connection = states.get("dtek_connection", {})
    return {
        # ok / emergency / planned / stabilization; None = unknown (e.g. DTEK unreachable)
        "status": value("outage_status"),
        # DTEK's own wording, e.g. "Екстренні відключення"
        "description": value("outage_description"),
        "start": value("outage_start"),
        # Estimated restoration
        "end": value("outage_end"),
        # Whether its last request to DTEK went through: otherwise "ok" may just be stale
        "connected": value("dtek_connection") == "ok",
        "checked_at": connection.get("attributes", {}).get("last_verified_at"),
    }

