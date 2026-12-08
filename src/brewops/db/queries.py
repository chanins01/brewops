"""Read and write queries. All timestamps are naive local time strings."""

import sqlite3
from datetime import date, timedelta
from typing import Any


def get_machines(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = conn.execute("SELECT id, name, floor, has_telemetry FROM machines ORDER BY id")
    return [dict(r) | {"has_telemetry": bool(r["has_telemetry"])} for r in rows]


def get_machine(conn: sqlite3.Connection, machine_id: int) -> dict[str, Any] | None:
    row = conn.execute(
        "SELECT id, name, floor, has_telemetry FROM machines WHERE id = ?", (machine_id,)
    ).fetchone()
    if row is None:
        return None
    return dict(row) | {"has_telemetry": bool(row["has_telemetry"])}


def get_drink_types(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = conn.execute("SELECT id, name, label FROM drink_types ORDER BY id")
    return [dict(r) for r in rows]


def drink_type_exists(conn: sqlite3.Connection, name: str) -> bool:
    row = conn.execute("SELECT 1 FROM drink_types WHERE name = ?", (name,)).fetchone()
    return row is not None


def insert_brew(
    conn: sqlite3.Connection,
    machine_id: int,
    drink_type: str,
    timestamp: str,
    duration_s: float,
    temp_c: float,
    source: str,
) -> int:
    cur = conn.execute(
        """
        INSERT INTO brew_events (machine_id, drink_type, timestamp, duration_s, temp_c, source)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (machine_id, drink_type, timestamp, duration_s, temp_c, source),
    )
    return cur.lastrowid


def insert_maintenance(
    conn: sqlite3.Connection,
    machine_id: int,
    type: str,
    timestamp: str,
    note: str | None = None,
    error_code: str | None = None,
) -> int:
    cur = conn.execute(
        """
        INSERT INTO maintenance_events (machine_id, type, timestamp, note, error_code)
        VALUES (?, ?, ?, ?, ?)
        """,
        (machine_id, type, timestamp, note, error_code),
    )
    return cur.lastrowid


def _date_clause(column: str, start: str | None, end: str | None) -> tuple[str, list[str]]:
    """Return (sql, params) for an inclusive date-range condition on `column`."""
    parts, params = [], []
    if start:
        parts.append(f"DATE({column}) >= ?")
        params.append(start)
    if end:
        parts.append(f"DATE({column}) <= ?")
        params.append(end)
    return " AND ".join(parts), params


def get_stats(conn: sqlite3.Connection, start: str | None = None, end: str | None = None) -> dict[str, Any]:
    """Dashboard numbers: totals, per-drink, per-day."""
    date_clause, date_params = _date_clause("timestamp", start, end)

    # Total brews
    where = f"WHERE {date_clause}" if date_clause else ""
    total = conn.execute(f"SELECT COUNT(*) AS n FROM brew_events {where}", date_params).fetchone()["n"]

    # Per drink
    per_drink_sql = """
        SELECT dt.name, dt.label, COUNT(be.id) AS count
        FROM drink_types dt
        LEFT JOIN brew_events be ON be.drink_type = dt.name
    """
    if date_clause:
        per_drink_sql += f" AND {date_clause}"
    per_drink_sql += " GROUP BY dt.id ORDER BY dt.id"

    per_drink = [
        dict(r)
        for r in conn.execute(per_drink_sql, date_params)
    ]

    # Per day
    per_day_sql = """
        SELECT DATE(timestamp) AS day, COUNT(*) AS count
        FROM brew_events
    """
    if date_clause:
        per_day_sql += f" WHERE {date_clause}"
    per_day_sql += " GROUP BY DATE(timestamp) ORDER BY day"

    per_day = [
        dict(r)
        for r in conn.execute(per_day_sql, date_params)
    ]

    # Zero-fill missing days when both bounds are given
    if start and end:
        start_date = date.fromisoformat(start)
        end_date = date.fromisoformat(end)
        if start_date <= end_date:
            per_day_dict = {row["day"]: row["count"] for row in per_day}
            per_day = []
            current = start_date
            while current <= end_date:
                day_str = current.isoformat()
                per_day.append({"day": day_str, "count": per_day_dict.get(day_str, 0)})
                current += timedelta(days=1)

    return {"total_brews": total, "per_drink": per_drink, "per_day": per_day}


def get_machine_health(conn: sqlite3.Connection, machine_id: int, start: str | None = None, end: str | None = None) -> dict[str, Any] | None:
    """Machine card: brew activity plus maintenance history."""
    machine = get_machine(conn, machine_id)
    if machine is None:
        return None

    date_clause, date_params = _date_clause("timestamp", start, end)

    brews_sql = "SELECT COUNT(*) AS count, MAX(timestamp) AS last_brew FROM brew_events WHERE machine_id = ?"
    brews_params = [machine_id]
    if date_clause:
        brews_sql += f" AND {date_clause}"
        brews_params.extend(date_params)

    brews = conn.execute(brews_sql, brews_params).fetchone()

    # Specialty drink (uses be.timestamp in the join)
    specialty_sql = """
        SELECT dt.name, dt.label, COUNT(be.id) AS count
        FROM drink_types dt
        LEFT JOIN brew_events be ON be.drink_type = dt.name AND be.machine_id = ?
    """
    specialty_params = [machine_id]
    if date_clause:
        specialty_sql += f" AND DATE(be.timestamp) >= ? AND DATE(be.timestamp) <= ?" if date_clause.startswith("DATE") else f" AND {date_clause}"
        specialty_params.extend(date_params)
    specialty_sql += " GROUP BY dt.id ORDER BY COUNT(be.id) DESC LIMIT 1"

    # Simpler: use direct date clause without the complex JOIN logic
    specialty_sql = """
        SELECT dt.name, dt.label, COUNT(be.id) AS count
        FROM drink_types dt
        LEFT JOIN brew_events be ON be.drink_type = dt.name AND be.machine_id = ?
    """
    specialty_params = [machine_id]
    if date_clause:
        specialty_sql += f" AND {date_clause}"
        specialty_params.extend(date_params)
    specialty_sql += " GROUP BY dt.id ORDER BY COUNT(be.id) DESC LIMIT 1"

    specialty = conn.execute(specialty_sql, specialty_params).fetchone()

    # Busiest day
    busiest_sql = "SELECT DATE(timestamp) AS day, COUNT(*) AS count FROM brew_events WHERE machine_id = ?"
    busiest_params = [machine_id]
    if date_clause:
        busiest_sql += f" AND {date_clause}"
        busiest_params.extend(date_params)
    busiest_sql += " GROUP BY DATE(timestamp) ORDER BY count DESC LIMIT 1"

    busiest = conn.execute(busiest_sql, busiest_params).fetchone()

    # Maintenance and errors (not filtered by date range)
    last_maintenance = conn.execute(
        """
        SELECT type, timestamp, note, error_code
        FROM maintenance_events
        WHERE machine_id = ? AND type != 'error'
        ORDER BY timestamp DESC LIMIT 1
        """,
        (machine_id,),
    ).fetchone()
    recent_errors = [
        dict(r)
        for r in conn.execute(
            """
            SELECT timestamp, error_code, note
            FROM maintenance_events
            WHERE machine_id = ? AND type = 'error'
            ORDER BY timestamp DESC LIMIT 5
            """,
            (machine_id,),
        )
    ]

    return machine | {
        "brew_count": brews["count"],
        "last_brew": brews["last_brew"],
        "specialty_drink": dict(specialty) if specialty and specialty["count"] > 0 else None,
        "busiest_day": busiest["day"] if busiest else None,
        "last_maintenance": dict(last_maintenance) if last_maintenance else None,
        "recent_errors": recent_errors,
    }
