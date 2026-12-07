"""The tiktok mirror leg: repo parsing, JSONL tolerance, and the git fetch.

Fixtures are copied from tiktok-engine's zod shapes (its src/schema/index.ts):
one account, two posts, snapshots including a duplicate checkpoint captured by
two different sources, one experiment, and one corrupt JSONL line.
"""
import datetime as dt
import json
import logging
import sqlite3
import subprocess

import pytest

from estate_analytics import schema
from estate_analytics.sources import tiktok

ACCOUNT = {
    "alias": "a1-money", "niche": "personal finance", "platform": "tiktok",
    "type": "personal", "device": "bench-samsung-a16", "handle": "moneyfacts",
    "plusTag": "tiktok1122334",
    "credentialRef": "secret/ardenone-cluster/tiktok-lab/a1-money",
    "createdAt": "2026-11-01", "createdBy": "operator", "status": "active",
    "verifications": [], "beadId": "tte-111111111111",
}

POST_A = {
    "postId": "d0001-money-numbers@a1-money", "deckId": "d0001-money-numbers",
    "deckSha256": "ab" * 32, "account": "a1-money",
    "postedAt": "2026-11-24T15:05:00Z",
    "url": "https://www.tiktok.com/@moneyfacts/video/7412345678901234567",
    "mode": "manual", "aiLabelOn": True, "beadId": "tte-222222222222",
    "status": "live",
}
POST_B = {
    "postId": "d0002-money-pain@a1-money", "deckId": "d0002-money-pain",
    "deckSha256": "cd" * 32, "account": "a1-money",
    "postedAt": "2026-12-01T15:10:00Z",
    "mode": "api_inbox", "aiLabelOn": False, "beadId": "tte-333333333333",
    "status": "live",
}

# The 7d checkpoint of post A appears twice: once from phone capture, once
# from a studio export -- one row per source, PK (post_id, checkpoint, source).
SNAPSHOTS_A = [
    {"postId": POST_A["postId"], "checkpoint": "24h",
     "capturedAt": "2026-11-24T16:05:00Z", "source": "phone_capture",
     "views": 412, "likes": 33, "comments": 2, "shares": 1,
     "avgWatchSeconds": 6.4},
    {"postId": POST_A["postId"], "checkpoint": "7d",
     "capturedAt": "2026-12-01T15:20:00Z", "source": "phone_capture",
     "views": 1980, "likes": 151, "comments": 12, "shares": 9, "saves": 24,
     "followersGained": 11, "avgWatchSeconds": 7.1, "fullWatchRate": 22.5},
    {"postId": POST_A["postId"], "checkpoint": "7d",
     "capturedAt": "2026-12-01T18:00:00Z", "source": "studio_export",
     "views": 1991, "likes": 153, "comments": 12, "shares": 9, "saves": 26,
     "followersGained": 12},
]
SNAPSHOTS_B = [
    # Same checkpoint, same source, two captures: the later capturedAt wins.
    {"postId": POST_B["postId"], "checkpoint": "24h",
     "capturedAt": "2026-12-01T16:10:00Z", "source": "phone_capture",
     "views": 300, "likes": 20, "comments": 1, "shares": 0},
    {"postId": POST_B["postId"], "checkpoint": "24h",
     "capturedAt": "2026-12-01T17:40:00Z", "source": "phone_capture",
     "views": 355, "likes": 26, "comments": 2, "shares": 1},
]
CORRUPT_LINE = '{"postId": "d0002-money-pain@a1-money", "checkpoint": "7d"'

EXPERIMENT = {
    "id": "exp-001-hook-form", "account": "a1-money",
    "prereg": {
        "hypothesis": "number-outcome hooks out-pull direct-pain",
        "variable": "hook_form",
        "arms": {"A": "number-outcome", "B": "direct-pain"},
        "primaryMetric": "views_7d", "secondaryMetrics": [],
        "minPerArm": 10, "maxWeeks": 4, "postWindow": "evening",
        "startDate": "2026-11-23"},
    "status": "concluded",
    "result": {"decidedAt": "2026-12-01T20:00:00Z", "outcome": "A leads",
               "nA": 6, "nB": 5, "diffMedianLog10": 0.18,
               "ci90": [0.02, 0.34], "call": "keep"},
}


def _repo(tmp_path):
    """A checked-out tiktok-engine tree matching the engine's layout."""
    repo = tmp_path / "tiktok-engine"
    (repo / "content" / "accounts").mkdir(parents=True)
    (repo / "content" / "posts").mkdir(parents=True)
    (repo / "data" / "metrics").mkdir(parents=True)
    (repo / "experiments").mkdir(parents=True)
    (repo / "content" / "accounts" / "a1-money.json").write_text(json.dumps(ACCOUNT))
    (repo / "content" / "posts" / f"{POST_A['postId']}.json").write_text(json.dumps(POST_A))
    (repo / "content" / "posts" / f"{POST_B['postId']}.json").write_text(json.dumps(POST_B))
    lines = [json.dumps(s) for s in (*SNAPSHOTS_A, *SNAPSHOTS_B)] + [CORRUPT_LINE]
    (repo / "data" / "metrics" / f"{POST_A['postId']}.jsonl").write_text(
        "\n".join(lines[:3]) + "\n")
    (repo / "data" / "metrics" / f"{POST_B['postId']}.jsonl").write_text(
        "\n".join(lines[3:]) + "\n")
    (repo / "experiments" / f"{EXPERIMENT['id']}.json").write_text(json.dumps(EXPERIMENT))
    return repo


def test_parse_maps_all_four_tables(tmp_path):
    out = tiktok.parse_repo(_repo(tmp_path))
    assert set(out) == {"tiktok_accounts", "tiktok_posts", "tiktok_snapshots",
                        "tiktok_experiments"}
    assert out["tiktok_accounts"] == [
        ("a1-money", "personal finance", "moneyfacts", "active", dt.date(2026, 11, 1))]
    assert out["tiktok_posts"] == [
        (POST_A["postId"], "d0001-money-numbers", "a1-money",
         dt.datetime(2026, 11, 24, 15, 5, tzinfo=dt.timezone.utc),
         POST_A["url"], "manual", True, "live"),
        (POST_B["postId"], "d0002-money-pain", "a1-money",
         dt.datetime(2026, 12, 1, 15, 10, tzinfo=dt.timezone.utc),
         "", "api_inbox", False, "live"),
    ]
    # Duplicate checkpoint from two sources -> two rows; the JSONL-line views
    # and the optional Studio fields survive as their own columns.
    assert sum(1 for r in out["tiktok_snapshots"] if r[1] == "7d") == 2
    assert sorted(r[2] for r in out["tiktok_snapshots"] if r[1] == "7d") == [
        "phone_capture", "studio_export"]
    assert out["tiktok_snapshots"][0][:4] == (
        POST_A["postId"], "24h", "phone_capture",
        dt.datetime(2026, 11, 24, 16, 5, tzinfo=dt.timezone.utc))
    assert out["tiktok_snapshots"][1][10:12] == (7.1, 22.5)
    assert out["tiktok_experiments"] == [(
        "exp-001-hook-form", "a1-money", "hook_form", "number-outcome",
        "direct-pain", "concluded", dt.date(2026, 11, 23), "A leads", "keep",
        dt.datetime(2026, 12, 1, 20, 0, tzinfo=dt.timezone.utc), 6, 5, 0.18)]


def test_mirror_never_carries_credential_references(tmp_path):
    """credentialRef is an OpenBao path in the source data; the mirror stores
    no column for it, so a credential path cannot leak through the panel."""
    out = tiktok.parse_repo(_repo(tmp_path))
    assert "secret/" not in str(out)


def test_corrupt_jsonl_line_is_skipped_not_fatal(tmp_path, caplog):
    repo = _repo(tmp_path)
    with caplog.at_level(logging.WARNING):
        out = tiktok.parse_repo(repo)
    assert sum(1 for r in out["tiktok_snapshots"] if r[0] == POST_B["postId"]) == 2
    assert any("invalid JSON" in rec.getMessage() for rec in caplog.records)


def test_corrupt_json_file_is_skipped_not_fatal(tmp_path, caplog):
    repo = _repo(tmp_path)
    (repo / "content" / "accounts" / "broken.json").write_text("{not json")
    with caplog.at_level(logging.WARNING):
        out = tiktok.parse_repo(repo)
    assert len(out["tiktok_accounts"]) == 1
    assert any("unreadable" in rec.getMessage() for rec in caplog.records)


def test_snapshot_with_bad_counts_is_skipped(tmp_path, caplog):
    repo = _repo(tmp_path)
    path = repo / "data" / "metrics" / "bad.jsonl"
    path.write_text(json.dumps({"postId": "x", "checkpoint": "1h", "nope": True}))
    with caplog.at_level(logging.WARNING):
        out = tiktok.parse_repo(repo)
    assert not [r for r in out["tiktok_snapshots"] if r[0] == "x"]


def test_missing_repo_dir_is_an_empty_mirror(tmp_path):
    assert tiktok.parse_repo(tmp_path / "absent") == {}


def test_fetch_repo_clones_then_updates_from_a_local_remote(tmp_path):
    """Real git path end-to-end against a local remote (no HTTP transport, so
    the token plumbing is exercised without the network)."""
    src = tmp_path / "engine"
    subprocess.run(["git", "init", "-q", "-b", "main", str(src)], check=True)
    subprocess.run(["git", "-C", str(src), "-c", "user.email=t@t", "-c",
                    "user.name=t", "commit", "-qm", "init", "--allow-empty"],
                   check=True)
    mirror = tmp_path / "mirror"
    assert tiktok.fetch_repo(mirror, str(src), "unused") == 1
    assert (mirror / ".git").is_dir()

    subprocess.run(["git", "-C", str(src), "-c", "user.email=t@t", "-c",
                    "user.name=t", "commit", "-qm", "second", "--allow-empty"],
                   check=True)
    assert tiktok.fetch_repo(mirror, str(src), "unused") == 1
    head = subprocess.run(["git", "-C", str(mirror), "rev-parse", "HEAD"],
                          capture_output=True, text=True, check=True).stdout
    upstream = subprocess.run(["git", "-C", str(src), "rev-parse", "HEAD"],
                              capture_output=True, text=True, check=True).stdout
    assert head == upstream

    assert tiktok.fetch_repo(mirror, str(src), "unused") == 0  # already current


def test_failed_clone_leaves_no_repo_dir(tmp_path):
    """A bad clone must not leave a half-written checkout a later cycle would
    try to fetch from."""
    with pytest.raises(RuntimeError):
        tiktok.fetch_repo(tmp_path / "mirror", str(tmp_path / "absent-src"), "t")
    assert not (tmp_path / "mirror").exists()


def test_token_reaches_git_only_through_askpass_env(monkeypatch, tmp_path):
    """The credential must never be an argv element, a remote URL, or part of
    the askpass script itself; git reads it from the process environment via
    the script, and the scratch dir is cleaned up afterwards."""
    monkeypatch.delenv("TIKTOK_REPO_USER", raising=False)
    monkeypatch.delenv("TIKTOK_REPO_TOKEN", raising=False)
    with tiktok._TokenAuth() as auth:
        env = auth.env()
        env["TIKTOK_REPO_USER"] = "mirror-bot"
        env["TIKTOK_REPO_TOKEN"] = "tok-abc123"
        assert env["GIT_ASKPASS"] == str(auth.script)
        assert env["GIT_TERMINAL_PROMPT"] == "0"
        assert auth.script.stat().st_mode & 0o777 == 0o700
        # The script carries no credential text.
        assert "tok-abc123" not in auth.script.read_text()
        for prompt, expected in (("Username:", "mirror-bot"), ("Password:", "tok-abc123")):
            answer = subprocess.run(["sh", str(auth.script), prompt], env=env,
                                    capture_output=True, text=True, check=True).stdout
            assert answer == f"{expected}\n"
    assert not auth.script.exists()


def _snapshot_db():
    db = sqlite3.connect(":memory:")
    db.execute(next(d for d in schema.DDL if "tiktok_snapshots (" in d))
    return db


def _put(db, row):
    db.execute(schema.UPSERTS["tiktok_snapshots"].replace("%s", "?"), row)


def _snap(post, checkpoint, source, captured_at, views):
    return (post, checkpoint, source, captured_at, views, 0, 0, 0, 0, 0,
            None, None)


def test_latest_captured_at_within_a_source_wins():
    db = _snapshot_db()
    post, check = "d0001@a1-money", "24h"
    _put(db, _snap(post, check, "phone_capture", "2026-12-01T16:00:00Z", 300))
    # A stale replay of an earlier capture must not roll the row backwards.
    _put(db, _snap(post, check, "phone_capture", "2026-12-01T15:00:00Z", 280))
    (views,) = db.execute("SELECT views FROM tiktok_snapshots").fetchone()
    assert views == 300
    # A later capture of the same checkpoint supersedes it.
    _put(db, _snap(post, check, "phone_capture", "2026-12-01T17:00:00Z", 355))
    (views,) = db.execute("SELECT views FROM tiktok_snapshots").fetchone()
    assert views == 355


def test_duplicate_checkpoint_from_two_sources_keeps_both_rows():
    db = _snapshot_db()
    post, check = "d0001@a1-money", "7d"
    _put(db, _snap(post, check, "phone_capture", "2026-12-01T15:20:00Z", 1980))
    _put(db, _snap(post, check, "studio_export", "2026-12-01T18:00:00Z", 1991))
    rows = db.execute(
        "SELECT source, views FROM tiktok_snapshots ORDER BY source").fetchall()
    assert rows == [("phone_capture", 1980), ("studio_export", 1991)]
