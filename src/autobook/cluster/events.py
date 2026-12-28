"""Split a time-ordered photo stream into events by time gaps and GPS jumps."""

from __future__ import annotations

import math
import re
import statistics
from datetime import datetime


def haversine_km(a: tuple[float, float], b: tuple[float, float]) -> float:
    lat1, lon1, lat2, lon2 = map(math.radians, (*a, *b))
    h = math.sin((lat2 - lat1) / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin((lon2 - lon1) / 2) ** 2
    return 2 * 6371.0 * math.asin(math.sqrt(min(1.0, h)))


def _ts(p: dict) -> float:
    return datetime.fromisoformat(p["taken"]).timestamp()


MIN_GAP_HOURS, GAP_FACTOR = 3.0, 4.0
TINY = 3  # photos: a smaller event joins the closer neighbour, if that is within a day
DAY_S = 24 * 3600


def gap_limit(times: list[float], min_gap_hours: float = MIN_GAP_HOURS, gap_factor: float = GAP_FACTOR) -> float:
    """Seconds without a photo after which a new event begins."""
    gaps = [b - a for a, b in zip(times, times[1:])]
    return max(min_gap_hours * 3600, gap_factor * (statistics.median(gaps) if gaps else 0.0))


def split_events(photos: list[dict], *, min_gap_hours: float = MIN_GAP_HOURS, gap_factor: float = GAP_FACTOR,
                 jump_km: float = 30.0, jump_min_gap_minutes: float = 30.0,
                 min_event_size: int = TINY) -> list[list[dict]]:
    """Return lists of photos (time-ordered), one list per event.

    A new event starts when the gap to the previous photo exceeds
    max(min_gap_hours, gap_factor * median gap), or when the position jumps more
    than jump_km and at least jump_min_gap_minutes passed (so one long drive with
    photos along the way is not cut into pieces).
    """
    photos = sorted(photos, key=lambda p: (p["taken"], p["id"]))
    if not photos:
        return []
    times = [_ts(p) for p in photos]
    threshold = gap_limit(times, min_gap_hours, gap_factor)

    events: list[list[dict]] = [[photos[0]]]
    last_pos = (photos[0]["lat"], photos[0]["lon"]) if photos[0].get("lat") is not None else None
    for i in range(1, len(photos)):
        p = photos[i]
        gap = times[i] - times[i - 1]
        pos = (p["lat"], p["lon"]) if p.get("lat") is not None else None
        jump = (pos is not None and last_pos is not None and haversine_km(pos, last_pos) > jump_km
                and gap >= jump_min_gap_minutes * 60)
        if gap > threshold or jump:
            events.append([])
        events[-1].append(p)
        if pos is not None:
            last_pos = pos

    # merge tiny events into the closer neighbour (in time), if it is within a day
    changed = True
    while changed and len(events) > 1:
        changed = False
        for i, ev in enumerate(events):
            if len(ev) >= min_event_size:
                continue
            before = _ts(ev[0]) - _ts(events[i - 1][-1]) if i > 0 else math.inf
            after = _ts(events[i + 1][0]) - _ts(ev[-1]) if i + 1 < len(events) else math.inf
            if min(before, after) > DAY_S:
                continue
            if before <= after:
                events[i - 1].extend(ev)
            else:
                events[i + 1][:0] = ev
            del events[i]
            changed = True
            break
    return events


def describe_events(groups: list[list[dict]]) -> list[dict]:
    """Event records: id, idx, start, end, n, median GPS, photo ids, days."""
    out = []
    for i, ev in enumerate(groups):
        gps = [(p["lat"], p["lon"]) for p in ev if p.get("lat") is not None]
        lat = statistics.median(g[0] for g in gps) if gps else None
        lon = statistics.median(g[1] for g in gps) if gps else None
        days = sorted({p["taken"][:10] for p in ev})
        out.append({
            "id": f"ev_{i + 1:02d}",
            "idx": i,
            "start": ev[0]["taken"],
            "end": ev[-1]["taken"],
            "n": len(ev),
            "lat": lat,
            "lon": lon,
            "data": {"photo_ids": [p["id"] for p in ev], "days": days,
                     "gps_share": round(len(gps) / len(ev), 2),
                     "track": [[round(a, 5), round(b, 5)] for a, b in gps[:: max(1, len(gps) // 50)]]},
        })
    return out


def extend_events(photos: list[dict], known: list[dict], new: set[str]) -> list[dict]:
    """The event records after the photos `new` came in. The known events keep their ids, so chapters and wishes
    go on meaning the same ones: a new photo joins the event it was taken in or right before or after, and only
    photos from other times make new events. Places of new events are not named here."""
    photos = sorted(photos, key=lambda p: (p["taken"], p["id"]))
    records = {e["id"]: e for e in known}
    times, n = [_ts(p) for p in photos], len(photos)
    limit = gap_limit(times)
    gap = lambda k: times[k] - times[k - 1] if 0 < k < n else math.inf  # noqa: E731 - before photo k
    home: list = [p["event_id"] if p["id"] not in new and p.get("event_id") in records else None for p in photos]
    fresh: list[range] = []  # new events, as positions in photos; until they get an id, the position stands for it
    i = 0
    while i < n:
        if home[i] is not None:
            i += 1
            continue
        j = i  # photos i to j - 1 are new, between two known ones (or at an end)
        while j < n and home[j] is None:
            j += 1
        before, after = home[i - 1] if i else None, home[j] if j < n else None
        if before is not None and before == after:
            home[i:j] = [before] * (j - i)
        else:
            cuts = [k for k in range(i, j + 1) if gap(k) > limit] or [max(range(i, j + 1), key=gap)]
            home[i:cuts[0]] = [before] * (cuts[0] - i)
            home[cuts[-1]:j] = [after] * (j - cuts[-1])
            for a, b in zip(cuts, cuts[1:]):
                for ev in split_events(photos[a:b]):
                    fresh.append(range(a, a + len(ev)))
                    home[a:a + len(ev)] = [a] * len(ev)
                    a += len(ev)
        i = j
    for ev in fresh:
        before, after = gap(ev.start), gap(ev.stop)
        if len(ev) < TINY and min(before, after) <= DAY_S:
            home[ev.start:ev.stop] = [home[ev.start - 1] if before <= after else home[ev.stop]] * len(ev)
    number = max((int(m.group(1)) for e in records if (m := re.match(r"ev_(\d+)$", e))), default=0)
    ids: dict = {}
    for h in home:
        if h not in records and h not in ids:
            ids[h] = f"ev_{number + len(ids) + 1:02d}"
    home = [ids.get(h, h) for h in home]
    groups: dict[str, list[dict]] = {}
    for p, h in zip(photos, home):
        groups.setdefault(h, []).append(p)
    out = describe_events(list(groups.values()))
    for e, eid in zip(out, groups):
        e["id"] = eid
        old = records.get(eid) or {}
        if old.get("place") and not old["data"].get("place_inferred"):
            e.update(place=old["place"], country=old.get("country"))
            e["data"].update({k: v for k, v in old["data"].items() if k == "admin1"})
    return out
