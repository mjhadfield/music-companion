"""Regression tests for Phase 3 curation enhancements and approved Phase 2.3 staging dedup.
Throwaway databases and temp cover directories only; zero network calls."""
import json
import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

os.environ.setdefault("MUSIC_DB_PATH", str(Path(tempfile.mkdtemp()) / "test_p3.sqlite"))
os.environ.setdefault("MUSIC_COVERS_DIR", str(Path(tempfile.mkdtemp()) / "covers"))

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE.parent.parent))

import album_years  # noqa: E402
import common  # noqa: E402
import cover_step  # noqa: E402
import covers  # noqa: E402
import discogs_import  # noqa: E402
import integrity  # noqa: E402
import merge  # noqa: E402
import setlistfm_pull  # noqa: E402
import suggest  # noqa: E402
from api import batch, general, housekeeping, songtools, vinyl  # noqa: E402
from api.core import ApiError, Req  # noqa: E402
from migrations import migrate  # noqa: E402


def _fake_jpeg(width: int = 250) -> bytes:
    pad = b"\xff\xe0" + (2 + width).to_bytes(2, "big") + b"\0" * width
    return b"\xff\xd8" + pad + b"\xff\xc0\x00\x11\x08" + width.to_bytes(2, "big") + width.to_bytes(2, "big") + b"\0" * 12


class Phase3CurationTests(unittest.TestCase):
    def setUp(self):
        self._orig_covers = (covers.COVERS_DIR, covers.PENDING_DIR, covers.REMOVED_DIR)
        tmp_cov = Path(tempfile.mkdtemp()) / "covers"
        covers.COVERS_DIR = tmp_cov
        covers.PENDING_DIR = tmp_cov / ".pending"
        covers.REMOVED_DIR = tmp_cov / ".removed"
        covers.COVERS_DIR.mkdir(parents=True, exist_ok=True)
        for p in (common.DB_PATH, Path(f"{common.DB_PATH}-wal"), Path(f"{common.DB_PATH}-shm")):
            if p.exists():
                p.unlink()
        conn = sqlite3.connect(common.DB_PATH)
        conn.executescript((HERE.parent.parent.parent / "schema.sql").read_text())
        migrate(conn)
        conn.commit()
        conn.close()
        self.conn = common.connect()

    def tearDown(self):
        self.conn.close()
        covers.COVERS_DIR, covers.PENDING_DIR, covers.REMOVED_DIR = self._orig_covers

    def test_staging_dedupe_and_importers_skip_exact_duplicates(self):
        self.conn.executemany(
            "INSERT INTO staging_discogs_rows (id, raw_json) VALUES (?, ?)",
            [(1, '{"id": 1}'), (2, '{"id": 1}'), (3, '{"id": 2}'), (4, '{"id": 1}')],
        )
        self.conn.executemany(
            "INSERT INTO staging_setlistfm_rows (id, raw_json) VALUES (?, ?)",
            [(10, '{"sl": "a"}'), (11, '{"sl": "a"}'), (12, '{"sl": "b"}')],
        )
        self.conn.commit()

        out = housekeeping.dedupe_staging(self.conn)
        self.assertEqual(out["staging_discogs_rows"], 2)
        self.assertEqual(out["staging_setlistfm_rows"], 1)
        # Kept MAX(id) per distinct raw_json
        d_rows = self.conn.execute("SELECT id, raw_json FROM staging_discogs_rows ORDER BY id").fetchall()
        s_rows = self.conn.execute("SELECT id, raw_json FROM staging_setlistfm_rows ORDER BY id").fetchall()
        self.assertEqual([(r[0], r[1]) for r in d_rows], [(3, '{"id": 2}'), (4, '{"id": 1}')])
        self.assertEqual([(r[0], r[1]) for r in s_rows], [(11, '{"sl": "a"}'), (12, '{"sl": "b"}')])

        # Discogs importer: dry_run writes 0 staging rows; live run skips duplicates
        raw_one = json.dumps({"release_id": 77, "artist": "Gojira", "title": "Magma"})
        self.conn.execute("INSERT INTO staging_discogs_rows (raw_json) VALUES (?)", (raw_one,))
        self.conn.commit()
        discogs_import.import_rows(
            [{"release_id": "77", "artist": "Gojira", "title": "Magma"}],
            set(),
            [raw_one],
            dry_run=True,
        )
        discogs_import.import_rows(
            [{"release_id": "77", "artist": "Gojira", "title": "Magma"}],
            set(),
            [raw_one],
            dry_run=False,
        )
        self.assertEqual(self.conn.execute("SELECT count(*) FROM staging_discogs_rows WHERE raw_json = ?", (raw_one,)).fetchone()[0], 1)

        # setlist.fm importer skips inserting duplicate raw_json
        sl = {"id": "sl-99", "eventDate": "01-06-2025", "artist": {"name": "Gojira", "mbid": "mb-1"},
              "venue": {"name": "Hammersmith Apollo", "city": {"name": "London", "country": {"code": "GB"}}}, "sets": {"set": []}}
        self.conn.execute("INSERT INTO staging_setlistfm_rows (raw_json) VALUES (?)", (json.dumps(sl),))
        self.conn.commit()
        with mock.patch("setlistfm_pull.require_env", side_effect=lambda k: "val"), \
             mock.patch("setlistfm_pull.fetch_page", return_value={"total": 1, "itemsPerPage": 20, "setlist": [sl]}):
            setlistfm_pull.pull(1)
        self.assertEqual(self.conn.execute("SELECT count(*) FROM staging_setlistfm_rows").fetchone()[0], 3)

    def test_overview_coverage_and_cached_years_preview(self):
        self.conn.executescript("""
            INSERT INTO artists (id, name, mbid) VALUES (1, 'Band A', 'art-mb-1'), (2, 'Band B', NULL);
            INSERT INTO albums (id, artist_id, title, mbid, year, release_type, cover_status) VALUES
                (10, 1, 'With Everything', 'rg-10', 2020, 'album', 'ok'),
                (11, 1, 'Yearless Cached', 'rg-11', NULL, NULL, NULL),
                (12, 2, 'Bare Album', NULL, NULL, NULL, NULL);
            INSERT INTO songs (id, artist_id, album_id, title, length_ms) VALUES
                (100, 1, 10, 'S1', 200000),
                (101, 1, 11, 'S2', NULL),
                (102, 2, 12, 'S3', NULL);
            INSERT INTO genres (id, name) VALUES (1, 'metal');
            INSERT INTO album_genres (album_id, genre_id, source) VALUES (10, 1, 'musicbrainz');
            INSERT INTO vinyl_holdings (id, album_id, raw_artist_text, raw_title_text) VALUES (1, 10, 'Band A', 'With Everything');
            INSERT INTO setlists (id, setlistfm_id, event_date, artist_id, raw_artist_text) VALUES (1, 'sf-1', '2025-05-01', 1, 'Band A');
            INSERT INTO setlist_songs (id, setlist_id, song_id, position, raw_song_text) VALUES (1, 1, 100, 1, 'S1');
            INSERT INTO mb_cache (key, payload_json, fetched_at) VALUES (
                'browse:release-groups:art-mb-1',
                '[{"mbid": "rg-11", "title": "Yearless Cached", "primaryType": "Album", "secondaryTypes": [], "firstReleaseDate": "2018-04-01"}]',
                datetime('now')
            );
        """)
        plays = [(100, 1, 10)] * 3 + [(101, 1, 11)] * 2 + [(102, 2, 12)] * 5
        self.conn.executemany(
            "INSERT INTO scrobbles (song_id, artist_id, album_id, played_at, raw_artist_text, raw_track_text) VALUES (?, ?, ?, '2026-01-01', 'a', 's')",
            plays,
        )
        self.conn.commit()

        ov = general.overview(Req({}, {}))
        cov = ov["coverage"]
        self.assertEqual(cov["totalPlays"], 10)
        self.assertEqual(cov["artistMbid"], 5)
        self.assertEqual(cov["albumMbid"], 5)
        self.assertEqual(cov["year"], 3)
        self.assertEqual(cov["releaseType"], 3)
        self.assertEqual(cov["cover"], 3)
        self.assertEqual(cov["length"], 3)
        self.assertEqual(cov["genre"], 3)
        self.assertEqual(cov["vinyl"], 3)
        self.assertEqual(cov["live"], 3)
        self.assertEqual(ov["albums"]["cachedYearsReady"], 1)

        prev = album_years.preview(self.conn)
        self.assertEqual(prev["count"], 1)
        self.assertEqual(prev["yearless"], 1)
        self.assertEqual(prev["highPlayReady"], 0)
        self.assertEqual(prev["yearlessHighPlay"], 0)
        self.assertEqual(prev["sample"][0]["albumId"], 11)

    def test_duplicate_scrobbles_queue_and_undoable_delete(self):
        self.conn.executescript("""
            INSERT INTO artists (id, name) VALUES (1, 'Gojira');
            INSERT INTO albums (id, artist_id, title) VALUES (10, 1, 'Magma');
            INSERT INTO songs (id, artist_id, album_id, title) VALUES (100, 1, 10, 'Stranded');
            INSERT INTO scrobbles (id, song_id, artist_id, album_id, played_at, source, raw_artist_text, raw_track_text) VALUES
                (1, 100, 1, 10, '2026-05-01T12:00:00Z', 'lastfm', 'Gojira', 'Stranded'),
                (2, 100, 1, 10, '2026-05-01T12:00:03Z', 'listenbrainz', 'Gojira', 'Stranded'),
                (3, 100, 1, 10, '2026-05-01T12:00:20Z', 'lastfm', 'Gojira', 'Stranded'),
                (4, 100, 1, 10, '2026-05-01T12:05:00Z', 'lastfm', 'Gojira', 'Stranded');
            INSERT INTO scrobble_releases (scrobble_id, release_mbid) VALUES (2, 'rel-2');
            INSERT INTO scrobble_tracks (scrobble_id, lastfm_mbid) VALUES (2, 'lfm-track-2');
        """)
        self.conn.commit()

        q5 = songtools.duplicate_scrobbles(Req({"minDelta": "0", "maxDelta": "5"}, {}))
        self.assertEqual(q5["total"], 1)
        self.assertEqual(q5["items"][0]["dup"]["id"], 2)
        self.assertEqual(q5["items"][0]["keep"]["id"], 1)
        self.assertEqual(q5["within5"], 1)
        self.assertEqual(q5["within30"], 1)

        q30 = songtools.duplicate_scrobbles(Req({"minDelta": "6", "maxDelta": "30"}, {}))
        self.assertEqual(q30["total"], 1)
        self.assertEqual(q30["items"][0]["dup"]["id"], 3)

        # Queued batch delete removes row 2 and child metadata, then full undo restores all three
        res = batch.apply(Req({}, {"actions": [{"type": "deleteScrobbles", "scrobbleIds": [2]}]}))
        self.assertIsNone(self.conn.execute("SELECT 1 FROM scrobbles WHERE id = 2").fetchone())
        self.assertIsNone(self.conn.execute("SELECT 1 FROM scrobble_releases WHERE scrobble_id = 2").fetchone())
        self.assertIsNone(self.conn.execute("SELECT 1 FROM scrobble_tracks WHERE scrobble_id = 2").fetchone())

        general.undo(Req({}, {"kind": "batchv2", "id": res["batchId"]}))
        self.assertIsNotNone(self.conn.execute("SELECT 1 FROM scrobbles WHERE id = 2").fetchone())
        self.assertIsNotNone(self.conn.execute("SELECT 1 FROM scrobble_releases WHERE scrobble_id = 2").fetchone())
        self.assertIsNotNone(self.conn.execute("SELECT 1 FROM scrobble_tracks WHERE scrobble_id = 2").fetchone())

    def test_new_integrity_checks_and_quick_fixes(self):
        self.conn.executescript("""
            INSERT INTO artists (id, name) VALUES (1, 'Band A'), (2, 'Other Band');
            INSERT INTO albums (id, artist_id, title, mbid, release_type, cover_status) VALUES
                (10, 1, 'Studio Album', 'rg-10', 'album', 'ok'),
                (11, 1, 'Compilation', 'rg-11', 'compilation', NULL),
                (12, 1, 'Orphan Album', NULL, 'album', NULL);
            INSERT INTO album_artists (album_id, artist_id, position) VALUES (10, 1, 0), (11, 1, 0), (12, 1, 0);
            INSERT INTO songs (id, artist_id, album_id, title) VALUES
                (100, 1, 11, 'Hit Song'),
                (101, 1, 10, 'Orphan Song'),
                (102, 2, 10, 'Guest Track');
            INSERT INTO scrobbles (id, song_id, artist_id, album_id, played_at, raw_artist_text, raw_track_text) VALUES
                (1, 102, 2, 10, '2026-04-01T10:00:00Z', 'Other Band', 'Guest Track'),
                (2, 100, 1, 10, '2026-04-01T10:05:00Z', 'Band A', 'Hit Song');
            INSERT INTO genres (id, name) VALUES (1, 'metal');
            INSERT INTO album_genres (album_id, genre_id, source) VALUES (10, 1, 'musicbrainz');
            INSERT INTO genre_hidden (album_id, genre_id) VALUES (10, 1);
            INSERT INTO alias_overrides (id, source, source_key, canonical_type, canonical_id) VALUES
                (50, 'lastfm', 'cover:999:ghost song', 'song', 100);
        """)
        self.conn.commit()

        # Orphan cover file on disk (not cover_status='ok', not a vinyl cover_file)
        (covers.COVERS_DIR / "10.jpg").write_bytes(_fake_jpeg())
        (covers.COVERS_DIR / "9999.jpg").write_bytes(_fake_jpeg())

        rep = integrity.report(self.conn)
        by_name = {i["check"]: i for i in rep["items"]}
        self.assertEqual(by_name["alias_key_missing_artist"]["count"], 1)
        self.assertEqual(by_name["orphan_songs"]["count"], 1)
        self.assertEqual(by_name["orphan_albums"]["count"], 1)
        self.assertEqual(by_name["genre_hidden_conflict"]["count"], 1)
        self.assertEqual(by_name["orphan_covers"]["count"], 1)
        self.assertEqual(by_name["scrobbles_album_artist_mismatch"]["count"], 1)
        self.assertGreaterEqual(by_name["song_anchored_to_compilation_or_single"]["count"], 1)

        # Fix alias_key_missing_artist, orphan_songs, orphan_albums, genre_hidden_conflict via batch
        res = batch.apply(Req({}, {"actions": [
            {"type": "removeAlias", "aliasId": 50},
            {"type": "deleteOrphanSongs", "songIds": [101]},
            {"type": "deleteOrphanAlbums", "albumIds": [12]},
            {"type": "fixGenreHiddenConflicts"},
        ]}))
        self.assertIsNone(self.conn.execute("SELECT 1 FROM songs WHERE id = 101").fetchone())
        self.assertIsNone(self.conn.execute("SELECT 1 FROM albums WHERE id = 12").fetchone())
        self.assertEqual(self.conn.execute("SELECT count(*) FROM genre_hidden").fetchone()[0], 0)
        self.assertIsNone(self.conn.execute("SELECT 1 FROM alias_overrides WHERE id = 50").fetchone())

        # Undo restores all four cleanly
        general.undo(Req({}, {"kind": "batchv2", "id": res["batchId"]}))
        self.assertIsNotNone(self.conn.execute("SELECT 1 FROM songs WHERE id = 101").fetchone())
        self.assertIsNotNone(self.conn.execute("SELECT 1 FROM albums WHERE id = 12").fetchone())
        self.assertEqual(self.conn.execute("SELECT count(*) FROM genre_hidden").fetchone()[0], 1)
        self.assertIsNotNone(self.conn.execute("SELECT 1 FROM alias_overrides WHERE id = 50").fetchone())

        # Set aside orphan cover moves 9999.jpg to .removed/ and leaves 10.jpg untouched
        sa = housekeeping.set_aside_orphan_covers(Req({}, {}))
        self.assertEqual(sa["moved"], 1)
        self.assertTrue((covers.COVERS_DIR / "10.jpg").is_file())
        self.assertFalse((covers.COVERS_DIR / "9999.jpg").exists())
        self.assertEqual(len(list(covers.REMOVED_DIR.glob("9999*.jpg"))), 1)

    def test_song_length_none_autoclear_and_recheck(self):
        self.conn.executescript("""
            INSERT INTO artists (id, name) VALUES (1, 'Band');
            INSERT INTO songs (id, artist_id, title, mbid, length_ms, length_source) VALUES
                (10, 1, 'Was Unmatched', NULL, NULL, 'none'),
                (11, 1, 'Already Has MBID', 'rec-11', NULL, 'none'),
                (12, 1, 'Still No MBID', NULL, NULL, 'none');
        """)
        self.conn.commit()

        # Giving song 10 an MBID clears length_source='none' automatically
        e = merge.edit_entity(self.conn, "song", 10, {"mbid": "rec-10"}, "assigned mbid")
        self.conn.commit()
        self.assertEqual(self.conn.execute("SELECT length_source FROM songs WHERE id = 10").fetchone()[0], None)
        self.assertEqual(e["changes"]["length_source"], ["none", None])

        # Song 11 still has length_source='none' and mbid IS NOT NULL
        st = songtools.length_status(Req({}, {}))
        self.assertEqual(st["noneWithMbid"], 1)
        self.assertEqual(st["toLookUp"], 1)

        rc = songtools.recheck_none_lengths(Req({}, {}))
        self.assertEqual(rc["cleared"], 1)
        st2 = songtools.length_status(Req({}, {}))
        self.assertEqual(st2["noneWithMbid"], 0)
        self.assertEqual(st2["toLookUp"], 2)

    def test_queue_top_uncovered_and_vinyl_prepare(self):
        self.conn.executescript("""
            INSERT INTO artists (id, name) VALUES (1, 'Band');
            INSERT INTO albums (id, artist_id, title, mbid, cover_status) VALUES
                (10, 1, 'Vinyl Copy', 'rg-10', NULL),
                (11, 1, 'Most Played', 'rg-11', NULL),
                (12, 1, 'Not On CAA', 'rg-12', NULL);
            INSERT INTO songs (id, artist_id, album_id, title) VALUES
                (1, 1, 10, 't1'), (2, 1, 11, 't2'), (3, 1, 12, 't3');
            INSERT INTO vinyl_holdings (id, album_id, discogs_release_id, raw_artist_text, raw_title_text)
                VALUES (5, 10, 7777, 'Band', 'Vinyl Copy');
        """)
        plays = [(1, 10)] * 1 + [(2, 11)] * 8 + [(3, 12)] * 2
        self.conn.executemany(
            "INSERT INTO scrobbles (song_id, artist_id, album_id, played_at, raw_artist_text, raw_track_text) VALUES (?, 1, ?, '2026-01-01', 'Band', 't')",
            plays,
        )
        self.conn.commit()

        cover_step.PAUSE = 0
        asked = []

        def fake_front(mbid, size=covers.FULL):
            asked.append((mbid, size))
            return None if mbid == "rg-12" else _fake_jpeg(size)

        with mock.patch("covers.caa_front", side_effect=fake_front):
            res = cover_step.queue_top_uncovered(self.conn, limit=10, log=lambda *_: None)
        self.assertEqual(res["found"], 2)
        self.assertEqual(res["notOnArchive"], 1)
        # Vinyl album is prioritised first, then most played
        self.assertEqual([m for m, _ in asked], ["rg-10", "rg-11", "rg-12"])
        self.assertEqual(
            self.conn.execute("SELECT count(*) FROM import_events WHERE kind = 'new_cover' AND reviewed_at IS NULL").fetchone()[0],
            2,
        )
        self.assertEqual(self.conn.execute("SELECT cover_status FROM albums WHERE id = 12").fetchone()[0], "none")

        # POST /api/vinyl/prepare fetches cached release, pressing details, and cover choices
        fake_full = {
            "master_id": 555,
            "images": [{"type": "primary", "uri": "https://img.example/1.jpg", "uri150": "https://img.example/t1.jpg", "width": 600, "height": 600}],
        }
        fake_rg = {"title": "Vinyl Copy", "firstReleaseDate": "2019-09-01"}
        fake_press = {"country": "UK", "released": "2019", "tracklist": [{}, {}], "styles": ["Heavy Metal"]}
        with mock.patch("mbcache.discogs_release_full", return_value=fake_full), \
             mock.patch("mbcache.release_group", return_value=fake_rg), \
             mock.patch("suggest.fetch_pressing_details", return_value=fake_press):
            prep = vinyl.prepare_record(Req({}, {"vinylId": 5}))
        self.assertEqual(prep["vinylId"], 5)
        self.assertEqual(prep["pressing"]["country"], "UK")
        self.assertEqual(prep["releaseGroup"]["firstReleaseDate"], "2019-09-01")
        self.assertEqual([c["source"] for c in prep["coverChoices"]], ["caa-album", "discogs"])


if __name__ == "__main__":
    unittest.main()
