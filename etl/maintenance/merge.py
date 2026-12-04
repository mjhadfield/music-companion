"""
The one merge engine (artists, albums, songs) plus identity edits -- every destructive change
the maintenance tool makes goes through here, and every one of them is reversible:

  * A merge writes an undo journal into merge_log.undo_json: the absorbed row exactly as it
    was, the id of every row whose foreign key it moved, every album_artists credit it dropped,
    and every alias_overrides row it inserted/updated/rekeyed. undo_merge() replays that
    backwards in one transaction.
  * An identity edit (mbid/title/year) records old -> new values in edit_log; undo_edit()
    puts the old values back.

Replaces the old "copy the whole 126MB database before every merge" safety net (65GB of
copies by September 2026) with one full snapshot per server session -- ensure_snapshot(),
called before the first write -- which is still there for anything the journal can't cover.

Every function here takes an open connection and does NOT commit: callers own the
transaction (BEGIN IMMEDIATE ... commit/rollback), so a batch of merges can be all-or-nothing.
"""
import json
import sqlite3
import threading
import time
from datetime import datetime

from common import DB_PATH

SNAPSHOT_DIR = DB_PATH.parent / ".snapshots"
SNAPSHOT_KEEP = 5
SNAPSHOT_MAX_AGE_SECONDS = 6 * 3600
_snapshot_lock = threading.Lock()
_last_snapshot_at = 0.0


class MergeError(Exception):
    """A merge/undo that can't go ahead -- message is shown to the user verbatim."""

    def __init__(self, message: str, code: str = "merge_error"):
        super().__init__(message)
        self.code = code


# -- Session snapshot ------------------------------------------------------------------------

def ensure_snapshot() -> str | None:
    """Full copy of the database via SQLite's online backup API (consistent even mid-write),
    at most once per SNAPSHOT_MAX_AGE_SECONDS per server process. Only auto-* files are ever
    pruned -- a hand-made snapshot (e.g. pre-redesign-*.sqlite) is never touched."""
    global _last_snapshot_at
    with _snapshot_lock:
        if time.monotonic() - _last_snapshot_at < SNAPSHOT_MAX_AGE_SECONDS and _last_snapshot_at:
            return None
        SNAPSHOT_DIR.mkdir(parents=True, exist_ok=True)
        dest_path = SNAPSHOT_DIR / f"auto-{datetime.now():%Y%m%d-%H%M%S}.sqlite"
        src = sqlite3.connect(DB_PATH, timeout=15)
        dest = sqlite3.connect(dest_path)
        try:
            src.backup(dest)
        finally:
            dest.close()
            src.close()
        _last_snapshot_at = time.monotonic()
        autos = sorted(SNAPSHOT_DIR.glob("auto-*.sqlite"))
        for old in autos[:-SNAPSHOT_KEEP]:
            old.unlink()
        return str(dest_path)


def labelled_snapshot(label: str) -> str:
    """An extra, named full copy -- e.g. before a big reviewed batch. Named "batch-*" so the
    auto-* pruning never touches it; the newest SNAPSHOT_KEEP batch-* copies are kept."""
    SNAPSHOT_DIR.mkdir(parents=True, exist_ok=True)
    safe = "".join(ch if ch.isalnum() or ch in "-_" else "-" for ch in label)[:40]
    dest_path = SNAPSHOT_DIR / f"batch-{datetime.now():%Y%m%d-%H%M%S}-{safe}.sqlite"
    src = sqlite3.connect(DB_PATH, timeout=15)
    dest = sqlite3.connect(dest_path)
    try:
        src.backup(dest)
    finally:
        dest.close()
        src.close()
    for old in sorted(SNAPSHOT_DIR.glob("batch-*.sqlite"))[:-SNAPSHOT_KEEP]:
        old.unlink()
    return str(dest_path)


# -- Helpers ---------------------------------------------------------------------------------

def _row_dict(conn, table: str, row_id: int) -> dict | None:
    cur = conn.execute(f"SELECT * FROM {table} WHERE id = ?", (row_id,))
    row = cur.fetchone()
    return dict(zip([d[0] for d in cur.description], row)) if row else None


def _move(conn, journal: dict, rows_moved: dict, table: str, column: str, absorbed_id: int, canonical_id: int, extra_where: str = "") -> None:
    ids = [r[0] for r in conn.execute(f"SELECT id FROM {table} WHERE {column} = ? {extra_where}", (absorbed_id,))]
    if ids:
        conn.execute(f"UPDATE {table} SET {column} = ? WHERE {column} = ? {extra_where}", (canonical_id, absorbed_id))
    journal["moved"][f"{table}.{column}"] = ids
    rows_moved[table] = rows_moved.get(table, 0) + len(ids)


def _move_album_genres(conn, journal: dict, rows_moved: dict, absorbed_id: int, canonical_id: int) -> None:
    """Genres (and removed-genre decisions) follow the album. Keyed (album, genre), so ones the
    survivor already has are dropped instead -- journaled either way for undo."""
    for table, cols in (("album_genres", "genre_id, source, votes, created_at"), ("genre_hidden", "genre_id, created_at")):
        dup = f"genre_id IN (SELECT genre_id FROM {table} WHERE album_id = ?)"
        dropped = [list(r) for r in conn.execute(f"SELECT {cols} FROM {table} WHERE album_id = ? AND {dup}", (absorbed_id, canonical_id))]
        conn.execute(f"DELETE FROM {table} WHERE album_id = ? AND {dup}", (absorbed_id, canonical_id))
        moved = [r[0] for r in conn.execute(f"SELECT genre_id FROM {table} WHERE album_id = ?", (absorbed_id,))]
        conn.execute(f"UPDATE {table} SET album_id = ? WHERE album_id = ?", (canonical_id, absorbed_id))
        journal[f"{table}_moved"], journal[f"{table}_dropped"] = moved, dropped
        rows_moved[table] = len(moved)


ARTIST_ABOUT_COLS = ("text", "original_text", "source", "edited", "wiki_url", "wiki_title", "thumbnail_url", "tagline",
                     "area", "begin_area", "formed", "ended", "type", "links_json", "changed_upstream", "fetched_at", "updated_at")


def _move_artist_extras(conn, journal: dict, rows_moved: dict, absorbed_id: int, canonical_id: int) -> None:
    """An artist's own MusicBrainz genres and its About follow it into the survivor; ones the
    survivor already has are dropped instead (the survivor's About wins) -- journaled for undo."""
    if not _has_table(conn, "artist_about"):
        return
    dup = "genre_id IN (SELECT genre_id FROM artist_mb_genres WHERE artist_id = ?)"
    dropped = [list(r) for r in conn.execute(f"SELECT genre_id, votes, fetched_at FROM artist_mb_genres WHERE artist_id = ? AND {dup}", (absorbed_id, canonical_id))]
    conn.execute(f"DELETE FROM artist_mb_genres WHERE artist_id = ? AND {dup}", (absorbed_id, canonical_id))
    moved = [r[0] for r in conn.execute("SELECT genre_id FROM artist_mb_genres WHERE artist_id = ?", (absorbed_id,))]
    conn.execute("UPDATE artist_mb_genres SET artist_id = ? WHERE artist_id = ?", (canonical_id, absorbed_id))
    journal["artist_mb_genres_moved"], journal["artist_mb_genres_dropped"] = moved, dropped
    rows_moved["artist_mb_genres"] = len(moved)
    about = conn.execute(f"SELECT {', '.join(ARTIST_ABOUT_COLS)} FROM artist_about WHERE artist_id = ?", (absorbed_id,)).fetchone()
    if about:
        if conn.execute("SELECT 1 FROM artist_about WHERE artist_id = ?", (canonical_id,)).fetchone():
            conn.execute("DELETE FROM artist_about WHERE artist_id = ?", (absorbed_id,))
            journal["artist_about_dropped"] = list(about)
        else:
            conn.execute("UPDATE artist_about SET artist_id = ? WHERE artist_id = ?", (canonical_id, absorbed_id))
            journal["artist_about_moved"] = True


def _undo_artist_extras(conn, j: dict, absorbed_id: int, canonical_id: int) -> None:
    if not _has_table(conn, "artist_about"):
        return
    moved = j.get("artist_mb_genres_moved") or []
    if moved:
        conn.execute("UPDATE artist_mb_genres SET artist_id = ? WHERE artist_id = ? AND genre_id IN (SELECT value FROM json_each(?))",
                     (absorbed_id, canonical_id, json.dumps(moved)))
    conn.executemany("INSERT OR IGNORE INTO artist_mb_genres (artist_id, genre_id, votes, fetched_at) VALUES (?, ?, ?, ?)",
                     [(absorbed_id, *r) for r in j.get("artist_mb_genres_dropped") or []])
    if j.get("artist_about_moved"):
        conn.execute("UPDATE artist_about SET artist_id = ? WHERE artist_id = ?", (absorbed_id, canonical_id))
    if j.get("artist_about_dropped"):
        conn.execute(f"INSERT OR IGNORE INTO artist_about (artist_id, {', '.join(ARTIST_ABOUT_COLS)}) VALUES (?, {', '.join('?' * len(ARTIST_ABOUT_COLS))})",
                     (absorbed_id, *j["artist_about_dropped"]))


def _has_table(conn, name: str) -> bool:
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (name,)).fetchone() is not None


def _move_album_parts(conn, journal: dict, absorbed_id: int, canonical_id: int) -> None:
    """Set links follow the album on either side (the set, or a part of one). Journaled: the
    original rows and the ones written in their place, for undo."""
    orig = [list(r) for r in conn.execute("SELECT album_id, part_album_id, position FROM album_parts WHERE album_id = ? OR part_album_id = ?",
                                          (absorbed_id, absorbed_id))]
    if not orig:
        return
    conn.execute("DELETE FROM album_parts WHERE album_id = ? OR part_album_id = ?", (absorbed_id, absorbed_id))
    inserted = []
    for a, p, pos in orig:
        a2, p2 = (canonical_id if a == absorbed_id else a), (canonical_id if p == absorbed_id else p)
        if a2 != p2 and conn.execute("INSERT OR IGNORE INTO album_parts (album_id, part_album_id, position) VALUES (?, ?, ?)", (a2, p2, pos)).rowcount:
            inserted.append([a2, p2])
    journal["album_parts"] = {"orig": orig, "inserted": inserted}


def _move_track_lengths(conn, journal: dict, rows_moved: dict, absorbed_id: int, canonical_id: int) -> None:
    """Track lengths follow the album. Keyed (album_id, title), so lines the survivor already
    has are dropped instead -- journaled either way for undo."""
    if not _has_table(conn, "track_lengths"):
        return
    dup = "title IN (SELECT title FROM track_lengths WHERE album_id = ?)"
    dropped = [list(r) for r in conn.execute(
        f"SELECT title, length_ms, source FROM track_lengths WHERE album_id = ? AND {dup}",
        (absorbed_id, canonical_id),
    )]
    conn.execute(f"DELETE FROM track_lengths WHERE album_id = ? AND {dup}", (absorbed_id, canonical_id))
    moved = [r[0] for r in conn.execute("SELECT title FROM track_lengths WHERE album_id = ?", (absorbed_id,))]
    if moved:
        conn.execute("UPDATE track_lengths SET album_id = ? WHERE album_id = ?", (canonical_id, absorbed_id))
    journal["track_lengths_moved"], journal["track_lengths_dropped"] = moved, dropped
    rows_moved["track_lengths"] = len(moved)


def set_album_parts(conn, album_id: int, part_ids: list[int], reason: str = "set of albums") -> dict:
    """The albums a set contains (see migration 011), replacing any before. [] = not a set.
    Journaled in edit_log as {"_parts": {"before", "after"}}; undo_edit puts "before" back."""
    part_ids = list(dict.fromkeys(int(p) for p in part_ids))
    album = _row_dict(conn, "albums", album_id)
    if not album:
        raise MergeError("album not found", "not_found")
    if album_id in part_ids:
        raise MergeError("A set can't contain itself.")
    for pid in part_ids:
        if not _row_dict(conn, "albums", pid):
            raise MergeError(f"album #{pid} not found", "not_found")
        if conn.execute("SELECT 1 FROM album_parts WHERE album_id = ?", (pid,)).fetchone():
            raise MergeError("That album is itself a set -- sets can't be nested.")
    if part_ids and conn.execute("SELECT 1 FROM album_parts WHERE part_album_id = ?", (album_id,)).fetchone():
        raise MergeError("This album is part of a set itself -- it can't be a set too.")
    before = [r[0] for r in conn.execute("SELECT part_album_id FROM album_parts WHERE album_id = ? ORDER BY position", (album_id,))]
    if before == part_ids:
        return {"editId": None, "parts": part_ids}
    conn.execute("DELETE FROM album_parts WHERE album_id = ?", (album_id,))
    conn.executemany("INSERT INTO album_parts (album_id, part_album_id, position) VALUES (?, ?, ?)",
                     [(album_id, pid, i) for i, pid in enumerate(part_ids)])
    edit_id = conn.execute("INSERT INTO edit_log (entity_type, entity_id, entity_name, changes_json, reason) VALUES ('album', ?, ?, ?, ?)",
                           (album_id, album["title"], json.dumps({"_parts": {"before": before, "after": part_ids}}), reason)).lastrowid
    return {"editId": edit_id, "parts": part_ids}


def _undo_parts(conn, album_id: int, d: dict) -> None:
    now = [r[0] for r in conn.execute("SELECT part_album_id FROM album_parts WHERE album_id = ? ORDER BY position", (album_id,))]
    if now != d["after"]:
        raise MergeError("The set's albums have changed again since -- undo the later change first.", "diverged")
    conn.execute("DELETE FROM album_parts WHERE album_id = ?", (album_id,))
    conn.executemany("INSERT INTO album_parts (album_id, part_album_id, position) VALUES (?, ?, ?)",
                     [(album_id, pid, i) for i, pid in enumerate(d["before"])])


def set_track_link(conn, album_id: int, track_title: str, song_id: int | None, reason: str = "tracklist match") -> dict:
    """This album's tracklist line `track_title` is song `song_id` (None: no hand match, back to
    matching by title). Replaces any link the line had. Journaled in edit_log as {"_trackLink":
    {"before": [[id, song_id], ...], "after": [id, song_id] | None, "title"}}; undo_edit puts "before" back."""
    album = _row_dict(conn, "albums", album_id)
    if not album:
        raise MergeError("album not found", "not_found")
    title = (track_title or "").strip()
    if not title:
        raise MergeError("a track title is required")
    song = None
    if song_id is not None:
        song = _row_dict(conn, "songs", song_id)
        if not song:
            raise MergeError("song not found", "not_found")
        if song["artist_id"] != album["artist_id"]:
            raise MergeError("That song is another artist's -- only this album's artist's songs can go on its tracklist.", "different_artist")
    key = title.lower()
    before = [list(r) for r in conn.execute("SELECT id, song_id FROM track_links WHERE album_id = ? AND lower(track_title) = ?", (album_id, key))]
    if [s for _i, s in before] == ([song_id] if song_id is not None else []):
        return {"editId": None}
    conn.execute("DELETE FROM track_links WHERE album_id = ? AND lower(track_title) = ?", (album_id, key))
    after = [conn.execute("INSERT INTO track_links (album_id, track_title, song_id) VALUES (?, ?, ?)",
                          (album_id, title, song_id)).lastrowid, song_id] if song_id is not None else None
    edit_id = conn.execute("INSERT INTO edit_log (entity_type, entity_id, entity_name, changes_json, reason) VALUES ('album', ?, ?, ?, ?)",
                           (album_id, album["title"], json.dumps({"_trackLink": {"title": title, "before": before, "after": after, "song": song["title"] if song_id is not None else None}}), reason)).lastrowid
    return {"editId": edit_id}


def _undo_track_link(conn, album_id: int, d: dict) -> None:
    # (id, song): a replaced link can get the same rowid back, so the id alone doesn't show a change
    now = [list(r) for r in conn.execute("SELECT id, song_id FROM track_links WHERE album_id = ? AND lower(track_title) = ?", (album_id, d["title"].lower()))]
    if now != ([d["after"]] if d["after"] is not None else []):
        raise MergeError("That track's match has changed again since -- undo the later change first.", "diverged")
    conn.execute("DELETE FROM track_links WHERE album_id = ? AND lower(track_title) = ?", (album_id, d["title"].lower()))
    for link_id, song_id in d["before"]:  # a song merged away since is gone -- nothing to put back
        if _row_dict(conn, "songs", song_id):
            conn.execute("INSERT INTO track_links (id, album_id, track_title, song_id) VALUES (?, ?, ?, ?)", (link_id, album_id, d["title"], song_id))


_TRACKLIST_COLS = "position, number, disc, title, recording_mbid, length_ms"
_TL_SOURCE_COLS = "source, release_mbid, release_title, release_date, country, format, fetched_at"


def _move_album_tracklist(conn, journal: dict, absorbed_id: int, canonical_id: int) -> None:
    """The album's MusicBrainz tracklist: the survivor keeps its own; if it has none it takes the
    absorbed album's; otherwise the absorbed one's is dropped. Journaled for undo."""
    try:
        has_own = conn.execute("SELECT 1 FROM album_tracklist_sources WHERE album_id = ?", (canonical_id,)).fetchone()
    except Exception:  # pre-migration database
        return
    if not conn.execute("SELECT 1 FROM album_tracklist_sources WHERE album_id = ?", (absorbed_id,)).fetchone():
        return
    if not has_own:
        conn.execute("UPDATE album_tracklists SET album_id = ? WHERE album_id = ?", (canonical_id, absorbed_id))
        conn.execute("UPDATE album_tracklist_sources SET album_id = ? WHERE album_id = ?", (canonical_id, absorbed_id))
        journal["tracklist_moved"] = True
        return
    journal["tracklist_dropped"] = {
        "tracks": [list(r) for r in conn.execute(f"SELECT {_TRACKLIST_COLS} FROM album_tracklists WHERE album_id = ?", (absorbed_id,))],
        "source": list(conn.execute(f"SELECT {_TL_SOURCE_COLS} FROM album_tracklist_sources WHERE album_id = ?", (absorbed_id,)).fetchone())}
    conn.execute("DELETE FROM album_tracklists WHERE album_id = ?", (absorbed_id,))
    conn.execute("DELETE FROM album_tracklist_sources WHERE album_id = ?", (absorbed_id,))


def _upsert_alias(conn, journal: dict, source: str, source_key: str, canonical_type: str, canonical_id: int, note: str) -> None:
    existing = conn.execute(
        "SELECT id, canonical_id, note FROM alias_overrides WHERE source = ? AND source_key = ? AND canonical_type = ?",
        (source, source_key, canonical_type),
    ).fetchone()
    if existing:
        if existing[1] != canonical_id:
            conn.execute("UPDATE alias_overrides SET canonical_id = ?, note = ? WHERE id = ?", (canonical_id, note, existing[0]))
            journal["alias_updated"].append([existing[0], existing[1], existing[2]])
        return
    cur = conn.execute(
        "INSERT INTO alias_overrides (source, source_key, canonical_type, canonical_id, note) VALUES (?, ?, ?, ?, ?)",
        (source, source_key, canonical_type, canonical_id, note),
    )
    journal["alias_inserted"].append(cur.lastrowid)


def _repoint_aliases(conn, journal: dict, rows_moved: dict, canonical_type: str, absorbed_id: int, canonical_id: int) -> None:
    """absorbed may itself have been an earlier merge's target -- repoint those overrides."""
    rows = conn.execute(
        "SELECT id FROM alias_overrides WHERE canonical_type = ? AND canonical_id = ?", (canonical_type, absorbed_id)
    ).fetchall()
    for (alias_id,) in rows:
        conn.execute("UPDATE alias_overrides SET canonical_id = ? WHERE id = ?", (canonical_id, alias_id))
        journal["alias_updated"].append([alias_id, absorbed_id, None])
    rows_moved["alias_overrides_repointed"] = len(rows)


# Which import sources look albums/songs up by (artist id, lowercased title) -- and which raw
# columns hold the text each source used.
_RAW_TITLE_SOURCES = {
    "albums": [("listenbrainz", "SELECT DISTINCT raw_album_text FROM scrobbles WHERE album_id = ?"),
               ("discogs", "SELECT DISTINCT raw_title_text FROM vinyl_holdings WHERE album_id = ?")],
    "songs": [("listenbrainz", "SELECT DISTINCT raw_track_text FROM scrobbles WHERE song_id = ?"),
              ("setlistfm", "SELECT DISTINCT raw_song_text FROM setlist_songs WHERE song_id = ?")],
}


_RAW_ARTIST_SOURCES = [
    ("listenbrainz", "SELECT DISTINCT raw_artist_text FROM scrobbles WHERE artist_id = ?"),
    ("setlistfm", "SELECT DISTINCT raw_artist_text FROM setlists WHERE artist_id = ?"),
    ("discogs", "SELECT DISTINCT raw_artist_text FROM vinyl_holdings vh JOIN albums al ON al.id = vh.album_id WHERE al.artist_id = ?"),
]


def alias_old_artist_names(conn, row: dict, new_name: str) -> list[int]:
    """Importers match artists by exact lowercased name when no MBID is present -- before renaming
    an artist, route its old name and every raw artist spelling pointing at it to this row."""
    new_key = (new_name or "").strip().lower()
    inserted = []
    for source, query in _RAW_ARTIST_SOURCES:
        raws = {row["name"]} | {r[0] for r in conn.execute(query, (row["id"],)) if r[0]}
        for raw in raws:
            raw_key = raw.strip().lower()
            if not raw_key or raw_key == new_key:
                continue
            if conn.execute(
                "SELECT 1 FROM alias_overrides WHERE source = ? AND source_key = ? AND canonical_type = 'artist'",
                (source, raw_key),
            ).fetchone():
                continue
            cur = conn.execute(
                "INSERT INTO alias_overrides (source, source_key, canonical_type, canonical_id, note) VALUES (?, ?, 'artist', ?, ?)",
                (source, raw_key, row["id"], f"renamed to {new_name!r} on {datetime.now():%Y-%m-%d}"),
            )
            inserted.append(cur.lastrowid)
    return inserted


def alias_old_titles(conn, table: str, row: dict, new_title: str) -> list[int]:
    """Importers find an album/song by exact (artist, title) -- so renaming one would make the
    next import of its OLD spelling create a fresh duplicate. Before a rename, route every
    spelling the row is currently known by (its old title + each source's raw text) to it via
    alias_overrides. Existing overrides are never overwritten. Returns the inserted alias ids.
    (Harmless to leave behind if the rename is undone: they point at this same row.)"""
    if table not in _RAW_TITLE_SOURCES:
        return []
    ctype = "album" if table == "albums" else "song"
    new_key = (new_title or "").strip().lower()
    inserted = []
    for source, query in _RAW_TITLE_SOURCES[table]:
        raws = {row["title"]} | {r[0] for r in conn.execute(query, (row["id"],)) if r[0]}
        for raw in raws:
            raw_key = raw.strip().lower()
            if not raw_key or raw_key == new_key:
                continue
            key = f"{row['artist_id']}:{raw_key}"
            if conn.execute("SELECT 1 FROM alias_overrides WHERE source = ? AND source_key = ? AND canonical_type = ?",
                            (source, key, ctype)).fetchone():
                continue
            cur = conn.execute(
                "INSERT INTO alias_overrides (source, source_key, canonical_type, canonical_id, note) VALUES (?, ?, ?, ?, ?)",
                (source, key, ctype, row["id"], f"renamed to {new_title!r} on {datetime.now():%Y-%m-%d}"))
            inserted.append(cur.lastrowid)
    return inserted


def _set_canonical_fields(conn, journal: dict, table: str, canonical_id: int, fields: dict) -> None:
    """Change fields on the surviving row, remembering what they were (for undo)."""
    if not fields:
        return
    before = _row_dict(conn, table, canonical_id)
    if "title" in fields and fields["title"] != before["title"]:
        journal["alias_inserted"] += alias_old_titles(conn, table, before, fields["title"])
    if "name" in fields and table == "artists" and fields["name"] != before["name"]:
        journal["alias_inserted"] += alias_old_artist_names(conn, before, fields["name"])
    journal["canonical_before"].update({k: before[k] for k in fields if k not in journal["canonical_before"]})
    sets = ", ".join(f"{k} = ?" for k in fields)
    conn.execute(f"UPDATE {table} SET {sets} WHERE id = ?", (*fields.values(), canonical_id))


def _new_journal(absorbed_row: dict) -> dict:
    return {
        "absorbed_row": absorbed_row, "moved": {}, "notes": [],
        "album_artists_deleted": [], "album_artists_moved": [],
        "alias_inserted": [], "alias_updated": [], "alias_rekeyed": [], "alias_deleted": [],
        "canonical_before": {},
    }


def _log_merge(conn, entity_type: str, absorbed: dict, name_field: str, canonical: dict, rows_moved: dict, journal: dict) -> int:
    cur = conn.execute(
        """
        INSERT INTO merge_log (entity_type, absorbed_id, absorbed_name, absorbed_mbid,
                               canonical_id, canonical_name, rows_moved_json, undo_json)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (entity_type, absorbed["id"], absorbed[name_field], absorbed.get("mbid"), canonical["id"], canonical[name_field],
         json.dumps(rows_moved), json.dumps(journal)),
    )
    return cur.lastrowid


def _load_pair(conn, table: str, absorbed_id: int, canonical_id: int) -> tuple[dict, dict]:
    if not absorbed_id or not canonical_id:
        raise MergeError("absorbedId and canonicalId are required")
    if absorbed_id == canonical_id:
        raise MergeError("absorbedId and canonicalId must differ")
    absorbed = _row_dict(conn, table, absorbed_id)
    canonical = _row_dict(conn, table, canonical_id)
    if not absorbed or not canonical:
        raise MergeError(f"both ids must be existing {table}", "not_found")
    return absorbed, canonical


def _note_rows(conn, journal, rows_moved, entity_type, absorbed_id, canonical_id):
    ids = [r[0] for r in conn.execute("SELECT id FROM notes WHERE entity_type = ? AND entity_id = ?", (entity_type, absorbed_id))]
    if ids:
        conn.execute("UPDATE notes SET entity_id = ? WHERE entity_type = ? AND entity_id = ?", (canonical_id, entity_type, absorbed_id))
    journal["notes"] = ids
    rows_moved["notes"] = len(ids)


# -- Merges ----------------------------------------------------------------------------------

def merge_artists(conn, absorbed_id: int, canonical_id: int) -> dict:
    absorbed, canonical = _load_pair(conn, "artists", absorbed_id, canonical_id)
    if absorbed["mbid"] and canonical["mbid"] and absorbed["mbid"] != canonical["mbid"]:
        raise MergeError(
            "Both artists have different MusicBrainz ids -- artist mbids are trusted, so these are "
            "treated as different artists. Correct one of the mbids first if one is wrong.",
            "distinct_mbids",
        )
    journal, rows_moved = _new_journal(absorbed), {}

    # album_artists: PK (album_id, artist_id) -- drop absorbed's credit where canonical is
    # already credited on the same album, then reassign what's left.
    dropped = conn.execute(
        "SELECT album_id, artist_id, position FROM album_artists WHERE artist_id = ? "
        "AND album_id IN (SELECT album_id FROM album_artists WHERE artist_id = ?)",
        (absorbed_id, canonical_id),
    ).fetchall()
    conn.execute(
        "DELETE FROM album_artists WHERE artist_id = ? AND album_id IN (SELECT album_id FROM album_artists WHERE artist_id = ?)",
        (absorbed_id, canonical_id),
    )
    journal["album_artists_deleted"] = [list(r) for r in dropped]
    moved_aa = [r[0] for r in conn.execute("SELECT album_id FROM album_artists WHERE artist_id = ?", (absorbed_id,))]
    conn.execute("UPDATE album_artists SET artist_id = ? WHERE artist_id = ?", (canonical_id, absorbed_id))
    journal["album_artists_moved"] = moved_aa
    rows_moved["album_artists_collisions_dropped"] = len(dropped)
    rows_moved["album_artists_reassigned"] = len(moved_aa)

    for table in ("albums", "songs", "scrobbles", "setlists", "artist_mb_aliases", "artist_links"):
        _move(conn, journal, rows_moved, table, "artist_id", absorbed_id, canonical_id)
    _move(conn, journal, rows_moved, "artist_links", "linked_artist_id", absorbed_id, canonical_id)
    _note_rows(conn, journal, rows_moved, "artist", absorbed_id, canonical_id)
    _repoint_aliases(conn, journal, rows_moved, "artist", absorbed_id, canonical_id)

    # Album/song overrides are keyed "<artist id>:<title>" -- and live cover overrides are keyed
    # "cover:<performer id>:<title>" -- rekey absorbed's to canonical so they keep matching after this merge.
    for old_prefix, new_prefix, ctypes in (
        (f"{absorbed_id}:", f"{canonical_id}:", ("album", "song")),
        (f"cover:{absorbed_id}:", f"cover:{canonical_id}:", ("song",)),
    ):
        marks = ",".join("?" * len(ctypes))
        for alias_id, source, key, ctype, cid, note in conn.execute(
            f"SELECT id, source, source_key, canonical_type, canonical_id, note FROM alias_overrides "
            f"WHERE canonical_type IN ({marks}) AND substr(source_key, 1, ?) = ?",
            (*ctypes, len(old_prefix), old_prefix),
        ).fetchall():
            new_key = f"{new_prefix}{key[len(old_prefix):]}"
            clash = conn.execute(
                "SELECT 1 FROM alias_overrides WHERE source = ? AND source_key = ? AND canonical_type = ?",
                (source, new_key, ctype),
            ).fetchone()
            if clash:  # canonical already has an override for that exact title -- it wins
                conn.execute("DELETE FROM alias_overrides WHERE id = ?", (alias_id,))
                journal["alias_deleted"].append([alias_id, source, key, ctype, cid, note])
            else:
                conn.execute("UPDATE alias_overrides SET source_key = ? WHERE id = ?", (new_key, alias_id))
                journal["alias_rekeyed"].append([alias_id, key])

    note = f"merged from duplicate artist id {absorbed_id} on {datetime.now():%Y-%m-%d}"
    for source in ("listenbrainz", "setlistfm", "discogs"):
        _upsert_alias(conn, journal, source, absorbed["name"].strip().lower(), "artist", canonical_id, note)

    _move_artist_extras(conn, journal, rows_moved, absorbed_id, canonical_id)
    conn.execute("DELETE FROM artists WHERE id = ?", (absorbed_id,))
    if absorbed["mbid"] and not canonical["mbid"]:
        _set_canonical_fields(conn, journal, "artists", canonical_id, {"mbid": absorbed["mbid"]})
    log_id = _log_merge(conn, "artist", absorbed, "name", canonical, rows_moved, journal)
    return {"logId": log_id, "absorbedId": absorbed_id, "absorbedName": absorbed["name"],
            "canonicalId": canonical_id, "canonicalName": canonical["name"], "rowsMoved": rows_moved}


def merge_albums(conn, absorbed_id: int, canonical_id: int, identity: dict | None = None) -> dict:
    """`identity` ({mbid, title, year}, all optional) is applied to the survivor after the
    absorbed row is gone -- so an mbid the absorbed album held can move to whichever album was
    picked as primary, in the same transaction. Without it, the survivor adopts the absorbed
    album's mbid only if it has none of its own."""
    absorbed, canonical = _load_pair(conn, "albums", absorbed_id, canonical_id)
    if absorbed["artist_id"] != canonical["artist_id"]:
        raise MergeError("These albums belong to different artists -- only albums by the same artist can be merged.", "different_artist")
    journal, rows_moved = _new_journal(absorbed), {}

    dropped = conn.execute(
        "SELECT album_id, artist_id, position FROM album_artists WHERE album_id = ? "
        "AND artist_id IN (SELECT artist_id FROM album_artists WHERE album_id = ?)",
        (absorbed_id, canonical_id),
    ).fetchall()
    conn.execute(
        "DELETE FROM album_artists WHERE album_id = ? AND artist_id IN (SELECT artist_id FROM album_artists WHERE album_id = ?)",
        (absorbed_id, canonical_id),
    )
    journal["album_artists_deleted"] = [list(r) for r in dropped]
    moved_aa = [r[0] for r in conn.execute("SELECT artist_id FROM album_artists WHERE album_id = ?", (absorbed_id,))]
    conn.execute("UPDATE album_artists SET album_id = ? WHERE album_id = ?", (canonical_id, absorbed_id))
    journal["album_artists_moved"] = moved_aa
    rows_moved["album_artists_collisions_dropped"] = len(dropped)
    rows_moved["album_artists_reassigned"] = len(moved_aa)

    for table in ("songs", "vinyl_holdings", "scrobbles", "album_releases", "track_links"):  # editions / hand-matched tracks follow the album
        _move(conn, journal, rows_moved, table, "album_id", absorbed_id, canonical_id)
    _move_album_genres(conn, journal, rows_moved, absorbed_id, canonical_id)
    _move_album_tracklist(conn, journal, absorbed_id, canonical_id)
    _move_album_parts(conn, journal, absorbed_id, canonical_id)
    _move_track_lengths(conn, journal, rows_moved, absorbed_id, canonical_id)
    _note_rows(conn, journal, rows_moved, "album", absorbed_id, canonical_id)
    _repoint_aliases(conn, journal, rows_moved, "album", absorbed_id, canonical_id)

    # Close the loop for future imports: an override per raw title the *moved* rows were known
    # by in each source, keyed on the artist id (see get_or_create_album's docstring).
    note = f"merged from duplicate album id {absorbed_id} on {datetime.now():%Y-%m-%d}"
    moved_vinyl = journal["moved"].get("vinyl_holdings.album_id", [])
    moved_scrobbles = journal["moved"].get("scrobbles.album_id", [])
    titles = {"discogs": {absorbed["title"]}, "listenbrainz": {absorbed["title"]}}
    if moved_vinyl:
        titles["discogs"] |= {r[0] for r in conn.execute(
            f"SELECT DISTINCT raw_title_text FROM vinyl_holdings WHERE id IN ({','.join('?' * len(moved_vinyl))})", moved_vinyl)}
    if moved_scrobbles:
        titles["listenbrainz"] |= {r[0] for r in conn.execute(
            "SELECT DISTINCT raw_album_text FROM scrobbles WHERE album_id = ? AND raw_album_text IS NOT NULL "
            "AND id IN (SELECT value FROM json_each(?))", (canonical_id, json.dumps(moved_scrobbles)))}
    for source, raw_titles in titles.items():
        for raw in raw_titles:
            if raw and raw.strip():
                _upsert_alias(conn, journal, source, f"{absorbed['artist_id']}:{raw.strip().lower()}", "album", canonical_id, note)

    conn.execute("DELETE FROM albums WHERE id = ?", (absorbed_id,))

    fields = {}
    identity = identity or {}
    if identity.get("mbid"):
        fields["mbid"] = identity["mbid"]
    elif absorbed["mbid"] and not canonical["mbid"]:
        fields["mbid"] = absorbed["mbid"]
    if identity.get("title"):
        fields["title"] = identity["title"]
    if identity.get("year"):
        fields["year"] = int(identity["year"])
    if "mbid" in fields and fields["mbid"] != canonical["mbid"]:
        clash = conn.execute("SELECT id, title FROM albums WHERE mbid = ? AND id != ?", (fields["mbid"], canonical_id)).fetchone()
        if clash:
            raise MergeError(f'That mbid is still linked to "{clash[1]}" -- merge that album too, or pick another id.', "mbid_conflict")
        # Old art may be for a different pressing -- let the next sweep refetch under the new id.
        fields.update({"cover_status": None, "cover_updated_at": None})
    fields = {k: v for k, v in fields.items() if canonical.get(k) != v}
    _set_canonical_fields(conn, journal, "albums", canonical_id, fields)

    log_id = _log_merge(conn, "album", absorbed, "title", canonical, rows_moved, journal)
    return {"logId": log_id, "absorbedId": absorbed_id, "absorbedTitle": absorbed["title"],
            "canonicalId": canonical_id, "canonicalTitle": fields.get("title", canonical["title"]), "rowsMoved": rows_moved}


def merge_songs(conn, absorbed_id: int, canonical_id: int, identity: dict | None = None) -> dict:
    """`identity` ({title, mbid}, optional) renames the survivor -- e.g. the studio "Creeping Death
    (Remastered)" absorbing the setlist's "Creeping Death" can end up called just "Creeping
    Death". Old spellings keep routing to it (alias_old_titles, journaled for undo)."""
    absorbed, canonical = _load_pair(conn, "songs", absorbed_id, canonical_id)
    if absorbed["artist_id"] != canonical["artist_id"]:
        raise MergeError("These songs belong to different artists -- only songs by the same artist can be merged.", "different_artist")
    journal, rows_moved = _new_journal(absorbed), {}

    _move(conn, journal, rows_moved, "scrobbles", "song_id", absorbed_id, canonical_id)
    _move(conn, journal, rows_moved, "setlist_songs", "song_id", absorbed_id, canonical_id)
    _move(conn, journal, rows_moved, "song_tracks", "song_id", absorbed_id, canonical_id)  # track ids follow the song
    _move(conn, journal, rows_moved, "track_links", "song_id", absorbed_id, canonical_id)  # so do hand-matched tracklist lines
    _note_rows(conn, journal, rows_moved, "song", absorbed_id, canonical_id)
    _repoint_aliases(conn, journal, rows_moved, "song", absorbed_id, canonical_id)

    note = f"merged from duplicate song id {absorbed_id} on {datetime.now():%Y-%m-%d}"
    moved_sc = journal["moved"].get("scrobbles.song_id", [])
    moved_sl = journal["moved"].get("setlist_songs.song_id", [])
    titles = {"listenbrainz": {absorbed["title"]}, "setlistfm": {absorbed["title"]}}
    if moved_sc:
        titles["listenbrainz"] |= {r[0] for r in conn.execute(
            "SELECT DISTINCT raw_track_text FROM scrobbles WHERE id IN (SELECT value FROM json_each(?))", (json.dumps(moved_sc),))}
    if moved_sl:
        titles["setlistfm"] |= {r[0] for r in conn.execute(
            "SELECT DISTINCT raw_song_text FROM setlist_songs WHERE id IN (SELECT value FROM json_each(?))", (json.dumps(moved_sl),))}
    for source, raw_titles in titles.items():
        for raw in raw_titles:
            if raw and raw.strip():
                _upsert_alias(conn, journal, source, f"{absorbed['artist_id']}:{raw.strip().lower()}", "song", canonical_id, note)

    conn.execute("DELETE FROM songs WHERE id = ?", (absorbed_id,))
    fields = {}
    if identity and identity.get("mbid"):
        fields["mbid"] = identity["mbid"]
    elif absorbed["mbid"] and not canonical["mbid"]:
        fields["mbid"] = absorbed["mbid"]
    if fields.get("mbid") and fields["mbid"] != canonical["mbid"]:
        clash = conn.execute("SELECT id, title FROM songs WHERE mbid = ? AND id != ?", (fields["mbid"], canonical_id)).fetchone()
        if clash:
            raise MergeError(f'That recording id is still linked to "{clash[1]}" -- merge that song too.', "mbid_conflict")
    if absorbed["album_id"] and not canonical["album_id"]:
        fields["album_id"] = absorbed["album_id"]
    if identity and identity.get("title") and identity["title"] != canonical["title"]:
        fields["title"] = identity["title"]
    _set_canonical_fields(conn, journal, "songs", canonical_id, fields)

    log_id = _log_merge(conn, "song", absorbed, "title", canonical, rows_moved, journal)
    return {"logId": log_id, "absorbedId": absorbed_id, "absorbedTitle": absorbed["title"],
            "canonicalId": canonical_id, "canonicalTitle": fields.get("title", canonical["title"]), "rowsMoved": rows_moved}


# -- Undo ------------------------------------------------------------------------------------

_TABLE = {"artist": "artists", "album": "albums", "song": "songs", "vinyl": "vinyl_holdings"}


def undo_merge(conn, log_id: int) -> dict:
    row = conn.execute(
        "SELECT entity_type, absorbed_id, canonical_id, undo_json, undone_at, absorbed_name, canonical_name FROM merge_log WHERE id = ?",
        (log_id,),
    ).fetchone()
    if not row:
        raise MergeError("merge not found", "not_found")
    entity_type, absorbed_id, canonical_id, undo_json, undone_at, absorbed_name, canonical_name = row
    if undone_at:
        raise MergeError("This merge was already undone.", "already_undone")
    if not undo_json:
        raise MergeError("This merge predates the undo journal -- it can only be reversed by restoring a snapshot.", "no_journal")
    j = json.loads(undo_json)
    table = _TABLE[entity_type]

    if not conn.execute(f"SELECT 1 FROM {table} WHERE id = ?", (canonical_id,)).fetchone():
        raise MergeError(f'"{canonical_name}" has itself been merged away since -- undo that later merge first.', "canonical_gone")
    if conn.execute(f"SELECT 1 FROM {table} WHERE id = ?", (absorbed_id,)).fetchone():
        raise MergeError("The absorbed row's id is in use again -- can't restore it.", "id_in_use")

    # Every moved row that still exists must still point at canonical -- if a later action moved
    # it elsewhere, reversing this one would silently clobber that.
    skipped = 0
    for key, ids in j["moved"].items():
        tbl, col = key.split(".")
        if not ids:
            continue
        current = dict(conn.execute(f"SELECT id, {col} FROM {tbl} WHERE id IN (SELECT value FROM json_each(?))", (json.dumps(ids),)).fetchall())
        wrong = [i for i, v in current.items() if v != canonical_id]
        if wrong:
            raise MergeError(f"{len(wrong)} {tbl} row(s) have been moved again since this merge -- undo the later change first.", "diverged")
        skipped += len(ids) - len(current)  # re-imported since (e.g. a setlist refresh) -- nothing to move back

    # Canonical first: a field it adopted (e.g. the absorbed row's mbid) must be released
    # before the absorbed row can have it back under the UNIQUE constraint.
    before = j["canonical_before"]
    if before:
        conn.execute(f"UPDATE {table} SET {', '.join(f'{k} = ?' for k in before)} WHERE id = ?", (*before.values(), canonical_id))
    absorbed_mbid = j["absorbed_row"].get("mbid")
    if absorbed_mbid and table in _UNIQUE_MBID:
        if conn.execute(f"SELECT 1 FROM {table} WHERE mbid = ?", (absorbed_mbid,)).fetchone():
            raise MergeError("The absorbed row's MusicBrainz id is now used by another row -- clear or undo that first.", "mbid_conflict")
    cols = list(j["absorbed_row"])
    conn.execute(f"INSERT INTO {table} ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})", [j["absorbed_row"][c] for c in cols])

    for key, ids in j["moved"].items():
        tbl, col = key.split(".")
        if ids:
            conn.execute(f"UPDATE {tbl} SET {col} = ? WHERE {col} = ? AND id IN (SELECT value FROM json_each(?))",
                         (absorbed_id, canonical_id, json.dumps(ids)))
    if j["notes"]:
        conn.execute("UPDATE notes SET entity_id = ? WHERE id IN (SELECT value FROM json_each(?))", (absorbed_id, json.dumps(j["notes"])))

    if entity_type == "artist":
        for album_id in j["album_artists_moved"]:
            conn.execute("UPDATE album_artists SET artist_id = ? WHERE album_id = ? AND artist_id = ?", (absorbed_id, album_id, canonical_id))
        _undo_artist_extras(conn, j, absorbed_id, canonical_id)
    elif entity_type == "album":
        for artist_id in j["album_artists_moved"]:
            conn.execute("UPDATE album_artists SET album_id = ? WHERE artist_id = ? AND album_id = ?", (absorbed_id, artist_id, canonical_id))
    for album_id, artist_id, position in j["album_artists_deleted"]:
        conn.execute("INSERT OR IGNORE INTO album_artists (album_id, artist_id, position) VALUES (?, ?, ?)", (album_id, artist_id, position))
    if entity_type == "album" and j.get("tracklist_moved"):
        conn.execute("UPDATE album_tracklists SET album_id = ? WHERE album_id = ?", (absorbed_id, canonical_id))
        conn.execute("UPDATE album_tracklist_sources SET album_id = ? WHERE album_id = ?", (absorbed_id, canonical_id))
    if entity_type == "album" and j.get("tracklist_dropped"):
        d = j["tracklist_dropped"]
        conn.executemany(f"INSERT OR IGNORE INTO album_tracklists (album_id, {_TRACKLIST_COLS}) VALUES (?, ?, ?, ?, ?, ?, ?)",
                         [(absorbed_id, *t) for t in d["tracks"]])
        conn.execute(f"INSERT OR IGNORE INTO album_tracklist_sources (album_id, {_TL_SOURCE_COLS}) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                     (absorbed_id, *d["source"]))
    if entity_type == "album" and j.get("album_parts"):  # set links went with the album
        for a, p in j["album_parts"]["inserted"]:
            conn.execute("DELETE FROM album_parts WHERE album_id = ? AND part_album_id = ?", (a, p))
        conn.executemany("INSERT OR IGNORE INTO album_parts (album_id, part_album_id, position) VALUES (?, ?, ?)",
                         [tuple(r) for r in j["album_parts"]["orig"]])
    if entity_type == "album":  # genres and track lengths went with the album
        if _has_table(conn, "track_lengths"):
            moved_tl = j.get("track_lengths_moved") or []
            if moved_tl:
                conn.execute(
                    "UPDATE track_lengths SET album_id = ? WHERE album_id = ? AND title IN (SELECT value FROM json_each(?))",
                    (absorbed_id, canonical_id, json.dumps(moved_tl)),
                )
            for title, length_ms, source in j.get("track_lengths_dropped") or []:
                conn.execute(
                    "INSERT OR IGNORE INTO track_lengths (album_id, title, length_ms, source) VALUES (?, ?, ?, ?)",
                    (absorbed_id, title, length_ms, source),
                )
        for table, cols in (("album_genres", "genre_id, source, votes, created_at"), ("genre_hidden", "genre_id, created_at")):
            moved = j.get(f"{table}_moved") or []
            if moved:
                conn.execute(f"UPDATE {table} SET album_id = ? WHERE album_id = ? AND genre_id IN (SELECT value FROM json_each(?))",
                             (absorbed_id, canonical_id, json.dumps(moved)))
            for row in j.get(f"{table}_dropped") or []:
                conn.execute(f"INSERT OR IGNORE INTO {table} (album_id, {cols}) VALUES (?, {', '.join('?' * len(row))})", (absorbed_id, *row))

    if j["alias_inserted"]:
        conn.execute("DELETE FROM alias_overrides WHERE id IN (SELECT value FROM json_each(?))", (json.dumps(j["alias_inserted"]),))
    for alias_id, old_canonical, old_note in j["alias_updated"]:
        if old_note is None:
            conn.execute("UPDATE alias_overrides SET canonical_id = ? WHERE id = ?", (old_canonical, alias_id))
        else:
            conn.execute("UPDATE alias_overrides SET canonical_id = ?, note = ? WHERE id = ?", (old_canonical, old_note, alias_id))
    for alias_id, old_key in j["alias_rekeyed"]:
        conn.execute("UPDATE alias_overrides SET source_key = ? WHERE id = ?", (old_key, alias_id))
    for alias_id, source, key, ctype, cid, note in j["alias_deleted"]:
        conn.execute("INSERT OR IGNORE INTO alias_overrides (id, source, source_key, canonical_type, canonical_id, note) VALUES (?, ?, ?, ?, ?, ?)",
                     (alias_id, source, key, ctype, cid, note))

    conn.execute("UPDATE merge_log SET undone_at = datetime('now') WHERE id = ?", (log_id,))
    return {"logId": log_id, "entityType": entity_type, "restoredId": absorbed_id, "restoredName": absorbed_name,
            "canonicalName": canonical_name, "skippedReimported": skipped}


# -- Identity edits --------------------------------------------------------------------------

EDITABLE = {"artists": {"mbid", "name"}, "albums": {"mbid", "title", "year", "cover_status", "cover_updated_at", "release_type", "release_type_source"},
            "songs": {"mbid", "title", "album_id", "length_source"}, "vinyl_holdings": {"album_id", "mb_release_id", "disc_colour", "cover_file", "display_title", "release_year",
                               # the Discogs-owned fields: changed only by applying a "Changed on Discogs" Inbox item
                               "media_condition", "sleeve_condition", "rating", "notes", "catalog_number", "label", "format", "date_added",
                               "press_kind", "press_year"}}
_NAME_FIELD = {"artists": "name", "albums": "title", "songs": "title", "vinyl_holdings": "raw_title_text"}
_UNIQUE_MBID = {"artists", "albums", "songs"}  # vinyl_holdings.mb_release_id is deliberately not unique


def edit_entity(conn, entity_type: str, entity_id: int, changes: dict, reason: str) -> dict:
    """Apply field changes to one artist/album/song, recording old values in edit_log.
    Returns {"editId", "changes"} (only fields that actually changed). Raises MergeError with
    code "mbid_conflict" (and .conflict set) if the new mbid is already taken."""
    table = _TABLE[entity_type]
    row = _row_dict(conn, table, entity_id)
    if not row:
        raise MergeError(f"{entity_type} not found", "not_found")
    unknown = set(changes) - EDITABLE[table]
    if unknown:
        raise MergeError(f"can't edit {sorted(unknown)} here")
    row_keys = set(row.keys())
    if (
        table == "songs"
        and "mbid" in changes
        and changes["mbid"]
        and changes["mbid"] != row["mbid"]
        and "length_source" not in changes
        and "length_ms" in row_keys
        and "length_source" in row_keys
        and row["length_ms"] is None
        and row["length_source"] == "none"
    ):
        changes = {**changes, "length_source": None}
    diff = {k: [row[k], v] for k, v in changes.items() if row[k] != v}
    if not diff:
        return {"editId": None, "changes": {}}
    if "mbid" in diff and diff["mbid"][1] and table in _UNIQUE_MBID:
        clash = conn.execute(f"SELECT id, {_NAME_FIELD[table]} FROM {table} WHERE mbid = ? AND id != ?", (diff["mbid"][1], entity_id)).fetchone()
        if clash:
            err = MergeError(f'That MusicBrainz id is already linked to "{clash[1]}" in your library.', "mbid_conflict")
            err.conflict = {"id": clash[0], "name": clash[1]}
            raise err
    if "title" in diff:
        alias_old_titles(conn, table, row, diff["title"][1])
    if "name" in diff and table == "artists":
        alias_old_artist_names(conn, row, diff["name"][1])
    conn.execute(f"UPDATE {table} SET {', '.join(f'{k} = ?' for k in diff)} WHERE id = ?", (*[v[1] for v in diff.values()], entity_id))
    cur = conn.execute(
        "INSERT INTO edit_log (entity_type, entity_id, entity_name, changes_json, reason) VALUES (?, ?, ?, ?, ?)",
        (entity_type, entity_id, row[_NAME_FIELD[table]], json.dumps(diff), reason),
    )
    return {"editId": cur.lastrowid, "changes": diff}


def relink_live(conn, from_song: int, to_song: int, performer_id: int, reason: str, created_song: bool = False) -> int:
    """Point ONE band's live plays of a song at a different song -- the case merges can't cover:
    setlist.fm files a cover under its original artist (Anthrax playing "Antisocial" lands on
    Trust's song), but the band's own studio recording is the version that matters. Only this
    performer's setlist entries move; the original artist's song, scrobbles and own shows stay
    exactly as they are. A performer-scoped alias ("cover:<performer>:<title>") makes
    setlist.fm's next re-pull link them the same way. Journaled in edit_log for undo."""
    src = _row_dict(conn, "songs", from_song)
    dst = _row_dict(conn, "songs", to_song)
    if not src or not dst:
        raise MergeError("both songs must exist", "not_found")
    rows = conn.execute(
        """SELECT ss.id, ss.raw_song_text FROM setlist_songs ss JOIN setlists st ON st.id = ss.setlist_id
           WHERE ss.song_id = ? AND st.artist_id = ?""", (from_song, performer_id)).fetchall()
    if not rows:
        raise MergeError("that band has no live plays of this song to re-link", "not_found")
    ids = [r[0] for r in rows]
    conn.execute(f"UPDATE setlist_songs SET song_id = ? WHERE id IN ({','.join('?' * len(ids))})", (to_song, *ids))
    alias_inserted, alias_updated = [], []
    for raw in {r[1] for r in rows if r[1]}:
        key = f"cover:{performer_id}:{raw.strip().lower()}"
        existing = conn.execute("SELECT id, canonical_id FROM alias_overrides WHERE source = 'setlistfm' AND source_key = ? AND canonical_type = 'song'",
                                (key,)).fetchone()
        if existing:
            if existing[1] != to_song:
                conn.execute("UPDATE alias_overrides SET canonical_id = ? WHERE id = ?", (to_song, existing[0]))
                alias_updated.append([existing[0], existing[1]])
        else:
            cur = conn.execute("INSERT INTO alias_overrides (source, source_key, canonical_type, canonical_id, note) VALUES ('setlistfm', ?, 'song', ?, ?)",
                               (key, to_song, f"live re-link for performer {performer_id} on {datetime.now():%Y-%m-%d}"))
            alias_inserted.append(cur.lastrowid)
    detail = {"from": from_song, "to": to_song, "performer": performer_id, "setlistSongIds": ids, "aliasInserted": alias_inserted,
              "aliasUpdated": alias_updated, "createdSong": to_song if created_song else None, "toTitle": dst["title"]}
    cur = conn.execute("INSERT INTO edit_log (entity_type, entity_id, entity_name, changes_json, reason) VALUES ('song', ?, ?, ?, ?)",
                       (from_song, src["title"], json.dumps({"_relink": detail}), reason))
    return cur.lastrowid


def _undo_relink(conn, d: dict) -> None:
    ids = d["setlistSongIds"]
    current = dict(conn.execute(f"SELECT id, song_id FROM setlist_songs WHERE id IN ({','.join('?' * len(ids))})", ids).fetchall())
    if any(v != d["to"] for v in current.values()):
        raise MergeError("Some of those live plays have been re-linked again since -- undo the later change first.", "diverged")
    if not conn.execute("SELECT 1 FROM songs WHERE id = ?", (d["from"],)).fetchone():
        raise MergeError("The original song has been merged away since -- undo that merge first.", "gone")
    if current:
        conn.execute(f"UPDATE setlist_songs SET song_id = ? WHERE id IN ({','.join('?' * len(current))})", (d["from"], *current))
    for alias_id in d["aliasInserted"]:
        conn.execute("DELETE FROM alias_overrides WHERE id = ?", (alias_id,))
    for alias_id, old in d["aliasUpdated"]:
        conn.execute("UPDATE alias_overrides SET canonical_id = ? WHERE id = ?", (old, alias_id))
    if d.get("createdSong"):
        sid = d["createdSong"]
        refs = sum(conn.execute(q, (sid,)).fetchone()[0] for q in (
            "SELECT count(*) FROM scrobbles WHERE song_id = ?", "SELECT count(*) FROM setlist_songs WHERE song_id = ?",
            "SELECT count(*) FROM notes WHERE entity_type = 'song' AND entity_id = ?"))
        if refs:
            raise MergeError("The song created by this re-link is in use elsewhere now -- can't remove it.", "diverged")
        conn.execute("DELETE FROM alias_overrides WHERE canonical_type = 'song' AND canonical_id = ?", (sid,))
        conn.execute("DELETE FROM songs WHERE id = ?", (sid,))


def create_album(conn, artist_ids: list[int], title: str, year: int | None, mbid: str | None, reason: str) -> tuple[int, int]:
    """A new album a human asked for -- e.g. from MusicBrainz, for a song only ever heard live, so
    it has somewhere to belong before it's been scrobbled. artist_ids[0] is the album artist.
    Journaled in edit_log as {"_created": ...}; undo_edit removes it again (only while nothing
    points at it). -> (album id, edit id)"""
    if mbid:
        clash = conn.execute("SELECT title FROM albums WHERE mbid = ?", (mbid,)).fetchone()
        if clash:
            err = MergeError(f'That MusicBrainz id is already linked to "{clash[0]}" in your library.', "mbid_conflict")
            err.conflict = {"name": clash[0]}
            raise err
    album_id = conn.execute("INSERT INTO albums (artist_id, title, year, mbid) VALUES (?, ?, ?, ?)",
                            (artist_ids[0], title, year, mbid)).lastrowid
    for pos, aid in enumerate(dict.fromkeys(artist_ids)):
        conn.execute("INSERT INTO album_artists (album_id, artist_id, position) VALUES (?, ?, ?)", (album_id, aid, pos))
    edit_id = conn.execute("INSERT INTO edit_log (entity_type, entity_id, entity_name, changes_json, reason) VALUES ('album', ?, ?, ?, ?)",
                           (album_id, title, json.dumps({"_created": {"artistIds": list(dict.fromkeys(artist_ids)), "mbid": mbid}}), reason)).lastrowid
    return album_id, edit_id


def _undo_created(conn, album_id: int) -> None:
    for table, col in (("songs", "album_id"), ("scrobbles", "album_id"), ("vinyl_holdings", "album_id"), ("album_releases", "album_id")):
        if conn.execute(f"SELECT 1 FROM {table} WHERE {col} = ? LIMIT 1", (album_id,)).fetchone():
            raise MergeError("That album has songs, plays or pressings on it now -- undo those first.", "diverged")
    if conn.execute("SELECT 1 FROM merge_log WHERE entity_type = 'album' AND canonical_id = ? AND undone_at IS NULL", (album_id,)).fetchone():
        raise MergeError("Another album has been merged into it since -- undo that merge first.", "diverged")
    conn.execute("DELETE FROM review_marks WHERE entity_type = 'album' AND entity_id = ?", (album_id,))
    conn.execute("DELETE FROM notes WHERE entity_type = 'album' AND entity_id = ?", (album_id,))
    conn.execute("DELETE FROM album_genres WHERE album_id = ?", (album_id,))  # derived since -- goes with it
    conn.execute("DELETE FROM album_parts WHERE album_id = ? OR part_album_id = ?", (album_id, album_id))
    conn.execute("DELETE FROM album_tracklists WHERE album_id = ?", (album_id,))
    conn.execute("DELETE FROM album_tracklist_sources WHERE album_id = ?", (album_id,))
    if _has_table(conn, "track_lengths"):
        conn.execute("DELETE FROM track_lengths WHERE album_id = ?", (album_id,))
    conn.execute("DELETE FROM genre_hidden WHERE album_id = ?", (album_id,))
    conn.execute("DELETE FROM album_artists WHERE album_id = ?", (album_id,))
    conn.execute("DELETE FROM albums WHERE id = ?", (album_id,))


def split_album(conn, album_id: int, raw_titles: list[str], identity: dict, releases: list[str] = (),
                merge_log_id: int | None = None) -> dict:
    """Takes an absorbed album back out of `album_id` -- for merges made before undo journals
    existed, which undo_merge can't reverse. What belonged to it is recovered from the source
    text every row still carries: scrobbles (and pressings) whose raw album title is one of
    `raw_titles` move to a new album with `identity` ({title, year, mbid}), with every song
    that was only ever played from them, the editions in `releases`, and the import aliases for
    those titles. Journaled in edit_log as {"_split": ...} -- undo_edit puts it all back."""
    src = _row_dict(conn, "albums", album_id)
    if not src:
        raise MergeError("album not found", "not_found")
    if identity.get("mbid"):
        clash = conn.execute("SELECT title FROM albums WHERE mbid = ?", (identity["mbid"],)).fetchone()
        if clash:
            raise MergeError(f'That mbid is already linked to "{clash[0]}".', "mbid_conflict")
    lowered = sorted({t.strip().lower() for t in raw_titles if t and t.strip()})
    marks = ",".join("?" * len(lowered))
    scrobbles = [r[0] for r in conn.execute(
        f"SELECT id FROM scrobbles WHERE album_id = ? AND lower(raw_album_text) IN ({marks})", (album_id, *lowered))]
    vinyl = [r[0] for r in conn.execute(
        f"SELECT id FROM vinyl_holdings WHERE album_id = ? AND lower(raw_title_text) IN ({marks})", (album_id, *lowered))]
    if not scrobbles and not vinyl:
        raise MergeError("Nothing on this album carries those source titles.", "merge_error")
    new_id = conn.execute("INSERT INTO albums (artist_id, title, year, mbid) VALUES (?, ?, ?, ?)",
                          (src["artist_id"], identity.get("title") or raw_titles[0], identity.get("year"), identity.get("mbid"))).lastrowid
    conn.execute("INSERT INTO album_artists (album_id, artist_id, position) SELECT ?, artist_id, position FROM album_artists WHERE album_id = ?",
                 (new_id, album_id))
    moved = json.dumps(scrobbles)
    conn.execute("UPDATE scrobbles SET album_id = ? WHERE id IN (SELECT value FROM json_each(?))", (new_id, moved))
    conn.execute("UPDATE vinyl_holdings SET album_id = ? WHERE id IN (SELECT value FROM json_each(?))", (new_id, json.dumps(vinyl)))
    # songs only ever played from the absorbed album's rows (none of their plays are left behind)
    songs = [r[0] for r in conn.execute(
        "SELECT id FROM songs WHERE album_id = ? AND id IN (SELECT song_id FROM scrobbles WHERE album_id = ?) "
        "AND NOT EXISTS (SELECT 1 FROM scrobbles x WHERE x.song_id = songs.id AND x.album_id = ?)", (album_id, new_id, album_id))]
    conn.execute("UPDATE songs SET album_id = ? WHERE id IN (SELECT value FROM json_each(?))", (new_id, json.dumps(songs)))
    aliases = [r[0] for r in conn.execute(
        f"SELECT id FROM alias_overrides WHERE canonical_type = 'album' AND canonical_id = ? "
        f"AND substr(source_key, instr(source_key, ':') + 1) IN ({marks})", (album_id, *lowered))]
    conn.execute("UPDATE alias_overrides SET canonical_id = ? WHERE id IN (SELECT value FROM json_each(?))", (new_id, json.dumps(aliases)))
    editions = [r[0] for r in conn.execute(
        f"SELECT id FROM album_releases WHERE album_id = ? AND release_mbid IN ({','.join('?' * len(releases)) or 'NULL'})", (album_id, *releases))]
    conn.execute("UPDATE album_releases SET album_id = ? WHERE id IN (SELECT value FROM json_each(?))", (new_id, json.dumps(editions)))
    if merge_log_id:
        conn.execute("UPDATE merge_log SET undone_at = datetime('now') WHERE id = ? AND undone_at IS NULL", (merge_log_id,))
    detail = {"from": album_id, "fromTitle": src["title"], "to": new_id, "scrobbleIds": scrobbles, "vinylIds": vinyl, "songIds": songs,
              "aliasIds": aliases, "editionIds": editions, "mergeLogId": merge_log_id}
    edit_id = conn.execute("INSERT INTO edit_log (entity_type, entity_id, entity_name, changes_json, reason) VALUES ('album', ?, ?, ?, ?)",
                           (new_id, identity.get("title") or raw_titles[0], json.dumps({"_split": detail}),
                            f"split out of album #{album_id}" + (f" (reverses merge #{merge_log_id})" if merge_log_id else ""))).lastrowid
    return {"editId": edit_id, "albumId": new_id, "scrobbles": len(scrobbles), "vinyl": len(vinyl), "songs": len(songs),
            "aliases": len(aliases), "editions": len(editions)}


def _undo_split(conn, d: dict) -> None:
    back, new = d["from"], d["to"]
    if conn.execute("SELECT 1 FROM merge_log WHERE entity_type = 'album' AND canonical_id = ? AND undone_at IS NULL", (new,)).fetchone():
        raise MergeError("Another album has been merged into the split-out one since -- undo that merge first.", "diverged")
    if not _row_dict(conn, "albums", back):
        raise MergeError("The album it was split from is gone -- undo that first.", "gone")
    for table in ("scrobbles", "vinyl_holdings", "songs", "album_releases"):
        conn.execute(f"UPDATE {table} SET album_id = ? WHERE album_id = ?", (back, new))
    conn.execute("UPDATE alias_overrides SET canonical_id = ? WHERE canonical_type = 'album' AND canonical_id = ?", (back, new))
    conn.execute("DELETE FROM review_marks WHERE entity_type = 'album' AND entity_id = ?", (new,))
    conn.execute("DELETE FROM notes WHERE entity_type = 'album' AND entity_id = ?", (new,))
    conn.execute("DELETE FROM album_genres WHERE album_id = ?", (new,))
    conn.execute("DELETE FROM album_parts WHERE album_id = ? OR part_album_id = ?", (new, new))
    conn.execute("DELETE FROM album_tracklists WHERE album_id = ?", (new,))
    conn.execute("DELETE FROM album_tracklist_sources WHERE album_id = ?", (new,))
    if _has_table(conn, "track_lengths"):
        conn.execute("DELETE FROM track_lengths WHERE album_id = ?", (new,))
    conn.execute("DELETE FROM genre_hidden WHERE album_id = ?", (new,))
    conn.execute("DELETE FROM album_artists WHERE album_id = ?", (new,))
    conn.execute("DELETE FROM albums WHERE id = ?", (new,))
    if d.get("mergeLogId"):
        conn.execute("UPDATE merge_log SET undone_at = NULL WHERE id = ?", (d["mergeLogId"],))


def split_song(conn, song_id: int, raw_titles: list[str], title: str, merge_log_id: int | None = None) -> dict:
    """Takes a song back out of `song_id` by the text it arrived under -- the song-level twin of
    split_album, for a merge whose journal can no longer be replayed (a later change depends on
    it) or a version that was never its own row. Every play (raw_track_text) and live sighting
    (raw_song_text) whose source text is one of `raw_titles` moves to a new song called `title`,
    with the import aliases for those spellings, so future imports keep landing on it.
    Journaled in edit_log as {"_splitSong": ...}; undo_edit puts it all back."""
    src = _row_dict(conn, "songs", song_id)
    if not src:
        raise MergeError("song not found", "not_found")
    title = (title or "").strip()
    if not title:
        raise MergeError("the split-out song needs a title")
    # importers find a song by (artist, exact title) -- two rows with one title would make that a coin toss
    clash = conn.execute("SELECT id FROM songs WHERE artist_id = ? AND lower(title) = lower(?)", (src["artist_id"], title)).fetchone()
    if clash:
        raise MergeError(f'This artist already has a song called "{title}" -- pick a different title (e.g. "{title} - Live").', "title_conflict")
    lowered = sorted({t.strip().lower() for t in raw_titles if t and t.strip()})
    if not lowered:
        raise MergeError("pick at least one spelling to split out")
    marks = ",".join("?" * len(lowered))
    scrobbles = [r[0] for r in conn.execute(
        f"SELECT id FROM scrobbles WHERE song_id = ? AND lower(raw_track_text) IN ({marks})", (song_id, *lowered))]
    shows = [r[0] for r in conn.execute(
        f"SELECT id FROM setlist_songs WHERE song_id = ? AND lower(raw_song_text) IN ({marks})", (song_id, *lowered))]
    if not scrobbles and not shows:
        raise MergeError("Nothing on this song arrived under that spelling.")
    total_plays = conn.execute("SELECT count(*) FROM scrobbles WHERE song_id = ?", (song_id,)).fetchone()[0]
    total_shows = conn.execute("SELECT count(*) FROM setlist_songs WHERE song_id = ?", (song_id,)).fetchone()[0]
    if len(scrobbles) == total_plays and len(shows) == total_shows:
        raise MergeError("That's every play and show this song has -- rename it instead of splitting.")
    # the split-out song's album: where most of its plays came from, else the original's
    album = conn.execute(f"SELECT album_id FROM scrobbles WHERE id IN (SELECT value FROM json_each(?)) AND album_id IS NOT NULL "
                         f"GROUP BY album_id ORDER BY count(*) DESC LIMIT 1", (json.dumps(scrobbles),)).fetchone()
    new_id = conn.execute("INSERT INTO songs (artist_id, album_id, title) VALUES (?, ?, ?)",
                          (src["artist_id"], album[0] if album else src["album_id"], title)).lastrowid
    conn.execute("UPDATE scrobbles SET song_id = ? WHERE id IN (SELECT value FROM json_each(?))", (new_id, json.dumps(scrobbles)))
    conn.execute("UPDATE setlist_songs SET song_id = ? WHERE id IN (SELECT value FROM json_each(?))", (new_id, json.dumps(shows)))
    aliases = [r[0] for r in conn.execute(
        f"SELECT id FROM alias_overrides WHERE canonical_type = 'song' AND canonical_id = ? "
        f"AND substr(source_key, instr(source_key, ':') + 1) IN ({marks})", (song_id, *lowered))]
    conn.execute("UPDATE alias_overrides SET canonical_id = ? WHERE id IN (SELECT value FROM json_each(?))", (new_id, json.dumps(aliases)))
    if merge_log_id:
        conn.execute("UPDATE merge_log SET undone_at = datetime('now') WHERE id = ? AND entity_type = 'song' AND undone_at IS NULL", (merge_log_id,))
    detail = {"from": song_id, "fromTitle": src["title"], "to": new_id, "rawTitles": lowered, "scrobbleIds": scrobbles,
              "setlistSongIds": shows, "aliasIds": aliases, "mergeLogId": merge_log_id}
    edit_id = conn.execute("INSERT INTO edit_log (entity_type, entity_id, entity_name, changes_json, reason) VALUES ('song', ?, ?, ?, ?)",
                           (new_id, title, json.dumps({"_splitSong": detail}),
                            f"split out of song #{song_id}" + (f" (reverses merge #{merge_log_id})" if merge_log_id else ""))).lastrowid
    return {"editId": edit_id, "songId": new_id, "scrobbles": len(scrobbles), "shows": len(shows), "aliases": len(aliases)}


def _undo_split_song(conn, d: dict) -> None:
    back, new = d["from"], d["to"]
    if not _row_dict(conn, "songs", back):
        raise MergeError("The song it was split from has been merged away since -- undo that first.", "gone")
    if not _row_dict(conn, "songs", new):
        raise MergeError("The split-out song has been merged away since -- undo that merge first.", "gone")
    for table, key in (("scrobbles", "scrobbleIds"), ("setlist_songs", "setlistSongIds")):
        ids = json.dumps(d[key])
        moved_again = conn.execute(f"SELECT count(*) FROM {table} WHERE id IN (SELECT value FROM json_each(?)) AND song_id != ?",
                                   (ids, new)).fetchone()[0]
        if moved_again:
            raise MergeError(f"Some of those {table.replace('_', ' ')} have moved again since -- undo the later change first.", "diverged")
    others = sum(conn.execute(q, (new, *x)).fetchone()[0] for q, x in (
        ("SELECT count(*) FROM scrobbles WHERE song_id = ? AND id NOT IN (SELECT value FROM json_each(?))", (json.dumps(d["scrobbleIds"]),)),
        ("SELECT count(*) FROM setlist_songs WHERE song_id = ? AND id NOT IN (SELECT value FROM json_each(?))", (json.dumps(d["setlistSongIds"]),)),
        ("SELECT count(*) FROM track_links WHERE song_id = ?", ()), ("SELECT count(*) FROM song_tracks WHERE song_id = ?", ()),
        ("SELECT count(*) FROM notes WHERE entity_type = 'song' AND entity_id = ?", ())))
    if others:
        raise MergeError("The split-out song has gathered other plays, links or notes since -- undo or move those first.", "diverged")
    conn.execute("UPDATE scrobbles SET song_id = ? WHERE id IN (SELECT value FROM json_each(?))", (back, json.dumps(d["scrobbleIds"])))
    conn.execute("UPDATE setlist_songs SET song_id = ? WHERE id IN (SELECT value FROM json_each(?))", (back, json.dumps(d["setlistSongIds"])))
    conn.execute("UPDATE alias_overrides SET canonical_id = ? WHERE id IN (SELECT value FROM json_each(?))", (back, json.dumps(d["aliasIds"])))
    conn.execute("DELETE FROM review_marks WHERE entity_type = 'song' AND entity_id = ?", (new,))
    conn.execute("DELETE FROM songs WHERE id = ?", (new,))
    if d.get("mergeLogId"):
        conn.execute("UPDATE merge_log SET undone_at = NULL WHERE id = ?", (d["mergeLogId"],))


def move_album_plays(conn, from_album: int, to_album: int, raw_titles: list[str], reason: str) -> dict:
    """Moves what arrived under a given album name from one album to ANOTHER EXISTING album -- for
    scrobbles filed under the wrong album (e.g. an old merge put "Led Zeppelin (Remaster)" into
    Led Zeppelin II). Recovered from the source text every row keeps: those scrobbles (and
    pressings), songs only ever played from them, the editions they were played from, and the
    import aliases for those names (so future imports go to the right album too). Journaled in
    edit_log as {"_movePlays": ...}; undo_edit moves exactly those rows back."""
    src, dst = _row_dict(conn, "albums", from_album), _row_dict(conn, "albums", to_album)
    if not src or not dst:
        raise MergeError("both albums must exist", "not_found")
    if src["artist_id"] != dst["artist_id"]:
        raise MergeError("Plays can only move between albums of the same artist.", "different_artist")
    lowered = sorted({t.strip().lower() for t in raw_titles if t and t.strip()})
    marks = ",".join("?" * len(lowered))
    scrobbles = [r[0] for r in conn.execute(
        f"SELECT id FROM scrobbles WHERE album_id = ? AND lower(raw_album_text) IN ({marks})", (from_album, *lowered))]
    vinyl = [r[0] for r in conn.execute(
        f"SELECT id FROM vinyl_holdings WHERE album_id = ? AND lower(raw_title_text) IN ({marks})", (from_album, *lowered))]
    if not scrobbles and not vinyl:
        raise MergeError("Nothing on this album arrived under that name.", "merge_error")
    moved = json.dumps(scrobbles)
    conn.execute("UPDATE scrobbles SET album_id = ? WHERE id IN (SELECT value FROM json_each(?))", (to_album, moved))
    conn.execute("UPDATE vinyl_holdings SET album_id = ? WHERE id IN (SELECT value FROM json_each(?))", (to_album, json.dumps(vinyl)))
    songs = [r[0] for r in conn.execute(
        "SELECT id FROM songs WHERE album_id = ? AND id IN (SELECT song_id FROM scrobbles WHERE id IN (SELECT value FROM json_each(?))) "
        "AND NOT EXISTS (SELECT 1 FROM scrobbles x WHERE x.song_id = songs.id AND x.album_id = ?)", (from_album, moved, from_album))]
    conn.execute("UPDATE songs SET album_id = ? WHERE id IN (SELECT value FROM json_each(?))", (to_album, json.dumps(songs)))
    aliases = [r[0] for r in conn.execute(
        f"SELECT id FROM alias_overrides WHERE canonical_type = 'album' AND canonical_id = ? "
        f"AND substr(source_key, instr(source_key, ':') + 1) IN ({marks})", (from_album, *lowered))]
    conn.execute("UPDATE alias_overrides SET canonical_id = ? WHERE id IN (SELECT value FROM json_each(?))", (to_album, json.dumps(aliases)))
    # editions only these scrobbles were played from follow them
    editions = [r[0] for r in conn.execute(
        "SELECT ar.id FROM album_releases ar WHERE ar.album_id = ? AND ar.release_mbid IN "
        "(SELECT sr.release_mbid FROM scrobble_releases sr WHERE sr.scrobble_id IN (SELECT value FROM json_each(?))) "
        "AND NOT EXISTS (SELECT 1 FROM scrobble_releases x JOIN scrobbles s ON s.id = x.scrobble_id "
        "               WHERE x.release_mbid = ar.release_mbid AND s.album_id = ?)", (from_album, moved, from_album))]
    conn.execute("UPDATE album_releases SET album_id = ? WHERE id IN (SELECT value FROM json_each(?))", (to_album, json.dumps(editions)))
    detail = {"from": from_album, "fromTitle": src["title"], "to": to_album, "toTitle": dst["title"], "rawTitles": lowered,
              "scrobbleIds": scrobbles, "vinylIds": vinyl, "songIds": songs, "aliasIds": aliases, "editionIds": editions}
    edit_id = conn.execute("INSERT INTO edit_log (entity_type, entity_id, entity_name, changes_json, reason) VALUES ('album', ?, ?, ?, ?)",
                           (to_album, dst["title"], json.dumps({"_movePlays": detail}), reason)).lastrowid
    return {"editId": edit_id, "scrobbles": len(scrobbles), "vinyl": len(vinyl), "songs": len(songs), "aliases": len(aliases),
            "editions": len(editions)}


def move_song_plays(conn, from_album: int, to_album: int, song_ids: list[int], reason: str) -> dict:
    """Moves the plays of some songs from one album to another of the same artist -- a single's tracks
    that are on its album, while its B-sides stay (singles.py kind "tracks"). Those songs' scrobbles
    filed under from_album go to to_album, and any of the songs filed under from_album is re-filed there.
    No aliases change: the single stays a release of its own. Journaled as {"_moveSongPlays": ...}."""
    src, dst = _row_dict(conn, "albums", from_album), _row_dict(conn, "albums", to_album)
    if not src or not dst:
        raise MergeError("both albums must exist", "not_found")
    if src["artist_id"] != dst["artist_id"]:
        raise MergeError("Plays can only move between albums of the same artist.", "different_artist")
    ids = json.dumps(sorted(set(song_ids)))
    scrobbles = [r[0] for r in conn.execute(
        "SELECT id FROM scrobbles WHERE album_id = ? AND song_id IN (SELECT value FROM json_each(?))", (from_album, ids))]
    songs = [r[0] for r in conn.execute("SELECT id FROM songs WHERE album_id = ? AND id IN (SELECT value FROM json_each(?))", (from_album, ids))]
    if not scrobbles and not songs:
        raise MergeError("Nothing of those songs is on that album.", "merge_error")
    conn.execute("UPDATE scrobbles SET album_id = ? WHERE id IN (SELECT value FROM json_each(?))", (to_album, json.dumps(scrobbles)))
    conn.execute("UPDATE songs SET album_id = ? WHERE id IN (SELECT value FROM json_each(?))", (to_album, json.dumps(songs)))
    detail = {"from": from_album, "fromTitle": src["title"], "to": to_album, "toTitle": dst["title"], "scrobbleIds": scrobbles, "songIds": songs}
    edit_id = conn.execute("INSERT INTO edit_log (entity_type, entity_id, entity_name, changes_json, reason) VALUES ('album', ?, ?, ?, ?)",
                           (to_album, dst["title"], json.dumps({"_moveSongPlays": detail}), reason)).lastrowid
    return {"editId": edit_id, "scrobbles": len(scrobbles), "songs": len(songs)}


def _undo_move_song_plays(conn, d: dict) -> None:
    back, to = d["from"], d["to"]
    if not _row_dict(conn, "albums", back) or not _row_dict(conn, "albums", to):
        raise MergeError("One of those albums has been merged away since -- undo that first.", "gone")
    for table, key in (("scrobbles", "scrobbleIds"), ("songs", "songIds")):
        ids = json.dumps(d[key])
        moved_again = conn.execute(f"SELECT count(*) FROM {table} WHERE id IN (SELECT value FROM json_each(?)) AND album_id != ?", (ids, to)).fetchone()[0]
        if moved_again:
            raise MergeError(f"Some of those {table} have moved again since -- undo the later change first.", "diverged")
    conn.execute("UPDATE scrobbles SET album_id = ? WHERE id IN (SELECT value FROM json_each(?)) AND album_id = ?",
                 (back, json.dumps(d["scrobbleIds"]), to))
    conn.execute("UPDATE songs SET album_id = ? WHERE id IN (SELECT value FROM json_each(?)) AND album_id = ?",
                 (back, json.dumps(d["songIds"]), to))


def _undo_move_plays(conn, d: dict) -> None:
    back, to = d["from"], d["to"]
    if not _row_dict(conn, "albums", back) or not _row_dict(conn, "albums", to):
        raise MergeError("One of those albums has been merged away since -- undo that first.", "gone")
    for table, key in (("scrobbles", "scrobbleIds"), ("vinyl_holdings", "vinylIds"), ("songs", "songIds"), ("album_releases", "editionIds")):
        ids = json.dumps(d[key])
        moved_again = conn.execute(f"SELECT count(*) FROM {table} WHERE id IN (SELECT value FROM json_each(?)) AND album_id != ?", (ids, to)).fetchone()[0]
        if moved_again:
            raise MergeError(f"Some of those {table.replace('_', ' ')} have moved again since -- undo the later change first.", "diverged")
        conn.execute(f"UPDATE {table} SET album_id = ? WHERE id IN (SELECT value FROM json_each(?))", (back, ids))
    conn.execute("UPDATE alias_overrides SET canonical_id = ? WHERE id IN (SELECT value FROM json_each(?))", (back, json.dumps(d["aliasIds"])))


def create_artist(conn, name: str, mbid: str | None, reason: str) -> tuple[int, int]:
    """A new artist a human asked for -- e.g. a same-named band that an old merge had folded into
    another artist. Journaled in edit_log as {"_createdArtist": ...}; undo_edit removes it again
    (only while nothing points at it). -> (artist id, edit id)"""
    name = (name or "").strip()
    if not name:
        raise MergeError("the new artist needs a name")
    if mbid:
        clash = conn.execute("SELECT name FROM artists WHERE mbid = ?", (mbid,)).fetchone()
        if clash:
            raise MergeError(f'That MusicBrainz id is already the artist "{clash[0]}" in your library -- move it there instead.', "mbid_conflict")
    artist_id = conn.execute("INSERT INTO artists (name, mbid) VALUES (?, ?)", (name, mbid)).lastrowid
    edit_id = conn.execute("INSERT INTO edit_log (entity_type, entity_id, entity_name, changes_json, reason) VALUES ('artist', ?, ?, ?, ?)",
                           (artist_id, name, json.dumps({"_createdArtist": {"mbid": mbid}}), reason)).lastrowid
    return artist_id, edit_id


def _undo_created_artist(conn, artist_id: int) -> None:
    for table in ("albums", "songs", "scrobbles", "setlists", "album_artists", "artist_links"):
        if conn.execute(f"SELECT 1 FROM {table} WHERE artist_id = ? LIMIT 1", (artist_id,)).fetchone():
            raise MergeError("That artist has albums, songs, plays or links now -- undo those first.", "diverged")
    if _has_table(conn, "artist_mb_aliases") and conn.execute("SELECT 1 FROM artist_mb_aliases WHERE artist_id = ? LIMIT 1", (artist_id,)).fetchone():
        raise MergeError("That artist has MusicBrainz aliases now -- remove those first.", "diverged")
    if conn.execute("SELECT 1 FROM artist_links WHERE linked_artist_id = ? LIMIT 1", (artist_id,)).fetchone():
        raise MergeError("Another artist is linked to that one now -- unlink it first.", "diverged")
    for table, col in (("review_marks", "entity_id"), ("notes", "entity_id")):
        conn.execute(f"DELETE FROM {table} WHERE entity_type = 'artist' AND {col} = ?", (artist_id,))
    if _has_table(conn, "artist_about"):  # fetched for it since -- re-fetchable, not a decision
        conn.execute("DELETE FROM artist_mb_genres WHERE artist_id = ?", (artist_id,))
        conn.execute("DELETE FROM artist_about WHERE artist_id = ?", (artist_id,))
    conn.execute("DELETE FROM artists WHERE id = ?", (artist_id,))


def move_album_to_artist(conn, album_id: int, to_artist: int, reason: str, keep_credit: bool = False) -> dict:
    """Gives a whole album -- with its songs and their plays -- to another artist: for an album an
    old artist merge folded into the wrong artist (a same-named band). Only when it's self-contained:
    its songs are played from nowhere else, no live shows, no aliases point at them (those would keep
    routing imports to the old artist), and nothing else is filed on it. Journaled in edit_log as
    {"_moveArtist": ...}; undo_edit puts it all back. keep_credit: the old artist stays credited
    second (a member's solo album filed under the band: Kiss's 1978 solo LPs)."""
    album = _row_dict(conn, "albums", album_id)
    dest = _row_dict(conn, "artists", to_artist)
    if not album or not dest:
        raise MergeError("album and artist must both exist", "not_found")
    src = album["artist_id"]
    if src == to_artist:
        raise MergeError("That album is already that artist's.")
    songs = [r[0] for r in conn.execute("SELECT id FROM songs WHERE album_id = ?", (album_id,))]
    marks = ",".join("?" * len(songs)) or "NULL"
    if conn.execute(f"SELECT 1 FROM songs WHERE id IN ({marks}) AND artist_id != ?", (*songs, src)).fetchone():
        raise MergeError("Some songs on that album belong to a third artist -- sort those out first.")
    if conn.execute(f"SELECT 1 FROM scrobbles WHERE song_id IN ({marks}) AND (album_id IS NULL OR album_id != ?)", (*songs, album_id)).fetchone():
        raise MergeError("Some of its songs have been played from other albums too -- move those plays first.")
    if conn.execute(f"SELECT 1 FROM scrobbles WHERE album_id = ? AND song_id NOT IN ({marks})", (album_id, *songs)).fetchone():
        raise MergeError("Plays of songs filed elsewhere are on that album -- move those first.")
    if _has_table(conn, "track_links") and conn.execute(f"SELECT 1 FROM track_links WHERE album_id = ? AND song_id NOT IN ({marks})", (album_id, *songs)).fetchone():
        raise MergeError("Hand-matched track links on that album point to songs filed elsewhere -- clear those first.")
    if conn.execute(f"SELECT 1 FROM setlist_songs WHERE song_id IN ({marks})", songs).fetchone():
        raise MergeError("Some of its songs were seen live under the old artist -- relink those first.")
    if conn.execute(f"SELECT 1 FROM alias_overrides WHERE (canonical_type = 'song' AND canonical_id IN ({marks})) OR (canonical_type = 'album' AND canonical_id = ?)",
                    (*songs, album_id)).fetchone():
        raise MergeError("Import aliases point at that album or its songs -- they'd keep routing to the old artist.")
    credits = [list(r) for r in conn.execute("SELECT artist_id, position FROM album_artists WHERE album_id = ? ORDER BY position", (album_id,))]
    scrobbles = [r[0] for r in conn.execute(f"SELECT id FROM scrobbles WHERE song_id IN ({marks})", songs)]
    conn.execute("UPDATE albums SET artist_id = ? WHERE id = ?", (to_artist, album_id))
    conn.execute("DELETE FROM album_artists WHERE album_id = ?", (album_id,))
    new_credits = [to_artist] + ([src] if keep_credit else []) + [a for a, _ in credits if a not in (src, to_artist)]
    for pos, aid in enumerate(new_credits):
        conn.execute("INSERT INTO album_artists (album_id, artist_id, position) VALUES (?, ?, ?)", (album_id, aid, pos))
    conn.execute(f"UPDATE songs SET artist_id = ? WHERE id IN ({marks})", (to_artist, *songs))
    conn.execute("UPDATE scrobbles SET artist_id = ? WHERE id IN (SELECT value FROM json_each(?))", (to_artist, json.dumps(scrobbles)))
    detail = {"album": album_id, "from": src, "to": to_artist, "toName": dest["name"], "credits": credits, "songIds": songs, "scrobbleIds": scrobbles}
    edit_id = conn.execute("INSERT INTO edit_log (entity_type, entity_id, entity_name, changes_json, reason) VALUES ('album', ?, ?, ?, ?)",
                           (album_id, album["title"], json.dumps({"_moveArtist": detail}), reason)).lastrowid
    return {"editId": edit_id, "songs": len(songs), "scrobbles": len(scrobbles)}


def _undo_move_artist(conn, d: dict) -> None:
    album = _row_dict(conn, "albums", d["album"])
    if not album or album["artist_id"] != d["to"]:
        raise MergeError("That album has changed hands again since -- undo the later change first.", "diverged")
    songs = json.dumps(d["songIds"])
    if conn.execute("SELECT count(*) FROM songs WHERE id IN (SELECT value FROM json_each(?)) AND artist_id = ?", (songs, d["to"])).fetchone()[0] != len(d["songIds"]):
        raise MergeError("Some of those songs have moved or merged since -- undo the later change first.", "diverged")
    conn.execute("UPDATE albums SET artist_id = ? WHERE id = ?", (d["from"], d["album"]))
    conn.execute("DELETE FROM album_artists WHERE album_id = ?", (d["album"],))
    for aid, pos in d["credits"]:
        conn.execute("INSERT INTO album_artists (album_id, artist_id, position) VALUES (?, ?, ?)", (d["album"], aid, pos))
    conn.execute("UPDATE songs SET artist_id = ? WHERE id IN (SELECT value FROM json_each(?))", (d["from"], songs))
    conn.execute("UPDATE scrobbles SET artist_id = ? WHERE id IN (SELECT value FROM json_each(?))", (d["from"], json.dumps(d["scrobbleIds"])))


def linked_artists(conn, artist_id: int) -> list[int]:
    """The artists linked to this one (either way round), oldest link first."""
    return [r[0] for r in conn.execute(
        """SELECT CASE WHEN artist_id = ? THEN linked_artist_id ELSE artist_id END AS other FROM artist_links
           WHERE (artist_id = ? OR linked_artist_id = ?) AND artist_id != linked_artist_id GROUP BY other ORDER BY min(id)""",
        (artist_id, artist_id, artist_id))]


def link_artists(conn, a: int, b: int, reason: str = "linked artists") -> dict:
    """Link two artists (a solo act and the band: Ace Frehley / Kiss). Journaled in edit_log as
    {"_artistLink": ...}; undo_edit removes the link again."""
    if a == b:
        raise MergeError("An artist can't be linked to itself.")
    names = dict(conn.execute("SELECT id, name FROM artists WHERE id IN (?, ?)", (a, b)).fetchall())
    if len(names) != 2:
        raise MergeError("both artists must exist", "not_found")
    if b in linked_artists(conn, a):
        raise MergeError(f'{names[a]} and {names[b]} are already linked.', "already")
    lo, hi = sorted((a, b))
    link_id = conn.execute("INSERT INTO artist_links (artist_id, linked_artist_id) VALUES (?, ?)", (lo, hi)).lastrowid
    edit_id = conn.execute("INSERT INTO edit_log (entity_type, entity_id, entity_name, changes_json, reason) VALUES ('artist', ?, ?, ?, ?)",
                           (a, names[a], json.dumps({"_artistLink": {"added": [link_id, lo, hi], "names": [names[a], names[b]]}}), reason)).lastrowid
    return {"editId": edit_id, "linkId": link_id}


def unlink_artists(conn, a: int, b: int, reason: str = "unlinked artists") -> dict:
    rows = [list(r) for r in conn.execute(
        "SELECT id, artist_id, linked_artist_id, created_at FROM artist_links WHERE (artist_id = ? AND linked_artist_id = ?) OR (artist_id = ? AND linked_artist_id = ?)",
        (a, b, b, a))]
    if not rows:
        raise MergeError("Those artists aren't linked.", "not_found")
    conn.execute(f"DELETE FROM artist_links WHERE id IN ({','.join('?' * len(rows))})", [r[0] for r in rows])
    name = (conn.execute("SELECT name FROM artists WHERE id = ?", (a,)).fetchone() or [""])[0]
    edit_id = conn.execute("INSERT INTO edit_log (entity_type, entity_id, entity_name, changes_json, reason) VALUES ('artist', ?, ?, ?, ?)",
                           (a, name, json.dumps({"_artistLink": {"removed": rows}}), reason)).lastrowid
    return {"editId": edit_id}


def delete_scrobbles(conn, scrobble_ids: list[int], reason: str = "remove duplicate scrobbles") -> dict:
    """Delete reviewed scrobbles (plus dependent scrobble_releases / scrobble_tracks rows) while
    journaling every deleted row in edit_log for full undo."""
    ids = sorted({int(i) for i in scrobble_ids})
    if not ids:
        raise MergeError("no scrobbles specified")
    marks = ",".join("?" * len(ids))
    cols = [r[1] for r in conn.execute("PRAGMA table_info(scrobbles)")]
    rows = conn.execute(f"SELECT {', '.join(cols)} FROM scrobbles WHERE id IN ({marks}) ORDER BY id", ids).fetchall()
    if len(rows) != len(ids):
        raise MergeError("one or more scrobbles no longer exist", "not_found")
    scrobble_rows = [dict(zip(cols, r)) for r in rows]
    rel_rows = (
        [list(r) for r in conn.execute(f"SELECT scrobble_id, release_mbid FROM scrobble_releases WHERE scrobble_id IN ({marks})", ids)]
        if _has_table(conn, "scrobble_releases") else []
    )
    trk_rows = (
        [list(r) for r in conn.execute(f"SELECT scrobble_id, lastfm_mbid FROM scrobble_tracks WHERE scrobble_id IN ({marks})", ids)]
        if _has_table(conn, "scrobble_tracks") else []
    )
    if _has_table(conn, "scrobble_releases"):
        conn.execute(f"DELETE FROM scrobble_releases WHERE scrobble_id IN ({marks})", ids)
    if _has_table(conn, "scrobble_tracks"):
        conn.execute(f"DELETE FROM scrobble_tracks WHERE scrobble_id IN ({marks})", ids)
    conn.execute(f"DELETE FROM scrobbles WHERE id IN ({marks})", ids)
    first_song = next((r["song_id"] for r in scrobble_rows if r.get("song_id")), 0)
    payload = {"scrobbles": scrobble_rows, "scrobble_releases": rel_rows, "scrobble_tracks": trk_rows}
    label = f"{len(scrobble_rows)} duplicate scrobble{'' if len(scrobble_rows) == 1 else 's'}"
    edit_id = conn.execute(
        "INSERT INTO edit_log (entity_type, entity_id, entity_name, changes_json, reason) VALUES ('song', ?, ?, ?, ?)",
        (first_song, label, json.dumps({"_deleteScrobbles": payload}), reason),
    ).lastrowid
    return {"editId": edit_id, "deleted": len(scrobble_rows)}


def _undo_delete_scrobbles(conn, d: dict) -> None:
    scrobble_rows = d.get("scrobbles") or []
    if not scrobble_rows:
        return
    ids = [int(r["id"]) for r in scrobble_rows]
    marks = ",".join("?" * len(ids))
    if conn.execute(f"SELECT 1 FROM scrobbles WHERE id IN ({marks}) LIMIT 1", ids).fetchone():
        raise MergeError("One or more of those scrobble ids exist again -- cannot restore.", "id_in_use")
    for table, col_key in (("artists", "artist_id"), ("albums", "album_id"), ("songs", "song_id")):
        refs = sorted({int(r[col_key]) for r in scrobble_rows if r.get(col_key) is not None})
        if refs:
            rmarks = ",".join("?" * len(refs))
            found = conn.execute(f"SELECT count(*) FROM {table} WHERE id IN ({rmarks})", refs).fetchone()[0]
            if found != len(refs):
                raise MergeError("A referenced artist, album or song was merged away since -- undo that merge first.", "gone")
    cols = list(scrobble_rows[0])
    conn.executemany(
        f"INSERT INTO scrobbles ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})",
        [[r[c] for c in cols] for r in scrobble_rows],
    )
    if d.get("scrobble_releases") and _has_table(conn, "scrobble_releases"):
        conn.executemany("INSERT OR IGNORE INTO scrobble_releases (scrobble_id, release_mbid) VALUES (?, ?)", d["scrobble_releases"])
    if d.get("scrobble_tracks") and _has_table(conn, "scrobble_tracks"):
        conn.executemany("INSERT OR IGNORE INTO scrobble_tracks (scrobble_id, lastfm_mbid) VALUES (?, ?)", d["scrobble_tracks"])


def _backup_rows(conn, sql: str, params) -> dict:
    cur = conn.execute(sql, params)
    cols = [d[0] for d in cur.description]
    return {"cols": cols, "rows": [list(r) for r in cur.fetchall()]}


def _restore_rows(conn, table: str, bundle: dict | None, ignore: bool = False) -> None:
    if not bundle or not bundle.get("rows") or not _has_table(conn, table):
        return
    cols = bundle["cols"]
    verb = "INSERT OR IGNORE INTO" if ignore else "INSERT INTO"
    conn.executemany(
        f"{verb} {table} ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})",
        bundle["rows"],
    )


def delete_orphan_songs(conn, song_ids: list[int], reason: str = "remove orphan songs") -> dict:
    """Remove songs with zero scrobbles, setlist_songs, and track_links, journaled for undo."""
    ids = sorted({int(i) for i in song_ids})
    if not ids:
        raise MergeError("no songs specified")
    marks = ",".join("?" * len(ids))
    song_bundle = _backup_rows(conn, f"SELECT * FROM songs WHERE id IN ({marks}) ORDER BY id", ids)
    if len(song_bundle["rows"]) != len(ids):
        raise MergeError("one or more songs no longer exist", "not_found")
    for table in ("scrobbles", "setlist_songs", "track_links"):
        if _has_table(conn, table) and conn.execute(f"SELECT 1 FROM {table} WHERE song_id IN ({marks}) LIMIT 1", ids).fetchone():
            raise MergeError(f"one or more selected songs now have {table} references", "not_orphan")
    payload = {
        "songs": song_bundle,
        "alias_overrides": _backup_rows(conn, f"SELECT * FROM alias_overrides WHERE canonical_type = 'song' AND canonical_id IN ({marks})", ids),
        "review_marks": _backup_rows(conn, f"SELECT * FROM review_marks WHERE entity_type = 'song' AND entity_id IN ({marks})", ids),
        "song_tracks": _backup_rows(conn, f"SELECT * FROM song_tracks WHERE song_id IN ({marks})", ids) if _has_table(conn, "song_tracks") else None,
        "suggestions": _backup_rows(conn, f"SELECT * FROM suggestions WHERE entity_type = 'song' AND entity_id IN ({marks})", ids),
    }
    conn.execute(f"DELETE FROM alias_overrides WHERE canonical_type = 'song' AND canonical_id IN ({marks})", ids)
    conn.execute(f"DELETE FROM review_marks WHERE entity_type = 'song' AND entity_id IN ({marks})", ids)
    if _has_table(conn, "song_tracks"):
        conn.execute(f"DELETE FROM song_tracks WHERE song_id IN ({marks})", ids)
    conn.execute(f"DELETE FROM suggestions WHERE entity_type = 'song' AND entity_id IN ({marks})", ids)
    conn.execute(f"DELETE FROM songs WHERE id IN ({marks})", ids)
    n = len(ids)
    edit_id = conn.execute(
        "INSERT INTO edit_log (entity_type, entity_id, entity_name, changes_json, reason) VALUES ('song', ?, ?, ?, ?)",
        (ids[0], f"{n} orphan song{'' if n == 1 else 's'}", json.dumps({"_deleteSongs": payload}), reason),
    ).lastrowid
    return {"editId": edit_id, "deleted": n}


def _undo_delete_songs(conn, d: dict) -> None:
    song_bundle = d.get("songs") or {}
    rows = song_bundle.get("rows") or []
    if not rows:
        return
    cols = song_bundle["cols"]
    id_idx = cols.index("id")
    ids = [int(r[id_idx]) for r in rows]
    marks = ",".join("?" * len(ids))
    if conn.execute(f"SELECT 1 FROM songs WHERE id IN ({marks}) LIMIT 1", ids).fetchone():
        raise MergeError("One or more of those song ids exist again -- cannot restore.", "id_in_use")
    for table, col_name in (("artists", "artist_id"), ("albums", "album_id")):
        if col_name in cols:
            idx = cols.index(col_name)
            refs = sorted({int(r[idx]) for r in rows if r[idx] is not None})
            if refs:
                rmarks = ",".join("?" * len(refs))
                if conn.execute(f"SELECT count(*) FROM {table} WHERE id IN ({rmarks})", refs).fetchone()[0] != len(refs):
                    raise MergeError("A referenced artist or album was merged away since -- undo that merge first.", "gone")
    _restore_rows(conn, "songs", song_bundle)
    _restore_rows(conn, "alias_overrides", d.get("alias_overrides"), ignore=True)
    _restore_rows(conn, "review_marks", d.get("review_marks"), ignore=True)
    _restore_rows(conn, "song_tracks", d.get("song_tracks"), ignore=True)
    _restore_rows(conn, "suggestions", d.get("suggestions"), ignore=True)


def delete_orphan_albums(conn, album_ids: list[int], reason: str = "remove orphan albums") -> dict:
    """Remove albums with zero songs, scrobbles, vinyl_holdings, and album_parts, journaled for undo."""
    ids = sorted({int(i) for i in album_ids})
    if not ids:
        raise MergeError("no albums specified")
    marks = ",".join("?" * len(ids))
    album_bundle = _backup_rows(conn, f"SELECT * FROM albums WHERE id IN ({marks}) ORDER BY id", ids)
    if len(album_bundle["rows"]) != len(ids):
        raise MergeError("one or more albums no longer exist", "not_found")
    for table in ("songs", "scrobbles", "vinyl_holdings"):
        if conn.execute(f"SELECT 1 FROM {table} WHERE album_id IN ({marks}) LIMIT 1", ids).fetchone():
            raise MergeError(f"one or more selected albums now have {table} references", "not_orphan")
    if _has_table(conn, "album_parts") and conn.execute(
        f"SELECT 1 FROM album_parts WHERE album_id IN ({marks}) OR part_album_id IN ({marks}) LIMIT 1", ids + ids
    ).fetchone():
        raise MergeError("one or more selected albums belong to an album set", "not_orphan")
    payload = {
        "albums": album_bundle,
        "album_artists": _backup_rows(conn, f"SELECT * FROM album_artists WHERE album_id IN ({marks})", ids),
        "album_genres": _backup_rows(conn, f"SELECT * FROM album_genres WHERE album_id IN ({marks})", ids) if _has_table(conn, "album_genres") else None,
        "genre_hidden": _backup_rows(conn, f"SELECT * FROM genre_hidden WHERE album_id IN ({marks})", ids) if _has_table(conn, "genre_hidden") else None,
        "album_releases": _backup_rows(conn, f"SELECT * FROM album_releases WHERE album_id IN ({marks})", ids) if _has_table(conn, "album_releases") else None,
        "album_tracklists": _backup_rows(conn, f"SELECT * FROM album_tracklists WHERE album_id IN ({marks})", ids) if _has_table(conn, "album_tracklists") else None,
        "album_tracklist_sources": _backup_rows(conn, f"SELECT * FROM album_tracklist_sources WHERE album_id IN ({marks})", ids) if _has_table(conn, "album_tracklist_sources") else None,
        "track_links": _backup_rows(conn, f"SELECT * FROM track_links WHERE album_id IN ({marks})", ids) if _has_table(conn, "track_links") else None,
        "track_lengths": _backup_rows(conn, f"SELECT * FROM track_lengths WHERE album_id IN ({marks})", ids) if _has_table(conn, "track_lengths") else None,
        "alias_overrides": _backup_rows(conn, f"SELECT * FROM alias_overrides WHERE canonical_type = 'album' AND canonical_id IN ({marks})", ids),
        "review_marks": _backup_rows(conn, f"SELECT * FROM review_marks WHERE entity_type = 'album' AND entity_id IN ({marks})", ids),
        "suggestions": _backup_rows(conn, f"SELECT * FROM suggestions WHERE entity_type = 'album' AND entity_id IN ({marks})", ids),
    }
    for table in ("album_artists", "album_genres", "genre_hidden", "album_releases", "album_tracklists", "album_tracklist_sources", "track_links", "track_lengths"):
        if _has_table(conn, table):
            conn.execute(f"DELETE FROM {table} WHERE album_id IN ({marks})", ids)
    conn.execute(f"DELETE FROM alias_overrides WHERE canonical_type = 'album' AND canonical_id IN ({marks})", ids)
    conn.execute(f"DELETE FROM review_marks WHERE entity_type = 'album' AND entity_id IN ({marks})", ids)
    conn.execute(f"DELETE FROM suggestions WHERE entity_type = 'album' AND entity_id IN ({marks})", ids)
    conn.execute(f"DELETE FROM albums WHERE id IN ({marks})", ids)
    n = len(ids)
    edit_id = conn.execute(
        "INSERT INTO edit_log (entity_type, entity_id, entity_name, changes_json, reason) VALUES ('album', ?, ?, ?, ?)",
        (ids[0], f"{n} orphan album{'' if n == 1 else 's'}", json.dumps({"_deleteAlbums": payload}), reason),
    ).lastrowid
    return {"editId": edit_id, "deleted": n}


def _undo_delete_albums(conn, d: dict) -> None:
    album_bundle = d.get("albums") or {}
    rows = album_bundle.get("rows") or []
    if not rows:
        return
    cols = album_bundle["cols"]
    ids = [int(r[cols.index("id")]) for r in rows]
    marks = ",".join("?" * len(ids))
    if conn.execute(f"SELECT 1 FROM albums WHERE id IN ({marks}) LIMIT 1", ids).fetchone():
        raise MergeError("One or more of those album ids exist again -- cannot restore.", "id_in_use")
    if "artist_id" in cols:
        idx = cols.index("artist_id")
        refs = sorted({int(r[idx]) for r in rows if r[idx] is not None})
        if refs and conn.execute(f"SELECT count(*) FROM artists WHERE id IN ({','.join('?' * len(refs))})", refs).fetchone()[0] != len(refs):
            raise MergeError("A referenced artist was merged away since -- undo that merge first.", "gone")
    _restore_rows(conn, "albums", album_bundle)
    for table in ("album_artists", "album_genres", "genre_hidden", "album_releases", "album_tracklists", "album_tracklist_sources", "track_links", "track_lengths"):
        _restore_rows(conn, table, d.get(table), ignore=True)
    _restore_rows(conn, "alias_overrides", d.get("alias_overrides"), ignore=True)
    _restore_rows(conn, "review_marks", d.get("review_marks"), ignore=True)
    _restore_rows(conn, "suggestions", d.get("suggestions"), ignore=True)


def fix_genre_hidden_conflicts(conn, reason: str = "clear genre_hidden conflicts") -> dict:
    """Delete rows in genre_hidden that also exist in album_genres, journaled for undo."""
    if not (_has_table(conn, "genre_hidden") and _has_table(conn, "album_genres")):
        return {"editId": None, "deleted": 0}
    bundle = _backup_rows(
        conn,
        "SELECT gh.* FROM genre_hidden gh JOIN album_genres ag ON ag.album_id = gh.album_id AND ag.genre_id = gh.genre_id",
        (),
    )
    if not bundle["rows"]:
        return {"editId": None, "deleted": 0}
    conn.execute(
        "DELETE FROM genre_hidden WHERE EXISTS (SELECT 1 FROM album_genres ag WHERE ag.album_id = genre_hidden.album_id AND ag.genre_id = genre_hidden.genre_id)"
    )
    n = len(bundle["rows"])
    aid_idx = bundle["cols"].index("album_id")
    edit_id = conn.execute(
        "INSERT INTO edit_log (entity_type, entity_id, entity_name, changes_json, reason) VALUES ('album', ?, ?, ?, ?)",
        (bundle["rows"][0][aid_idx], f"{n} hidden-genre conflict{'' if n == 1 else 's'}", json.dumps({"_fixGenreHidden": bundle}), reason),
    ).lastrowid
    return {"editId": edit_id, "deleted": n}


def _undo_fix_genre_hidden(conn, d: dict) -> None:
    _restore_rows(conn, "genre_hidden", d, ignore=True)


def _undo_artist_link(conn, d: dict) -> None:
    if d.get("added"):
        link_id = d["added"][0]
        if not conn.execute("SELECT 1 FROM artist_links WHERE id = ?", (link_id,)).fetchone():
            raise MergeError("That link was removed since -- nothing to undo.", "diverged")
        conn.execute("DELETE FROM artist_links WHERE id = ?", (link_id,))
    for row in d.get("removed") or []:
        conn.execute("INSERT INTO artist_links (id, artist_id, linked_artist_id, created_at) VALUES (?, ?, ?, ?)", row)


def undo_edit(conn, edit_id: int) -> dict:
    row = conn.execute("SELECT entity_type, entity_id, entity_name, changes_json, undone_at FROM edit_log WHERE id = ?", (edit_id,)).fetchone()
    if not row:
        raise MergeError("edit not found", "not_found")
    entity_type, entity_id, name, changes_json, undone_at = row
    if undone_at:
        raise MergeError("This edit was already undone.", "already_undone")
    special = json.loads(changes_json)
    if "_deleteScrobbles" in special:
        _undo_delete_scrobbles(conn, special["_deleteScrobbles"])
        conn.execute("UPDATE edit_log SET undone_at = datetime('now') WHERE id = ?", (edit_id,))
        return {"editId": edit_id, "entityType": entity_type, "entityId": entity_id, "name": name}
    if "_deleteSongs" in special:
        _undo_delete_songs(conn, special["_deleteSongs"])
        conn.execute("UPDATE edit_log SET undone_at = datetime('now') WHERE id = ?", (edit_id,))
        return {"editId": edit_id, "entityType": entity_type, "entityId": entity_id, "name": name}
    if "_deleteAlbums" in special:
        _undo_delete_albums(conn, special["_deleteAlbums"])
        conn.execute("UPDATE edit_log SET undone_at = datetime('now') WHERE id = ?", (edit_id,))
        return {"editId": edit_id, "entityType": entity_type, "entityId": entity_id, "name": name}
    if "_fixGenreHidden" in special:
        _undo_fix_genre_hidden(conn, special["_fixGenreHidden"])
        conn.execute("UPDATE edit_log SET undone_at = datetime('now') WHERE id = ?", (edit_id,))
        return {"editId": edit_id, "entityType": entity_type, "entityId": entity_id, "name": name}
    if "_genres" in special or "_genreRule" in special:
        import genres as genre_tags
        if "_genres" in special:
            if not _row_dict(conn, "albums", entity_id):
                raise MergeError(f'"{name}" has been merged away since -- undo that merge first.', "gone")
            genre_tags.undo_genre_edit(conn, special["_genres"])
        else:
            genre_tags.undo_genre_rule(conn, special["_genreRule"])
        conn.execute("UPDATE edit_log SET undone_at = datetime('now') WHERE id = ?", (edit_id,))
        return {"editId": edit_id, "entityType": entity_type, "entityId": entity_id, "name": name}
    table = _TABLE[entity_type]
    current = _row_dict(conn, table, entity_id)
    if not current:
        raise MergeError(f'"{name}" has been merged away since -- undo that merge first.', "gone")
    changes = json.loads(changes_json)
    if "_parts" in changes:
        _undo_parts(conn, entity_id, changes["_parts"])
        conn.execute("UPDATE edit_log SET undone_at = datetime('now') WHERE id = ?", (edit_id,))
        return {"editId": edit_id, "entityType": entity_type, "entityId": entity_id, "name": name}
    if "_trackLink" in changes:
        _undo_track_link(conn, entity_id, changes["_trackLink"])
        conn.execute("UPDATE edit_log SET undone_at = datetime('now') WHERE id = ?", (edit_id,))
        return {"editId": edit_id, "entityType": entity_type, "entityId": entity_id, "name": name}
    if "_movePlays" in changes:
        _undo_move_plays(conn, changes["_movePlays"])
        conn.execute("UPDATE edit_log SET undone_at = datetime('now') WHERE id = ?", (edit_id,))
        return {"editId": edit_id, "entityType": entity_type, "entityId": entity_id, "name": name}
    if "_about" in changes:
        import about
        about.undo_edit(conn, entity_id, changes["_about"])
        conn.execute("UPDATE edit_log SET undone_at = datetime('now') WHERE id = ?", (edit_id,))
        return {"editId": edit_id, "entityType": entity_type, "entityId": entity_id, "name": name}
    if "_artistLink" in changes:
        _undo_artist_link(conn, changes["_artistLink"])
        conn.execute("UPDATE edit_log SET undone_at = datetime('now') WHERE id = ?", (edit_id,))
        return {"editId": edit_id, "entityType": entity_type, "entityId": entity_id, "name": name}
    if "_createdArtist" in changes:
        _undo_created_artist(conn, entity_id)
        conn.execute("UPDATE edit_log SET undone_at = datetime('now') WHERE id = ?", (edit_id,))
        return {"editId": edit_id, "entityType": entity_type, "entityId": entity_id, "name": name}
    if "_moveArtist" in changes:
        _undo_move_artist(conn, changes["_moveArtist"])
        conn.execute("UPDATE edit_log SET undone_at = datetime('now') WHERE id = ?", (edit_id,))
        return {"editId": edit_id, "entityType": entity_type, "entityId": entity_id, "name": name}
    if "_created" in changes:
        _undo_created(conn, entity_id)
        conn.execute("UPDATE edit_log SET undone_at = datetime('now') WHERE id = ?", (edit_id,))
        return {"editId": edit_id, "entityType": entity_type, "entityId": entity_id, "name": name}
    if "_split" in changes:
        _undo_split(conn, changes["_split"])
        conn.execute("UPDATE edit_log SET undone_at = datetime('now') WHERE id = ?", (edit_id,))
        return {"editId": edit_id, "entityType": entity_type, "entityId": entity_id, "name": name}
    if "_splitSong" in changes:
        _undo_split_song(conn, changes["_splitSong"])
        conn.execute("UPDATE edit_log SET undone_at = datetime('now') WHERE id = ?", (edit_id,))
        return {"editId": edit_id, "entityType": entity_type, "entityId": entity_id, "name": name}
    if "_moveSongPlays" in changes:
        _undo_move_song_plays(conn, changes["_moveSongPlays"])
        conn.execute("UPDATE edit_log SET undone_at = datetime('now') WHERE id = ?", (edit_id,))
        return {"editId": edit_id, "entityType": entity_type, "entityId": entity_id, "name": name}
    if "_relink" in changes:
        _undo_relink(conn, changes["_relink"])
        conn.execute("UPDATE edit_log SET undone_at = datetime('now') WHERE id = ?", (edit_id,))
        return {"editId": edit_id, "entityType": entity_type, "entityId": entity_id, "name": name}
    diverged = [k for k, (_old, new) in changes.items() if current[k] != new]
    if diverged:
        raise MergeError(f"{', '.join(diverged)} changed again since this edit -- undo the later change first.", "diverged")
    if changes.get("mbid") and changes["mbid"][0] and table in _UNIQUE_MBID:
        clash = conn.execute(f"SELECT 1 FROM {table} WHERE mbid = ? AND id != ?", (changes["mbid"][0], entity_id)).fetchone()
        if clash:
            raise MergeError("The previous mbid is now used by another row -- can't restore it.", "mbid_conflict")
    conn.execute(f"UPDATE {table} SET {', '.join(f'{k} = ?' for k in changes)} WHERE id = ?", (*[v[0] for v in changes.values()], entity_id))
    conn.execute("UPDATE edit_log SET undone_at = datetime('now') WHERE id = ?", (edit_id,))
    return {"editId": edit_id, "entityType": entity_type, "entityId": entity_id, "name": name}
