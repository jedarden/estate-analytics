"""WAE's documented FORMAT JSON shape and the frozen event-v1 positions."""
import datetime as dt
import json
from pathlib import Path

from estate_analytics import main, schema, store
from estate_analytics.sources import fp_events


FIXTURE = Path(__file__).parent / "fixtures" / "fp_events_sql_response.json"


def response():
    return json.loads(FIXTURE.read_text())


def test_v1_positions_weight_and_unknown_schema(caplog):
    rows = fp_events.parse_response(response())
    assert len(rows) == 2
    assert rows[0] == (
        "event-a", dt.datetime(2026, 12, 6, 9, 10, 11, tzinfo=dt.timezone.utc),
        "example.test", "example.test", "/offer", "click_out", "link-a",
        "sub-a", "search.test", "newsletter", "email", "launch", "US",
        "human", "pv-a", "1", 3.5, 4,
    )
    assert rows[1][13] == "verified_bot" and rows[1][17] == 2
    assert "unknown schema '2'" in caplog.text


class Cursor:
    """Model Postgres' INSERT RETURNING on a conflict and its rollup writes."""

    def __init__(self):
        self.ids = set()
        self.daily = {}
        self.returned = None

    def execute(self, sql, params):
        if sql == schema.UPSERTS["fp_events"]:
            self.returned = None if params[0] in self.ids else (params[0],)
            self.ids.add(params[0])
        elif sql == schema.UPSERTS["fp_events_daily"]:
            key, count = params[:6], params[6]
            self.daily[key] = self.daily.get(key, 0) + count
        else:
            raise AssertionError(sql)

    def fetchone(self):
        return self.returned


def test_duplicate_ids_increment_weighted_rollup_once():
    cur = Cursor()
    rows = fp_events.parse_response(response())
    assert store._upsert_fp_events(cur, rows) == 2
    assert store._upsert_fp_events(cur, rows) == 0
    assert len(cur.ids) == 2
    assert cur.daily[(dt.date(2026, 12, 6), "example.test", "/offer",
                      "click_out", "sub-a", "human")] == 4
    assert cur.daily[(dt.date(2026, 12, 6), "example.test", "/offer",
                      "click_out", "sub-a", "verified_bot")] == 2
    assert "ON CONFLICT (event_id) DO NOTHING" in schema.UPSERTS["fp_events"]


def test_collect_pages_without_dropping_unknown_schema(monkeypatch):
    sample = response()
    calls = []
    pages = [
        {**sample, "data": sample["data"][:2], "rows": 2},
        {**sample, "data": sample["data"][2:], "rows": 1},
    ]

    def sql(_token, _account, query):
        calls.append(query)
        if query.startswith("SHOW TABLES"):
            return {"data": [{"name": "estate_events"}], "rows": 1}
        return pages.pop(0)

    monkeypatch.setattr(fp_events, "_sql", sql)
    monkeypatch.setattr(fp_events, "PAGE_SIZE", 2)
    got = fp_events.collect("token", "account", now=dt.datetime(
        2026, 12, 7, tzinfo=dt.timezone.utc))
    assert [row[0] for row in got["fp_events"]] == ["event-a", "event-b"]
    assert "timestamp >= toDateTime('2026-12-04 00:00:00')" in calls[1]
    assert "blob1 > 'event-b'" in calls[2]
    assert all("FORMAT JSON" in query for query in calls)


def test_pagination_cursor_escapes_clickhouse_string_literals():
    point = dt.datetime(2026, 12, 6, tzinfo=dt.timezone.utc)
    query = fp_events._page_query(point, point + dt.timedelta(days=1),
                                  (point, "event'\\"))
    assert "blob1 > 'event''\\\\'" in query


def test_absent_token_and_dataset_log_skipped_leg(monkeypatch):
    logged = []
    monkeypatch.setattr(main.store, "log_run", lambda *args: logged.append(args))
    monkeypatch.delenv("CF_EVENTS_TOKEN", raising=False)
    monkeypatch.delenv("CF_ANALYTICS_TOKEN", raising=False)
    results = {}
    main._run_fp_events("dsn", results)
    assert logged[-1][:4] == ("dsn", "fp_events", "skipped", 0)
    assert "no CF_EVENTS_TOKEN" in results["fp_events"]

    monkeypatch.setenv("CF_EVENTS_TOKEN", "token")
    monkeypatch.setenv("CF_ACCOUNT_ID", "account")
    monkeypatch.setattr(main.fp_events, "collect", lambda *a, **k: (
        _ for _ in ()).throw(fp_events.DatasetMissing("estate_events")))
    main._run_fp_events("dsn", results)
    assert logged[-1][4] == "estate_events dataset absent"
