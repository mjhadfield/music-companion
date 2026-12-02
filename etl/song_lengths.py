"""
Fill in each song's length (songs.length_ms, with songs.length_source saying where it came from).

In order, cheapest and most exact first:
  1. 'tracklist'    -- the album's MusicBrainz tracklist (album_tracklists): the same recording id,
                       else the same title on the song's own album;
  2. 'pressing'     -- your record's Discogs tracklist (vinyl_details), the same title on the song's album;
  3. 'listenbrainz' -- ListenBrainz's batched recording metadata API (/1/metadata/recording/, up to
                       50 recording MBIDs per request, <=1 req/s). New listens from listenbrainz_pull.py
                       also carry duration_ms directly on ingest. A recording MBID ListenBrainz has no
                       length for is marked 'none', so it isn't asked about again.

A live / demo / remix version only takes a length matched by recording id -- never the studio track's
by title. Lengths are information, not identity: nothing is merged, renamed or linked. Existing
historical 'lastfm' lengths are kept as-is.

Usage:
    python etl/song_lengths.py                  # tracklists for every song, then ListenBrainz for up to 500
    python etl/song_lengths.py --limit 5000     # ... ListenBrainz for up to 5000 songs with recording MBIDs
    python etl/song_lengths.py --limit 0        # tracklists only
"""
import argparse
import json
import os
import sys
import time
from pathlib import Path

import requests

sys.path.insert(0, str(Path(__file__).resolve().parent / "maintenance"))
from common import connect, load_env  # noqa: E402
from titles import split_title, track_key  # noqa: E402

LB_METADATA_URL = "https://api.listenbrainz.org/1/metadata/recording/"
LB_GAP = 1.05                          # ListenBrainz asks for <= 1 request per second
LB_BATCH = 50                          # MBIDs per request
UA = {"User-Agent": "MusicCompanion/1.0 (https://github.com/mjhadfield/music-companion)"}
VARIANTS = {"live", "demo", "remix", "edit", "acoustic", "instrumental", "version"}


def _secs(duration: str) -> int | None:
    """Discogs' "4:32" / "1:02:03" -> seconds."""
    try:
        parts = [int(p) for p in str(duration or "").strip().split(":")]
    except ValueError:
        return None
    if len(parts) < 2:
        return None
    total = 0
    for p in parts:
        total = total * 60 + p
    return total or None


def _variant(title: str) -> bool:
    return bool(split_title(title)[1] & VARIANTS)


def from_tracklists(conn) -> dict[str, int]:
    """Steps 1 and 2 for every song without a length. -> counts by source."""
    filled = {"tracklist": 0, "pressing": 0}
    # 1a. the same MusicBrainz recording
    filled["tracklist"] += conn.execute("""
        UPDATE songs SET length_ms = (SELECT t.length_ms FROM album_tracklists t WHERE t.recording_mbid = songs.mbid AND t.length_ms > 0 LIMIT 1),
                         length_source = 'tracklist'
        WHERE length_ms IS NULL AND mbid IS NOT NULL
          AND EXISTS (SELECT 1 FROM album_tracklists t WHERE t.recording_mbid = songs.mbid AND t.length_ms > 0)""").rowcount
    # 1b / 2. the same title on the song's own album: MusicBrainz's tracklist, then your pressing's
    by_album: dict[int, dict[str, tuple[int, str]]] = {}
    for album_id, title, ms in conn.execute("SELECT album_id, title, length_ms FROM album_tracklists WHERE length_ms > 0"):
        by_album.setdefault(album_id, {}).setdefault(track_key(title), (ms, "tracklist"))
    for album_id, tracklist in conn.execute("SELECT v.album_id, d.tracklist FROM vinyl_holdings v JOIN vinyl_details d ON d.holding_id = v.id WHERE d.tracklist IS NOT NULL"):
        for t in json.loads(tracklist or "[]"):
            secs = _secs(t.get("duration"))
            if secs and t.get("title") and (t.get("type") or "track") == "track":
                by_album.setdefault(album_id, {}).setdefault(track_key(t["title"]), (secs * 1000, "pressing"))
    rows = conn.execute("SELECT id, title, album_id FROM songs WHERE length_ms IS NULL AND album_id IS NOT NULL").fetchall()
    for song_id, title, album_id in rows:
        hit = by_album.get(album_id, {}).get(track_key(title))
        if hit and not _variant(title):
            conn.execute("UPDATE songs SET length_ms = ?, length_source = ? WHERE id = ?", (hit[0], hit[1], song_id))
            filled[hit[1]] += 1
    conn.commit()
    return filled


def listenbrainz_lengths(session: requests.Session, token: str, mbids: list[str]) -> dict[str, int | None]:
    """Batch-fetch recording lengths (in ms) from ListenBrainz /1/metadata/recording/."""
    if not mbids:
        return {}
    headers = {**UA, "Authorization": f"Token {token}"}
    for attempt in range(4):
        try:
            resp = session.get(LB_METADATA_URL, params={"recording_mbids": ",".join(mbids)}, headers=headers, timeout=25)
        except (requests.exceptions.ConnectionError, requests.exceptions.Timeout):
            if attempt < 3:
                time.sleep(2 ** (attempt + 1))
                continue
            raise
        if resp.status_code in (429, 500, 502, 503):
            retry = resp.headers.get("Retry-After") or resp.headers.get("X-RateLimit-Reset-In")
            wait = float(retry) + 0.5 if retry and retry.replace(".", "", 1).isdigit() else 2 ** (attempt + 1)
            time.sleep(wait)
            continue
        resp.raise_for_status()
        data = resp.json() or {}
        out: dict[str, int | None] = {}
        for m in mbids:
            rec = (data.get(m) or {}).get("recording") or {}
            ms = int(rec.get("length") or 0)
            out[m] = ms or None
        return out
    return {}


def from_listenbrainz(conn, limit: int, log=print, progress=None, cancelled=lambda: False) -> dict[str, int]:
    """Step 3: ListenBrainz recording metadata for up to `limit` songs with a recording MBID, most played first."""
    load_env()
    token = os.environ.get("LISTENBRAINZ_TOKEN")
    if not token:
        log("No LISTENBRAINZ_TOKEN in .env -- skipping ListenBrainz.")
        return {"listenbrainz": 0, "none": 0}
    rows = conn.execute("""
        SELECT so.id, so.mbid, (SELECT count(*) FROM scrobbles s WHERE s.song_id = so.id) AS plays
        FROM songs so
        WHERE so.length_ms IS NULL AND so.length_source IS NULL AND so.mbid IS NOT NULL
        ORDER BY plays DESC LIMIT ?""", (limit,)).fetchall()
    got = {"listenbrainz": 0, "none": 0}
    session = requests.Session()
    done = 0
    for start in range(0, len(rows), LB_BATCH):
        if cancelled():
            log("Cancelled.")
            break
        chunk = rows[start:start + LB_BATCH]
        if progress:
            progress(done, len(rows))
        mbids = list(dict.fromkeys(r[1] for r in chunk if r[1]))
        try:
            lengths = listenbrainz_lengths(session, token, mbids)
        except Exception as exc:
            log(f"  ! ListenBrainz metadata batch failed: {exc}")
            break
        for song_id, mbid, _plays in chunk:
            ms = lengths.get(mbid)
            conn.execute("UPDATE songs SET length_ms = ?, length_source = ? WHERE id = ?",
                         (ms, "listenbrainz" if ms else "none", song_id))
            got["listenbrainz" if ms else "none"] += 1
        conn.commit()
        done += len(chunk)
        if start + LB_BATCH < len(rows):
            time.sleep(LB_GAP)
    if progress:
        progress(done, len(rows))
    return got


def tracklist_lines(conn) -> list[tuple[int, str, str, str | None]]:
    """Tracklist lines with no length and none looked up yet: [(album_id, title, artist, recording_mbid)] --
    your pressings' Discogs tracklists (often no durations) and MusicBrainz lines without one."""
    have = {(a, t) for a, t in conn.execute("SELECT album_id, title FROM track_lengths")}
    out, seen = [], set()
    for album_id, artist, tracklist in conn.execute("""SELECT v.album_id, ar.name, d.tracklist FROM vinyl_holdings v JOIN vinyl_details d ON d.holding_id = v.id
                                                       JOIN albums al ON al.id = v.album_id JOIN artists ar ON ar.id = al.artist_id WHERE d.tracklist IS NOT NULL"""):
        for t in json.loads(tracklist or "[]"):
            title = (t.get("title") or "").strip()
            if title and (t.get("type") or "track") == "track" and not _secs(t.get("duration")) and (album_id, title) not in have | seen:
                seen.add((album_id, title))
                out.append((album_id, title, artist, None))
    for album_id, title, artist, rec_mbid in conn.execute("""SELECT t.album_id, t.title, ar.name, t.recording_mbid FROM album_tracklists t JOIN albums al ON al.id = t.album_id
                                                             JOIN artists ar ON ar.id = al.artist_id WHERE coalesce(t.length_ms, 0) = 0"""):
        if (album_id, title) not in have | seen:
            seen.add((album_id, title))
            out.append((album_id, title, artist, rec_mbid))
    return out


def lines_from_songs(conn, lines) -> int:
    """A line whose song you've played and whose length is known: free."""
    known = {}
    for album_id, title, ms in conn.execute("SELECT album_id, title, length_ms FROM songs WHERE length_ms IS NOT NULL AND album_id IS NOT NULL"):
        known.setdefault((album_id, track_key(title)), ms)
    n = 0
    for album_id, title, _artist, _rec in lines:
        ms = known.get((album_id, track_key(title)))
        if ms:
            conn.execute("INSERT OR IGNORE INTO track_lengths (album_id, title, length_ms, source) VALUES (?, ?, ?, 'song')", (album_id, title, ms))
            n += 1
    conn.commit()
    return n


def lines_from_listenbrainz(conn, limit: int, log=print, cancelled=lambda: False) -> int:
    """Fill tracklist lines that have a MusicBrainz recording_mbid using batched ListenBrainz metadata."""
    load_env()
    token = os.environ.get("LISTENBRAINZ_TOKEN")
    if not token:
        return 0
    todo = [ln for ln in tracklist_lines(conn) if ln[3]][:limit]
    if not todo:
        return 0
    session, n = requests.Session(), 0
    for start in range(0, len(todo), LB_BATCH):
        if cancelled():
            break
        chunk = todo[start:start + LB_BATCH]
        mbids = list(dict.fromkeys(ln[3] for ln in chunk if ln[3]))
        try:
            lengths = listenbrainz_lengths(session, token, mbids)
        except Exception as exc:
            log(f"  ! ListenBrainz tracklist metadata batch failed: {exc}")
            break
        for album_id, title, _artist, rec_mbid in chunk:
            ms = lengths.get(rec_mbid)
            conn.execute("INSERT OR IGNORE INTO track_lengths (album_id, title, length_ms, source) VALUES (?, ?, ?, ?)",
                         (album_id, title, ms, "listenbrainz" if ms else "none"))
            n += bool(ms)
        conn.commit()
        if start + LB_BATCH < len(todo):
            time.sleep(LB_GAP)
    return n


def run(limit: int = 500, log=print, progress=None, cancelled=lambda: False) -> dict[str, int]:
    conn = connect()
    try:
        if "length_ms" not in {r[1] for r in conn.execute("PRAGMA table_info(songs)")}:
            log("Songs have no length column yet -- the maintenance server adds it when it next starts. Skipped.")
            return {}
        filled = from_tracklists(conn)
        log(f"From tracklists: {filled['tracklist']} (MusicBrainz) + {filled['pressing']} (your pressings).")
        if limit:
            lines = tracklist_lines(conn)
            got_songs = lines_from_songs(conn, lines)
            got_lb = lines_from_listenbrainz(conn, limit, log, cancelled) if lines else 0
            log(f"Tracklist lines without a length: {len(lines)} -- {got_songs} from your songs, {got_lb} from ListenBrainz.")
            got = from_listenbrainz(conn, limit, log, progress, cancelled)
            filled.update(got)
            log(f"From ListenBrainz: {got['listenbrainz']} (and {got['none']} it has no length for).")
        left = conn.execute("SELECT count(*) FROM songs WHERE length_ms IS NULL AND length_source IS NULL AND mbid IS NOT NULL").fetchone()[0]
        unmatched = conn.execute("SELECT count(*) FROM songs WHERE length_ms IS NULL AND length_source IS NULL AND mbid IS NULL").fetchone()[0]
        if left:
            log(f"{left} song(s) with recording IDs still to look up.")
        elif unmatched:
            log(f"All songs with recording IDs have been looked up ({unmatched} without a recording ID wait for tracklists or their next ListenBrainz play).")
        else:
            log("Every song has been looked up.")
        return filled
    finally:
        conn.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--limit", "--listenbrainz", "--lastfm", dest="limit", type=int, default=500, metavar="N",
                        help="look up to N songs with recording MBIDs on ListenBrainz (most played first; 0 = tracklists only)")
    args = parser.parse_args()
    try:
        run(args.limit)
    except Exception as exc:  # part of every ListenBrainz refresh: never the reason one fails
        print(f"Song lengths stopped: {exc}")
