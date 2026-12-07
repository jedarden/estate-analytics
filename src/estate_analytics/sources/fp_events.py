"""Raw first-party events from the account-scoped Workers Analytics Engine SQL API.

Schema v1 is positional. Keep these positions in sync with organic-seo's
tests/fixtures/event-v1.json; new fields may only be appended there.
"""
import datetime as dt
import json
import logging
import urllib.error
import urllib.request

LOG = logging.getLogger(__name__)
DATASET = "estate_events"
PAGE_SIZE = 1000
COLUMNS = ("timestamp", "_sample_interval", "index1",
           *(f"blob{i}" for i in range(1, 15)), "double1")


class DatasetMissing(Exception):
    """The edge writer has not created its WAE dataset yet."""


def _sql(token, account_id, query):
    req = urllib.request.Request(
        f"https://api.cloudflare.com/client/v4/accounts/{account_id}/analytics_engine/sql",
        data=query.encode("utf-8"), method="POST",
        headers={"Authorization": f"Bearer {token}", "Content-Type": "text/plain",
                 "User-Agent": "estate-analytics"},
    )
    try:
        with urllib.request.urlopen(req, timeout=120) as response:
            result = json.load(response)
    except urllib.error.HTTPError as error:
        detail = error.read(2048).decode("utf-8", "replace")
        if error.code == 400 and any(mark in detail.lower() for mark in
                                     ("unknown table", "unknown dataset", "does not exist")):
            raise DatasetMissing(DATASET) from error
        raise RuntimeError(f"WAE SQL API HTTP {error.code}: {detail[:500]}") from error
    if not isinstance(result, dict) or not isinstance(result.get("data"), list):
        raise ValueError("WAE SQL API did not return FORMAT JSON data")
    if result.get("rows") != len(result["data"]):
        raise ValueError("WAE SQL API row count differs from returned data")
    return result


def _timestamp(value):
    parsed = dt.datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        # WAE's DateTime column is UTC even though FORMAT JSON omits its suffix.
        parsed = parsed.replace(tzinfo=dt.timezone.utc)
    return parsed.astimezone(dt.timezone.utc)


def parse_response(response):
    """Map a FORMAT JSON response to raw Postgres rows."""
    names = {column["name"] for column in response["meta"]}
    if not set(COLUMNS) <= names:
        raise ValueError(f"WAE SQL API missing columns: {sorted(set(COLUMNS) - names)}")
    rows = []
    for data in response["data"]:
        if data["blob14"] != "1":
            LOG.warning("fp_events: unknown schema %r for event_id %r, skipped",
                        data["blob14"], data["blob1"])
            continue
        weight = int(data["_sample_interval"])
        if weight < 1:
            raise ValueError("WAE event has invalid _sample_interval")
        rows.append((data["blob1"], _timestamp(data["timestamp"]), data["index1"],
                     *(data[f"blob{i}"] or "" for i in range(2, 15)),
                     float(data["double1"]), weight))
    return rows


def _literal(value):
    # WAE's ClickHouse dialect also treats backslash as an escape character.
    return "'" + value.replace("\\", "\\\\").replace("'", "''") + "'"


def _datetime_literal(value):
    return f"toDateTime({_literal(value.strftime('%Y-%m-%d %H:%M:%S'))})"


def _page_query(start, end, cursor=None):
    where = (f"timestamp >= {_datetime_literal(start)} "
             f"AND timestamp < {_datetime_literal(end)}")
    if cursor:
        stamp, event_id = cursor
        point = _datetime_literal(stamp)
        where += (f" AND (timestamp > {point} OR "
                  f"(timestamp = {point} AND blob1 > {_literal(event_id)}))")
    return (f"SELECT {', '.join(COLUMNS)} FROM {DATASET} WHERE {where} "
            f"ORDER BY timestamp, blob1 LIMIT {PAGE_SIZE} FORMAT JSON")


def collect(token, account_id, days=3, now=None):
    """Pull a fixed trailing window, paging by (timestamp, event_id)."""
    tables = _sql(token, account_id, "SHOW TABLES FORMAT JSON")["data"]
    if not any(DATASET in table.values() for table in tables):
        raise DatasetMissing(DATASET)
    end = now or dt.datetime.now(dt.timezone.utc)
    if end.tzinfo is None:
        raise ValueError("now must be timezone aware")
    end = end.astimezone(dt.timezone.utc)
    start = end - dt.timedelta(days=days)
    rows, cursor = [], None
    while True:
        response = _sql(token, account_id, _page_query(start, end, cursor))
        page = response["data"]
        rows.extend(parse_response(response))
        if len(page) < PAGE_SIZE:
            break
        last = page[-1]
        next_cursor = (_timestamp(last["timestamp"]), last["blob1"])
        if next_cursor == cursor:
            raise ValueError("WAE pagination made no progress")
        cursor = next_cursor
    return {"fp_events": rows}
