"""
Web UI for keeping data/music.sqlite clean: pulling fresh data (etl/refresh.py, with a
keep/discard decision), and the review tools for artists, vinyl, albums and songs.

It binds to the LAN with no password (Mike's call, 2026-11-19: it only lives on the home
network/Tailscale and is opened from Citadel's Curate page, so the Basic Auth prompt was just
friction). MAINTENANCE_PASSWORD is no longer read.

This file is just the shell: static files, the refresh/publish jobs and dispatch. The
API itself lives in api/*.py (registered into api.core.ROUTES), merges/undo in merge.py,
MusicBrainz access in mbcache.py, background sweeps in suggest.py.

Test instance (never touches the real database or the published site):
    MUSIC_DB_PATH=/tmp/x/music.sqlite MUSIC_COVERS_DIR=/tmp/x/covers MAINTENANCE_PORT=8653 \\
        python3 etl/maintenance/server.py

Usage:
    python3 etl/maintenance/server.py
    open http://localhost:8643/
"""
import json
import os
import sqlite3
import subprocess
import sys
import threading
import traceback
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

PAGE_DIR = Path(__file__).resolve().parent
KIT_DIR = (PAGE_DIR / "vendor" / "citadel-kit").resolve()
ROOT = PAGE_DIR.parent.parent
sys.path.insert(0, str(ROOT / "etl"))
sys.path.insert(0, str(PAGE_DIR))
from common import DB_OVERRIDDEN, DB_PATH, connect as db_connect, load_env  # noqa: E402
from migrations import migrate  # noqa: E402
import covers  # noqa: E402
import genre_fill  # noqa: E402
import merge  # noqa: E402
from api import about as _about, albums as _albums, artists as _artists, batch as _batch, editions as _editions, general as _general, genres as _genres, housekeeping as _housekeeping, imports as _imports, recordings as _recordings, songtools as _songtools, songs as _songs, vinyl as _vinyl, workbench as _workbench  # noqa: E402,F401  (registers routes)
from api.core import ROUTES, ApiError, Req, merge_error_response  # noqa: E402

load_env()
PORT = int(os.environ.get("MAINTENANCE_PORT", "8643"))

PAGES = {
    "/": "index.html",
    "/index.html": "index.html",
    "/artists.html": "artists.html",
    "/albums.html": "albums.html",
    "/vinyl.html": "vinyl.html",
    "/songs.html": "songs.html",
    "/workbench.html": "workbench.html",
    "/inbox.html": "inbox.html",
    "/genres.html": "genres.html",
}
# Pages folded into a tab of another page -- old bookmarks keep working.
REDIRECTS = {
    "/duplicates.html": "/artists.html#duplicates",
    "/album-duplicates.html": "/albums.html#duplicates",
    "/artist.html": "/workbench.html",   # the workbench's old name (?id=… is kept)
}
STATIC = {"/shared.js": ("shared.js", "application/javascript; charset=utf-8"),
          "/album-ui.js": ("album-ui.js", "application/javascript; charset=utf-8"),
          "/workbench-ui.js": ("workbench-ui.js", "application/javascript; charset=utf-8"),
          "/artist-ui.js": ("artist-ui.js", "application/javascript; charset=utf-8"),
          "/editions-ui.js": ("editions-ui.js", "application/javascript; charset=utf-8"),
          "/recordings-ui.js": ("recordings-ui.js", "application/javascript; charset=utf-8"),
          "/songtools-ui.js": ("songtools-ui.js", "application/javascript; charset=utf-8"),
          "/kit-bridge.js": ("kit-bridge.js", "application/javascript; charset=utf-8"),
          "/shared.css": ("shared.css", "text/css; charset=utf-8")}
KIT_TYPES = {
    ".css": "text/css; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".woff2": "font/woff2",
    ".ttf": "font/ttf",
}
BACKUP_DIR = DB_PATH.parent / ".refresh_backups"

# job_id -> {"lines": [str] (append-only), "done", "returncode", "kind": "refresh"|"build"|"sweep:*",
#            "backup": Path|None (refresh only -- the pre-run copy a rejection restores),
#            "decision": "accepted"|"rejected"|None, + "progress"/"cancel" for sweeps}.
# Lines are append-only and the client tracks its own offset, so a missed poll never drops output.
jobs: dict[str, dict] = {}
jobs_lock = threading.Lock()
_general.JOBS, _general.JOBS_LOCK = jobs, jobs_lock
MAX_COMPLETED_JOBS = 50


def _prune_jobs() -> None:
    """Cap finished in-memory job logs while preserving running jobs and pending refreshes.
    Call with jobs_lock held."""
    evictable = [
        jid
        for jid, job in jobs.items()
        if job.get("done")
        and not (
            job.get("kind") == "refresh"
            and job.get("decision") is None
            and job.get("returncode") == 0
        )
    ]
    for jid in evictable[:-MAX_COMPLETED_JOBS] if len(evictable) > MAX_COMPLETED_JOBS else ():
        jobs.pop(jid, None)


def _sqlite_backup(src_path: Path, dst_path: Path) -> None:
    """Consistent online SQLite backup (safe across concurrent readers and WAL mode)."""
    src = sqlite3.connect(src_path, timeout=15)
    dst = sqlite3.connect(dst_path, timeout=15)
    try:
        src.backup(dst)
    finally:
        dst.close()
        src.close()


def _pending_refresh() -> str | None:
    """The manual refresh still waiting for Accept / Reject, if any. Only a successful run whose
    pre-run backup still exists counts: a failed run never offers the choice, and without the backup
    a Reject has nothing to restore -- either way it must not hold up scheduled imports forever.
    Call with jobs_lock held."""
    for job_id, job in jobs.items():
        if (job["kind"] == "refresh" and job["done"] and job["decision"] is None and job["returncode"] == 0
                and job["backup"] and job["backup"].is_file()):
            return job_id
    return None


def _busy_reason(kinds=("refresh", "refresh-auto", "build", "sweep")) -> str | None:
    """Why a scheduled import shouldn't start now (None = free): something already running, or a
    manual refresh waiting for Accept / Reject (a Reject restores the pre-refresh copy)."""
    with jobs_lock:
        for job in jobs.values():
            kind = job["kind"].split(":")[0]
            if not job["done"] and kind in kinds:
                return {"refresh": "a manual refresh is running", "refresh-auto": "an automatic ListenBrainz update is running",
                        "build": "a publish is running", "sweep": "a MusicBrainz sweep is running"}[kind]
        if "refresh" in kinds and _pending_refresh():
            return "a manual refresh is waiting for Accept / Reject on the Maintenance home page"
    return None


genre_fill.JOBS, genre_fill.JOBS_LOCK, genre_fill.BUSY = jobs, jobs_lock, _busy_reason


def run_job(job_id: str, cmd_args: list[str]) -> None:
    proc = subprocess.Popen([sys.executable, *cmd_args], cwd=ROOT, stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT, text=True, bufsize=1)
    for line in proc.stdout:
        with jobs_lock:
            jobs[job_id]["lines"].append(line)
    proc.wait()
    with jobs_lock:
        jobs[job_id]["done"] = True
        jobs[job_id]["returncode"] = proc.returncode
        _prune_jobs()


class Handler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        pass  # keep the terminal quiet -- the web UI is the point

    def _send_json(self, payload, status=200):
        body = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _send_file(self, path: Path, content_type: str):
        body = path.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        if content_type.split(";")[0] in ("text/html", "application/javascript", "text/javascript", "text/css"):
            # the pages and scripts change with the tools: a browser must re-check them, never reuse a stale copy
            self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        self.wfile.write(body)

    def _read_json_body(self) -> dict:
        length = int(self.headers.get("Content-Length", 0))
        return json.loads(self.rfile.read(length) or b"{}")

    def _dispatch(self, method: str, path: str, query: dict, body: dict) -> bool:
        entry = ROUTES.get((method, path))
        if not entry:
            return False
        fn, mutating = entry
        try:
            if mutating:
                busy = _busy_reason(kinds=("refresh", "refresh-auto"))
                if busy:
                    return self._send_json({"error": "busy", "message": f"Can't edit right now: {busy}."}, 409) or True
                merge.ensure_snapshot()
            result = fn(Req(query, body))
            payload, status = result if isinstance(result, tuple) else (result, 200)
            self._send_json(payload, status)
        except ApiError as exc:
            self._send_json({"error": exc.code or str(exc), "message": str(exc), **exc.extra}, exc.status)
        except merge.MergeError as exc:
            self._send_json(*merge_error_response(exc))
        except Exception as exc:
            traceback.print_exc()
            self._send_json({"error": str(exc), "message": f"Server error: {exc}"}, 500)
        return True

    def do_GET(self):
        parts = urlsplit(self.path)
        path = parts.path
        query = {k: v[0] for k, v in parse_qs(parts.query).items()}

        if path in PAGES:
            return self._send_file(PAGE_DIR / PAGES[path], "text/html; charset=utf-8")
        if path in REDIRECTS:
            self.send_response(301)
            target = REDIRECTS[path]
            self.send_header("Location", f"{target}?{parts.query}" if parts.query and "#" not in target else target)
            self.send_header("Content-Length", "0")
            return self.end_headers()
        if path in STATIC:
            name, ctype = STATIC[path]
            return self._send_file(PAGE_DIR / name, ctype)
        if path.startswith("/vendor/citadel-kit/"):
            rel = path[len("/vendor/citadel-kit/"):]
            fp = (KIT_DIR / rel).resolve()
            if fp.is_relative_to(KIT_DIR) and fp.is_file() and fp.suffix in KIT_TYPES:
                return self._send_file(fp, KIT_TYPES[fp.suffix])
            return self.send_error(404)
        if path.startswith("/covers/pending/") and "/" not in path[len("/covers/pending/"):]:
            # an import's cover awaiting review in the Inbox (covers/.pending/)
            fp = covers.PENDING_DIR / path[len("/covers/pending/"):]
            if fp.is_file() and fp.suffix == ".jpg":
                return self._send_file(fp, "image/jpeg")
            return self.send_error(404)
        if path.startswith("/covers/") and "/" not in path[len("/covers/"):]:
            # Preview of a locally-cached cover -- the private working copy (data/covers/), not
            # the published one, so a just-fetched image shows before any publish has run.
            fp = covers.COVERS_DIR / path[len("/covers/"):]
            if fp.is_file() and fp.suffix == ".jpg":
                return self._send_file(fp, "image/jpeg")
            return self.send_error(404)
        if path == "/imports":
            imports_dir = ROOT / "imports"
            import discogs_api
            return self._send_json({"files": sorted(p.name for p in imports_dir.glob("*.csv")) if imports_dir.exists() else [],
                                    "discogsApi": bool(discogs_api.token())})  # a token: the collection can be read live
        if path in ("/api/scheduled/listenbrainz", "/api/scheduled/lastfm"):
            return self._scheduled_result(query.get("jobId", ""))
        if path == "/api/refresh/pending":
            # lets the page bring Accept / Reject back after a reload or from another device
            with jobs_lock:
                pending = _pending_refresh()
            return self._send_json({"jobId": pending})
        if path.startswith("/status/"):
            job_id = path[len("/status/"):]
            since = int(query.get("since", "0") or 0)
            with jobs_lock:
                job = jobs.get(job_id)
                if not job:
                    return self._send_json({"error": "unknown job"}, status=404)
                payload = {"lines": job["lines"][since:], "total": len(job["lines"]), "done": job["done"],
                           "returncode": job["returncode"], "kind": job["kind"], "decision": job["decision"],
                           "progress": job.get("progress")}
            return self._send_json(payload)
        if not self._dispatch("GET", path, query, {}):
            self.send_error(404)

    def do_POST(self):
        path = urlsplit(self.path).path
        try:
            body = self._read_json_body()
        except json.JSONDecodeError:
            return self._send_json({"error": "body must be JSON"}, 400)
        if path == "/run":
            return self._handle_run(body)
        if path == "/api/scheduled/listenbrainz":
            return self._handle_scheduled_listenbrainz()
        if path == "/build":
            return self._handle_build()
        if path.startswith("/decision/"):
            return self._handle_decision(path[len("/decision/"):], body)
        if not self._dispatch("POST", path, {}, body):
            self.send_error(404)

    def _handle_scheduled_listenbrainz(self):
        """The scheduled incremental ListenBrainz pull (Citadel's "ListenBrainz scrobbles" job). Same import as
        the manual Refresh, but accepted as it lands -- what's new goes to the import Inbox for review,
        and a session snapshot is taken first. Skipped (not failed) while anything else is running or a
        manual refresh is waiting for Accept / Reject."""
        busy = _busy_reason()
        if busy:
            return self._send_json({"skipped": busy})
        snapshot = merge.ensure_snapshot()
        conn = db_connect()
        try:
            run_before = conn.execute("SELECT coalesce(max(id), 0) FROM import_runs").fetchone()[0]
        finally:
            conn.close()
        job_id = uuid.uuid4().hex
        with jobs_lock:
            _prune_jobs()
            jobs[job_id] = {"lines": [], "done": False, "returncode": None, "kind": "refresh-auto", "backup": None,
                            "decision": "accepted", "runBefore": run_before}
        threading.Thread(target=run_job, args=(job_id, ["etl/refresh.py", "--listenbrainz"]), daemon=True).start()
        self._send_json({"jobId": job_id, "snapshot": snapshot})

    def _scheduled_result(self, job_id: str):
        with jobs_lock:
            job = jobs.get(job_id)
            if not job or job["kind"] != "refresh-auto":
                return self._send_json({"error": "unknown job"}, status=404)
            done, code, tail, run_before = job["done"], job["returncode"], job["lines"][-8:], job["runBefore"]
        out = {"done": done, "returncode": code}
        if done:
            conn = db_connect()
            try:
                row = conn.execute("SELECT summary_json FROM import_runs WHERE source IN ('listenbrainz', 'lastfm') AND id > ? ORDER BY id DESC LIMIT 1",
                                   (run_before,)).fetchone()
                out["summary"] = json.loads(row[0]) if row and row[0] else None
                out["inboxPending"] = conn.execute("SELECT count(*) FROM import_events WHERE reviewed_at IS NULL").fetchone()[0]
            finally:
                conn.close()
            if code:
                out["tail"] = [x.rstrip() for x in tail]
        self._send_json(out)

    def _handle_run(self, body):
        busy = _busy_reason()
        if busy:
            return self._send_json({"error": busy + " -- try again in a minute."}, status=409)
        args = []
        if body.get("listenbrainz"):
            args.append("--listenbrainz")
        if body.get("lastfm"):
            args.append("--lastfm")
        if body.get("setlistfm"):
            args.append("--setlistfm")
        if body.get("discogsApi"):
            args.append("--discogs-api")
        elif body.get("discogsFile"):
            imports_root = (ROOT / "imports").resolve()
            csv_path = (imports_root / str(body["discogsFile"])).resolve()
            if not csv_path.is_relative_to(imports_root) or not csv_path.is_file():
                return self._send_json({"error": f"{body['discogsFile']} not found"}, status=400)
            args += ["--discogs", str(csv_path)]
        if not args:
            return self._send_json({"error": "Select at least one source to refresh."}, status=400)
        if not DB_PATH.is_file():
            return self._send_json({"error": f"{DB_PATH} doesn't exist -- run the ETL scripts first."}, status=400)

        # Snapshot before touching it, so a rejection has something concrete to restore.
        BACKUP_DIR.mkdir(parents=True, exist_ok=True)
        job_id = uuid.uuid4().hex
        backup_path = BACKUP_DIR / f"{job_id}.sqlite"
        _sqlite_backup(DB_PATH, backup_path)
        with jobs_lock:
            _prune_jobs()
            jobs[job_id] = {"lines": [], "done": False, "returncode": None, "kind": "refresh", "backup": backup_path, "decision": None}
        threading.Thread(target=run_job, args=(job_id, ["etl/refresh.py", *args]), daemon=True).start()
        self._send_json({"jobId": job_id})

    def _handle_build(self):
        if DB_OVERRIDDEN:
            return self._send_json({"error": "Publishing is disabled on a test instance (MUSIC_DB_PATH is overridden)."}, status=409)
        busy = _busy_reason()
        if busy:
            return self._send_json({"error": busy + " -- try again once it finishes."}, status=409)
        job_id = uuid.uuid4().hex
        with jobs_lock:
            _prune_jobs()
            jobs[job_id] = {"lines": [], "done": False, "returncode": None, "kind": "build", "backup": None, "decision": None}
        threading.Thread(target=run_job, args=(job_id, ["etl/build_public_db.py"]), daemon=True).start()
        self._send_json({"jobId": job_id})

    def _handle_decision(self, job_id: str, body):
        action = body.get("action")
        if action not in ("accept", "reject"):
            return self._send_json({"error": "action must be 'accept' or 'reject'"}, status=400)
        with jobs_lock:
            job = jobs.get(job_id)
            if not job or job["kind"] != "refresh":
                return self._send_json({"error": "unknown refresh job"}, status=404)
            if not job["done"]:
                return self._send_json({"error": "job still running"}, status=409)
            if job["decision"] is not None:
                return self._send_json({"error": f"already {job['decision']}"}, status=409)
            backup_path = job["backup"]
        if action == "reject":
            if not backup_path or not backup_path.is_file():
                return self._send_json({"error": "backup no longer available"}, status=500)
            _sqlite_backup(backup_path, DB_PATH)
        # Either way the backup has done its job.
        if backup_path and backup_path.is_file():
            backup_path.unlink()
        with jobs_lock:
            jobs[job_id]["decision"] = "accepted" if action == "accept" else "rejected"
            _prune_jobs()
            decision = jobs[job_id]["decision"]
        self._send_json({"decision": decision})


def _lan_ip() -> str:
    """Best-effort LAN address for the startup message only -- doesn't send anything."""
    import socket
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        try:
            s.connect(("10.255.255.255", 1))
            return s.getsockname()[0]
        except OSError:
            return "this machine's LAN IP"


def main():
    conn = db_connect()
    try:
        applied = migrate(conn)
    finally:
        conn.close()
    if applied:
        print(f"Applied migrations: {', '.join(applied)}")
    if DB_OVERRIDDEN:
        print(f"TEST INSTANCE -- database {DB_PATH}, publishing disabled.")

    server = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    genre_fill.arm()  # a scheduled MusicBrainz genre fill survives a restart
    if genre_fill.scheduled():
        print(f"MusicBrainz genre fill scheduled for {genre_fill.scheduled()['at']}.")
    print(f"Maintenance UI: http://{_lan_ip()}:{PORT}/  (Ctrl+C to stop)")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
