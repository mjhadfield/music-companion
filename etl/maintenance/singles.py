"""
Singles filed as albums. Last.fm / Spotify treat a single as its own release, so a lead single
("Heretic", "The Chant", "Amazonia") turns into an album beside the studio album it came from --
its plays filed there, sometimes its own copy of the song. This finds them from your own data
(MusicBrainz release types are only extra evidence, when already cached):

  an album S is a single from album L (same artist) when every track of S -- the songs filed
  under it and the songs played from it -- is also on L (same title once edition words are set
  aside, and the same version tags, so a remix single never matches the original), S is small
  (<= MAX_TRACKS), and its title is one of those tracks (the lead single -- without that, a small
  "album" is usually a real album or compilation you've only played a song or two from). L is the
  bigger release, not a compilation or live album.

"On L" means a song filed under L, or a line of L's tracklist (your pressing's Discogs tracklist,
or the MusicBrainz one in album_tracklists) -- a single's song is often filed only under the single
(Ghost's Hunter's Moon), so L's own songs alone can't see it. Or MusicBrainz says so: its recording
search (mbcache.recording_release_groups, cached -- only read here, the "single-lookups" sweep and
the workbench's artist lookup fetch it) lists the release groups a recording of that title is on,
bonus tracks of one edition included (Sabaton's In the Army Now is on Carolus Rex). Tracklist-only
and MusicBrainz-only evidence is always Review.

Two kinds of item:
  fold     every track of S is on L. Folding (batch action "foldSingle"): S's own songs merge into
           their twins on L (or, on L's tracklist with no twin, simply move with it), then S merges
           into L -- plays move, the single's title and editions are aliased to L so future imports
           land there.
  tracks   the title track is on L but S has others that aren't (B-sides, a stray play): S stays a
           single; batch action "moveSingleTracks" moves only the tracks L has -- their plays, and
           their songs (merged into L's twins first). Future plays from the single still arrive on
           the single (an album alias can't pick tracks), so it can come back here. Always Review.
Journaled like any merge; undo puts it all back. High tier (arrives ticked) only for a fold with
nothing against it: no vinyl copy of the single, MusicBrainz doesn't call it an Album, no version
tags or edition words (remaster, deluxe, soundtrack...) in the single's title, every track a song on L.
"""
import json
import re
from collections import defaultdict

from common import artist_mbid_sets
from titles import base_key, split_title, track_key, variant_tags

MAX_TRACKS = 6
EDITION_WORDS = re.compile(r"\b(remaster(ed)?|deluxe|edition|anniversary|soundtrack|motion picture|expanded)\b", re.I)
COMPILATION_RE = re.compile(r"\b(greatest hits|best of|the very best|the collection|collection|anthology|essential|definitive|"
                            r"ultimate|gold|singles|hits|retrospective|rarities)\b", re.I)


def _in(ids) -> str:
    return ",".join("?" * len(ids))


def _track(title: str) -> tuple[str, frozenset]:
    """What makes two song rows one track here: the title without edition words, and its version tags."""
    return track_key(title) or base_key(title), frozenset(variant_tags(title))


RECORDING_RGS = "search:recording-rgs:"   # + artist mbid + ":" + lowercased title (mbcache.recording_release_groups_key)


def _chunks(items: list, size: int = 800):
    for i in range(0, len(items), size):
        yield items[i : i + size]


def _recording_rgs(c, artist_mbids: set[str]) -> dict[tuple[str, str], list[dict]]:
    """(artist mbid, lowercased title) -> the release groups MusicBrainz has that recording on, for
    whatever is cached."""
    if not artist_mbids:
        return {}
    out = {}
    queries = (
        [(f"{RECORDING_RGS}{m}:*",) for m in sorted(artist_mbids)]
        if len(artist_mbids) <= 20
        else [(RECORDING_RGS + "*",)]
    )
    for params in queries:
        for key, payload in c.execute("SELECT key, payload_json FROM mb_cache WHERE key GLOB ?", params):
            mbid, _, title = key[len(RECORDING_RGS):].partition(":")
            if mbid in artist_mbids:
                try:
                    out[(mbid, title)] = json.loads(payload) or []
                except ValueError:
                    continue
    return out


def _mb_types(
    c,
    *,
    album_mbids: set[str] | None = None,
    artist_mbids: set[str] | None = None,
) -> dict[str, tuple[str | None, list]]:
    """release-group mbid -> (primaryType, secondaryTypes), from whatever MusicBrainz data is cached."""
    out = {}

    def ingest(payload: str) -> None:
        try:
            data = json.loads(payload)
        except ValueError:
            return
        for rg in data if isinstance(data, list) else [data] if isinstance(data, dict) else []:
            if rg and rg.get("mbid"):
                out[rg["mbid"]] = (rg.get("primaryType"), rg.get("secondaryTypes") or [])

    if album_mbids is not None or artist_mbids is not None:
        for prefix, ids in (("browse:release-groups:", sorted(artist_mbids or ())), ("lookup:release-group:", sorted(album_mbids or ()))):
            for chunk in _chunks([f"{prefix}{m}" for m in ids]):
                for _k, payload in c.execute(f"SELECT key, payload_json FROM mb_cache WHERE key IN ({_in(chunk)})", chunk):
                    ingest(payload)
        return out

    for prefix in ("browse:release-groups:*", "lookup:release-group:*"):
        for _k, payload in c.execute("SELECT key, payload_json FROM mb_cache WHERE key GLOB ?", (prefix,)):
            ingest(payload)
    return out


def find_singles(c, artist_ids: list[int] | None = None, album_ids: list[int] | None = None) -> list[dict]:
    """Every single-filed-as-album, most played first. Restrict to some artists or albums."""
    where, args = "", []
    if artist_ids is not None:
        if not artist_ids:
            return []
        where, args = f"WHERE al.artist_id IN ({_in(artist_ids)})", list(artist_ids)
    albums = {r[0]: {"albumId": r[0], "artistId": r[1], "title": r[2], "mbid": r[3], "year": r[4]} for r in c.execute(
        f"SELECT al.id, al.artist_id, al.title, al.mbid, al.year FROM albums al {where}", args)}
    if not albums:
        return []
    artists = sorted({a["artistId"] for a in albums.values()})
    credited = defaultdict(set)                                        # album -> artists it credits
    for album_id, artist_id in c.execute(f"SELECT album_id, artist_id FROM album_artists WHERE artist_id IN ({_in(artists)})", artists):
        credited[album_id].add(artist_id)
    filed = defaultdict(list)                                          # album -> [(song id, title)] filed under it
    holds = defaultdict(lambda: defaultdict(set))                      # artist -> track -> albums it's filed on
    for sid, artist_id, album_id, title in c.execute(
            f"SELECT id, artist_id, album_id, title FROM songs WHERE artist_id IN ({_in(artists)}) AND album_id IS NOT NULL", artists):
        filed[album_id].append((sid, title))
        holds[artist_id][_track(title)].add(album_id)
    played = defaultdict(dict)                                         # album -> {song id: plays from it}
    titles = {}
    for album_id, sid, title, home, n in c.execute(
            f"""SELECT sc.album_id, s.id, s.title, s.album_id, count(*) FROM scrobbles sc JOIN songs s ON s.id = sc.song_id
                WHERE s.artist_id IN ({_in(artists)}) AND sc.album_id IS NOT NULL GROUP BY 1, 2""", artists):
        played[album_id][sid] = n
        titles[sid] = (title, home)
    listed = defaultdict(set)                                          # album -> tracks on its tracklist(s)
    for album_id, title in c.execute(
            f"SELECT t.album_id, t.title FROM album_tracklists t JOIN albums al ON al.id = t.album_id WHERE al.artist_id IN ({_in(artists)})", artists):
        listed[album_id].add(_track(title))
    for album_id, tracklist in c.execute(
            f"SELECT h.album_id, d.tracklist FROM vinyl_details d JOIN vinyl_holdings h ON h.id = d.holding_id "
            f"JOIN albums al ON al.id = h.album_id WHERE al.artist_id IN ({_in(artists)})", artists):
        try:
            lines = json.loads(tracklist or "[]")
        except ValueError:
            continue
        for x in lines if isinstance(lines, list) else []:
            if isinstance(x, dict) and (x.get("title") or "").strip() and x.get("type", "track") == "track":
                listed[album_id].add(_track(x["title"]))
    for album_id, keys in listed.items():
        for k in keys:
            if album_id in albums:
                holds[albums[album_id]["artistId"]][k].add(album_id)
    # MusicBrainz's word for it (cached recording searches): release group -> this artist's albums
    mbids_of = artist_mbid_sets(c, artists)
    all_artist_mbids = set().union(*mbids_of.values()) if mbids_of else set()
    rec_rgs = _recording_rgs(c, all_artist_mbids)
    album_mbids = sorted({a["mbid"] for a in albums.values() if a["mbid"]})
    resolved = {}
    if rec_rgs and album_mbids:
        if artist_ids is not None:
            for chunk in _chunks([f"resolve:release-group:{m}" for m in album_mbids]):
                for k, p in c.execute(f"SELECT key, payload_json FROM mb_cache WHERE key IN ({_in(chunk)})", chunk):
                    resolved[k.split(":", 2)[2]] = json.loads(p)
        else:
            for k, p in c.execute("SELECT key, payload_json FROM mb_cache WHERE key GLOB 'resolve:release-group:*'"):
                resolved[k.split(":", 2)[2]] = json.loads(p)
    rg_albums = defaultdict(set)
    for a in albums.values():
        if a["mbid"]:
            rg_albums[resolved.get(a["mbid"]) if isinstance(resolved.get(a["mbid"]), str) else a["mbid"]].add(a["albumId"])
    mb_on = defaultdict(set)                                           # (artist, track) -> albums MusicBrainz has it on

    def musicbrainz_homes(artist: int, title: str, k) -> None:
        if (artist, k) in mb_on:
            return
        found = set()
        for m in mbids_of.get(artist, ()):
            for rg in rec_rgs.get((m, title.strip().lower()), []):
                found |= {a for a in rg_albums.get(rg.get("mbid"), ()) if albums[a]["artistId"] == artist}
        mb_on[(artist, k)] = found
        holds[artist][k] |= found

    if artist_ids is not None:
        vinyl = {}
        for chunk in _chunks(list(albums)):
            for aid, n in c.execute(f"SELECT album_id, count(*) FROM vinyl_holdings WHERE album_id IN ({_in(chunk)}) GROUP BY album_id", chunk):
                vinyl[aid] = n
        scoped_mbids = {a["mbid"] for a in albums.values() if a["mbid"]} | {v for v in resolved.values() if isinstance(v, str)}
        mb = _mb_types(c, album_mbids=scoped_mbids, artist_mbids=all_artist_mbids)
    else:
        vinyl = dict(c.execute("SELECT album_id, count(*) FROM vinyl_holdings GROUP BY album_id").fetchall())
        mb = _mb_types(c)
    sizes = {a: max(len(filed.get(a, [])), len(listed.get(a, ()))) for a in set(filed) | set(listed)}
    dismissed = {(a, b) for a, b in c.execute("SELECT entity_id_a, entity_id_b FROM duplicate_dismissals WHERE entity_type = 'album'")}

    def unsuitable(album: dict) -> str | None:
        """Why an album can't be the studio album a single came from."""
        tags = split_title(album["title"])[1]
        types = mb.get(album["mbid"] or "", (None, []))
        if "live" in tags or "Live" in types[1]:
            return "live"
        if COMPILATION_RE.search(album["title"] or "") or "Compilation" in types[1]:
            return "compilation"
        return None

    out = []
    for s in albums.values():
        if album_ids is not None and s["albumId"] not in album_ids:
            continue
        artist = s["artistId"]
        own = filed.get(s["albumId"], [])
        tracks = {}                                                    # track -> {title, songId, filedHere, plays}
        for sid, title in own:
            t = tracks.setdefault(_track(title), {"title": title, "songIds": [], "ownIds": [], "plays": 0, "filedHere": True})
            t["songIds"].append(sid)
            t["ownIds"].append(sid)                                    # filed under the single: these merge into the twin
        for sid, n in played.get(s["albumId"], {}).items():
            title, home = titles[sid]
            t = tracks.setdefault(_track(title), {"title": title, "songIds": [], "ownIds": [], "plays": 0, "filedHere": home == s["albumId"]})
            t["plays"] += n
            if sid not in t["songIds"]:
                t["songIds"].append(sid)
        if not tracks or len(tracks) > MAX_TRACKS:
            continue
        key = _track(s["title"])[0]                                    # same normalising as the tracks (apostrophe-blind)
        lead = [k for k in tracks if k[0] == key]                      # the title track(s) --
        lead = [k for k in lead if not k[1]] or lead                   # the plain one when there is one, not its remixes (Pendulum's Halo)
        if not lead:
            continue
        for k, t in tracks.items():
            musicbrainz_homes(artist, t["title"], k)
        holders = lambda k: {a for a in holds[artist].get(k, set())  # noqa: E731
                             if a != s["albumId"] and artist in credited.get(a, set()) and a in albums}
        # albums (of this artist, other than S) that have the title track -- a fold needs every track there too
        homes = None
        for k in lead:
            homes = holders(k) if homes is None else homes & holders(k)
        homes = [a for a in homes or () if sizes.get(a, 0) > len(tracks) and not unsuitable(albums[a])
                 and (min(a, s["albumId"]), max(a, s["albumId"])) not in dismissed]
        if not homes:
            continue
        covers = {a: {k for k in tracks if a in holders(k)} for a in homes}
        target = albums[sorted(homes, key=lambda a: (-len(covers[a]), not albums[a]["mbid"], -sizes.get(a, 0), albums[a]["year"] or 9999, a))[0]]
        on_target = covers[target["albumId"]]
        kind = "fold" if len(on_target) == len(tracks) else "tracks"
        target_songs = {}
        for sid, title in filed.get(target["albumId"], []):
            target_songs.setdefault(_track(title), (sid, title))
        rows = []
        for k, t in tracks.items():
            twin = target_songs.get(k)
            via = None if k not in on_target else "song" if twin else "tracklist" if k in listed.get(target["albumId"], ()) else "musicbrainz"
            rows.append({"title": t["title"], "plays": t["plays"], "songIds": t["songIds"], "ownIds": t["ownIds"], "filedHere": bool(t["ownIds"]),
                         "twin": {"songId": twin[0], "title": twin[1]} if twin else None, "onTarget": via is not None, "via": via})
        mb_type = mb.get(s["mbid"] or "", (None, []))
        reasons = []
        if kind == "tracks":
            stay = [r["title"] for r in rows if not r["onTarget"]]
            reasons.append(f"{'/'.join(stay[:3])}{'…' if len(stay) > 3 else ''} {'is' if len(stay) == 1 else 'are'}n't on {target['title']} "
                           f"(B-sides?) -- {'it stays' if len(stay) == 1 else 'they stay'} on the single; only the tracks {target['title']} has move")
        if any(r["via"] == "tracklist" for r in rows):
            reasons.append(f"{target['title']}'s tracklist lists {'it' if len(on_target) == 1 else 'them'}, but no song is filed there yet -- the single's song moves there")
        if any(r["via"] == "musicbrainz" for r in rows):
            n = sum(r["via"] == "musicbrainz" for r in rows)
            reasons.append(f"MusicBrainz lists {'it' if n == 1 else 'them'} on {target['title']} (on at least one edition, maybe as a bonus track), "
                           f"but no song of {'it' if n == 1 else 'them'} is filed there yet -- the single's song moves there")
        if vinyl.get(s["albumId"]):
            reasons.append(f"you own {vinyl[s['albumId']]} copy of it on vinyl -- a real single in your collection")
        if mb_type[0] == "Album":
            reasons.append("MusicBrainz calls it an Album")
        if variant_tags(s["title"]):
            reasons.append(f"its title says {'/'.join(sorted(variant_tags(s['title'])))}")
        if EDITION_WORDS.search(s["title"] or ""):
            reasons.append("its title reads like an edition of an album (remaster / deluxe / soundtrack...)")
        moving = [r for r in rows if r["onTarget"]]
        out.append({"key": f"sg:{s['albumId']}", "kind": kind, "singleId": s["albumId"], "title": s["title"], "mbid": s["mbid"], "year": s["year"],
                    "artistId": artist, "target": {"albumId": target["albumId"], "title": target["title"], "mbid": target["mbid"],
                                                    "year": target["year"], "songs": sizes.get(target["albumId"], 0)},
                    "tracks": sorted(rows, key=lambda r: (not r["onTarget"], -r["plays"])), "plays": sum(r["plays"] for r in rows),
                    "movingPlays": sum(r["plays"] for r in moving),
                    "songsToMerge": sum(1 for r in moving if r["filedHere"] and r["twin"]), "titleTrack": True,
                    "mbType": mb_type[0], "vinyl": vinyl.get(s["albumId"], 0), "tier": "review" if reasons else "high", "reasons": reasons})
    out.sort(key=lambda x: (x["tier"] != "high", -x["plays"], x["singleId"]))
    return out


def lookup_candidates(c, artist_ids: list[int] | None = None) -> list[dict]:
    """Possible singles whose title track MusicBrainz hasn't been asked about yet (no cached recording
    search under the artist's own MusicBrainz id), most played first -- what the "single-lookups" sweep
    and the workbench's artist lookup fetch, one request each. A possible single: at most MAX_TRACKS
    tracks, one of them its title (the plain version), and MusicBrainz doesn't call it an Album."""
    where, args = "", []
    if artist_ids is not None:
        if not artist_ids:
            return []
        where, args = f"AND al.artist_id IN ({_in(artist_ids)})", list(artist_ids)
    rows = c.execute(f"""
        SELECT al.id, al.title, al.mbid, ar.mbid, (SELECT count(*) FROM scrobbles s WHERE s.album_id = al.id) AS plays
        FROM albums al JOIN artists ar ON ar.id = al.artist_id
        WHERE ar.mbid IS NOT NULL {where}""", args).fetchall()
    if not rows:
        return []
    ids = [r[0] for r in rows]
    tracks = defaultdict(set)
    for album_id, title in c.execute(f"SELECT album_id, title FROM songs WHERE album_id IN ({_in(ids)})", ids):
        tracks[album_id].add(title)
    for album_id, title in c.execute(f"""SELECT DISTINCT sc.album_id, s.title FROM scrobbles sc JOIN songs s ON s.id = sc.song_id
                                        WHERE sc.album_id IN ({_in(ids)})""", ids):
        tracks[album_id].add(title)
    artist_mbids = {r[3] for r in rows if r[3]}
    if artist_ids is not None and len(artist_mbids) <= 20:
        cached = set()
        for m in sorted(artist_mbids):
            cached.update(k for (k,) in c.execute("SELECT key FROM mb_cache WHERE key GLOB ?", (f"{RECORDING_RGS}{m}:*",)))
        mb = _mb_types(c, album_mbids={r[2] for r in rows if r[2]}, artist_mbids=artist_mbids)
    else:
        cached = {k for (k,) in c.execute("SELECT key FROM mb_cache WHERE key GLOB ?", (RECORDING_RGS + "*",))}
        mb = _mb_types(c)
    out = []
    for aid, title, mbid, artist_mbid, plays in rows:
        mine = tracks.get(aid, set())
        if not mine or len({_track(t) for t in mine}) > MAX_TRACKS or mb.get(mbid or "", (None, []))[0] == "Album":
            continue
        key = _track(title)[0]
        lead = sorted(t for t in mine if _track(t) == (key, frozenset()))
        if not lead:
            continue
        if f"{RECORDING_RGS}{artist_mbid}:{lead[0].strip().lower()}" in cached:
            continue
        out.append({"albumId": aid, "title": lead[0], "artistMbid": artist_mbid, "plays": plays})
    out.sort(key=lambda x: (-x["plays"], x["albumId"]))
    return out
