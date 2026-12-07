"""Read-only mirror of the private jedarden/tiktok-engine git repo.

tiktok-engine keeps every durable shape in git (accounts, post logs, metric
snapshots, experiments; see its src/schema/index.ts). This leg shallow-fetches
main once per cycle and upserts what it finds -- the engine stays the source of
truth and nothing here ever writes back (tiktok-engine plan DN-16).

The repo is private on Forgejo. git.ardenone.com is Cloudflare-fronted HTTPS
with no SSH listener, so DN-16's deploy-key idea has no transport; the leg
reads over HTTPS with a read-scoped Forgejo access token (`read:repository`)
instead -- the same pattern git-activity-exporter uses for Forgejo. The token
reaches git through GIT_ASKPASS, whose script reads it from the process
environment: never an argv element (ps), never a remote URL in .git/config,
never a log line. It is delivered to the pod by ExternalSecret as
TIKTOK_REPO_TOKEN content, the same content-not-path convention GSC_SA_JSON
uses.

Absent credential -> the caller skips the leg with a log line. Absent repo
directories are simply an empty mirror: the engine commits accounts before it
commits posts, and a fresh deployment clones on the next cycle.
"""
import datetime as dt
import json
import logging
import os
import pathlib
import shutil
import subprocess
import tempfile

LOG = logging.getLogger(__name__)

DEFAULT_REPO_URL = "https://git.ardenone.com/jedarden/tiktok-engine.git"
DEFAULT_REPO_DIR = "/tmp/tiktok-engine"
DEFAULT_USER = "jedarden"
BRANCH = "main"

# The askpass script itself contains no credential: it echoes whichever value
# git asks for, from environment variables set only for the git child process.
ASKPASS = ('#!/bin/sh\n'
           'case "$1" in\n'
           '  *[Uu]sername*) printf "%s\\n" "$TIKTOK_REPO_USER";;\n'
           '  *) printf "%s\\n" "$TIKTOK_REPO_TOKEN";;\n'
           'esac\n')


class _TokenAuth:
    """A mode-700 scratch directory holding a credential-free askpass script,
    deleted on context exit."""

    def __init__(self):
        self.script = None
        self._dir = None

    def __enter__(self):
        self._dir = tempfile.TemporaryDirectory(prefix="tiktok-auth-")
        self.script = pathlib.Path(self._dir.name) / "askpass.sh"
        self.script.write_text(ASKPASS)
        self.script.chmod(0o700)
        return self

    def __exit__(self, *exc):
        self._dir.cleanup()
        return False

    def env(self):
        env = dict(os.environ)
        env.update(
            GIT_ASKPASS=str(self.script),
            GIT_TERMINAL_PROMPT="0",  # never hang waiting on a human
        )
        return env


def _run_git(args, env):
    result = subprocess.run(
        ["git", *args], capture_output=True, text=True, timeout=600,
        env=env, check=False)
    if result.returncode != 0:
        raise RuntimeError(
            f"git {args[0]} failed ({result.returncode}): "
            f"{result.stderr.strip()[:300]}")
    return result.stdout


def fetch_repo(repo_dir, url, token, user=DEFAULT_USER):
    """Shallow-clone or shallow-update repo_dir to origin/main. Returns 1 when
    the checkout moved, 0 when it was already current."""
    repo_dir = pathlib.Path(repo_dir)
    with _TokenAuth() as auth:
        env = auth.env()
        env["TIKTOK_REPO_USER"] = user
        env["TIKTOK_REPO_TOKEN"] = token
        if (repo_dir / ".git").is_dir():
            before = _run_git(["-C", str(repo_dir), "rev-parse", "HEAD"], env).strip()
            _run_git(["-C", str(repo_dir), "fetch", "--depth", "1", "origin",
                      BRANCH], env)
            _run_git(["-C", str(repo_dir), "reset", "--hard", "FETCH_HEAD"], env)
            _run_git(["-C", str(repo_dir), "clean", "-fdq"], env)
            return 1 if _run_git(
                ["-C", str(repo_dir), "rev-parse", "HEAD"], env).strip() != before else 0
        repo_dir.parent.mkdir(parents=True, exist_ok=True)
        # Clone into a scratch dir and move into place: a failed clone must not
        # leave a half-written repo_dir that a later cycle would try to fetch.
        staging = tempfile.mkdtemp(prefix="tiktok-clone-")
        try:
            _run_git(["clone", "--depth", "1", "--branch", BRANCH, url, staging], env)
            if repo_dir.exists():
                shutil.rmtree(repo_dir)
            shutil.move(staging, repo_dir)
            staging = None
            return 1
        finally:
            if staging:
                shutil.rmtree(staging, ignore_errors=True)


def _datetime(value):
    parsed = dt.datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.timezone.utc)
    return parsed.astimezone(dt.timezone.utc)


def _date(value):
    return dt.date.fromisoformat(str(value)[:10])


def _json(path):
    """Parse one repo JSON file; a corrupt file is logged and skipped, never
    fatal -- one bad file must not cost the rest of the mirror."""
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except (json.JSONDecodeError, UnicodeDecodeError, OSError) as error:
        LOG.warning("tiktok: unreadable %s (%s), skipped", path, error)
        return None


def _jsonl(path):
    """Yield parsed objects from a metrics JSONL file. Invalid lines are
    logged and skipped -- captures append across runs, so one truncated line
    is expected eventually and never fatal."""
    with open(path, encoding="utf-8") as fh:
        for n, line in enumerate(fh, 1):
            line = line.strip()
            if not line:
                continue
            try:
                yield json.loads(line)
            except json.JSONDecodeError as error:
                LOG.warning("tiktok: %s line %d invalid JSON (%s), skipped", path, n, error)


def _accounts(repo_dir):
    rows = []
    for path in sorted((repo_dir / "content" / "accounts").glob("*.json")):
        data = _json(path)
        if not isinstance(data, dict):
            continue
        # credentialRef is an OpenBao path by construction and is not stored:
        # this mirror carries no credential references at all.
        rows.append((data.get("alias", path.stem), data.get("niche", ""),
                     data.get("handle", ""), data.get("status", ""),
                     _date(data["createdAt"]) if data.get("createdAt") else None))
    return rows


def _posts(repo_dir):
    rows = []
    for path in sorted((repo_dir / "content" / "posts").glob("*.json")):
        data = _json(path)
        if not isinstance(data, dict):
            continue
        rows.append((data.get("postId", path.stem), data.get("deckId", ""),
                     data.get("account", ""), _datetime(data["postedAt"]),
                     data.get("url", ""), data.get("mode", ""),
                     bool(data.get("aiLabelOn", False)), data.get("status", "")))
    return rows


def _snapshots(repo_dir):
    rows = []
    for path in sorted((repo_dir / "data" / "metrics").glob("*.jsonl")):
        for data in _jsonl(path):
            if not isinstance(data, dict):
                LOG.warning("tiktok: %s line is not an object, skipped", path)
                continue
            try:
                rows.append((data["postId"], data["checkpoint"], data["source"],
                             _datetime(data["capturedAt"]),
                             int(data.get("views", 0)), int(data.get("likes", 0)),
                             int(data.get("comments", 0)), int(data.get("shares", 0)),
                             int(data.get("saves", 0)),
                             int(data.get("followersGained", 0)),
                             data.get("avgWatchSeconds"), data.get("fullWatchRate")))
            except (KeyError, TypeError, ValueError) as error:
                LOG.warning("tiktok: %s snapshot unusable (%s), skipped", path, error)
    return rows


def _experiments(repo_dir):
    rows = []
    for path in sorted((repo_dir / "experiments").glob("*.json")):
        data = _json(path)
        if not isinstance(data, dict):
            continue
        prereg = data.get("prereg") or {}
        arms = prereg.get("arms") or {}
        result = data.get("result") or {}
        rows.append((data.get("id", path.stem), data.get("account", ""),
                     prereg.get("variable", ""), arms.get("A", ""), arms.get("B", ""),
                     data.get("status", ""),
                     _date(prereg["startDate"]) if prereg.get("startDate") else None,
                     result.get("outcome", ""), result.get("call", ""),
                     _datetime(result["decidedAt"]) if result.get("decidedAt") else None,
                     int(result.get("nA", 0)), int(result.get("nB", 0)),
                     result.get("diffMedianLog10")))
    return rows


def parse_repo(repo_dir):
    """Map a checked-out tiktok-engine tree to {table: [row_tuple, ...]}."""
    repo_dir = pathlib.Path(repo_dir)
    if not repo_dir.is_dir():
        LOG.info("tiktok: %s not checked out yet, mirror is empty", repo_dir)
        return {}
    return {
        "tiktok_accounts": _accounts(repo_dir),
        "tiktok_posts": _posts(repo_dir),
        "tiktok_snapshots": _snapshots(repo_dir),
        "tiktok_experiments": _experiments(repo_dir),
    }


def collect(token, repo_dir=None, url=None, user=DEFAULT_USER):
    """Fetch main and return the mirror rows for store.upsert."""
    repo_dir = repo_dir or os.environ.get("TIKTOK_REPO_DIR", DEFAULT_REPO_DIR)
    url = url or os.environ.get("TIKTOK_REPO_URL", DEFAULT_REPO_URL)
    fetch_repo(repo_dir, url, token, user)
    return parse_repo(repo_dir)
