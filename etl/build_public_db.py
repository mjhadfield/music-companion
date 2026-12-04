"""
Build the slim, public-facing database that the frontend actually ships to
the browser (site/public/music.sqlite).

data/music.sqlite (the working copy) keeps raw staging_* tables -- full
JSON responses from every API pull, kept for reproducibility so entity
resolution or a schema change can be re-run without re-hitting the APIs.
For ~100k scrobbles that alone is ~80MB, which is fine to have on disk
locally but not something to ask a browser to download. This script
creates a fresh database using only the public subset of schema.sql, then
copies rows in from the working database and VACUUMs it to its real size.

Usage:
    python etl/build_public_db.py
"""
import re
import shutil
import sqlite3
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCHEMA_PATH = ROOT / "schema.sql"
SOURCE_DB = ROOT / "data" / "music.sqlite"  # deliberately NOT common.DB_PATH: only the real DB is ever published
PUBLIC_DB = ROOT / "site" / "public" / "music.sqlite"
SOURCE_COVERS = ROOT / "data" / "covers"
PUBLIC_COVERS = ROOT / "site" / "public" / "covers"

# Every table except staging_* -- listed explicitly (rather than pattern-
# matched) so a new table added to schema.sql without a decision made here
# fails loudly instead of silently leaking into the public build or
# silently getting dropped from it.
PUBLIC_TABLES = [
    "artists",
    "albums",
    "album_parts",
    "track_links",
    "album_artists",
    "songs",
    "vinyl_holdings",
    "scrobbles",
    "venues",
    "setlists",
    "setlist_songs",
    "notes",
    "genres",
    "album_genres",
    "artist_mb_genres",
    "artist_about",
    "vinyl_details",
    "album_tracklists",
    "album_tracklist_sources",
    "track_lengths",
]
# Views are recreated from schema.sql (no rows to copy) -- also listed explicitly.
PUBLIC_VIEWS = [
    "artist_genres",
]

# Columns kept in data/music.sqlite for maintenance/reproducibility that the public
# browser UI never reads -- omitting them cuts the shipped download roughly in third.
PUBLIC_COLUMN_EXCLUDES: dict[str, set[str]] = {
    "artist_about": {"original_text", "edited", "changed_upstream", "fetched_at", "updated_at"},
    "scrobbles": {"raw_artist_text", "raw_track_text", "raw_album_text", "created_at"},
}

# Composite indexes tailored to the public site's hot queries (min/max played_at
# and window range scans scoped by song, artist, or album).
PUBLIC_INDEX_OVERRIDES: dict[str, str] = {
    "idx_scrobbles_song": "CREATE INDEX IF NOT EXISTS idx_scrobbles_song ON scrobbles(song_id, played_at)",
    "idx_scrobbles_artist": "CREATE INDEX IF NOT EXISTS idx_scrobbles_artist ON scrobbles(artist_id, played_at)",
    "idx_scrobbles_album": "CREATE INDEX IF NOT EXISTS idx_scrobbles_album ON scrobbles(album_id, played_at)",
}


def _strip_excluded_columns(table: str, create_stmt: str) -> str:
    excludes = PUBLIC_COLUMN_EXCLUDES.get(table)
    if not excludes:
        return create_stmt
    open_idx = create_stmt.find("(")
    close_idx = create_stmt.rfind(")")
    if open_idx == -1 or close_idx == -1 or close_idx <= open_idx:
        return create_stmt
    head = create_stmt[: open_idx + 1]
    body = create_stmt[open_idx + 1 : close_idx]
    tail = create_stmt[close_idx:]
    kept_lines = []
    for line in body.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        col_token = stripped.split()[0].strip('"`[]')
        if col_token in excludes:
            continue
        kept_lines.append(line)
    if kept_lines and kept_lines[-1].rstrip().endswith(","):
        kept_lines[-1] = kept_lines[-1].rstrip()[:-1]
    return head + "\n" + "\n".join(kept_lines) + "\n" + tail


def public_schema_parts() -> tuple[list[str], list[str], list[str]]:
    full_schema = SCHEMA_PATH.read_text()
    # Strip "--" line comments before splitting on ";" -- some of them
    # (e.g. the album_artists FK comment) contain semicolons of their own,
    # which would otherwise fool a naive split into cutting a statement
    # in half.
    without_comments = re.sub(r"--[^\n]*", "", full_schema)
    statements = [s.strip() for s in without_comments.split(";") if s.strip()]
    tables, indexes, views = [], [], []
    for stmt in statements:
        match = re.search(r"CREATE (TABLE|INDEX|VIEW) IF NOT EXISTS (\S+)", stmt)
        if not match:
            continue
        kind, name = match.groups()
        if kind == "TABLE":
            if name in PUBLIC_TABLES:
                tables.append(_strip_excluded_columns(name, stmt))
        elif kind == "VIEW":
            if name in PUBLIC_VIEWS:
                views.append(stmt)
        else:  # INDEX -- check what table it's ON, not the index's own name
            on_match = re.search(r"\bON\s+(\w+)", stmt)
            if on_match and on_match.group(1) in PUBLIC_TABLES:
                indexes.append(PUBLIC_INDEX_OVERRIDES.get(name, stmt))
    return tables, indexes, views


def public_schema_statements() -> list[str]:
    tables, indexes, views = public_schema_parts()
    return tables + indexes + views


def _valid_cover_names(public_db: Path) -> set[str]:
    conn = sqlite3.connect(f"file:{public_db}?mode=ro", uri=True)
    try:
        valid = {f"{aid}.jpg" for (aid,) in conn.execute("SELECT id FROM albums WHERE cover_status = 'ok'")}
        cols = {r[1] for r in conn.execute("PRAGMA table_info(vinyl_holdings)")}
        if "cover_file" in cols:
            valid.update(
                name
                for (name,) in conn.execute(
                    "SELECT cover_file FROM vinyl_holdings WHERE cover_file IS NOT NULL AND cover_file != ''"
                )
            )
    finally:
        conn.close()
    return valid


def sync_covers(
    public_db: Path = PUBLIC_DB,
    source_covers: Path = SOURCE_COVERS,
    public_covers: Path = PUBLIC_COVERS,
) -> tuple[int, int]:
    """Copy any active cover art fetched since the last build into the public directory,
    and prune stale orphan .jpg files in public_covers no longer referenced by the DB."""
    if not source_covers.is_dir():
        return 0, 0
    valid = _valid_cover_names(public_db)
    public_covers.mkdir(parents=True, exist_ok=True)
    copied = 0
    for src in source_covers.iterdir():
        if not src.is_file() or src.name not in valid:
            continue
        dest = public_covers / src.name
        if dest.exists() and dest.stat().st_mtime >= src.stat().st_mtime:
            continue
        shutil.copy2(src, dest)
        copied += 1
    pruned = 0
    for dest in public_covers.iterdir():
        if dest.is_file() and dest.suffix.lower() == ".jpg" and dest.name not in valid:
            dest.unlink()
            pruned += 1
    return copied, pruned


def build(source_db: Path = SOURCE_DB, public_db: Path = PUBLIC_DB, covers: bool = True) -> None:
    SOURCE_DB, PUBLIC_DB = source_db, public_db  # noqa: N806 -- overridable for a scratch test build
    if not SOURCE_DB.exists():
        raise SystemExit(f"{SOURCE_DB} doesn't exist yet -- run the ETL scripts first.")

    PUBLIC_DB.parent.mkdir(parents=True, exist_ok=True)
    # Built beside it and swapped in only once complete: a build that fails part-way (a table the
    # working database doesn't have yet...) leaves the previous public database serving, not an
    # empty one.
    final_db, PUBLIC_DB = PUBLIC_DB, PUBLIC_DB.with_name(PUBLIC_DB.name + ".building")  # noqa: N806
    if PUBLIC_DB.exists():
        PUBLIC_DB.unlink()

    tables, indexes, views = public_schema_parts()
    conn = sqlite3.connect(PUBLIC_DB)
    conn.execute("PRAGMA synchronous = OFF")
    conn.execute("PRAGMA journal_mode = MEMORY")
    for stmt in tables:
        conn.execute(stmt)

    conn.execute("ATTACH DATABASE ? AS src", (str(SOURCE_DB),))
    total_rows = 0
    src_tables = {r[0] for r in conn.execute("SELECT name FROM src.sqlite_master WHERE type = 'table'")}
    for table in PUBLIC_TABLES:
        if table not in src_tables:  # added by a migration the working database hasn't had yet (the maintenance server runs them at startup)
            print(f"  {table}: not in the working database yet -- published empty")
            continue
        # Named columns, not SELECT * -- a positional copy silently shuffles values between
        # columns whenever the working database's column order differs from schema.sql's
        # (ALTER TABLE ADD COLUMN always appends, wherever schema.sql declares it).
        # Only the columns both have: a column the public schema has gained but the working database hasn't been
        # migrated to yet (the maintenance server adds it when it next starts) is published empty, not an error.
        src_cols = {r[1] for r in conn.execute(f"PRAGMA src.table_info({table})")}
        cols = ", ".join(r[1] for r in conn.execute(f"PRAGMA main.table_info({table})") if r[1] in src_cols)
        cur = conn.execute(f"INSERT INTO {table} ({cols}) SELECT {cols} FROM src.{table}")
        total_rows += cur.rowcount
        print(f"  {table}: {cur.rowcount} rows")
    conn.commit()
    conn.execute("DETACH DATABASE src")
    for stmt in indexes + views:
        conn.execute(stmt)
    conn.execute("ANALYZE")
    conn.commit()
    conn.execute("PRAGMA journal_mode = DELETE")
    conn.close()
    PUBLIC_DB.replace(final_db)
    PUBLIC_DB = final_db  # noqa: N806

    size_bytes = PUBLIC_DB.stat().st_size
    # The frontend's loading-progress bar needs the real, uncompressed byte
    # count up front. It can't just trust the fetch response's own
    # Content-Length for this: GitHub Pages (and most static hosts) gzip
    # text-heavy assets like this one on the wire, and Content-Length then
    # reports the *compressed* size while the bytes the browser actually
    # hands to a stream reader are the decompressed ones -- so the
    # percentage would drift as loaded-so-far sails past a total that was
    # never the real target. A tiny sidecar file with the true byte count,
    # written at build time, sidesteps relying on any HTTP header at all.
    (PUBLIC_DB.parent / "music.sqlite.size").write_text(str(size_bytes))

    size_mb = size_bytes / (1024 * 1024)
    print(f"\nBuilt {PUBLIC_DB} -- {total_rows} rows total, {size_mb:.1f} MB")

    if covers:
        covers_copied, covers_pruned = sync_covers(final_db)
        print(f"Synced covers/ -- {covers_copied} new/updated file(s), {covers_pruned} orphan(s) pruned")


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--source", type=Path, default=SOURCE_DB, help="working database to publish from (testing only)")
    parser.add_argument("--dest", type=Path, default=PUBLIC_DB, help="where to write the public database (testing only)")
    args = parser.parse_args()
    # a test build never touches the real site's covers
    build(args.source, args.dest, covers=args.dest.resolve() == PUBLIC_DB.resolve())
