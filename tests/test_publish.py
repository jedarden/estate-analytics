"""The panel's data contract. These guard the parts that fail silently:
JSON-unserialisable types from psycopg, and the referrer snapshot semantics.
"""
import datetime as dt, decimal, json
from estate_analytics import publish

class FakeCursor:
    def __init__(self, rows, cols): self._rows, self.description = rows, [type("D",(),{"name":c}) for c in cols]
    def execute(self, sql): pass
    def fetchall(self): return self._rows
    def __enter__(self): return self
    def __exit__(self, *a): return False

class FakeConn:
    def __init__(self, per_query): self.per_query, self.calls = per_query, []
    def cursor(self):
        names = list(publish.QUERIES)
        # Beyond the QUERIES loop the stitched collectors (site-daily,
        # tiktok-weekly) run their own SQL; the defaults cover them.
        name = names[len(self.calls)] if len(self.calls) < len(names) \
            else f"stitched-{len(self.calls)}"
        self.calls.append(name)
        rows, cols = self.per_query.get(name, ([], ["x"]))
        return FakeCursor(rows, cols)

class FakeS3:
    def __init__(self): self.objects = {}
    def put_object(self, Bucket, Key, Body, **kw): self.objects[Key] = (Bucket, Body, kw)

def _conn():
    return FakeConn({
        "search": ([("sc-domain:devimprint.com", dt.date(2026,9,8), 4, 158, decimal.Decimal("5.6"))],
                   ["site","day","clicks","impressions","avg_position"]),
        "traffic": ([(dt.date(2026,9,9), "jedarden.com", 30)], ["day","host","pageviews"]),
        "repo-traffic": ([(dt.date(2026,9,9), 100, 40, 3)], ["day","views","uniques","clones"]),
    })

def test_dates_and_decimals_survive_json():
    """psycopg returns date and Decimal; json.dumps raises on both."""
    ds = publish.collect_datasets(_conn())
    json.dumps(ds)  # must not raise
    assert ds["search"][0]["day"] == "2026-09-08"
    assert ds["search"][0]["site"] == "sc-domain:devimprint.com"
    assert ds["search"][0]["avg_position"] == 5.6

def test_publish_writes_every_dataset_plus_meta():
    s3 = FakeS3()
    n = publish.publish(_conn(), s3, "dashboard-site", "estate-analytics")
    # Every QUERIES dataset, plus the two stitched collectors, plus meta.
    assert n == len(publish.QUERIES) + 3
    keys = set(s3.objects)
    assert "estate-analytics/data/meta.json" in keys
    for q in publish.QUERIES:
        assert f"estate-analytics/data/{q}.json" in keys
    assert "estate-analytics/data/site-daily.json" in keys
    assert "estate-analytics/data/tiktok-weekly.json" in keys

def test_publish_writes_under_the_data_prefix_only():
    """dashboard-site CI syncs the repo over the bucket but excludes */data/*.
    Anything written outside data/ would be deleted on the next site push."""
    s3 = FakeS3()
    publish.publish(_conn(), s3, "dashboard-site", "estate-analytics")
    assert all(k.startswith("estate-analytics/data/") for k in s3.objects)

def test_meta_reports_latest_day_per_source():
    meta = publish.build_meta(publish.collect_datasets(_conn()))
    assert meta["latest"]["search"] == "2026-09-08"
    assert meta["latest"]["traffic"] == "2026-09-09"
    assert meta["rows"]["search"] == 1

def test_referrer_query_is_snapshot_keyed_not_summed_across_days():
    """repo_referrers_daily is a trailing-14-day snapshot per day. Grouping by
    snapshot_day keeps each observation separate; a query that summed across
    days would multiply-count the same fortnight."""
    sql = publish.QUERIES["ai-referrals"]
    assert "GROUP BY snapshot_day, referrer" in sql
    assert "chatgpt.com" in sql and "perplexity.ai" in sql

def test_meta_is_json_serialisable():
    json.dumps(publish.build_meta(publish.collect_datasets(_conn())))


def test_gate_datasets_are_published_with_their_thresholds():
    """The gate numbers come from the halfonadouble.com growth audit s3.1. If a
    threshold moves there, it must move here -- the panel compares against these."""
    for name in ("ga4-gates", "index-gate", "striking-distance"):
        assert name in publish.QUERIES
    assert "1000  AS journey_sessions_gate" in publish.QUERIES["ga4-gates"]
    assert "25000 AS raptive_pageviews_gate" in publish.QUERIES["ga4-gates"]
    assert "80 AS target_pct" in publish.QUERIES["index-gate"]
    # Head terms at position 70+ need authority, not tweaks: keep them out.
    assert "BETWEEN 8 AND 20" in publish.QUERIES["striking-distance"]


# --- GA4 automation filter ----------------------------------------------------
import re, sqlite3
from estate_analytics import schema
from estate_analytics.sources import ga4


class FixtureCursor:
    def __init__(self, db): self.db = db
    def execute(self, sql, params=()):
        # The fixture exercises the new dataset's real SQL against tables.
        # Other panel datasets are outside this fixture's contract.
        if sql in publish.QUERIES.values():
            self.rows, names = [], ["x"]
        else:
            cur = self.db.execute(sql.replace("%s", "?"),
                                  tuple(str(value) if isinstance(value, dt.date) else value
                                        for value in params))
            self.rows, names = cur.fetchall(), [c[0] for c in cur.description]
        self.description = [type("D", (), {"name": name}) for name in names]
    def fetchall(self): return self.rows
    def __enter__(self): return self
    def __exit__(self, *a): return False


class FixtureConn:
    def __init__(self, db): self.db = db
    def cursor(self): return FixtureCursor(self.db)


def test_site_daily_publish_from_fixture_tables():
    today = dt.date.today()
    yesterday = today - dt.timedelta(days=1)
    outside = today - dt.timedelta(days=400)
    db = sqlite3.connect(":memory:")
    for table in ("gsc_date_daily", "cf_rum_site_daily", "fp_events_daily",
                  "tiktok_posts", "tiktok_snapshots", "tiktok_experiments"):
        db.execute(next(ddl for ddl in schema.DDL if f"{table} (" in ddl))
    db.executemany("INSERT INTO gsc_date_daily VALUES (?, ?, ?, ?)", [
        ("sc-domain:alpha.test", today.isoformat(), 5, 28),
        ("sc-domain:shared.test", today.isoformat(), 0, 0),
        ("sc-domain:alpha.test", outside.isoformat(), 10, 100)])
    db.executemany("INSERT INTO cf_rum_site_daily VALUES (?, ?, ?, ?)", [
        (today.isoformat(), "shared.test", 7, 13),
        (today.isoformat(), "beta.test", 0, 0),
        (yesterday.isoformat(), "shared.test", 3, 5)])
    db.executemany("INSERT INTO fp_events_daily VALUES (?, ?, ?, ?, ?, ?, ?)", [
        (today.isoformat(), "shared.test", "/offer", "click_out", "a", "human", 4),
        (today.isoformat(), "shared.test", "/offer", "click_out", "a", "verified_bot", 9),
        (today.isoformat(), "shared.test", "/", "page_view", "a", "human", 11)])

    s3 = FakeS3()
    publish.publish(FixtureConn(db), s3, "dashboard-site", "estate-analytics",
                    ["sc-domain:alpha.test", "sc-domain:shared.test"],
                    {"shared.test": "zone1", "beta.test": "zone2"})
    rows = json.loads(s3.objects["estate-analytics/data/site-daily.json"][1])
    assert len(rows) == 3 * 400
    assert {row["host"] for row in rows} == {"alpha.test", "shared.test", "beta.test"}
    assert {row["day"] for row in rows} == {
        (today - dt.timedelta(days=n)).isoformat() for n in range(400)}
    assert set(rows[0]) == {"day", "host", *publish.SITE_DAILY_COLUMNS}
    by_host = {row["host"]: row for row in rows if row["day"] == today.isoformat()}
    assert by_host["alpha.test"] == {
        "day": today.isoformat(), "host": "alpha.test", "gsc_clicks": 5,
        "gsc_impressions": 28, "cf_rum_visits": None, "cf_rum_pageviews": None,
        "human_click_outs": None}
    assert by_host["shared.test"]["gsc_clicks"] == 0
    assert by_host["shared.test"]["cf_rum_visits"] == 7
    assert by_host["shared.test"]["cf_rum_pageviews"] == 13
    assert by_host["shared.test"]["human_click_outs"] == 4
    assert by_host["beta.test"]["gsc_clicks"] is None
    assert by_host["beta.test"]["cf_rum_visits"] == 0
    assert by_host["beta.test"]["human_click_outs"] is None


def test_tiktok_weekly_posts_median_and_experiments_from_fixture_tables():
    """One row per account per ISO week. A post's views_7d is its '7d'
    checkpoint (MAX across capture sources); weeks with no observed 7d views
    publish null rather than zero, like site-daily does for absent sources."""
    db = sqlite3.connect(":memory:")
    for table in ("tiktok_posts", "tiktok_snapshots", "tiktok_experiments"):
        db.execute(next(d for d in schema.DDL if f"{table} (" in d))
    db.executemany(schema.UPSERTS["tiktok_posts"].replace("%s", "?"), [
        ("p1@a1", "d1", "a1-money", "2026-11-24 15:05:00+00:00", "u", "manual", 1, "live"),
        ("p2@a1", "d2", "a1-money", "2026-12-01 15:10:00+00:00", "", "api_inbox", 0, "live"),
        ("p3@a1", "d3", "a1-money", "2026-11-26 09:00:00+00:00", "", "manual", 1, "live"),
    ])
    # p1's 7d checkpoint exists from two sources (1980 captured by phone,
    # 1991 by studio export) -- the join must count the post once, not twice.
    db.executemany(schema.UPSERTS["tiktok_snapshots"].replace("%s", "?"), [
        ("p1@a1", "7d", "phone_capture", "2026-12-01 15:20:00", 1980, 0, 0, 0, 0, 0, None, None),
        ("p1@a1", "7d", "studio_export", "2026-12-01 18:00:00", 1991, 0, 0, 0, 0, 0, None, None),
        ("p3@a1", "7d", "phone_capture", "2026-12-03 09:00:00", 812, 0, 0, 0, 0, 0, None, None),
        ("p3@a1", "1h", "phone_capture", "2026-11-26 10:00:00", 412, 0, 0, 0, 0, 0, None, None),
    ])
    db.executemany(schema.UPSERTS["tiktok_experiments"].replace("%s", "?"), [
        ("exp-001", "a1-money", "hook_form", "A", "B", "concluded", "2026-11-23",
         "A leads", "keep", "2026-12-01 20:00:00", 6, 5, 0.18),
        ("exp-002", "a1-money", "format", "A", "B", "running", "2026-11-25",
         "", "", None, 0, 0, None),
    ])
    assert publish.collect_tiktok_weekly(FixtureConn(db)) == [
        {"account": "a1-money", "week": "2026-W48", "posts": 2,
         "median_views_7d": (812 + 1991) / 2,
         "experiments": [
             {"id": "exp-001", "status": "concluded", "outcome": "A leads", "call": "keep"},
             {"id": "exp-002", "status": "running", "outcome": "", "call": ""}]},
        {"account": "a1-money", "week": "2026-W49", "posts": 1,
         "median_views_7d": None, "experiments": []}]


def test_publish_failure_does_not_fail_cycle_even_if_error_log_fails(monkeypatch):
    import contextlib
    import boto3
    import psycopg
    from estate_analytics import main

    @contextlib.contextmanager
    def connect(_dsn):
        yield _conn()

    def fail(*args, **kwargs):
        raise RuntimeError("publish unavailable")

    monkeypatch.setenv("DEST_S3_BUCKET", "dashboard-site")
    monkeypatch.setenv("DEST_S3_ACCESS_KEY_ID", "test-key")
    monkeypatch.setattr(boto3, "client", lambda *a, **k: FakeS3())
    monkeypatch.setattr(psycopg, "connect", connect)
    monkeypatch.setattr(main.publish_mod, "publish", fail)
    monkeypatch.setattr(main.store, "log_run", fail)
    main._publish_dashboard("dsn", {})  # must return despite both failures

GA4_DATASETS = ("ga4-gates", "ga4-traffic", "ga4-countries", "ga4-automation")

def _ga4_db():
    """ga4_daily in sqlite with a bot burst and real readers inside the window,
    plus an old bot row outside the 30-day gate window."""
    day = lambda n: (dt.date.today() - dt.timedelta(days=n)).isoformat()
    rows = [
        ("hoad", day(3), "Direct", "(direct)", "Singapore", 2885, 1, 2800, 2800, 2942, 3.0),
        ("hoad", day(3), "Direct", "(direct)", "United States", 20, 11, 15, 10, 52, 900.0),
        ("hoad", day(3), "Organic Search", "google", "Canada", 4, 3, 4, 3, 12, 300.0),
        ("hoad", day(3), "Direct", "(direct)", "Brazil", 6, 0, 6, 6, 6, 0.0),
        ("hoad", day(2), "Direct", "(direct)", "United States", 30, 1, 30, 30, 30, 1.0),
        ("hoad", day(60), "Direct", "(direct)", "Singapore", 500, 0, 500, 500, 500, 0.0),
    ]
    db = sqlite3.connect(":memory:")
    db.execute(next(d for d in schema.DDL if "ga4_daily (" in d))
    db.executemany(schema.UPSERTS["ga4_daily"].replace("%s", "?"), rows)
    return db

def _run(db, name):
    """Run a published GA4 query in sqlite. Only the date arithmetic and the
    numeric cast are Postgres-specific; the windows and FILTERs run as-is."""
    sql = re.sub(r"CURRENT_DATE - INTERVAL '(\d+) days'", r"date('now', '-\1 days')",
                 publish.QUERIES[name]).replace("::numeric", "")
    cur = db.execute(sql)
    cols = [c[0] for c in cur.description]
    return [dict(zip(cols, r)) for r in cur.fetchall()]

def test_every_ga4_session_dataset_reads_the_classified_rows():
    for name in GA4_DATASETS:
        assert ga4.CLASSIFIED_DAILY_SQL in publish.QUERIES[name], name
        assert "FROM ga4_daily\n" not in publish.QUERIES[name].replace(ga4.CLASSIFIED_DAILY_SQL, ""), name

def test_gates_use_figures_excluding_automation():
    (g,) = _run(_ga4_db(), "ga4-gates")
    # Flagged: the Singapore burst (2885 / 1 engaged) and the US cell on day 2
    # (30 / 1 engaged). Brazil (6 / 0) is under the session floor and is kept.
    assert g["automated_sessions"] == 2885 + 30
    assert g["sessions_excl_automation"] == 20 + 4 + 6
    assert g["page_views_excl_automation"] == 52 + 12 + 6
    assert g["tier1_sessions_excl_automation"] == 20 + 4
    assert g["engaged_sessions"] == 1 + 11 + 3 + 0 + 1
    # Raw totals stay alongside, for comparison; the 60-day-old row is outside.
    assert g["raw_sessions"] == 2885 + 20 + 4 + 6 + 30
    assert g["raw_page_views"] == 2942 + 52 + 12 + 6 + 30
    assert g["journey_sessions_gate"] == 1000 and g["raptive_pageviews_gate"] == 25000

def test_ga4_datasets_lead_with_engaged_and_never_publish_bare_sessions():
    db = _ga4_db()
    for name in ("ga4-gates", "ga4-traffic", "ga4-countries"):
        rows = _run(db, name)
        assert rows, name
        for r in rows:
            assert {"engaged_sessions", "sessions_excl_automation", "automated_sessions",
                    "raw_sessions"} <= set(r), name
            assert "sessions" not in r and "page_views" not in r, name
    countries = [r["country"] for r in _run(db, "ga4-countries")]
    # Ranked by engaged sessions: Singapore's 2,885 raw sessions do not lead.
    assert countries[0] == "United States" and countries.index("Singapore") > countries.index("Canada")

def test_automation_dataset_lists_each_flagged_cell():
    cells = _run(_ga4_db(), "ga4-automation")
    assert [(r["country"], r["channel"], r["sessions"]) for r in cells] == [
        ("Singapore", "Direct", 500), ("Singapore", "Direct", 2885), ("United States", "Direct", 30)]

def test_meta_publishes_the_automation_rule():
    meta = publish.build_meta(publish.collect_datasets(_conn()))
    assert meta["ga4_automation_rule"] == {
        "cell": ["property", "day", "country", "channel"],
        "min_sessions": ga4.AUTOMATION_MIN_SESSIONS,
        "max_engaged_pct": ga4.AUTOMATION_MAX_ENGAGED_PCT}
