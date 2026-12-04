"""
Pull scrobble history from the ListenBrainz API into music.sqlite.

Requires LISTENBRAINZ_TOKEN and LISTENBRAINZ_USERNAME in .env (see .env.example).
Sends the user token in the Authorization header (never in query parameters) and paces
requests to at most 1 per second, respecting ListenBrainz's X-RateLimit-* headers.

By default this runs *incrementally*: it checks the newest played_at already stored and
walks backward from now using max_ts until it reaches that timestamp, so a daily pull
usually finishes in a single request. Pass --full to walk the full ListenBrainz history
(safe to re-run -- listens are deduplicated against both ListenBrainz and historical
Last.fm scrobbles).

Usage:
    python etl/listenbrainz_pull.py                  # incremental (or full, if empty)
    python etl/listenbrainz_pull.py --full            # force full history re-pull
    python etl/listenbrainz_pull.py --max-pages 2     # smoke-test against a few pages
    python etl/listenbrainz_pull.py --resolve-limit 0 # no MusicBrainz lookups this run
    python etl/listenbrainz_pull.py --min-ts 1796100000

Differences from Last.fm handled here:
  - Timestamps: Spotify's ListenBrainz importer logs track end time (~start + duration),
    whereas Last.fm logged start time. Deduplication checks exact ListenBrainz timestamps
    and also matches historical Last.fm rows within the track's duration window so the
    cutover seam never double-counts a play.
  - Multi-artist credits: Spotify joins all artists into track_metadata.artist_name; we
    take additional_info.artist_names[0] as the primary artist (matching artist_mbids[0]).
  - Heuristic mbid_mapping: ListenBrainz's canonical mapper can substitute an original
    studio album or single for compilations/short titles. Existing exact-title albums and
    alias_overrides are always checked first, and heuristic release/recording MBIDs are
    only accepted when their base title (and variant tags for songs) agree with the listen.
  - Song lengths: additional_info.duration_ms backfills songs.length_ms on ingest with
    length_source = 'listenbrainz' (zero extra API calls).
"""
import argparse
import json
import sqlite3
import sys
import time
import urllib.parse
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests

HERE = Path(__file__).resolve().parent
if str(HERE / "maintenance") not in sys.path:
    sys.path.insert(0, str(HERE / "maintenance"))

import releases  # noqa: E402
from common import (RELEASE_PARENT_KEY, _find_override, connect, credit_mismatch, finish_import_run, get_or_create_album,  # noqa: E402
                    get_or_create_artist, get_or_create_song, load_env, record_event, require_env, start_import_run)
from titles import base_key, variant_tags  # noqa: E402

API_BASE = "https://api.listenbrainz.org/1"
PAGE_SIZE = 100                 # ListenBrainz allows up to 1000; 100 covers ~1-2 days in one light request
REQUEST_DELAY_SECONDS = 1.05    # ListenBrainz asks for <= 1 request per second
RESOLVE_LIMIT = 150             # default cap on new MusicBrainz release lookups per run (1/s)
OVERLAP_SECONDS = 48 * 3600     # re-check last 48h on incremental pulls so late/offline listens aren't skipped
EARLIEST_PLAUSIBLE = datetime(2002, 1, 1, tzinfo=timezone.utc)
UA = "MusicCompanion/1.0 (https://github.com/mjhadfield/music-companion)"


def _raise_http_error(resp: requests.Response) -> None:
    """Raise a plain error without exposing credentials."""
    detail = ""
    try:
        body = resp.json()
        if isinstance(body, dict) and (body.get("error") or body.get("message")):
            detail = f" — {body.get('error') or body.get('message')}"
    except ValueError:
        pass
    raise RuntimeError(f"ListenBrainz returned HTTP {resp.status_code}{detail}")


def _rate_limit_wait(resp: requests.Response, default_wait: float) -> float:
    """Honour Retry-After / X-RateLimit-Reset-In when present."""
    for hdr in ("Retry-After", "X-RateLimit-Reset-In"):
        val = resp.headers.get(hdr)
        if val is not None:
            try:
                return max(float(val) + 0.5, 1.0)
            except ValueError:
                pass
    return default_wait


def _respect_rate_headers(resp: requests.Response) -> None:
    rem = resp.headers.get("X-RateLimit-Remaining")
    reset_in = resp.headers.get("X-RateLimit-Reset-In")
    if rem is not None and reset_in is not None:
        try:
            if int(rem) <= 1:
                wait = max(float(reset_in) + 0.5, REQUEST_DELAY_SECONDS)
                time.sleep(wait)
        except ValueError:
            pass


def fetch_page(session: requests.Session, token: str, username: str, max_ts: int | None = None,
               count: int = PAGE_SIZE) -> dict:
    url = f"{API_BASE}/user/{urllib.parse.quote(username)}/listens"
    params: dict = {"count": count}
    if max_ts is not None:
        params["max_ts"] = max_ts
    headers = {"User-Agent": UA}
    if token:
        headers["Authorization"] = f"Token {token}"

    last_exc: Exception | None = None
    for attempt in range(1, 5):
        try:
            resp = session.get(url, params=params, headers=headers, timeout=30)
        except (requests.exceptions.ConnectionError, requests.exceptions.Timeout) as exc:
            last_exc = exc
            if attempt < 4:
                wait = 2 ** attempt
                print(f"  ... connection reset/timeout, retrying in {wait}s", flush=True)
                time.sleep(wait)
                continue
            raise RuntimeError(f"ListenBrainz connection failed after {attempt} attempts: {type(exc).__name__}") from exc
        if resp.status_code == 200:
            _respect_rate_headers(resp)
            return resp.json()
        if resp.status_code in (429, 500, 502, 503):
            wait = _rate_limit_wait(resp, 2 ** attempt)
            print(f"  ... got HTTP {resp.status_code}, retrying in {wait:.1f}s", flush=True)
            time.sleep(wait)
            continue
        _raise_http_error(resp)
    if last_exc:
        raise RuntimeError(f"ListenBrainz connection failed: {type(last_exc).__name__}") from last_exc
    _raise_http_error(resp)


def most_recent_played_at(conn) -> tuple[int | None, str | None]:
    row = conn.execute(
        "SELECT played_at, source FROM scrobbles ORDER BY played_at DESC LIMIT 1"
    ).fetchone()
    if not row:
        return None, None
    dt = datetime.fromisoformat(row[0])
    dt = dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)
    return int(dt.timestamp()), row[1]


def extract_fields(listen: dict) -> dict:
    """Normalise one ListenBrainz listen object into the fields the importer needs."""
    tm = listen.get("track_metadata") or {}
    ai = tm.get("additional_info") or {}
    mm = tm.get("mbid_mapping") or {}

    artist_names = ai.get("artist_names") if isinstance(ai.get("artist_names"), list) else []
    raw_artist = (artist_names[0] if artist_names else tm.get("artist_name") or "").strip()
    raw_track = (tm.get("track_name") or "").strip()
    raw_album = (tm.get("release_name") or "").strip()

    explicit_artist_mbids = ai.get("artist_mbids") if isinstance(ai.get("artist_mbids"), list) else []
    mapped_artist_mbids = mm.get("artist_mbids") if isinstance(mm.get("artist_mbids"), list) else []
    artist_mbid = (explicit_artist_mbids[0] if explicit_artist_mbids else
                   mapped_artist_mbids[0] if mapped_artist_mbids else None) or None

    explicit_release_mbid = (ai.get("release_mbid") or "").strip() or None
    mapped_release_mbid = (mm.get("release_mbid") or "").strip() or None
    mapped_rg_mbid = (mm.get("release_group_mbid") or "").strip() or None

    explicit_recording_mbid = (ai.get("recording_mbid") or "").strip() or None
    mapped_recording_mbid = (mm.get("recording_mbid") or "").strip() or None
    mapped_recording_name = (mm.get("recording_name") or "").strip() or None

    duration_ms = None
    if ai.get("duration_ms") is not None:
        try:
            ms = int(ai["duration_ms"])
            if 1000 <= ms <= 36_000_000:
                duration_ms = ms
        except (TypeError, ValueError):
            pass
    elif ai.get("duration") is not None:
        try:
            ms = int(round(float(ai["duration"]) * 1000))
            if 1000 <= ms <= 36_000_000:
                duration_ms = ms
        except (TypeError, ValueError):
            pass

    return {
        "listened_at": listen.get("listened_at"),
        "raw_artist": raw_artist,
        "raw_track": raw_track,
        "raw_album": raw_album,
        "artist_mbid": artist_mbid,
        "explicit_release_mbid": explicit_release_mbid,
        "mapped_release_mbid": mapped_release_mbid,
        "mapped_rg_mbid": mapped_rg_mbid,
        "explicit_recording_mbid": explicit_recording_mbid,
        "mapped_recording_mbid": mapped_recording_mbid,
        "mapped_recording_name": mapped_recording_name,
        "duration_ms": duration_ms,
    }


def is_duplicate(conn, raw_artist: str, raw_track: str, played: datetime, duration_ms: int | None) -> bool:
    """True if this listen is already stored -- either at the exact timestamp (ListenBrainz re-pull)
    or as a historical Last.fm scrobble whose start-time sits within this track's duration window."""
    played_at = played.isoformat()
    if conn.execute(
        "SELECT 1 FROM scrobbles WHERE lower(raw_artist_text) = lower(?) AND lower(raw_track_text) = lower(?) AND played_at = ? LIMIT 1",
        (raw_artist, raw_track, played_at),
    ).fetchone():
        return True

    # Seam check against Last.fm rows (Last.fm recorded start time; ListenBrainz logs end time,
    # so Last.fm played_at falls in [listened_at - duration - 30s, listened_at + 15s]).
    dur_s = (duration_ms / 1000.0) if duration_ms else 300.0
    lo = (played - timedelta(seconds=dur_s + 30)).isoformat()
    hi = (played + timedelta(seconds=15)).isoformat()
    if conn.execute(
        "SELECT 1 FROM scrobbles WHERE source = 'lastfm' AND lower(raw_artist_text) = lower(?) "
        "AND lower(raw_track_text) = lower(?) AND played_at BETWEEN ? AND ? LIMIT 1",
        (raw_artist, raw_track, lo, hi),
    ).fetchone():
        return True
    return False


def _has_existing_album_match(conn, artist_id: int, raw_album: str) -> bool:
    """True when (artist, raw_album) already matches a known album by override or exact title."""
    if _find_override(conn, "listenbrainz", f"{artist_id}:{raw_album.strip().lower()}", "album") is not None:
        return True
    return conn.execute(
        "SELECT 1 FROM albums WHERE artist_id = ? AND lower(title) = ? LIMIT 1",
        (artist_id, raw_album.lower()),
    ).fetchone() is not None


def _heuristic_release_ok(conn, release_mbid: str, raw_album: str) -> bool:
    """Only accept ListenBrainz's canonical mbid_mapping release when MusicBrainz's cached release
    group title shares the listen's base title -- stops compilations/short titles from being hijacked."""
    row = conn.execute("SELECT payload_json FROM mb_cache WHERE key = ?", (RELEASE_PARENT_KEY.format(release_mbid),)).fetchone()
    if not row:
        return False
    parent = json.loads(row[0]) or {}
    parent_title = (parent.get("title") or "").strip()
    if not parent_title:
        return False
    return base_key(parent_title) == base_key(raw_album)


def _trusted_recording_mbid(fields: dict) -> tuple[str | None, bool]:
    """Return (recording_mbid, prefer_title). Explicit recording MBIDs are trusted directly;
    heuristic mbid_mapping recordings are accepted only when base title and variant tags match."""
    if fields["explicit_recording_mbid"]:
        return fields["explicit_recording_mbid"], False
    rec = fields["mapped_recording_mbid"]
    rec_name = fields["mapped_recording_name"]
    if not rec or not rec_name:
        return None, True
    if base_key(rec_name) != base_key(fields["raw_track"]):
        return None, True
    if variant_tags(rec_name) != variant_tags(fields["raw_track"]):
        return None, True
    return rec, True


def _releases_to_resolve(conn, parsed_page: list[dict]) -> list[str]:
    """Pick only release MBIDs worth asking MusicBrainz about on this page: explicit release MBIDs,
    plus heuristic mapped_release_mbids for listens whose album isn't already matched by override or title."""
    out = []
    for f in parsed_page:
        if not f["raw_album"] or not f["raw_artist"]:
            continue
        if f["explicit_release_mbid"]:
            out.append(f["explicit_release_mbid"])
            continue
        if not f["mapped_release_mbid"]:
            continue
        # Quick read-only check whether the artist already has this exact album title / override.
        aid = _find_override(conn, "listenbrainz", f["raw_artist"].lower(), "artist")
        if aid is None and f["artist_mbid"]:
            try:
                row = conn.execute("SELECT artist_id FROM artist_mb_aliases WHERE mbid = ?", (f["artist_mbid"],)).fetchone()
            except sqlite3.OperationalError:
                row = None
            aid = row[0] if row else None
        if aid is None and f["artist_mbid"]:
            row = conn.execute("SELECT id FROM artists WHERE mbid = ?", (f["artist_mbid"],)).fetchone()
            aid = row[0] if row else None
        if aid is None:
            row = conn.execute("SELECT id FROM artists WHERE lower(name) = ?", (f["raw_artist"].lower(),)).fetchone()
            aid = row[0] if row else None
        if aid is not None and _has_existing_album_match(conn, aid, f["raw_album"]):
            continue
        out.append(f["mapped_release_mbid"])
    return out


def _has_staging_table(conn) -> bool:
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'staging_listenbrainz_rows'"
    ).fetchone() is not None


def _has_length_col(conn) -> bool:
    return "length_ms" in {r[1] for r in conn.execute("PRAGMA table_info(songs)")}


def ingest_listens(conn, listens: list[dict], *, run_id: int | None, budget: dict,
                   artist_cache: dict, album_cache: dict, song_cache: dict,
                   has_staging: bool, has_length: bool) -> dict:
    """Process one page of ListenBrainz listens. Resolves new release MBIDs before writes."""
    parsed = [(listen, extract_fields(listen)) for listen in listens]

    releases_looked_up = 0
    if run_id is not None:
        candidates = _releases_to_resolve(conn, [f for _, f in parsed])
        if candidates:
            releases_looked_up = releases.resolve_new(conn, candidates, budget)

    now = datetime.now(timezone.utc)
    counts = {"imported": 0, "duplicates": 0, "invalid": 0, "lengths": 0, "releasesLookedUp": releases_looked_up}

    for listen, f in parsed:
        ts = f["listened_at"]
        if ts is None:
            counts["invalid"] += 1
            continue
        try:
            played = datetime.fromtimestamp(int(ts), tz=timezone.utc)
        except (TypeError, ValueError, OSError):
            counts["invalid"] += 1
            continue
        played_at = played.isoformat()

        raw_artist, raw_track, raw_album = f["raw_artist"], f["raw_track"], f["raw_album"]
        if not raw_artist or not raw_track:
            counts["invalid"] += 1
            continue
        if played < EARLIEST_PLAUSIBLE or played > now + timedelta(hours=1):
            if has_staging:
                conn.execute("INSERT INTO staging_listenbrainz_rows (raw_json) VALUES (?)", (json.dumps(listen),))
            record_event(conn, "suspect", "scrobble", None, {
                "reason": "implausible-date", "playedAt": played_at,
                "artist": raw_artist, "track": raw_track, "album": raw_album,
            })
            counts["invalid"] += 1
            continue

        if is_duplicate(conn, raw_artist, raw_track, played, f["duration_ms"]):
            counts["duplicates"] += 1
            continue

        if has_staging:
            conn.execute("INSERT INTO staging_listenbrainz_rows (raw_json) VALUES (?)", (json.dumps(listen),))

        artist_id = get_or_create_artist(conn, artist_cache, raw_artist, mbid=f["artist_mbid"], source="listenbrainz")
        if raw_artist.lower() in ("[unknown]", "unknown artist", "unknown"):
            record_event(conn, "suspect", "artist", artist_id, {"reason": "placeholder-artist", "name": raw_artist})

        album_id = None
        release_mbid = None
        if raw_album:
            if f["explicit_release_mbid"]:
                release_mbid = f["explicit_release_mbid"]
            elif (f["mapped_release_mbid"] and run_id is not None
                  and not _has_existing_album_match(conn, artist_id, raw_album)
                  and _heuristic_release_ok(conn, f["mapped_release_mbid"], raw_album)):
                release_mbid = f["mapped_release_mbid"]
            album_id = get_or_create_album(
                conn, album_cache, [artist_id], raw_album,
                release_mbid=release_mbid if run_id is not None else None,
                source="listenbrainz",
            )

        rec_mbid, prefer_title = _trusted_recording_mbid(f)
        song_id = get_or_create_song(
            conn, song_cache, artist_id, raw_track, album_id=album_id,
            mbid=rec_mbid, source="listenbrainz", prefer_title=prefer_title,
        )

        if has_length and f["duration_ms"]:
            cur = conn.execute(
                "UPDATE songs SET length_ms = ?, length_source = 'listenbrainz' WHERE id = ? AND length_ms IS NULL",
                (f["duration_ms"], song_id),
            )
            if cur.rowcount:
                counts["lengths"] += 1

        conn.execute(
            """
            INSERT INTO scrobbles (
                song_id, artist_id, album_id, played_at,
                raw_artist_text, raw_track_text, raw_album_text, source
            ) VALUES (?, ?, ?, ?, ?, ?, ?, 'listenbrainz')
            """,
            (song_id, artist_id, album_id, played_at, raw_artist, raw_track, raw_album or None),
        )
        scrobble_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
        if release_mbid and run_id is not None and not credit_mismatch(conn, artist_id, release_mbid):
            conn.execute("INSERT INTO scrobble_releases (scrobble_id, release_mbid) VALUES (?, ?)", (scrobble_id, release_mbid))
        counts["imported"] += 1

    conn.commit()
    return counts


def pull(full: bool = False, max_pages: int | None = None, resolve_limit: int = RESOLVE_LIMIT,
         min_ts: int | None = None) -> None:
    load_env()
    token = require_env("LISTENBRAINZ_TOKEN")
    username = require_env("LISTENBRAINZ_USERNAME")

    conn = connect()
    has_staging = _has_staging_table(conn)
    has_length = _has_length_col(conn)

    if min_ts is not None:
        stop_ts = min_ts
        print(f"Pulling ListenBrainz listens after {datetime.fromtimestamp(stop_ts, tz=timezone.utc).isoformat()}")
    elif full:
        stop_ts = None
        print("Full ListenBrainz history pull (paced at <= 1 req/s).")
    else:
        latest_ts, last_src = most_recent_played_at(conn)
        if latest_ts is not None:
            stop_ts = max(0, latest_ts - OVERLAP_SECONDS)
            print(f"Incremental pull: fetching listens after {datetime.fromtimestamp(stop_ts, tz=timezone.utc).isoformat()} "
                  f"(48h overlap before {datetime.fromtimestamp(latest_ts, tz=timezone.utc).isoformat()}, last source: {last_src})")
        else:
            stop_ts = None
            print("Full ListenBrainz history pull (database has no scrobbles yet).")

    artist_cache: dict = {}
    album_cache: dict = {}
    song_cache: dict = {}

    run_id = start_import_run(conn, "listenbrainz")
    budget = {"left": resolve_limit}
    session = requests.Session()

    page = 1
    cursor_max_ts: int | None = None
    imported = 0
    skipped_duplicate = 0
    skipped_invalid = 0
    lengths_filled = 0
    releases_looked_up = 0
    run_error: str | None = None

    try:
        while True:
            data = fetch_page(session, token, username, max_ts=cursor_max_ts, count=PAGE_SIZE)
            payload = data.get("payload") or {}
            listens = payload.get("listens") or []
            if not listens:
                break

            # Filter out listens older than our incremental stop timestamp (keeping anything strictly
            # after stop_ts; overlap + seam deduplication handles late syncs and the Last.fm cutover).
            reached_stop = False
            if stop_ts is not None:
                filtered = []
                for item in listens:
                    ts = item.get("listened_at")
                    if ts is not None and int(ts) <= stop_ts:
                        reached_stop = True
                    else:
                        filtered.append(item)
                to_process = filtered
            else:
                to_process = listens

            if to_process:
                res = ingest_listens(
                    conn, to_process, run_id=run_id, budget=budget,
                    artist_cache=artist_cache, album_cache=album_cache, song_cache=song_cache,
                    has_staging=has_staging, has_length=has_length,
                )
                imported += res["imported"]
                skipped_duplicate += res["duplicates"]
                skipped_invalid += res["invalid"]
                lengths_filled += res["lengths"]
                releases_looked_up += res["releasesLookedUp"]

            print(f"  page {page}: {imported} imported so far ({skipped_duplicate} duplicates)")

            if reached_stop or len(listens) < PAGE_SIZE:
                break
            if max_pages and page >= max_pages:
                print(f"Stopping early at --max-pages={max_pages}")
                break

            timestamps = [int(item["listened_at"]) for item in listens if item.get("listened_at") is not None]
            if not timestamps:
                break
            oldest_ts = min(timestamps)
            # ListenBrainz max_ts is exclusive; step to oldest_ts + 1 when multiple listens share that
            # second across a page boundary, as long as the cursor still strictly decreases.
            next_max_ts = oldest_ts + 1 if (cursor_max_ts is None or oldest_ts + 1 < cursor_max_ts) and timestamps.count(oldest_ts) > 1 else oldest_ts
            if cursor_max_ts is not None and next_max_ts >= cursor_max_ts:
                break
            cursor_max_ts = next_max_ts
            page += 1
            time.sleep(REQUEST_DELAY_SECONDS)
    except Exception as exc:
        run_error = str(exc)
        raise
    finally:
        summary = {
            "imported": imported,
            "duplicates": skipped_duplicate,
            "invalid": skipped_invalid,
            "lengthsFilled": lengths_filled,
            "releasesLookedUp": releases_looked_up,
        }
        if run_error:
            summary["error"] = run_error
        if run_id is not None:
            summary["events"] = dict(conn.execute("SELECT kind, count(*) FROM import_events WHERE run_id = ? GROUP BY kind", (run_id,)).fetchall())
        finish_import_run(conn, summary)
        conn.close()

    print(
        f"Done. Imported {imported} scrobbles "
        f"(skipped {skipped_duplicate} duplicates, {skipped_invalid} invalid"
        + (f", filled {lengths_filled} song lengths" if lengths_filled else "") + ")."
    )
    if releases_looked_up or budget["left"] < resolve_limit:
        print(f"Looked up {releases_looked_up} new album editions on MusicBrainz.")
    if summary.get("events"):
        print("For review (maintenance > Inbox): " + ", ".join(f"{n} {k.replace('_', ' ')}" for k, n in sorted(summary["events"].items())))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--full", action="store_true", help="pull entire ListenBrainz history, ignoring what's already stored")
    parser.add_argument("--max-pages", type=int, default=None, help="stop after N pages (for testing)")
    parser.add_argument("--resolve-limit", type=int, default=RESOLVE_LIMIT, help="max new MusicBrainz release lookups this run")
    parser.add_argument("--min-ts", type=int, default=None, help="only import listens strictly after this Unix timestamp")
    args = parser.parse_args()
    pull(full=args.full, max_pages=args.max_pages, resolve_limit=args.resolve_limit, min_ts=args.min_ts)
