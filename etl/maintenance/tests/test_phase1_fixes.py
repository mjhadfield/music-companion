"""Regression tests for Phase 1 integrity, durability, importer, and explorer fixes.
Throwaway databases only, zero network calls."""
import json
import os
import sqlite3
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

os.environ.setdefault("MUSIC_DB_PATH", str(Path(tempfile.mkdtemp()) / "test.sqlite"))  # before common is imported

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE.parent.parent))

import artist_lookup  # noqa: E402
import common  # noqa: E402
import discogs_import  # noqa: E402
import genres as genre_tags  # noqa: E402
import integrity  # noqa: E402
import listenbrainz_pull as lb  # noqa: E402
import merge  # noqa: E402
import setlistfm_pull  # noqa: E402
from api import general, vinyl as vinyl_api  # noqa: E402
from api.core import Req  # noqa: E402
from explore import server as explore_server  # noqa: E402
from migrations import migrate  # noqa: E402


class Phase1FixesTests(unittest.TestCase):
    def setUp(self):
        if common.DB_PATH.exists():
            common.DB_PATH.unlink()
        conn = sqlite3.connect(common.DB_PATH)
        conn.executescript((HERE.parent.parent.parent / "schema.sql").read_text())
        migrate(conn)
        conn.executescript("""
            INSERT INTO artists (id, name, mbid) VALUES
                (1, 'Black Sabbath', '5182c1d9-c7d2-4dad-afa0-ccfeada921a8'),
                (2, 'Black Sabath', NULL),
                (3, 'Earth, Wind & Fire', 'aaaaaaaa-0000-0000-0000-000000000003');
            INSERT INTO albums (id, artist_id, title, year, mbid) VALUES
                (10, 1, 'Paranoid', 1970, '11111111-0000-0000-0000-000000000010'),
                (11, 1, 'Paranoid (Deluxe)', 1970, NULL);
            INSERT INTO album_artists (album_id, artist_id, position) VALUES (10, 1, 0), (11, 1, 0);
            INSERT INTO songs (id, artist_id, album_id, title, mbid) VALUES
                (100, 1, 10, 'War Pigs', '22222222-0000-0000-0000-000000000100'),
                (101, 3, NULL, 'September', NULL);
            INSERT INTO genres (id, name) VALUES (1, 'heavy metal'), (2, 'metal');
        """)
        conn.commit()
        conn.close()
        self.conn = common.connect()

    def tearDown(self):
        self.conn.close()

    def test_merge_albums_moves_track_lengths_and_undoes_cleanly(self):
        self.conn.executemany(
            "INSERT INTO track_lengths (album_id, title, length_ms, source) VALUES (?, ?, ?, ?)",
            [
                (10, "War Pigs", 477000, "song"),
                (11, "War Pigs", 478000, "lastfm"),   # clashes with canonical -> dropped
                (11, "Luke's Wall", 120000, "lastfm"),  # moved to canonical
            ],
        )
        self.conn.commit()

        res = merge.merge_albums(self.conn, 11, 10)
        self.conn.commit()
        self.assertEqual(res["rowsMoved"]["track_lengths"], 1)
        rows = dict(self.conn.execute("SELECT title, length_ms FROM track_lengths WHERE album_id = 10").fetchall())
        self.assertEqual(rows, {"War Pigs": 477000, "Luke's Wall": 120000})
        self.assertEqual(integrity.counts(self.conn, hard_only=True)["fk_violations"], 0)

        merge.undo_merge(self.conn, res["logId"])
        self.conn.commit()
        self.assertEqual(
            dict(self.conn.execute("SELECT title, length_ms FROM track_lengths WHERE album_id = 11").fetchall()),
            {"War Pigs": 478000, "Luke's Wall": 120000},
        )
        self.assertEqual(
            dict(self.conn.execute("SELECT title, length_ms FROM track_lengths WHERE album_id = 10").fetchall()),
            {"War Pigs": 477000},
        )

    def test_undo_created_and_split_clean_up_track_lengths(self):
        aid, eid = merge.create_album(self.conn, [1], "Temp Album", 1971, None, "test")
        self.conn.execute("INSERT INTO track_lengths (album_id, title, length_ms, source) VALUES (?, 'Intro', 35000, 'song')", (aid,))
        self.conn.commit()
        merge.undo_edit(self.conn, eid)
        self.assertIsNone(self.conn.execute("SELECT 1 FROM albums WHERE id = ?", (aid,)).fetchone())
        self.assertEqual(self.conn.execute("SELECT count(*) FROM track_lengths WHERE album_id = ?", (aid,)).fetchone()[0], 0)

        self.conn.execute("INSERT INTO scrobbles (song_id, artist_id, album_id, played_at, raw_artist_text, raw_track_text, raw_album_text) "
                          "VALUES (100, 1, 10, '2026-01-01T12:00:00+00:00', 'Black Sabbath', 'War Pigs', 'Split Me')")
        split = merge.split_album(self.conn, 10, ["Split Me"], {"title": "Split Me"})
        new_id = split["albumId"]
        self.conn.execute("INSERT INTO track_lengths (album_id, title, length_ms, source) VALUES (?, 'War Pigs', 477000, 'song')", (new_id,))
        self.conn.execute("INSERT INTO notes (entity_type, entity_id, body_markdown) VALUES ('album', ?, 'temp')", (new_id,))
        self.conn.commit()
        merge.undo_edit(self.conn, split["editId"])
        self.assertIsNone(self.conn.execute("SELECT 1 FROM albums WHERE id = ?", (new_id,)).fetchone())
        self.assertEqual(self.conn.execute("SELECT count(*) FROM track_lengths WHERE album_id = ?", (new_id,)).fetchone()[0], 0)
        self.assertEqual(self.conn.execute("SELECT count(*) FROM notes WHERE entity_type = 'album' AND entity_id = ?", (new_id,)).fetchone()[0], 0)

    def test_merge_artists_rekeys_cover_aliases_and_rename_aliases_old_name(self):
        self.conn.execute(
            "INSERT INTO alias_overrides (source, source_key, canonical_type, canonical_id) VALUES "
            "('setlistfm', 'cover:2:antisocial', 'song', 100)"
        )
        self.conn.execute(
            "INSERT INTO scrobbles (song_id, artist_id, album_id, played_at, raw_artist_text, raw_track_text) "
            "VALUES (100, 1, 10, '2026-01-01T12:00:00+00:00', 'Black Sabbath (UK)', 'War Pigs')"
        )
        self.conn.commit()

        res = merge.merge_artists(self.conn, 2, 1)
        self.assertEqual(
            self.conn.execute("SELECT source_key FROM alias_overrides WHERE canonical_type = 'song' AND canonical_id = 100").fetchone()[0],
            "cover:1:antisocial",
        )
        merge.undo_merge(self.conn, res["logId"])
        self.assertEqual(
            self.conn.execute("SELECT source_key FROM alias_overrides WHERE canonical_type = 'song' AND canonical_id = 100").fetchone()[0],
            "cover:2:antisocial",
        )

        merge.edit_entity(self.conn, "artist", 1, {"name": "Sabbath"}, "rename")
        keys = {r[0] for r in self.conn.execute("SELECT source_key FROM alias_overrides WHERE canonical_type = 'artist' AND canonical_id = 1")}
        self.assertIn("black sabbath", keys)
        self.assertIn("black sabbath (uk)", keys)

    def test_genre_clear_rule_undo_restores_rule_and_handles_artist_mb_genres(self):
        self.conn.execute("INSERT INTO album_genres (album_id, genre_id, source, votes) VALUES (10, 2, 'musicbrainz', 5)")
        self.conn.execute("INSERT INTO artist_mb_genres (artist_id, genre_id, votes) VALUES (1, 2, 4)")
        self.conn.commit()

        eid1 = genre_tags.set_rule(self.conn, 2, "merge", 1)
        self.assertEqual(self.conn.execute("SELECT genre_id FROM artist_mb_genres WHERE artist_id = 1").fetchone()[0], 1)
        eid2 = genre_tags.clear_rule(self.conn, 2)
        self.assertIsNone(self.conn.execute("SELECT action FROM genre_rules WHERE genre_id = 2").fetchone())

        merge.undo_edit(self.conn, eid2)
        self.assertEqual(self.conn.execute("SELECT action, target_genre_id FROM genre_rules WHERE genre_id = 2").fetchone(), ("merge", 1))
        merge.undo_edit(self.conn, eid1)
        self.assertEqual(self.conn.execute("SELECT genre_id FROM artist_mb_genres WHERE artist_id = 1").fetchone()[0], 2)

    def test_cross_artist_mbid_does_not_create_play_song_artist_mismatch(self):
        common.start_import_run(self.conn, "listenbrainz")
        # Artist 3 ("Earth, Wind & Fire") has a listen whose MBID matches Black Sabbath's "War Pigs" (song 100)
        sid = common.get_or_create_song(
            self.conn, {}, 3, "War Pigs (Cover)",
            mbid="22222222-0000-0000-0000-000000000100", source="listenbrainz",
        )
        self.assertNotEqual(sid, 100)
        self.assertEqual(self.conn.execute("SELECT artist_id FROM songs WHERE id = ?", (sid,)).fetchone()[0], 3)
        self.assertEqual(
            self.conn.execute("SELECT kind, entity_id FROM import_events WHERE kind = 'mbid_clash'").fetchone(),
            ("mbid_clash", sid),
        )
        # Same for albums
        aid = common.get_or_create_album(
            self.conn, {}, [3], "Paranoid",
            mbid="11111111-0000-0000-0000-000000000010", source="listenbrainz",
        )
        self.assertNotEqual(aid, 10)
        self.assertEqual(self.conn.execute("SELECT artist_id FROM albums WHERE id = ?", (aid,)).fetchone()[0], 3)
        common.finish_import_run(self.conn, {})

    def test_listenbrainz_48h_overlap_and_run_closed_on_error(self):
        latest = int(datetime(2026, 12, 2, 12, 0, 0, tzinfo=timezone.utc).timestamp())
        self.conn.execute(
            "INSERT INTO scrobbles (song_id, artist_id, album_id, played_at, raw_artist_text, raw_track_text, source) "
            "VALUES (100, 1, 10, ?, 'Black Sabbath', 'War Pigs', 'listenbrainz')",
            (datetime.fromtimestamp(latest, tz=timezone.utc).isoformat(),),
        )
        self.conn.commit()

        # Late offline scrobble 3 hours earlier than `latest` should STILL be imported due to 48h overlap!
        late_ts = latest - 3 * 3600
        page = {"payload": {"listens": [
            {"listened_at": latest, "track_metadata": {"artist_name": "Black Sabbath", "track_name": "War Pigs"}},
            {"listened_at": late_ts, "track_metadata": {"artist_name": "Black Sabbath", "track_name": "Iron Man"}},
        ]}}
        with mock.patch.object(lb, "load_env"), mock.patch.object(lb, "require_env", return_value="x"), \
                mock.patch.object(lb, "fetch_page", return_value=page), mock.patch("builtins.print"):
            lb.pull(full=False, resolve_limit=0)

        self.assertEqual(
            self.conn.execute("SELECT count(*) FROM scrobbles WHERE raw_track_text = 'Iron Man'").fetchone()[0],
            1,
        )
        # If fetch_page raises mid-run, finish_import_run still sets finished_at
        with mock.patch.object(lb, "load_env"), mock.patch.object(lb, "require_env", return_value="x"), \
                mock.patch.object(lb, "fetch_page", side_effect=RuntimeError("boom")), mock.patch("builtins.print"):
            with self.assertRaises(RuntimeError):
                lb.pull(full=False, resolve_limit=0)
        row = self.conn.execute("SELECT finished_at, summary_json FROM import_runs ORDER BY id DESC LIMIT 1").fetchone()
        self.assertIsNotNone(row[0])
        self.assertIn("boom", json.loads(row[1]).get("error", ""))

    def test_setlistfm_upsert_preserves_setlist_id_for_notes(self):
        sl_id = setlistfm_pull.upsert_setlist(self.conn, "sfm-1", 1, None, "2025-07-05", "Back to the Beginning", "Black Sabbath")
        self.conn.execute("INSERT INTO notes (entity_type, entity_id, body_markdown) VALUES ('setlist', ?, 'Epic night')", (sl_id,))
        self.conn.commit()
        sl_id2 = setlistfm_pull.upsert_setlist(self.conn, "sfm-1", 1, None, "2025-07-05", "Back to the Beginning (Final)", "Black Sabbath")
        self.assertEqual(sl_id2, sl_id)
        self.assertEqual(integrity.counts(self.conn, hard_only=True)["notes_missing_entity"], 0)

    def test_discogs_api_preserves_comma_in_artist_name_and_vinyl_pressing_year(self):
        fake_inst = [{
            "id": 999999,
            "date_added": "2026-11-01T10:00:00-07:00",
            "rating": 5,
            "notes": [],
            "basic_information": {
                "artists": [{"name": "Earth, Wind & Fire"}],
                "title": "All 'N All",
                "labels": [{"name": "CBS", "catno": "86051"}],
                "formats": [{"name": "Vinyl", "qty": "1", "descriptions": ["LP", "Album", "Reissue"]}],
                "year": 2018,
            },
        }]
        import discogs_api
        with mock.patch.object(discogs_api, "identity", return_value="mike"), \
                mock.patch.object(discogs_api, "collection_fields", return_value={}), \
                mock.patch.object(discogs_api, "collection_instances", return_value=fake_inst), \
                mock.patch("builtins.print"):
            discogs_import.import_api(dry_run=False)

        self.assertIsNone(self.conn.execute("SELECT id FROM artists WHERE name = 'Earth'").fetchone())
        rows = vinyl_api.holdings(self.conn)
        ewf = next(r for r in rows if r["discogsReleaseId"] == 999999)
        self.assertEqual(ewf["artist"]["name"], "Earth, Wind & Fire")
        self.assertEqual(ewf["pressingYear"], 2018)

    def test_artist_lookup_does_not_requeue_cached_browse(self):
        self.conn.execute(
            "INSERT INTO mb_cache (key, payload_json, fetched_at) VALUES (?, '[]', datetime('now'))",
            ("browse:release-groups:5182c1d9-c7d2-4dad-afa0-ccfeada921a8",),
        )
        self.conn.commit()
        keys = [k for k, _ in artist_lookup.todo(self.conn, 1)]
        self.assertNotIn("browse:release-groups:5182c1d9-c7d2-4dad-afa0-ccfeada921a8", keys)

    def test_explore_validate_comments_and_schema_includes_views(self):
        self.assertIsNone(explore_server.validate("SELECT 1 -- a; comment"))
        self.assertIsNone(explore_server.validate("/* leading; comment */ SELECT 1;"))
        self.assertIsNotNone(explore_server.validate("SELECT 1; SELECT 2"))
        schema = explore_server.get_schema()
        self.assertIn("artist_genres", schema)
        self.assertTrue(schema["artist_genres"]["is_view"])

    def test_suggestion_undo_preserves_prior_hand_rejected_suggestions(self):
        s_hand = self.conn.execute(
            "INSERT INTO suggestions (entity_type, entity_id, mbid, label, confidence, tier, source, status) "
            "VALUES ('album', 11, 'aaaaaaaa-0000-0000-0000-000000000098', 'Wrong', 50, 'low', 'mb-search', 'rejected')"
        ).lastrowid
        s_acc = self.conn.execute(
            "INSERT INTO suggestions (entity_type, entity_id, mbid, label, confidence, tier, source, status) "
            "VALUES ('album', 11, 'aaaaaaaa-0000-0000-0000-000000000099', 'Right', 95, 'high', 'mb-search', 'pending')"
        ).lastrowid
        s_sib = self.conn.execute(
            "INSERT INTO suggestions (entity_type, entity_id, mbid, label, confidence, tier, source, status) "
            "VALUES ('album', 11, 'aaaaaaaa-0000-0000-0000-000000000097', 'Other', 70, 'medium', 'mb-search', 'pending')"
        ).lastrowid
        self.conn.commit()

        out = general.decide_suggestion(Req({}, {"id": s_acc, "action": "accept"}))
        general.undo(Req({}, {"kind": "edit", "id": out["editId"]}))
        statuses = dict(self.conn.execute("SELECT id, status FROM suggestions WHERE entity_id = 11").fetchall())
        self.assertEqual(statuses[s_hand], "rejected")
        self.assertEqual(statuses[s_acc], "pending")
        self.assertEqual(statuses[s_sib], "pending")


if __name__ == "__main__":
    unittest.main()
