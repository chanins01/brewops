# Plan: dashboard date-range filter (ticket 005)

Source ticket: `tickets/005-date-filter.md`. Goal: let a user pick a date range
on the dashboard, and have the numbers, charts and machine cards follow it.

**Read `AGENTS.md` first.** Key rules for this change: SQL lives only in
`src/brewops/db/queries.py`; the API layer is thin; the frontend is vanilla JS
with no external resources (`tests/test_frontend.py` fails on any `http://` or
`https://` in the frontend files); every change needs tests (DB-level in
`tests/test_db.py`, endpoint-level in `tests/test_api.py`); work on a feature
branch and open a PR to `main`, never commit to `main`.

## Decisions (already made, do not re-litigate)

- Filter params are two optional dates, `start` and `end`, format `YYYY-MM-DD`.
  Both are **inclusive** (a brew at `2026-06-07 23:59:59` is inside `end=2026-06-07`).
- Either bound may be omitted (open-ended). No params = all time = today's behaviour.
- Brew-based numbers follow the filter. Maintenance fields on machine cards
  (`last_maintenance`, `recent_errors`) do **not**: they describe the machine's
  current state, not activity in a period.
- Machine count tile is not filtered.
- The filter lives in the page only (no URL persistence, no localStorage).

## How data flows today (for orientation)

`frontend/app.js: loadDashboard()` calls:
1. `GET /api/stats` -> `api/main.py: stats()` -> `queries.get_stats(conn)`. Returns
   `{total_brews, per_drink[{name,label,count}], per_day[{day,count}]}`.
2. `GET /api/machines` -> only used for the machine-count tile.
3. `GET /api/machines/{id}` per machine -> `queries.get_machine_health(conn, id)`.

Timestamps in `brew_events.timestamp` are text, `YYYY-MM-DD HH:MM:SS`.

## Step 1: `src/brewops/db/queries.py`

### `get_stats(conn, start=None, end=None)`

Signature gains two optional keyword args, `start: str | None`, `end: str | None`
(date strings `YYYY-MM-DD`, already validated by the API layer). Return shape is
unchanged.

Build the date condition once, as a SQL fragment plus params, and reuse it:

```python
def _date_clause(column, start, end):
    """Return (sql, params) for an inclusive date-range condition on `column`."""
    parts, params = [], []
    if start:
        parts.append(f"DATE({column}) >= ?")
        params.append(start)
    if end:
        parts.append(f"DATE({column}) <= ?")
        params.append(end)
    return " AND ".join(parts), params
```

Apply it to the three queries:

- **total:** `SELECT COUNT(*) FROM brew_events` plus `WHERE <clause>` when non-empty.
- **per_day:** same `WHERE` before the `GROUP BY`.
- **per_drink: the trap.** This query is `drink_types dt LEFT JOIN brew_events be`.
  The date condition **must go in the `ON` clause** (`ON be.drink_type = dt.name
  AND DATE(be.timestamp) >= ? ...`), not in a `WHERE`. A `WHERE` would turn the
  LEFT JOIN into an inner join and drinks with zero brews in the range would
  vanish from the bars. They must stay, with `count` 0 (existing behaviour:
  `test_stats_math` asserts `cappuccino == 0`).

Params order must match placeholder order in each statement.

### Zero-fill missing days (`per_day`)

When **both** `start` and `end` are given, `per_day` must contain one entry per
calendar day from `start` to `end` inclusive, with `count: 0` for days with no
brews. Otherwise the timeline bars are evenly spaced and silently hide quiet
days. Do this in Python after the query (use `datetime.date` and `timedelta`):
build a dict from the query rows, then walk the range.

When only one bound or neither is given, keep the current behaviour (only days
that have brews), because an open-ended range has no defined set of days.

If `start > end`, return an empty `per_day` (the API rejects this earlier, but
the query function must not loop forever or crash).

### `get_machine_health(conn, machine_id, start=None, end=None)`

Add the same two optional args. Apply `_date_clause("timestamp", ...)` (column
name `timestamp`, this table is not joined with another that has the same
column, except in `specialty` where it's `be.timestamp`) to the four brew-based
queries, each already has `WHERE machine_id = ?`, so append `AND <clause>`:

- `brews` (`brew_count`, `last_brew`) - `last_brew` becomes "last brew within the range".
- `specialty` (joins `drink_types dt`, use `be.timestamp`).
- `busiest_day`.

Leave `last_maintenance` and `recent_errors` untouched. Return keys are unchanged.
With no brews in range: `brew_count` 0, `last_brew` None, `specialty_drink` None,
`busiest_day` None (the existing code already handles all of these).

## Step 2: `src/brewops/api/main.py`

Add a helper next to `parse_timestamp`:

```python
def parse_range(start: str | None, end: str | None) -> tuple[str | None, str | None]:
```

- Treat `None` and empty string as "not given".
- Parse each given value with `datetime.strptime(value, "%Y-%m-%d")`; on
  `ValueError` raise `HTTPException(400, f"unparsable date {value!r}, expected YYYY-MM-DD")`.
- If both given and `start > end`: `HTTPException(400, "start must not be after end")`.
- Return the normalized strings (`YYYY-MM-DD`).
- Future dates are **allowed** (unlike brew timestamps); a future range just
  returns empty results. Don't reject them.

Update the two routes:

```python
@app.get("/api/stats")
def stats(start: str | None = None, end: str | None = None, conn=Depends(get_db)):
    start, end = parse_range(start, end)
    return queries.get_stats(conn, start, end)

@app.get("/api/machines/{machine_id}")
def machine_health(machine_id: int, start: str | None = None, end: str | None = None, conn=Depends(get_db)):
    start, end = parse_range(start, end)
    ...  # pass start, end to queries.get_machine_health; keep the existing 404
```

`/api/machines` (the plain list) is unchanged. The POST routes are unchanged.
Validation (400) should happen before the 404 check is fine either way, but keep
the 404 behaviour for unknown machines.

## Step 3: frontend

### `src/brewops/frontend/index.html`

Inside `<section id="dashboard">`, **above** `<div class="stat-tiles">`, add a
filter bar:

```html
<form id="range-filter" class="range-filter">
  <label for="range-start">From</label>
  <input type="date" id="range-start">
  <label for="range-end">To</label>
  <input type="date" id="range-end">
  <button type="button" id="range-clear">All time</button>
  <p id="range-message" class="message" role="status"></p>
</form>
```

No other markup is needed. Do not add any external script, font or URL.
Also rename the tile label `brews total` to `brews in range` is **not**
required; instead update the label text dynamically (below).

### `src/brewops/frontend/app.js`

1. Add a helper `rangeQuery()` that reads `#range-start` and `#range-end` and
   returns `""` or a string like `?start=2026-06-01&end=2026-06-07` (only
   include a param when its input has a value; use `URLSearchParams`).
2. In `loadDashboard()`:
   - `fetchJSON("/api/stats" + rangeQuery())`
   - each machine call: `fetchJSON("/api/machines/" + m.id + rangeQuery())`
   - leave `/api/machines` alone.
3. Client-side guard before fetching: if both inputs are set and start > end,
   write "Start date must not be after end date." into `#range-message`
   (add class `error`), **do not fetch**, and leave the current charts as-is.
   Otherwise clear the message. (String comparison works for `YYYY-MM-DD`.)
4. Wiring (put in a new `setupRangeFilter()` called next to `setupForms()` at
   the bottom of the file): `change` events on both date inputs call
   `loadDashboard()`; the `#range-clear` button empties both inputs then calls
   `loadDashboard()`.
5. Tile labels: set `#total-brews`'s sibling label text to `brews total` when no
   range is active and `brews in range` when either input has a value. Give the
   label elements ids (e.g. `total-brews-label`) in the HTML for this. Leave
   the "brews on last active day" tile as is; it already reads from the last
   entry of `per_day`.
   - Careful: with zero-filled `per_day`, the last entry can be a 0-count day.
     Compute the "last active day" tile from the last entry **with
     `count > 0`**, falling back to 0. Fix this in `loadDashboard()`.
6. `renderTimeline(perDay)`: it already returns early on an empty array. With
   zero-filled data, `max` can be `0` (all days empty), which makes
   `day.count / max` NaN. Use `Math.max(1, ...)` for `max`, as `renderDrinkBars`
   does. A 0-count bar has height 0, which is fine.
7. `renderDrinkBars` already uses `Math.max(1, ...)`; no change.
8. The brew/maintenance form submit handlers already call `loadDashboard()`, so
   the active filter is preserved after logging an event; no change needed.
   (A just-logged brew outside the range won't appear; that is expected.)

### `src/brewops/frontend/style.css`

Add a `.range-filter` rule: a horizontal flex row with a small gap, wrapping on
narrow screens, matching the existing look (reuse CSS variables like
`--panel`, don't hard-code a new palette). Note `#dashboard` is a bento grid
(see the `#dashboard > .panel:has(...)` rules around line 109-140), so make the
filter bar span the full width (`grid-column: 1 / -1`) and check that the
existing panel placement rules still work. Label and input font size should
match the form panels.

## Edge cases checklist

| Case | Expected behaviour |
|---|---|
| No params | Identical to today; existing tests keep passing unchanged. |
| Only `start` | Everything from that date onward. No zero-fill. |
| Only `end` | Everything up to and including that date. No zero-fill. |
| `start == end` | Exactly one day; `per_day` has a single entry (zero-filled if empty). |
| Range with no brews | `total_brews` 0; `per_drink` still lists **all** drink types with count 0; `per_day` is all zeros if both bounds given, else `[]`; cards show 0 brews, "never" for last brew, no specialty/busiest lines; no JS errors; no NaN widths. |
| `start` after `end` | API: 400 with a clear message. Frontend: inline message, no fetch. |
| Garbage date (`?start=banana`, `2026-13-45`) | API: 400. |
| Empty string param (`?start=`) | Treated as not given. |
| Future range | 200 with empty results, not an error. |
| Last day of range at 23:59:59 | Included (inclusive end). |
| Machine without telemetry (Old Faithful) | Same filtering; its manual brews count. |
| Unknown machine id with a range | Still 404. |
| Logging a brew while filtered | Dashboard reloads with the filter still applied. |

## Tests to add

Existing fixtures: `tests/test_db.py` has a `conn` fixture (temp DB, call
`insert_brew(conn, machine_id, drink, "YYYY-MM-DD HH:MM:SS", dur, temp, source)`
then `conn.commit()`); `tests/test_api.py` has a `db` fixture seeded with brews
on 2026-06-01 (2x espresso, machine 1) and 2026-06-02 (1 latte, machine 2), and
a descale on 2026-06-03, and calls endpoints with
`request(app, "GET", "/api/stats?...")` from `asgi_client`.

**`tests/test_db.py`**
- `get_stats` with `start` only, `end` only, both: totals, per-drink and per-day correct.
- Inclusive end: a brew at `... 23:59:59` on the `end` date is counted.
- Zero-count drinks remain in `per_drink` when the range excludes all of their brews.
- Empty range: `total_brews == 0`, all `per_drink` counts 0, `per_day` empty without
  zero-fill (one bound) and all-zero with both bounds.
- Zero-fill: a range with a gap day yields an entry with `count: 0` for the gap, in order.
- `start > end` returns empty `per_day` and doesn't hang.
- `get_machine_health` with a range: `brew_count`, `last_brew`, `specialty_drink`,
  `busiest_day` reflect only the range; `last_maintenance` and `recent_errors`
  are unaffected by the range.
- Empty range for a machine: `brew_count == 0`, others `None`.

**`tests/test_api.py`**
- `/api/stats?start=2026-06-02&end=2026-06-02` returns only the latte.
- `/api/stats?start=2026-06-02` and `?end=2026-06-01` (open-ended).
- `/api/stats?start=banana` -> 400; `?start=2026-06-05&end=2026-06-01` -> 400.
- `/api/stats?start=&end=` behaves like no filter.
- `/api/machines/1?start=2026-06-02&end=2026-06-02` -> `brew_count == 0`,
  `busiest_day is None`, `last_maintenance` still the descale.
- `/api/machines/999?start=2026-06-01` -> 404.

**`tests/test_frontend.py`**
- Index contains the filter controls (`range-start`, `range-end`, `range-clear`).
- The existing no-external-resources test must still pass.

Keep all existing tests passing without modification (except where a test
needs the new optional args, which it shouldn't).

## How to verify

1. `uv run pytest` - everything green, including the new tests.
2. Manual check in a browser:
   ```
   uv run seed
   uv run start
   ```
   Open http://localhost:8123 and check:
   - On load, numbers match what they were before (no filter).
   - Pick a one-week range: the tiles, drink bars, timeline and machine cards
     all change, and quiet days appear as empty slots in the timeline.
   - Pick a range with no data (e.g. far in the future): zeros everywhere, all
     drink labels still listed, no console errors.
   - Set From later than To: inline error, charts unchanged, no request sent
     (check the Network tab).
   - Click "All time": back to the original numbers.
   - Log a brew with a range active: the dashboard refreshes and keeps the range.
   - Compare against SQLite directly for one range, e.g.
     `SELECT COUNT(*) FROM brew_events WHERE DATE(timestamp) BETWEEN '2026-06-01' AND '2026-06-07';`
     must equal the "brews in range" tile.
3. Confirm no `http://` / `https://` was added to anything under `src/brewops/frontend/`.
4. Commit on a feature branch (e.g. `date-filter`), open a PR to `main`.

## Out of scope

Presets like "last 7 days", URL-shareable filters, filtering the maintenance
history, per-machine date filters, and the CSV ingestion path.
