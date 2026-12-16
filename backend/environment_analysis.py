"""Summarize recorded environmental alarm episodes for a selectable lookback."""
from datetime import datetime, timedelta, timezone

SHANGHAI = timezone(timedelta(hours=8), "Asia/Shanghai")
PERIODS = (
    ("凌晨", "00:00–06:00"),
    ("上午", "06:00–12:00"),
    ("下午", "12:00–18:00"),
    ("夜间", "18:00–24:00"),
)
BATCH_SIZE = 2000
DETAIL_SIZE = 20
CLOSED_AT = "CASE WHEN w.state='closed' THEN w.updated_at WHEN w.state IS NULL THEN a.resolved_at END"


def window(now, days, as_of=None):
    end = min(now, as_of) if as_of is not None else now
    return end - days * 86400, end


def episodes(connection, device_id, start, end):
    # Use the existing (device_id, opened_at) index and bound MySQL's materialized result.
    last_opened, last_id = start, ""
    while True:
        rows = connection.execute(f"""
            SELECT a.id,a.location,a.metric,a.opened_at,a.recovered_at,{CLOSED_AT} AS closed_at
            FROM environment_alarms a LEFT JOIN environment_alarm_workflows w ON w.alarm_id=a.id
            WHERE a.device_id=? AND a.opened_at>=? AND a.opened_at<=?
              AND (a.opened_at>? OR (a.opened_at=? AND a.id>?))
            ORDER BY a.opened_at,a.id LIMIT ?
        """, (device_id, start, end, last_opened, last_opened, last_id, BATCH_SIZE)).fetchall()
        if not rows:
            break
        yield from rows
        if len(rows) < BATCH_SIZE:
            break
        last_opened, last_id = rows[-1]["opened_at"], rows[-1]["id"]


def duration(alarm, end):
    recovered = alarm["recovered_at"]
    return max(0, min(end, recovered if recovered is not None else end) - alarm["opened_at"])


def summary(connection, mode, start, end):
    devices = connection.execute("SELECT id,name FROM environment_devices WHERE mode=?", (mode,)).fetchall()
    groups = []
    for device in devices:
        locations = {}
        for alarm in episodes(connection, device["id"], start, end):
            key = (alarm["location"], alarm["metric"])
            item = locations.get(key)
            if item is None:
                item = {
                    "device_id": device["id"], "device_name": device["name"], "location": alarm["location"],
                    "metric": alarm["metric"], "count": 0, "active_count": 0, "unresolved_count": 0,
                    "total_duration_seconds": 0, "longest_duration_seconds": 0,
                    "last_opened_at": alarm["opened_at"], "period_counts": [0] * len(PERIODS),
                }
                locations[key] = item
            seconds = duration(alarm, end)
            item["count"] += 1
            item["active_count"] += int(alarm["recovered_at"] is None or alarm["recovered_at"] > end)
            item["unresolved_count"] += int(alarm["closed_at"] is None or alarm["closed_at"] > end)
            item["total_duration_seconds"] += seconds
            item["longest_duration_seconds"] = max(item["longest_duration_seconds"], seconds)
            item["last_opened_at"] = alarm["opened_at"]
            period = datetime.fromtimestamp(alarm["opened_at"], SHANGHAI).hour // 6
            item["period_counts"][period] += 1
        groups.extend(locations.values())
    groups.sort(key=lambda item: (
        -item["count"], -item["total_duration_seconds"], -item["last_opened_at"],
        item["device_id"], item["location"], item["metric"],
    ))
    return {
        "start_at": start,
        "end_at": end,
        "periods": [{"label": name, "hours": hours} for name, hours in PERIODS],
        "total_count": sum(item["count"] for item in groups),
        "groups": groups,
    }


def details(connection, device_id, location, metric, start, end, offset):
    rows = connection.execute(f"""
        SELECT a.id,a.device_name,a.opened_at,a.recovered_at,a.resolved_at,a.reading,a.threshold_value,
               a.resolved_by,a.resolution,{CLOSED_AT} AS closed_at,
               CASE WHEN w.state IS NULL AND a.resolved_at IS NOT NULL THEN 1 ELSE 0 END AS legacy_processed
        FROM environment_alarms a LEFT JOIN environment_alarm_workflows w ON w.alarm_id=a.id
        WHERE a.device_id=? AND a.location=? AND a.metric=? AND a.opened_at>=? AND a.opened_at<=?
        ORDER BY a.opened_at DESC,a.id DESC LIMIT ? OFFSET ?
    """, (device_id, location, metric, start, end, DETAIL_SIZE + 1, offset)).fetchall()
    items = []
    for row in rows[:DETAIL_SIZE]:
        item = dict(row)
        item["duration_seconds"] = duration(row, end)
        if item["closed_at"] is not None and item["closed_at"] > end:
            item.update(closed_at=None, legacy_processed=0)
        if item["resolved_at"] is not None and item["resolved_at"] > end:
            item.update(resolved_at=None, resolved_by=None, resolution=None)
        if item["recovered_at"] is not None and item["recovered_at"] > end:
            item["recovered_at"] = None
        items.append(item)
    return {"items": items, "next_offset": offset + DETAIL_SIZE if len(rows) > DETAIL_SIZE else None}
