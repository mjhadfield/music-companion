"""ListenBrainz scrobble puller (etl/listenbrainz_pull.py): primary-artist extraction, Last.fm seam
deduplication, alias_overrides inheritance, heuristic mbid_mapping safety (no album hijacking,
variant-safe recording MBIDs), duration_ms backfill, and staging_listenbrainz_rows evidence.
Throwaway database, zero network calls."""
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

import common  # noqa: E402
import listenbrainz_pull as lb  # noqa: E402
from api import imports as imports_api  # noqa: E402
from api.core import Req  # noqa: E402
from migrations import migrate  # noqa: E402

ART_SABBATH = "5182c1d9-c7d2-4dad-afa0-ccfeada921a8"
ART_QOTSA = "7dc8f5bd-9d0b-4087-9f73-dc164950bbd8"
ART_FIR = "e56ab1ae-1cfa-4d0e-b33b-af31bff677c7"
ART_OTHER = "aaaaaaaa-1111-2222-3333-444444444444"
RG_DEHUMANIZER = "0db80cc3-becc-3ee7-8abe-de42d368ca54"
RG_MOR = "e51e9779-2edc-3b39-959c-299fdb5ed940"
RG_LULLABIES = "5967a9ad-a0d5-34f7-bd53-f5d4bad80a67"
REL_MOR = "65251ffb-e363-404e-bc54-f11cc0fe4a04"
REL_LULLABIES_DLX = "14c91880-a7d3-3b96-be0b-0e378fe9767e"
REC_I = "daf1ca36-56be-430a-bb91-27e7c906d140"
REC_SISTER = "778f9f94-269c-46f7-9458-6668d658047a"


def make_listen(ts: int, artist: str, track: str, album: str = "", *,
                artist_names: list[str] | None = None, duration_ms: int | None = 200000,
                mapping: dict | None = None, extra_ai: dict | None = None) -> dict:
    ai = {"music_service": "spotify.com", "submission_client": "listenbrainz"}
    if artist_names is not None:
        ai["artist_names"] = artist_names
    if duration_ms is not None:
        ai["duration_ms"] = duration_ms
    if extra_ai:
        ai.update(extra_ai)
    tm: dict = {"artist_name": artist, "track_name": track, "additional_info": ai}
    if album:
        tm["release_name"] = album
    if mapping:
        tm["mbid_mapping"] = mapping
    return {"listened_at": ts, "track_metadata": tm}


class ListenBrainzPullTests(unittest.TestCase):
    def setUp(self):
        if common.DB_PATH.exists():
            common.DB_PATH.unlink()
        conn = sqlite3.connect(common.DB_PATH)
        conn.executescript((HERE.parent.parent.parent / "schema.sql").read_text())
        migrate(conn)
        conn.executescript(f"""
            INSERT INTO artists (id, name, mbid) VALUES
                (1, 'Black Sabbath', '{ART_SABBATH}'),
                (2, 'Queens of the Stone Age', '{ART_QOTSA}'),
                (3, 'Falling in Reverse', '{ART_FIR}');
            INSERT INTO albums (id, artist_id, title, mbid) VALUES
                (10, 1, 'Dehumanizer', '{RG_DEHUMANIZER}'),
                (11, 1, 'Master Of Reality', '{RG_MOR}'),
                (20, 2, 'Lullabies to Paralyze', '{RG_LULLABIES}');
            INSERT INTO songs (id, artist_id, album_id, title, mbid) VALUES
                (100, 1, 10, 'I - 2011 Remaster', NULL),
                (200, 2, 20, 'Little Sister', NULL);
            INSERT INTO alias_overrides (source, source_key, canonical_type, canonical_id) VALUES
                ('lastfm', '2:lullabies to paralyze (old alias)', 'album', 20),
                ('lastfm', '2:little sister - old edit', 'song', 200);
        """)
        conn.commit()
        conn.close()
        self.conn = common.connect()

    def tearDown(self):
        self.conn.close()

    def _run_ingest(self, listens: list[dict]) -> dict:
        run_id = common.start_import_run(self.conn, "listenbrainz")
        res = lb.ingest_listens(
            self.conn, listens, run_id=run_id, budget={"left": 0},
            artist_cache={}, album_cache={}, song_cache={},
            has_staging=True, has_length=True,
        )
        common.finish_import_run(self.conn, res)
        return res

    def test_seam_dedupe_skips_overlapping_lastfm_play_but_keeps_repeat(self):
        # Last.fm logged start time 07:16:46; Spotify->ListenBrainz logs end time 07:19:47 (+181s)
        t0 = int(datetime(2026, 12, 1, 7, 16, 46, tzinfo=timezone.utc).timestamp())
        self.conn.execute(
            "INSERT INTO scrobbles (song_id, artist_id, album_id, played_at, raw_artist_text, raw_track_text, raw_album_text, source) "
            "VALUES (200, 2, 20, ?, 'Queens of the Stone Age', 'Little Sister', 'Lullabies to Paralyze', 'lastfm')",
            (datetime.fromtimestamp(t0, tz=timezone.utc).isoformat(),),
        )
        self.conn.commit()

        same_play = make_listen(t0 + 181, "Queens of the Stone Age", "Little Sister", "Lullabies to Paralyze", duration_ms=181000)
        repeat_play = make_listen(t0 + 362, "Queens of the Stone Age", "Little Sister", "Lullabies to Paralyze", duration_ms=181000)
        res = self._run_ingest([repeat_play, same_play])

        self.assertEqual(res["imported"], 1)
        self.assertEqual(res["duplicates"], 1)
        # Re-running the same ListenBrainz play is also skipped
        res2 = self._run_ingest([repeat_play])
        self.assertEqual(res2["imported"], 0)
        self.assertEqual(res2["duplicates"], 1)

    def test_multi_artist_uses_primary_artist_and_inherits_lastfm_overrides(self):
        ts = int(datetime(2026, 12, 1, 10, 0, 0, tzinfo=timezone.utc).timestamp())
        collab = make_listen(
            ts, "Falling In Reverse, Corey Taylor, Serj Tankian", "Joseph", "Joseph",
            artist_names=["Falling In Reverse", "Corey Taylor", "Serj Tankian"],
            mapping={"artist_mbids": [ART_FIR, ART_OTHER]},
        )
        aliased = make_listen(
            ts + 300, "Queens of the Stone Age", "Little Sister - Old Edit", "Lullabies to Paralyze (Old Alias)",
            artist_names=["Queens of the Stone Age"], duration_ms=174026,
        )
        res = self._run_ingest([collab, aliased])
        self.assertEqual(res["imported"], 2)
        # Collaboration landed on existing Falling in Reverse (id 3), not a new joined artist
        self.assertEqual(self.conn.execute("SELECT count(*) FROM artists").fetchone()[0], 3)
        # Historical Last.fm album & song alias_overrides routed the ListenBrainz play cleanly
        sc = self.conn.execute("SELECT album_id, song_id, source FROM scrobbles WHERE raw_track_text = 'Little Sister - Old Edit'").fetchone()
        self.assertEqual(sc, (20, 200, "listenbrainz"))
        # Exact duration_ms backfilled songs.length_ms with length_source='listenbrainz'
        self.assertEqual(self.conn.execute("SELECT length_ms, length_source FROM songs WHERE id = 200").fetchone(), (174026, "listenbrainz"))

    def test_heuristic_mbid_mapping_never_hijacks_existing_or_mismatched_album(self):
        # Cache MusicBrainz parent metadata for REL_MOR (Master Of Reality) and REL_LULLABIES_DLX (Lullabies to Paralyze)
        self.conn.executemany(
            "INSERT INTO mb_cache (key, payload_json, fetched_at) VALUES (?, ?, datetime('now'))",
            [
                (common.RESOLVE_KEY.format(REL_MOR), json.dumps(RG_MOR)),
                (common.RELEASE_PARENT_KEY.format(REL_MOR), json.dumps({"title": "Master Of Reality", "artistMbids": [ART_SABBATH]})),
                (common.RESOLVE_KEY.format(REL_LULLABIES_DLX), json.dumps(RG_LULLABIES)),
                (common.RELEASE_PARENT_KEY.format(REL_LULLABIES_DLX), json.dumps({"title": "Lullabies to Paralyze", "artistMbids": [ART_QOTSA]})),
            ],
        )
        self.conn.commit()
        ts = int(datetime(2026, 12, 1, 11, 0, 0, tzinfo=timezone.utc).timestamp())
        # 1) Existing album Dehumanizer mis-mapped by LB to Master Of Reality -> stays on Dehumanizer (10)
        dehumanizer = make_listen(
            ts, "Black Sabbath", "I - 2011 Remaster", "Dehumanizer",
            mapping={"artist_mbids": [ART_SABBATH], "release_mbid": REL_MOR, "release_group_mbid": RG_MOR,
                     "recording_mbid": REC_I, "recording_name": "I"},
        )
        # 2) New compilation "Gold" mis-mapped by LB to Master Of Reality -> NOT linked to Master Of Reality (11)
        compilation = make_listen(
            ts + 300, "Black Sabbath", "Sweet Leaf", "Gold",
            mapping={"artist_mbids": [ART_SABBATH], "release_mbid": REL_MOR, "release_group_mbid": RG_MOR},
        )
        # 3) New edition "Lullabies To Paralyze (Deluxe Edition)" matching base title -> links cleanly to album 20!
        deluxe = make_listen(
            ts + 600, "Queens of the Stone Age", "Little Sister", "Lullabies To Paralyze (Deluxe Edition)",
            mapping={"artist_mbids": [ART_QOTSA], "release_mbid": REL_LULLABIES_DLX, "release_group_mbid": RG_LULLABIES,
                     "recording_mbid": REC_SISTER, "recording_name": "Little Sister"},
        )
        # 4) Live track mapped to studio recording -> recording MBID rejected so it stays separate from studio song
        live_track = make_listen(
            ts + 900, "Queens of the Stone Age", "Little Sister (Live)", "Lullabies to Paralyze",
            mapping={"artist_mbids": [ART_QOTSA], "recording_mbid": REC_SISTER, "recording_name": "Little Sister"},
        )
        self._run_ingest([dehumanizer, compilation, deluxe, live_track])

        self.assertEqual(self.conn.execute("SELECT album_id FROM scrobbles WHERE raw_album_text = 'Dehumanizer'").fetchone()[0], 10)
        gold_album_id = self.conn.execute("SELECT album_id FROM scrobbles WHERE raw_album_text = 'Gold'").fetchone()[0]
        self.assertNotEqual(gold_album_id, 11)
        self.assertEqual(self.conn.execute("SELECT album_id FROM scrobbles WHERE raw_album_text = 'Lullabies To Paralyze (Deluxe Edition)'").fetchone()[0], 20)
        self.assertEqual(self.conn.execute("SELECT mbid FROM songs WHERE id = 200").fetchone()[0], REC_SISTER)
        live_song = self.conn.execute("SELECT id, mbid FROM songs WHERE title = 'Little Sister (Live)'").fetchone()
        self.assertIsNotNone(live_song)
        self.assertNotEqual(live_song[0], 200)
        self.assertIsNone(live_song[1])

    def test_artist_id_evidence_reads_staging_listenbrainz_rows(self):
        ts = int(datetime(2026, 12, 1, 12, 0, 0, tzinfo=timezone.utc).timestamp())
        clash = make_listen(ts, "Black Sabbath", "Paranoid", "Paranoid", mapping={"artist_mbids": [ART_OTHER]})
        self._run_ingest([clash])
        ev_id = self.conn.execute(
            "SELECT id FROM import_events WHERE kind = 'suspect' AND json_extract(detail_json, '$.reason') = 'artist-mbid-differs'"
        ).fetchone()[0]
        with mock.patch.object(imports_api.mbcache, "artist", return_value=None):
            ev = imports_api.artist_id_evidence(Req({"eventId": str(ev_id)}, {}))
        self.assertEqual(ev["playCount"], 1)
        self.assertEqual(ev["plays"][0]["track"], "Paranoid")

    def test_http_error_never_exposes_token(self):
        fake_resp = mock.Mock(status_code=401)
        fake_resp.json.return_value = {"error": "Invalid token"}
        fake_session = mock.Mock()
        fake_session.get.return_value = fake_resp
        with self.assertRaises(RuntimeError) as ctx:
            lb.fetch_page(fake_session, "SUPER_SECRET_LB_TOKEN", "mike")
        self.assertNotIn("SUPER_SECRET_LB_TOKEN", str(ctx.exception))
        self.assertIn("401", str(ctx.exception))

    def test_fetch_page_retries_transient_connection_reset(self):
        import requests as req_lib
        ok_resp = mock.Mock(status_code=200, headers={})
        ok_resp.json.return_value = {"payload": {"listens": []}}
        fake_session = mock.Mock()
        fake_session.get.side_effect = [req_lib.exceptions.ConnectionError("reset"), ok_resp]
        with mock.patch.object(lb.time, "sleep"), mock.patch("builtins.print"):
            out = lb.fetch_page(fake_session, "tok", "mike")
        self.assertEqual(out, {"payload": {"listens": []}})
        self.assertEqual(fake_session.get.call_count, 2)

    def test_resolve_release_sets_mbid_handles_not_found_and_clash(self):
        run_id = common.start_import_run(self.conn, "lastfm")
        self.conn.execute("INSERT INTO albums (id, artist_id, title, mbid) VALUES (30, 1, 'Malina', NULL), (31, 1, 'Dup Album', NULL)")
        ev1 = self.conn.execute(
            "INSERT INTO import_events (run_id, kind, entity_type, entity_id, detail_json) VALUES (?, 'unresolved_release', 'album', 30, ?)",
            (run_id, json.dumps({"release": "rel-malina", "title": "Malina", "why": "not looked up yet"})),
        ).lastrowid
        ev2 = self.conn.execute(
            "INSERT INTO import_events (run_id, kind, entity_type, entity_id, detail_json) VALUES (?, 'unresolved_release', 'album', 31, ?)",
            (run_id, json.dumps({"release": "rel-missing", "title": "Dup Album", "why": "not looked up yet"})),
        ).lastrowid
        ev3 = self.conn.execute(
            "INSERT INTO import_events (run_id, kind, entity_type, entity_id, detail_json) VALUES (?, 'unresolved_release', 'album', 31, ?)",
            (run_id, json.dumps({"release": "rel-clash", "title": "Dup Album", "why": "not looked up yet"})),
        ).lastrowid
        self.conn.commit()

        fake_rgs = {"rel-malina": "rg-malina-new", "rel-missing": None, "rel-clash": RG_DEHUMANIZER}

        def fake_resolve(conn, rel):
            rg = fake_rgs[rel]
            conn.execute("INSERT OR REPLACE INTO mb_cache (key, payload_json, fetched_at) VALUES (?, ?, datetime('now'))",
                         (common.RESOLVE_KEY.format(rel), json.dumps(rg)))
            conn.commit()
            return rg

        with mock.patch.object(imports_api.releases, "resolve", side_effect=fake_resolve):
            r1 = imports_api.resolve_release(Req({}, {"eventId": ev1}))
            r2 = imports_api.resolve_release(Req({}, {"eventId": ev2}))
            r3 = imports_api.resolve_release(Req({}, {"eventId": ev3}))

        self.assertEqual((r1["status"], r1["mbidSet"]), ("resolved", True))
        self.assertEqual(self.conn.execute("SELECT mbid FROM albums WHERE id = 30").fetchone()[0], "rg-malina-new")
        self.assertIsNotNone(self.conn.execute("SELECT reviewed_at FROM import_events WHERE id = ?", (ev1,)).fetchone()[0])

        self.assertEqual(r2["status"], "not_found")
        self.assertEqual(json.loads(self.conn.execute("SELECT detail_json FROM import_events WHERE id = ?", (ev2,)).fetchone()[0])["why"], "not on MusicBrainz")

        self.assertEqual((r3["status"], r3["holderId"]), ("clash", 10))
        self.assertEqual(self.conn.execute("SELECT count(*) FROM import_events WHERE kind = 'mbid_clash' AND entity_id = 31").fetchone()[0], 1)


if __name__ == "__main__":
    unittest.main()
