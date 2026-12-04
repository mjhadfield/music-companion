"""Regression tests for Phase 2 public-DB slimming, cover resizing, and backend speedups.
Throwaway databases and directories only, zero network calls."""
import io
import json
import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

os.environ.setdefault("MUSIC_DB_PATH", str(Path(tempfile.mkdtemp()) / "test_p2.sqlite"))
os.environ.setdefault("MUSIC_COVERS_DIR", tempfile.mkdtemp())

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE.parent.parent))

import build_public_db  # noqa: E402
import common  # noqa: E402
import covers  # noqa: E402
import mbcache  # noqa: E402
import server  # noqa: E402
from api import albums as albums_api, imports as imports_api, workbench as wb_api  # noqa: E402
from api.core import Req  # noqa: E402
from migrations import migrate  # noqa: E402


class Phase2OptimizationsTests(unittest.TestCase):
    def setUp(self):
        self._orig_covers = (covers.COVERS_DIR, covers.PENDING_DIR, covers.REMOVED_DIR)
        tmp = Path(tempfile.mkdtemp()) / "covers"
        covers.COVERS_DIR = tmp
        covers.PENDING_DIR = tmp / ".pending"
        covers.REMOVED_DIR = tmp / ".removed"
        for p in (
            common.DB_PATH,
            Path(f"{common.DB_PATH}-wal"),
            Path(f"{common.DB_PATH}-shm"),
        ):
            if p.exists():
                p.unlink()
        conn = sqlite3.connect(common.DB_PATH)
        conn.executescript((HERE.parent.parent.parent / "schema.sql").read_text())
        migrate(conn)
        conn.executescript("""
            INSERT INTO artists (id, name, mbid) VALUES
                (1, 'Gojira', 'a1000000-0000-0000-0000-000000000001'),
                (2, 'Ghost', 'a2000000-0000-0000-0000-000000000002');
            INSERT INTO albums (id, artist_id, title, year, mbid, cover_status) VALUES
                (10, 1, 'Magma', 2016, 'rg-10', 'ok'),
                (20, 2, 'Meliora', 2015, 'rg-20', NULL);
            INSERT INTO album_artists (album_id, artist_id, position) VALUES (10, 1, 0), (20, 2, 0);
            INSERT INTO songs (id, artist_id, album_id, title) VALUES
                (100, 1, 10, 'Stranded'),
                (200, 2, 20, 'Cirice');
            INSERT INTO scrobbles (id, song_id, artist_id, album_id, played_at, raw_artist_text, raw_track_text, raw_album_text) VALUES
                (1, 100, 1, 10, '2026-06-01T12:00:00Z', 'Gojira', 'Stranded', 'Magma');
            INSERT INTO artist_about (artist_id, text, original_text, source, edited, changed_upstream, fetched_at)
                VALUES (1, 'French metal band.', 'French heavy metal band.', 'wikipedia', 1, 0, '2026-06-01T00:00:00');
            INSERT INTO alias_overrides (id, source, source_key, canonical_type, canonical_id)
                VALUES (1, 'lastfm', 'gojira_raw', 'artist', 1);
            INSERT INTO vinyl_holdings (id, album_id, raw_artist_text, raw_title_text, cover_file)
                VALUES (5, 10, 'Gojira', 'Magma', 'h5-abc123.jpg');
            INSERT INTO mb_cache (key, payload_json, fetched_at) VALUES
                ('lookup:release-group:rg-10', '{"mbid": "rg-10", "title": "Magma", "primaryType": "Album", "secondaryTypes": [], "firstReleaseDate": "2016-06-17", "artistMbids": ["a1000000-0000-0000-0000-000000000001"], "artistCredit": "Gojira"}', datetime('now')),
                ('lookup:release-group:rg-20', '{"mbid": "rg-20", "title": "Wrong Title", "primaryType": "Album", "secondaryTypes": [], "firstReleaseDate": "2014-01-01", "artistMbids": ["a2000000-0000-0000-0000-000000000002"], "artistCredit": "Ghost"}', datetime('now'));
        """)
        conn.commit()
        conn.close()
        self.conn = common.connect()

    def tearDown(self):
        self.conn.close()
        covers.COVERS_DIR, covers.PENDING_DIR, covers.REMOVED_DIR = self._orig_covers

    def test_connect_enables_wal_mode(self):
        mode = self.conn.execute("PRAGMA journal_mode").fetchone()[0].lower()
        self.assertEqual(mode, "wal")

    def test_public_db_slimming_and_composite_indexes(self):
        with tempfile.TemporaryDirectory() as tmp:
            pub = Path(tmp) / "music.sqlite"
            build_public_db.build(common.DB_PATH, pub, covers=False)
            self.assertTrue(pub.exists())
            self.assertTrue((Path(tmp) / "music.sqlite.size").exists())
            pconn = sqlite3.connect(pub)
            try:
                tables = {r[0] for r in pconn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                self.assertNotIn("alias_overrides", tables)
                scrobble_cols = [r[1] for r in pconn.execute("PRAGMA table_info(scrobbles)")]
                self.assertEqual(scrobble_cols, ["id", "song_id", "artist_id", "album_id", "played_at", "source"])
                about_cols = [r[1] for r in pconn.execute("PRAGMA table_info(artist_about)")]
                for excluded in ("original_text", "edited", "changed_upstream", "fetched_at", "updated_at"):
                    self.assertNotIn(excluded, about_cols)
                self.assertEqual(
                    [r[2] for r in pconn.execute("PRAGMA index_info(idx_scrobbles_song)")],
                    ["song_id", "played_at"],
                )
                self.assertEqual(
                    [r[2] for r in pconn.execute("PRAGMA index_info(idx_scrobbles_artist)")],
                    ["artist_id", "played_at"],
                )
                self.assertEqual(
                    [r[2] for r in pconn.execute("PRAGMA index_info(idx_scrobbles_album)")],
                    ["album_id", "played_at"],
                )
                plan = " ".join(
                    r[3]
                    for r in pconn.execute(
                        "EXPLAIN QUERY PLAN SELECT min(played_at) FROM scrobbles WHERE song_id = 100"
                    )
                )
                self.assertIn("USING COVERING INDEX idx_scrobbles_song", plan)
                self.assertEqual(pconn.execute("PRAGMA journal_mode").fetchone()[0].lower(), "delete")
            finally:
                pconn.close()

    def test_sync_covers_copies_valid_and_prunes_orphans(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src = root / "src_covers"
            dst = root / "pub_covers"
            src.mkdir()
            dst.mkdir()
            (src / "10.jpg").write_bytes(b"album10")
            (src / "h5-abc123.jpg").write_bytes(b"holding5")
            (src / "999.jpg").write_bytes(b"stale-src")
            (dst / "999.jpg").write_bytes(b"stale-dst")
            (dst / ".keep").write_text("keep")

            copied, pruned = build_public_db.sync_covers(common.DB_PATH, src, dst)
            self.assertEqual((copied, pruned), (2, 1))
            self.assertTrue((dst / "10.jpg").is_file())
            self.assertTrue((dst / "h5-abc123.jpg").is_file())
            self.assertFalse((dst / "999.jpg").exists())
            self.assertTrue((src / "999.jpg").is_file())  # source covers are never deleted
            self.assertTrue((dst / ".keep").is_file())      # non-jpg untouched

    def test_covers_resize_if_needed(self):
        from PIL import Image

        small_buf = io.BytesIO()
        Image.new("RGB", (400, 400), (10, 20, 30)).save(small_buf, format="JPEG")
        small_bytes = small_buf.getvalue()
        self.assertEqual(covers._resize_if_needed(small_bytes), small_bytes)

        fake_bytes = b"\xff\xd8\xff fake jpeg"
        self.assertEqual(covers._resize_if_needed(fake_bytes), fake_bytes)

        big_buf = io.BytesIO()
        Image.new("RGB", (1600, 1200), (200, 50, 50)).save(big_buf, format="PNG")
        resized = covers._resize_if_needed(big_buf.getvalue())
        with Image.open(io.BytesIO(resized)) as out_im:
            self.assertEqual(out_im.size, (800, 600))
            self.assertEqual(out_im.format, "JPEG")

    def test_mb_cache_glob_uses_index(self):
        plan = " ".join(
            r[3] for r in self.conn.execute("EXPLAIN QUERY PLAN SELECT key, payload_json FROM mb_cache WHERE key GLOB 'lookup:artist:*'")
        )
        self.assertIn("SEARCH mb_cache USING", plan)
        self.assertNotIn("SCAN mb_cache", plan)

    def test_discogs_cache_consolidates_into_full_entry(self):
        sample = {
            "title": "Magma",
            "country": "UK",
            "images": [{"type": "primary", "uri": "https://img.example/1.jpg", "uri150": "", "width": 600, "height": 600}],
        }
        mbcache.stats["misses"] = 0
        with mock.patch("discogs_api.release", return_value=sample) as rel_mock:
            full = mbcache.discogs_release_full(12345)
            details = mbcache.discogs_release_details(12345)
            images = mbcache.discogs_release_images(12345)
        self.assertEqual(rel_mock.call_count, 1)
        self.assertEqual(mbcache.stats["misses"], 1)
        self.assertEqual(full["title"], "Magma")
        self.assertEqual(details["country"], "UK")
        self.assertEqual(len(images), 1)

    def test_workbench_scoping_and_artists_memoization(self):
        # Single-artist verify matches unscoped verify filtered to artist 2
        global_flags = {f["albumId"] for f in albums_api.verify_albums(self.conn)["flagged"]}
        scoped_flags = {f["albumId"] for f in albums_api.verify_albums(self.conn, artist_id=2)["flagged"]}
        self.assertIn(20, global_flags)
        self.assertEqual(scoped_flags, {20})

        res1 = wb_api.artists(Req({}, {}))
        self.assertEqual(res1["count"], 2)
        # Warm cache hit must not even call _all_outstanding
        with mock.patch.object(wb_api, "_all_outstanding", side_effect=AssertionError("should be cached")):
            res2 = wb_api.artists(Req({}, {}))
        self.assertEqual(res2["count"], 2)

        # Committing a DB change from another connection bumps PRAGMA data_version and invalidates cache
        self.conn.execute("INSERT INTO artists (id, name) VALUES (3, 'Mastodon')")
        self.conn.execute("INSERT INTO albums (id, artist_id, title) VALUES (30, 3, 'Leviathan')")
        self.conn.commit()
        res3 = wb_api.artists(Req({}, {}))
        self.assertEqual(res3["count"], 3)

    def test_artist_id_evidence_sides_only_skips_staging_scan(self):
        self.conn.execute(
            "INSERT INTO import_runs (id, source) VALUES (1, 'listenbrainz')"
        )
        self.conn.execute(
            "INSERT INTO import_events (id, run_id, kind, entity_type, entity_id, detail_json) "
            "VALUES (9, 1, 'suspect', 'artist', 1, ?)",
            (json.dumps({"reason": "artist-mbid-differs", "mbid": "other-mbid", "localMbid": "a1000000-0000-0000-0000-000000000001"}),),
        )
        self.conn.commit()
        with mock.patch.object(mbcache, "artist", return_value={"name": "Gojira", "disambiguation": "French metal"}):
            ev = imports_api.artist_id_evidence(Req({"eventId": "9", "sidesOnly": "1"}, {}))
        self.assertEqual(ev["artistName"], "Gojira")
        self.assertEqual(ev["yours"]["disambiguation"], "French metal")
        self.assertNotIn("plays", ev)
        self.assertNotIn("gigs", ev)

    def test_server_prune_jobs_keeps_active_and_pending_refresh(self):
        with server.jobs_lock:
            server.jobs.clear()
            for i in range(60):
                server.jobs[f"done-{i}"] = {"done": True, "kind": "build", "decision": None, "returncode": 0, "lines": []}
            server.jobs["pending-ref"] = {"done": True, "kind": "refresh", "decision": None, "returncode": 0, "lines": []}
            server.jobs["running"] = {"done": False, "kind": "sweep:album", "decision": None, "returncode": None, "lines": []}
            server._prune_jobs()
            keys = set(server.jobs)
        self.assertIn("pending-ref", keys)
        self.assertIn("running", keys)
        self.assertEqual(len([k for k in keys if k.startswith("done-")]), server.MAX_COMPLETED_JOBS)
        self.assertIn("done-59", keys)
        self.assertNotIn("done-0", keys)


if __name__ == "__main__":
    unittest.main()
