"""
Background sweeps: batches of MusicBrainz lookups that turn into *suggestions* (or warm the
cache that the Verify tabs compute their flags from). A sweep never edits an entity -- it only
ever writes to `suggestions` and `mb_cache`; a human accepts or rejects each result.

One sweep runs at a time (a second start request is refused), always with a cap, always
cancellable, and every request it makes goes through mbcache -> musicbrainz.py's 1 req/s
throttle, so a sweep of N artists costs at most ~2-4 N seconds the first time and ~0 after.
"""
import json
import re
import threading
from collections import defaultdict

from rapidfuzz import fuzz

import mbcache
from common import artist_mbid_sets, connect as db_connect
from titles import base_key, normalize_artist_name, split_title, track_key

_active_lock = threading.Lock()
_active_job: str | None = None


def name_similarity(a: str, b: str) -> float:
    na, nb = normalize_artist_name(a), normalize_artist_name(b)
    return 100.0 if na == nb else fuzz.ratio(na, nb)


def local_album_titles(conn, artist_id: int, limit: int = 12) -> list[str]:
    """The artist's most-played/owned albums -- what corroborates (or contradicts) an mbid."""
    return [r[0] for r in conn.execute(
        """
        SELECT al.title FROM albums al
        LEFT JOIN (SELECT album_id, count(*) n FROM scrobbles WHERE album_id IS NOT NULL GROUP BY album_id) sc ON sc.album_id = al.id
        LEFT JOIN (SELECT album_id, count(*) n FROM vinyl_holdings GROUP BY album_id) vh ON vh.album_id = al.id
        -- any album they're credited on, not just as primary: "Kiss, Gene Simmons" is Gene's album too
        WHERE al.artist_id = ? OR al.id IN (SELECT album_id FROM album_artists WHERE artist_id = ?)
        ORDER BY coalesce(vh.n, 0) * 50 + coalesce(sc.n, 0) DESC
        LIMIT ?
        """,
        (artist_id, artist_id, limit),
    )]


def album_matches(local_titles: list[str], release_groups: list[dict]) -> list[str]:
    """Which local album titles appear (edition-normalised, fuzzy >= 90) in an MB discography."""
    mb_keys = [base_key(rg["title"] or "") for rg in release_groups or []]
    hits = []
    for title in local_titles:
        k = base_key(title)
        if k and any(k == m or fuzz.ratio(k, m) >= 90 for m in mb_keys):
            hits.append(title)
    return hits


def score_artist_candidate(local_name: str, cand: dict, exact_name_count: int, local_titles: list[str], matched: list[str] | None) -> tuple[float, str]:
    sim = name_similarity(local_name, cand["name"])
    if local_titles and matched is not None:
        ratio = len(matched) / len(local_titles)
        confidence = 0.45 * sim + 0.20 * cand["score"] + 0.35 * ratio * 100
    else:
        ratio = None
        confidence = 0.6 * sim + 0.4 * cand["score"]
    if sim == 100 and ((ratio is not None and ratio >= 0.4) or (ratio is None and exact_name_count == 1 and cand["score"] >= 95)):
        tier = "high"
    elif confidence >= 75 and not (exact_name_count > 1 and not (ratio or 0) > 0):
        tier = "medium"
    else:
        tier = "low"
    return round(confidence, 1), tier


# -- Sweeps ----------------------------------------------------------------------------------

def _artist_suggest(limit: int, log, progress, cancelled) -> None:
    conn = db_connect()
    try:
        targets = conn.execute(
            """
            SELECT ar.id, ar.name, count(sc.id) AS plays
            FROM artists ar JOIN scrobbles sc ON sc.artist_id = ar.id
            WHERE ar.mbid IS NULL
              AND NOT EXISTS (SELECT 1 FROM suggestions s WHERE s.entity_type = 'artist' AND s.entity_id = ar.id AND s.status = 'pending')
              AND NOT EXISTS (SELECT 1 FROM review_marks m WHERE m.entity_type = 'artist' AND m.entity_id = ar.id AND m.mark = 'no-mbid')
            GROUP BY ar.id ORDER BY plays DESC LIMIT ?
            """,
            (limit,),
        ).fetchall()
        taken = dict(conn.execute("SELECT mbid, name FROM artists WHERE mbid IS NOT NULL").fetchall())
        rejected = {(r[0], r[1]) for r in conn.execute("SELECT entity_id, mbid FROM suggestions WHERE entity_type = 'artist' AND status = 'rejected'")}
    finally:
        conn.close()

    log(f"Looking up {len(targets)} artist(s) with no MusicBrainz id, most-played first.")
    made = 0
    for i, (artist_id, name, plays) in enumerate(targets):
        if cancelled():
            log("Cancelled.")
            break
        progress(i, len(targets))
        try:
            cands = [c for c in (mbcache.search_artists(name, 5) or []) if c.get("mbid") and c["score"] >= 60]
        except Exception as exc:  # one failed lookup shouldn't end the sweep
            log(f"  ! {name}: {exc}")
            continue
        cands = [c for c in cands if (artist_id, c["mbid"]) not in rejected]
        if not cands:
            log(f"  - {name}: no plausible candidates")
            continue
        exact = sum(1 for c in cands if name_similarity(name, c["name"]) == 100)
        conn = db_connect()
        try:
            titles = local_album_titles(conn, artist_id)
        finally:
            conn.close()

        scored = []
        # Discography corroboration costs 1-3 extra requests per candidate, so only for the
        # two best name matches.
        for c in sorted(cands, key=lambda c: (-name_similarity(name, c["name"]), -c["score"]))[:2]:
            matched = None
            if titles and name_similarity(name, c["name"]) >= 85:
                try:
                    matched = album_matches(titles, mbcache.artist_release_groups(c["mbid"]))
                except Exception as exc:
                    log(f"  ! {name}: discography lookup failed ({exc})")
            confidence, tier = score_artist_candidate(name, c, exact, titles, matched)
            evidence = {
                "mbName": c["name"], "disambiguation": c.get("disambiguation"), "type": c.get("type"),
                "country": c.get("country"), "beginDate": c.get("beginDate"), "mbScore": c["score"],
                "nameSimilarity": name_similarity(name, c["name"]), "sameNameCandidates": exact,
                "albumsChecked": len(titles) if matched is not None else 0,
                "albumsMatched": matched or [],
                "alreadyLinkedTo": taken.get(c["mbid"]),
            }
            scored.append((confidence, tier, c, evidence))

        conn = db_connect()
        try:
            for confidence, tier, c, evidence in scored:
                label = c["name"] + (f" ({c['disambiguation']})" if c.get("disambiguation") else "")
                conn.execute(
                    """
                    INSERT INTO suggestions (entity_type, entity_id, mbid, label, confidence, tier, source, evidence_json)
                    VALUES ('artist', ?, ?, ?, ?, ?, 'mb-search', ?)
                    ON CONFLICT (entity_type, entity_id, mbid) DO UPDATE SET
                        confidence = excluded.confidence, tier = excluded.tier, evidence_json = excluded.evidence_json, label = excluded.label
                    WHERE suggestions.status = 'pending'
                    """,
                    (artist_id, c["mbid"], label, confidence, tier, json.dumps(evidence)),
                )
            conn.commit()
        finally:
            conn.close()
        made += 1
        best = max(scored, key=lambda s: s[0])
        log(f"  + {name} ({plays} plays): best guess {best[2]['name']} — {best[1]} ({best[0]})")
    progress(len(targets), len(targets))
    log(f"Done — suggestions for {made} artist(s). MusicBrainz requests made: {mbcache.stats['misses']} (session total).")


def _artist_verify(limit: int, log, progress, cancelled) -> None:
    """Warms the cache the Verify tab reads (artist lookup + discography) for the most-played
    artists that have an mbid but haven't been checked or marked as fine yet."""
    conn = db_connect()
    try:
        targets = conn.execute(
            """
            SELECT ar.id, ar.name, ar.mbid, count(sc.id) AS plays
            FROM artists ar LEFT JOIN scrobbles sc ON sc.artist_id = ar.id
            WHERE ar.mbid IS NOT NULL
              AND NOT EXISTS (SELECT 1 FROM mb_cache c WHERE c.key = 'browse:release-groups:' || ar.mbid)
              AND NOT EXISTS (SELECT 1 FROM review_marks m WHERE m.entity_type = 'artist' AND m.entity_id = ar.id AND m.mark = 'verified:artist-mbid')
            GROUP BY ar.id ORDER BY plays DESC LIMIT ?
            """,
            (limit,),
        ).fetchall()
    finally:
        conn.close()
    log(f"Checking {len(targets)} artist mbid(s), most-played first.")
    for i, (artist_id, name, mbid, plays) in enumerate(targets):
        if cancelled():
            log("Cancelled.")
            break
        progress(i, len(targets))
        try:
            info = mbcache.artist(mbid)
            if info:
                mbcache.artist_release_groups(mbid)
                conn2 = db_connect()
                try:
                    extra = artist_mbid_sets(conn2, [artist_id]).get(artist_id, set()) - {mbid}
                finally:
                    conn2.close()
                for alias in extra:  # "also releases as" discographies count too
                    mbcache.artist_release_groups(alias)
            log(f"  · {name}: {'ok' if info else 'NOT FOUND on MusicBrainz'}")
        except Exception as exc:
            log(f"  ! {name}: {exc}")
    progress(len(targets), len(targets))
    log(f"Done. MusicBrainz requests made: {mbcache.stats['misses']} (session total). Open the Verify tab to review flags.")


def _album_verify(limit: int, log, progress, cancelled) -> None:
    """Warms the release-group cache the Albums > Verify tab computes its flags from -- owned
    vinyl first, then most played."""
    conn = db_connect()
    try:
        targets = conn.execute(
            """
            SELECT al.id, al.title, al.mbid, ar.name,
                   (SELECT count(*) FROM vinyl_holdings v WHERE v.album_id = al.id) * 50
                   + (SELECT count(*) FROM scrobbles s WHERE s.album_id = al.id) AS weight
            FROM albums al JOIN artists ar ON ar.id = al.artist_id
            WHERE al.mbid IS NOT NULL
              AND NOT EXISTS (SELECT 1 FROM mb_cache c WHERE c.key = 'lookup:release-group:' || al.mbid)
              AND NOT EXISTS (SELECT 1 FROM review_marks m WHERE m.entity_type = 'album' AND m.entity_id = al.id AND m.mark = 'verified:album-mbid')
            ORDER BY weight DESC LIMIT ?
            """,
            (limit,),
        ).fetchall()
    finally:
        conn.close()
    log(f"Checking {len(targets)} album mbid(s) — vinyl first, then most played.")
    for i, (album_id, title, mbid, artist, _weight) in enumerate(targets):
        if cancelled():
            log("Cancelled.")
            break
        progress(i, len(targets))
        try:
            rg = mbcache.release_group(mbid)
            log(f"  · {artist} — {title}: {'ok' if rg else 'NOT a release group'}")
        except Exception as exc:
            log(f"  ! {artist} — {title}: {exc}")
    progress(len(targets), len(targets))
    log(f"Done. MusicBrainz requests made: {mbcache.stats['misses']} (session total). Review flags in the Verify tab.")


ALBUM_NO_MBID = "no-mbid"          # review mark: "MusicBrainz doesn't have this one" (bootleg, one-off)
_COMPILATION_WORDS = re.compile(r"\b(greatest hits|best of|the very best|anthology|essential|definitive|collection|singles)\b", re.I)


def _album_type_conflict(local_title: str, rg: dict) -> str | None:
    """Why this release group's type can't be this album, or None. Only clear conflicts: a live
    album vs a studio one (either way round), a compilation vs not."""
    local_tags = split_title(local_title)[1]
    local_live = "live" in local_tags
    rg_types = set(rg.get("secondaryTypes") or [])
    if "remix" in local_tags and rg.get("primaryType") == "Album" and "Remix" not in rg_types:
        return "yours is a remix, this is the original album"
    if "remix" not in local_tags and "Remix" in rg_types:
        return "this is a remix release"
    if local_live and "Live" not in rg_types:
        return "yours is live, this isn't"
    if not local_live and "Live" in rg_types:
        return "this is a live album, yours isn't"
    if bool(_COMPILATION_WORDS.search(local_title)) != ("Compilation" in rg_types) and "Compilation" in rg_types:
        return "this is a compilation"
    return None


def _overlap(played: list[str], tracks: list[str]) -> tuple[int, int]:
    """How many of the songs played from an album are on a tracklist (track_key, fuzzy >= 90)."""
    keys = [track_key(t) for t in tracks if t]
    hit = sum(1 for p in played if p and any(p == k or fuzz.ratio(p, k) >= 90 for k in keys))
    return hit, len(played)


def score_album_candidates(local_title: str, played: list[str], rgs: list[dict], tracklists: dict[str, list[str] | None]) -> list[dict]:
    """Scores the title-matching release groups for one album. `tracklists` holds the fetched
    tracklists (mbid -> titles, None = MusicBrainz had none). Returns [{rg, tier, confidence,
    evidence}] best first. High only for an exact title with no type conflict and at least half the
    played songs on its tracklist -- and only when exactly one candidate gets there."""
    key = base_key(local_title)
    out = []
    for rg in rgs:
        exact = base_key(rg.get("title") or "") == key
        score = 100.0 if exact else round(fuzz.ratio(key, base_key(rg.get("title") or "")), 1)
        conflict = _album_type_conflict(local_title, rg)
        ev = {"titleMatch": "exact" if exact else "fuzzy", "titleScore": score,
              "types": "/".join(t for t in [rg.get("primaryType"), *(rg.get("secondaryTypes") or [])] if t) or None,
              "firstReleaseDate": rg.get("firstReleaseDate"), "disambiguation": rg.get("disambiguation"), "typeConflict": conflict}
        tl = tracklists.get(rg["mbid"])
        pct = None
        if tl is not None and played:
            hit, n = _overlap(played, tl)
            pct = round(100 * hit / n)
            ev.update({"trackOverlap": pct, "tracksMatched": hit, "tracksPlayed": n, "tracksOnRelease": len(tl)})
        if not exact and pct is not None and pct < 20:
            continue                                   # a near title AND none of your songs: noise
        confidence = round(0.5 * score + 0.4 * (pct if pct is not None else 50) + (0 if conflict else 10), 1)
        out.append({"rg": rg, "confidence": confidence, "evidence": ev, "pct": pct, "exact": exact, "conflict": conflict})
    strong = [c for c in out if c["exact"] and not c["conflict"] and (c["pct"] or 0) >= 50]
    for c in out:
        if c in strong and len(strong) == 1:
            c["tier"] = "high"
        elif not c["conflict"] and ((c["exact"] and (c["pct"] is None or c["pct"] >= 20)) or (c["pct"] or 0) >= 50):
            c["tier"] = "medium"
        else:
            c["tier"] = "low"
    out.sort(key=lambda c: ({"high": 0, "medium": 1, "low": 2}[c["tier"]], -c["confidence"]))
    return out


def _album_suggest(limit: int, log, progress, cancelled) -> None:
    """MusicBrainz ids for albums that have none, from their artist's discography (one browse per
    artist, cached) -- title-matched, then checked against the songs you've played from the album
    (one tracklist lookup per strong candidate, ~2 requests). Writes suggestions only; a human
    accepts or rejects each one. Most-played and owned albums first."""
    conn = db_connect()
    try:
        targets = conn.execute(f"""
            SELECT al.id, al.title, al.artist_id, ar.name,
                   (SELECT count(*) FROM scrobbles sc WHERE sc.album_id = al.id) AS plays,
                   (SELECT count(*) FROM vinyl_holdings vh WHERE vh.album_id = al.id) AS vinyl
            FROM albums al JOIN artists ar ON ar.id = al.artist_id
            WHERE al.mbid IS NULL
              AND NOT EXISTS (SELECT 1 FROM album_parts ap WHERE ap.album_id = al.id)
              AND NOT EXISTS (SELECT 1 FROM suggestions s WHERE s.entity_type = 'album' AND s.entity_id = al.id AND s.status = 'pending')
              AND NOT EXISTS (SELECT 1 FROM review_marks m WHERE m.entity_type = 'album' AND m.entity_id = al.id AND m.mark = ?)
            ORDER BY vinyl * 50 + plays DESC, al.id LIMIT ?""", (ALBUM_NO_MBID, limit * 3)).fetchall()
        mbid_sets = artist_mbid_sets(conn)
        targets = [t for t in targets if mbid_sets.get(t[2])][:limit]
        linked = {m: (i, t) for i, t, m in conn.execute("SELECT id, title, mbid FROM albums WHERE mbid IS NOT NULL")}
        rejected = {(r[0], r[1]) for r in conn.execute("SELECT entity_id, mbid FROM suggestions WHERE entity_type = 'album' AND status = 'rejected'")}
        played = defaultdict(set)
        ids = [t[0] for t in targets]
        for i in range(0, len(ids), 800):
            chunk = ids[i:i + 800]
            marks = ",".join("?" * len(chunk))
            for aid, title in conn.execute(f"""SELECT DISTINCT sc.album_id, s.title FROM scrobbles sc JOIN songs s ON s.id = sc.song_id WHERE sc.album_id IN ({marks})
                                               UNION SELECT album_id, title FROM songs WHERE album_id IN ({marks})""", chunk + chunk):
                played[aid].add(track_key(title))
    finally:
        conn.close()

    log(f"Looking for MusicBrainz ids for {len(targets)} album(s) whose artist has one — owned and most played first.")
    made = none = 0
    for i, (aid, title, artist_id, artist, plays, vinyl) in enumerate(targets):
        if cancelled():
            log("Cancelled.")
            break
        progress(i, len(targets))
        try:
            rgs = []
            for mbid in sorted(mbid_sets[artist_id]):
                rgs += mbcache.artist_release_groups(mbid) or []
        except Exception as exc:
            log(f"  ! {artist}: discography lookup failed ({exc})")
            continue
        key = base_key(title)
        seen, cands = set(), []
        for rg in rgs:
            if not rg.get("mbid") or rg["mbid"] in seen or (aid, rg["mbid"]) in rejected:
                continue
            seen.add(rg["mbid"])
            k = base_key(rg.get("title") or "")
            if k and (k == key or fuzz.ratio(k, key) >= 92):
                cands.append(rg)
        if not cands:
            none += 1
            log(f"  - {artist} — {title}: nothing with that title in their MusicBrainz discography")
            continue
        # tracklists for the two likeliest only (each ~2 requests): exact titles, no type conflict, albums before singles
        cands.sort(key=lambda rg: (base_key(rg.get("title") or "") != key, _album_type_conflict(title, rg) is not None,
                                   rg.get("primaryType") != "Album", rg.get("firstReleaseDate") or "9999"))
        tracklists = {}
        if played.get(aid):
            for rg in cands[:2]:
                try:
                    tl = mbcache.release_group_tracklist(rg["mbid"])
                    tracklists[rg["mbid"]] = [t["title"] for t in (tl or {}).get("tracks") or []] if tl else None
                except Exception as exc:
                    log(f"  ! {artist} — {title}: tracklist lookup failed ({exc})")
        scored = score_album_candidates(title, sorted(played.get(aid, [])), cands[:5], tracklists)[:3]
        if not scored:
            none += 1
            continue
        conn = db_connect()
        try:
            for c in scored:
                other = linked.get(c["rg"]["mbid"])
                if other:
                    c["evidence"]["alreadyLinkedTo"] = {"albumId": other[0], "title": other[1]}
                conn.execute("""
                    INSERT INTO suggestions (entity_type, entity_id, mbid, label, confidence, tier, source, evidence_json)
                    VALUES ('album', ?, ?, ?, ?, ?, 'album-suggest', ?)
                    ON CONFLICT (entity_type, entity_id, mbid) DO UPDATE SET
                        confidence = excluded.confidence, tier = excluded.tier, evidence_json = excluded.evidence_json, label = excluded.label
                    WHERE suggestions.status = 'pending'""",
                    (aid, c["rg"]["mbid"], c["rg"].get("title"), c["confidence"], c["tier"], json.dumps(c["evidence"])))
            conn.commit()
        finally:
            conn.close()
        made += 1
        best = scored[0]
        ov = f", {best['pct']}% of played songs on it" if best["pct"] is not None else ""
        log(f"  + {artist} — {title}: {best['rg'].get('title')} ({best['evidence']['types'] or '?'}) — {best['tier']}{ov}")
    progress(len(targets), len(targets))
    log(f"Done — suggestions for {made} album(s), {none} with no match. MusicBrainz requests made: {mbcache.stats['misses']} (session total).")


def _write_vinyl_suggestion(vinyl_id: int, mbid: str, label: str, credited: bool, evidence: dict) -> None:
    conn = db_connect()
    try:
        conn.execute(
            """
            INSERT INTO suggestions (entity_type, entity_id, mbid, label, confidence, tier, source, evidence_json)
            VALUES ('vinyl', ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT (entity_type, entity_id, mbid) DO UPDATE SET evidence_json = excluded.evidence_json, label = excluded.label
            WHERE suggestions.status = 'pending'
            """,
            (vinyl_id, mbid, label, 100 if credited else 70, "high" if credited else "medium",
             "discogs-master" if evidence.get("kind") == "master" else "discogs-link", json.dumps(evidence)),
        )
        conn.commit()
    finally:
        conn.close()


def link_suggestions_for_holding(vinyl_id: int) -> int:
    """Exact, curated mappings only -- never a fuzzy guess:

      1. MusicBrainz's URL relationships say which MB *release* a Discogs release page is (the
         exact pressing). Its release group is the album.
      2. If MB doesn't know this pressing, Discogs' own API gives the release's *master* (every
         pressing of the album), and MB links masters to release groups -- the album identity,
         just not the specific pressing.

    Each becomes a pending 'vinyl' suggestion for a human to accept. Also warms the album's own
    release-group lookup (verification + original year). Returns suggestions made."""
    conn = db_connect()
    try:
        row = conn.execute(
            "SELECT vh.discogs_release_id, vh.mb_release_id, al.mbid, al.id FROM vinyl_holdings vh JOIN albums al ON al.id = vh.album_id WHERE vh.id = ?",
            (vinyl_id,)).fetchone()
        if not row:
            return 0
        rel_id, linked, album_mbid, album_id = row
        credited = [r[0] for r in conn.execute("SELECT artist_id FROM album_artists WHERE album_id = ?", (album_id,))]
        artist_mbids = {m for v in artist_mbid_sets(conn, credited).values() for m in v} if credited else set()
        decided = {r[0] for r in conn.execute(
            "SELECT mbid FROM suggestions WHERE entity_type = 'vinyl' AND entity_id = ? AND status != 'pending'", (vinyl_id,))}
        verified = conn.execute("SELECT 1 FROM review_marks WHERE entity_type = 'album' AND entity_id = ? AND mark = 'verified:album-mbid'",
                                (album_id,)).fetchone() is not None
    finally:
        conn.close()
    if album_mbid:
        mbcache.release_group(album_mbid)
    if not rel_id:
        return 0

    def relation(rg_mbid):
        return "confirms" if rg_mbid == album_mbid else "sets" if not album_mbid else "differs"

    made = 0
    release_links = mbcache.discogs_release(rel_id) or []
    for link in release_links[:3]:
        release = link["releaseMbid"]
        if release == linked or release in decided:
            continue
        rg = mbcache.release_parent_group(release)
        if not rg:
            continue
        credited = not artist_mbids or bool(artist_mbids & set(rg.get("artistMbids") or []))
        year = (rg.get("firstReleaseDate") or "")[:4]
        _write_vinyl_suggestion(vinyl_id, release, f"{rg.get('title')}{f' ({year})' if year else ''}", credited, {
            "kind": "release", "releaseMbid": release, "releaseTitle": link.get("releaseTitle"), "rg": rg,
            "relation": relation(rg["mbid"]), "artistMatches": credited})
        made += 1

    # Discogs' own details for the pressing (country, master) -- always useful, cached.
    details = mbcache.discogs_release_details(rel_id)
    if release_links or linked or not details or not details.get("masterId"):
        return made
    for rg_id in (mbcache.discogs_master_groups(details["masterId"]) or [])[:2]:
        if rg_id in decided or (rg_id == album_mbid and verified):
            continue
        rg = mbcache.release_group(rg_id)
        if not rg:
            continue
        credited = not artist_mbids or bool(artist_mbids & set(rg.get("artistMbids") or []))
        year = (rg.get("firstReleaseDate") or "")[:4]
        _write_vinyl_suggestion(vinyl_id, rg_id, f"{rg.get('title')}{f' ({year})' if year else ''}", credited, {
            "kind": "master", "masterId": details["masterId"], "rg": rg, "relation": relation(rg_id), "artistMatches": credited})
        made += 1
    return made


def _vinyl_check(limit: int, log, progress, cancelled) -> None:
    """Exact Discogs -> MusicBrainz pressing links + album release-group checks for the holdings
    that need it most: no album mbid first, then pressings not yet linked, then unverified."""
    conn = db_connect()
    try:
        targets = conn.execute(
            """
            SELECT vh.id, vh.raw_artist_text, vh.raw_title_text
            FROM vinyl_holdings vh JOIN albums al ON al.id = vh.album_id
            -- skip anything already fully checked: its pressing looked up (and, where MB didn't know the
            -- pressing, its Discogs details/master too) and its album's release group cached
            WHERE NOT (
                (vh.mb_release_id IS NOT NULL
                 OR (EXISTS (SELECT 1 FROM mb_cache c WHERE c.key = 'lookup:discogs-release:' || vh.discogs_release_id)
                     AND EXISTS (SELECT 1 FROM mb_cache c WHERE c.key = 'lookup:discogs-api:' || vh.discogs_release_id)))
                AND (al.mbid IS NULL OR EXISTS (SELECT 1 FROM mb_cache c WHERE c.key = 'lookup:release-group:' || al.mbid))
            )
              AND vh.discogs_release_id IS NOT NULL
            ORDER BY al.mbid IS NOT NULL, vh.mb_release_id IS NOT NULL, vh.date_added DESC
            LIMIT ?
            """,
            (limit,),
        ).fetchall()
    finally:
        conn.close()
    log(f"Checking {len(targets)} holding(s) — albums with no MBID first. MusicBrainz 1 req/s, Discogs ~23/min, all cached.")
    found = 0
    for i, (vid, artist, title) in enumerate(targets):
        if cancelled():
            log("Cancelled.")
            break
        progress(i, len(targets))
        try:
            n = link_suggestions_for_holding(vid)
            found += n
            log(f"  {'+' if n else '·'} {artist} — {title}: {'link found — review it' if n else 'nothing new'}")
        except Exception as exc:
            log(f"  ! {artist} — {title}: {exc}")
    progress(len(targets), len(targets))
    log(f"Done — {found} link(s) to review. Requests made (MusicBrainz + Discogs): {mbcache.stats['misses']} (session total).")


def _live_albums(limit: int, log, progress, cancelled, artist_id: int | None = None) -> None:
    """For live songs the Songs page shows as "not looked up" (no album, no mark, no close title
    in the library), ask MusicBrainz which albums the recording is on: for a cover, the band's
    OWN recording first (Anthrax's "Antisocial", not Trust's), then the song artist's. Uses the
    page's own status logic to pick targets, so the cap is never spent on songs that already
    have a match. Results only ever become suggestions -- nothing is applied. Cached."""
    from api.core import read_conn
    from api.songs import live_pairs
    from merge import linked_artists

    with read_conn() as c:
        rows, profiles, statuses = live_pairs(c, [artist_id] if artist_id else None)
        mbid_sets = artist_mbid_sets(c)  # own mbid + "also releases as" aliases
        names = dict(c.execute("SELECT id, name FROM artists").fetchall())
        links = {p: linked_artists(c, p) for p in {r[0] for r in rows}}   # a solo act's band: Ace Frehley -> Kiss
    shows = defaultdict(set)
    for perf, setlist_id, _d, song_id, *_ in rows:
        shows[(perf, song_id)].add(setlist_id)
    # also songs already found on an album you don't have, whose album details (true original
    # year, who MusicBrainz credits it to) haven't been fetched yet -- one request each
    targets = sorted(((perf, profiles[sid], st) for (perf, sid), st in statuses.items()
                      if (st["status"] == "unchecked" and st.get("lookable")) or (st["status"] == "newalbum" and st.get("needsDetail"))),
                     key=lambda t: -len(shows[(t[0], t[1]["songId"])]))[:limit]
    # the linked artists' album tracklists first: a match there (by title, in your own library) beats any search
    linked_ids = sorted({la for perf in links for la in links[perf]})   # every performer in scope, not only ones with targets
    if linked_ids and _linked_tracklists(linked_ids, 40, log, cancelled):
        with read_conn() as c:
            rows, profiles, statuses = live_pairs(c, [artist_id] if artist_id else None)
        targets = sorted(((perf, profiles[sid], st) for (perf, sid), st in statuses.items()
                          if (st["status"] == "unchecked" and st.get("lookable")) or (st["status"] == "newalbum" and st.get("needsDetail"))),
                         key=lambda t: -len(shows[(t[0], t[1]["songId"])]))[:limit]
    log(f"Looking up {len(targets)} live song(s) on MusicBrainz (1 request/second, cached). Results are suggestions for you to review.")
    found = detailed = 0
    for i, (perf, s, st) in enumerate(targets):
        if cancelled():
            log("Cancelled.")
            break
        progress(i, len(targets))
        try:
            if st["status"] == "newalbum":
                g = st["mbCandidates"][0]
                d = mbcache.release_group(g["rgMbid"]) or {}
                log(f"  i {s['artistName']} — {s['title']}: {d.get('title')} ({(d.get('firstReleaseDate') or '?')[:4]}), credited to {d.get('artistCredit')}")
                detailed += 1
                continue
            hits = []
            if s["artistId"] != perf:  # a cover: the band's own recording first
                for m in sorted(mbid_sets.get(perf, set())):
                    hits += [f"{names.get(perf)}'s: {g['title']}" for g in (mbcache.recording_release_groups(s["title"], m) or [])[:1]]
            if s["artistId"] != perf or not s.get("albumId"):  # then an artist linked to the performer
                for la in links.get(perf, []):
                    if la == s["artistId"]:
                        continue
                    for m in sorted(mbid_sets.get(la, set())):
                        hits += [f"{names.get(la)}'s: {g['title']}" for g in (mbcache.recording_release_groups(s["title"], m) or [])[:1]]
            firsts = []
            for m in sorted(mbid_sets.get(s["artistId"], set())):
                gs = (mbcache.recording_release_groups(s["title"], m) or [])[:1]
                firsts += gs
                hits += [g["title"] for g in gs]
            if s["artistId"] != perf:
                for m in sorted(mbid_sets.get(perf, set())):
                    firsts += (mbcache.recording_release_groups(s["title"], m) or [])[:1]  # cached just above
            for g in firsts[:1]:  # the likeliest album's details: original year + credit, for review
                mbcache.release_group(g["mbid"])
            found += bool(hits)
            log(f"  {'+' if hits else '·'} {s['artistName']} — {s['title']}: {' / '.join(hits) if hits else 'no album on MusicBrainz'}")
        except Exception as exc:
            log(f"  ! {s['artistName']} — {s['title']}: {exc}")
    progress(len(targets), len(targets))
    log(f"Done — {found} found on a MusicBrainz album{f', {detailed} album(s) checked' if detailed else ''}. Review them on the page. MusicBrainz requests made: {mbcache.stats['misses']} (session total).")


def _album_editions(limit: int, log, progress, cancelled) -> None:
    """Resolves the albums still identified by one edition (a Last.fm release id) to their
    release groups -- most played first. Only warms the cache; Albums > Editions lists what to do."""
    import releases
    from api.editions import CANDIDATES_SQL
    conn = db_connect()
    try:
        targets = conn.execute(
            f"SELECT c.id, c.title, c.mbid, c.artist_name FROM ({CANDIDATES_SQL}) c "
            "WHERE NOT EXISTS (SELECT 1 FROM mb_cache m WHERE m.key = 'resolve:release-group:' || c.mbid) "
            "ORDER BY c.vinyl DESC, c.plays DESC LIMIT ?", (limit,)).fetchall()
        log(f"Looking up {len(targets)} album edition(s) — most played first (about {len(targets)} seconds).")
        found = 0
        for i, (album_id, title, mbid, artist) in enumerate(targets):
            if cancelled():
                log("Cancelled.")
                break
            progress(i, len(targets))
            try:
                rg = releases.resolve(conn, mbid)
                found += bool(rg)
                if not rg:
                    log(f"  · {artist} — {title}: not on MusicBrainz")
            except Exception as exc:  # one failed lookup shouldn't end the sweep
                log(f"  ! {artist} — {title}: {exc}")
        progress(len(targets), len(targets))
        log(f"Done — {found} resolved. Review them on the page.")
    finally:
        conn.close()


def _song_recordings(limit: int, log, progress, cancelled) -> None:
    """Sorts Last.fm song ids into recordings vs track ids -- editions' tracklists first (one
    request sorts every song played from that edition; the ones covering the most-played songs go
    first), then direct lookups for songs no edition can sort. Only warms the cache; Songs >
    Recording ids lists what to do."""
    import releases
    from api.recordings import song_states
    conn = db_connect()
    try:
        st = song_states(conn)
        plays = {sid: s["plays"] for sid, s in st["songs"].items()}
        editions = sorted(st["editionsToFetch"].items(), key=lambda kv: -sum(plays[s] for s in kv[1]))
        asks = sorted(st["directToAsk"], key=lambda sid: -plays[sid])
        plan = [("edition", rel) for rel, _ in editions][:limit]
        plan += [("direct", st["songs"][sid]["mbid"]) for sid in asks][:max(0, limit - len(plan))]
        log(f"{len(editions)} edition tracklist(s) and {len(asks)} direct lookup(s) outstanding — doing {len(plan)} now, most-played songs first.")
        sorted_songs = 0
        for i, (kind, key) in enumerate(plan):
            if cancelled():
                log("Cancelled.")
                break
            progress(i, len(plan))
            try:
                if kind == "edition":
                    releases.resolve(conn, key)
                    sorted_songs += len(st["editionsToFetch"][key])
                else:
                    r = releases.sort_id(conn, key)
                    sorted_songs += 1
                    if not r.get("recording"):
                        log(f"  · {key}: MusicBrainz knows no recording or track with this id")
            except Exception as exc:  # one failed lookup shouldn't end the sweep
                log(f"  ! {key}: {exc}")
        progress(len(plan), len(plan))
        log(f"Done — up to {sorted_songs} song id(s) sorted. Review them on the page.")
    finally:
        conn.close()


def _genres(limit: int, log, progress, cancelled) -> None:
    """MusicBrainz genres for your albums: one browse per artist (100 albums a request, cached),
    applied to the albums that are exactly those release groups. Vinyl artists first, then most
    played; artists already fetched are skipped. `limit` = artists this batch."""
    import genres as genre_tags
    conn = db_connect()
    try:
        artists = conn.execute("""
            SELECT ar.id, ar.name, ar.mbid,
                   (SELECT count(*) FROM vinyl_holdings v JOIN album_artists aa ON aa.album_id = v.album_id WHERE aa.artist_id = ar.id) AS vinyl,
                   (SELECT count(*) FROM scrobbles s WHERE s.artist_id = ar.id) AS plays
            FROM artists ar
            WHERE ar.mbid IS NOT NULL AND EXISTS (SELECT 1 FROM album_artists aa JOIN albums al ON al.id = aa.album_id
                                                  WHERE aa.artist_id = ar.id AND al.mbid IS NOT NULL)
              AND NOT EXISTS (SELECT 1 FROM mb_cache m WHERE m.key = 'browse:rg-genres:' || ar.mbid)
            ORDER BY vinyl DESC, plays DESC LIMIT ?""", (limit,)).fetchall()
        log(f"Fetching MusicBrainz genres for {len(artists)} artist(s) — vinyl first, then most played (1–3 requests each).")
        mbid_sets = artist_mbid_sets(conn, [a[0] for a in artists]) if artists else {}
        tagged = 0
        for i, (aid, name, _mbid, _v, _p) in enumerate(artists):
            if cancelled():
                log("Cancelled.")
                break
            progress(i, len(artists))
            try:
                groups = []
                for m in sorted(mbid_sets.get(aid, set())):  # own id + "also releases as"
                    groups += mbcache.artist_release_group_genres(m) or []
                n = genre_tags.apply_musicbrainz_groups(conn, groups, [aid])
                conn.commit()
                tagged += n
                log(f"  · {name}: {n} album(s) of yours matched")
            except Exception as exc:  # one failed artist shouldn't end the sweep
                conn.rollback()
                log(f"  ! {name}: {exc}")
        progress(len(artists), len(artists))
        log(f"Done — genres applied to {tagged} album(s). Review them in Maintenance › Genres.")
    finally:
        conn.close()


def fetch_pressing_details(conn, hid: int, album_id: int, rid: int) -> dict | None:
    """One record's full Discogs detail -> vinyl_details (and its styles -> the album's Discogs genres).
    -> the Discogs release, or None when Discogs doesn't know the id. The caller commits."""
    import genres as genre_tags
    d = mbcache.discogs_release_full(rid)
    if not d:
        return None
    conn.execute("""
        INSERT INTO vinyl_details (holding_id, country, released, year, format_descriptions, format_text, identifiers,
                                   companies, tracklist, discogs_notes, genres, styles, fetched_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, datetime('now'))
        ON CONFLICT (holding_id) DO UPDATE SET country = excluded.country, released = excluded.released, year = excluded.year,
            format_descriptions = excluded.format_descriptions, format_text = excluded.format_text,
            identifiers = excluded.identifiers, companies = excluded.companies, tracklist = excluded.tracklist,
            discogs_notes = excluded.discogs_notes, genres = excluded.genres, styles = excluded.styles, fetched_at = excluded.fetched_at""",
        (hid, d.get("country"), d.get("released"), d.get("year") or None,
         json.dumps([x for f in d.get("formats") or [] for x in f.get("descriptions") or []]),
         "; ".join(f["text"] for f in d.get("formats") or [] if f.get("text")) or None,
         json.dumps(d.get("identifiers") or []), json.dumps(d.get("companies") or []), json.dumps(d.get("tracklist") or []),
         d.get("notes"), json.dumps(d.get("genres") or []), json.dumps(d.get("styles") or [])))
    genre_tags.apply_discogs_styles(conn, album_id)
    return d


def _pressings(limit: int, log, progress, cancelled) -> None:
    """Full Discogs detail for each record you own (pressing country and date, format
    descriptions, barcode/matrix, pressing plant, tracklist, notes, styles) -> vinyl_details,
    and the styles -> the album's Discogs genres. Discogs allows ~23 requests a minute, so this
    is about 2.6s a record. Records already fetched are skipped."""
    conn = db_connect()
    try:
        rows = conn.execute("""
            SELECT v.id, v.album_id, v.discogs_release_id, al.title FROM vinyl_holdings v JOIN albums al ON al.id = v.album_id
            WHERE v.discogs_release_id IS NOT NULL AND NOT EXISTS (SELECT 1 FROM vinyl_details d WHERE d.holding_id = v.id)
            ORDER BY v.date_added DESC LIMIT ?""", (limit,)).fetchall()
        log(f"Fetching Discogs pressing details for {len(rows)} record(s) (about {round(len(rows) * 2.6 / 60, 1)} minutes).")
        done = 0
        for i, (hid, album_id, rid, title) in enumerate(rows):
            if cancelled():
                log("Cancelled.")
                break
            progress(i, len(rows))
            try:
                d = fetch_pressing_details(conn, hid, album_id, rid)
                if not d:
                    log(f"  · {title}: Discogs doesn't know release {rid}")
                    continue
                fmt = (d.get("formats") or [{}])[0] if d.get("formats") else {}
                conn.commit()
                done += 1
                log(f"  · {title}: {d.get('country') or '?'} {d.get('released') or d.get('year') or ''} · {', '.join(d.get('styles') or []) or 'no styles'}"
                    + (f" · {fmt.get('text')}" if fmt.get("text") else ""))
            except Exception as exc:
                conn.rollback()
                log(f"  ! {title}: {exc}")
        progress(len(rows), len(rows))
        log(f"Done — {done} record(s) detailed.")
    finally:
        conn.close()


def store_mb_tracklist(conn, aid: int, tl: dict) -> None:
    """Keep MusicBrainz's original-release tracklist for an album (album_tracklists + its source row)."""
    conn.execute("DELETE FROM album_tracklists WHERE album_id = ?", (aid,))
    conn.executemany("INSERT INTO album_tracklists (album_id, position, number, disc, title, recording_mbid, length_ms) VALUES (?, ?, ?, ?, ?, ?, ?)",
                     [(aid, t["position"], t.get("number"), t.get("disc"), t["title"], t.get("recordingMbid"), t.get("lengthMs"))
                      for t in tl["tracks"] if t.get("title")])
    conn.execute("""INSERT INTO album_tracklist_sources (album_id, source, release_mbid, release_title, release_date, country, format)
                    VALUES (?, 'musicbrainz', ?, ?, ?, ?, ?) ON CONFLICT (album_id) DO UPDATE SET release_mbid = excluded.release_mbid,
                    release_title = excluded.release_title, release_date = excluded.release_date, country = excluded.country,
                    format = excluded.format, fetched_at = datetime('now')""",
                 (aid, tl.get("releaseMbid"), tl.get("releaseTitle"), tl.get("date"), tl.get("country"), tl.get("format")))


def _linked_tracklists(artist_ids: list[int], limit: int, log, cancelled) -> int:
    """Fetches MusicBrainz tracklists for the albums of these (linked) artists that don't have one
    yet, so Live sets can match a live song to the linked band's album by its tracklist ("2000 Man"
    is on Kiss's Dynasty). Albums you own on vinyl use their pressing's tracklist and are skipped.
    ~2 requests an album, once (cached); capped. -> albums fetched."""
    if not artist_ids:
        return 0
    conn = db_connect()
    try:
        marks = ",".join("?" * len(artist_ids))
        todo = conn.execute(f"""
            SELECT al.id, al.title, al.mbid FROM albums al JOIN album_artists aa ON aa.album_id = al.id
            WHERE aa.artist_id IN ({marks}) AND al.mbid IS NOT NULL
              AND NOT EXISTS (SELECT 1 FROM vinyl_holdings v WHERE v.album_id = al.id)
              AND NOT EXISTS (SELECT 1 FROM album_tracklist_sources t WHERE t.album_id = al.id)
              AND NOT EXISTS (SELECT 1 FROM mb_cache m WHERE m.key = 'browse:tracklist:' || al.mbid AND m.payload_json = 'null')
            GROUP BY al.id ORDER BY (SELECT count(*) FROM scrobbles s WHERE s.album_id = al.id) DESC LIMIT ?""", (*artist_ids, limit)).fetchall()
        done = 0
        if todo:
            log(f"Fetching tracklists for {len(todo)} album(s) of linked artists first (so their recordings can be matched by tracklist).")
        for aid, title, mbid in todo:
            if cancelled():
                break
            try:
                tl = mbcache.release_group_tracklist(mbid)
                if tl and tl.get("tracks"):
                    store_mb_tracklist(conn, aid, tl)
                    conn.commit()
                    done += 1
            except Exception as exc:
                conn.rollback()
                log(f"  ! {title}: {exc}")
        return done
    finally:
        conn.close()


def _album_tracklists(limit: int, log, progress, cancelled) -> None:
    """The album as first released (MusicBrainz's earliest official release of its release group)
    for albums NOT on vinyl -- vinyl albums use the pressing you own. Most played first; about 2
    requests an album (more for a classic with hundreds of releases). Albums still identified by
    one edition are skipped (convert them in Albums > Editions first)."""
    conn = db_connect()
    try:
        targets = conn.execute("""
            SELECT al.id, al.title, al.mbid, ar.name FROM albums al JOIN artists ar ON ar.id = al.artist_id
            WHERE al.mbid IS NOT NULL
              AND NOT EXISTS (SELECT 1 FROM vinyl_holdings v WHERE v.album_id = al.id)
              AND NOT EXISTS (SELECT 1 FROM album_tracklist_sources t WHERE t.album_id = al.id)
              AND NOT EXISTS (SELECT 1 FROM album_releases r WHERE r.release_mbid = al.mbid)
              AND NOT EXISTS (SELECT 1 FROM scrobble_releases r WHERE r.release_mbid = al.mbid)
              AND NOT EXISTS (SELECT 1 FROM mb_cache m WHERE m.key = 'browse:tracklist:' || al.mbid AND m.payload_json = 'null')
            ORDER BY (SELECT count(*) FROM scrobbles s WHERE s.album_id = al.id) DESC LIMIT ?""", (limit,)).fetchall()
        log(f"Fetching the original tracklist of {len(targets)} album(s) from MusicBrainz — most played first (about 2 requests each).")
        done = 0
        for i, (aid, title, mbid, artist) in enumerate(targets):
            if cancelled():
                log("Cancelled.")
                break
            progress(i, len(targets))
            try:
                tl = mbcache.release_group_tracklist(mbid)
                if not tl or not tl.get("tracks"):
                    log(f"  · {artist} — {title}: no official release on MusicBrainz")
                    continue
                store_mb_tracklist(conn, aid, tl)
                conn.commit()
                done += 1
                log(f"  · {artist} — {title}: {len(tl['tracks'])} tracks ({tl.get('date') or '?'} {tl.get('country') or ''} {tl.get('format') or ''})")
            except Exception as exc:
                conn.rollback()
                log(f"  ! {artist} — {title}: {exc}")
        progress(len(targets), len(targets))
        log(f"Done — {done} tracklist(s) stored. Publish for the site to use them.")
    finally:
        conn.close()


def _song_lengths(limit: int, log, progress, cancelled) -> None:
    """Each song's length (etl/song_lengths.py): from tracklists for every song (free), then ListenBrainz
    recording metadata for up to `limit` more (batched 50/request), most played first. Lengths are information
    only -- nothing is merged or renamed."""
    import song_lengths
    log(f"Lengths from tracklists for every song, then ListenBrainz for up to {limit}, most played first.")
    song_lengths.run(limit, log, progress, cancelled)
    log("Publish for the site to use them.")


def _genre_fill(limit: int, log, progress, cancelled) -> None:
    """Gathers what the MusicBrainz genre fill needs (genre_fill.gather) -- cache only, no tags."""
    import genre_fill
    genre_fill.gather(limit, log, progress, cancelled)


def _album_types(limit: int, log, progress, cancelled) -> None:
    """Release types for albums whose MusicBrainz type isn't cached yet (release_types.sweep)."""
    import release_types
    release_types.sweep(limit, log, progress, cancelled)


def _album_years(limit: int, log, progress, cancelled, artist_id: int | None = None) -> None:
    """Years for albums with an id and none: artist discography browses (album_years.sweep)."""
    import album_years
    album_years.sweep(limit, log, progress, cancelled, artist_id=artist_id)


def _single_lookups(limit: int, log, progress, cancelled, artist_id: int | None = None) -> None:
    """Which albums MusicBrainz has each possible single's title track on (singles.lookup_candidates),
    most played first -- one recording search each. Albums > Singles then shows what it found."""
    import singles
    conn = db_connect()
    try:
        todo = singles.lookup_candidates(conn, [artist_id] if artist_id else None)[:limit]
    finally:
        conn.close()
    log(f"Looking up {len(todo)} possible single(s) on MusicBrainz — most played first (about {len(todo)} seconds).")
    for i, x in enumerate(todo):
        if cancelled():
            log("Cancelled.")
            return
        progress(i, len(todo))
        try:
            homes = mbcache.recording_release_groups(x["title"], x["artistMbid"])
            albums = [g["title"] for g in homes if g.get("primaryType") == "Album" and not g.get("secondaryTypes")]
            if albums:
                log(f"  · {x['title']}: on {', '.join(albums[:3])}")
        except Exception as exc:  # one failed search shouldn't end the sweep
            log(f"  ! {x['title']}: {exc}")
    progress(len(todo), len(todo))
    log("Done — see Albums › Singles.")


def _artist_lookup(limit: int, log, progress, cancelled, artist_id: int | None = None) -> None:
    """One artist's page, on open: years, types, singles and genres (artist_lookup.py)."""
    import artist_lookup
    artist_lookup.run(limit, log, progress, cancelled, artist_id=artist_id)


def _artist_about(limit: int, log, progress, cancelled) -> None:
    """The artist page's About for artists that don't have one yet (about.sweep)."""
    import about
    about.sweep(limit, log, progress, cancelled)


def _covers_inbox(limit: int, log, progress, cancelled) -> None:
    """Fetch top uncovered albums with MBIDs into Inbox > Covers (cover_step.queue_top_uncovered)."""
    import cover_step
    conn = db_connect()
    try:
        cover_step.queue_top_uncovered(conn, limit=limit, log=log, progress=progress, cancelled=cancelled)
    finally:
        conn.close()


SWEEPS = {
    "genre-fill": _genre_fill,
    "artist-about": _artist_about,
    "covers-inbox": _covers_inbox,
    "album-tracklists": _album_tracklists,
    "song-lengths": _song_lengths,
    "genres": _genres,
    "pressings": _pressings,
    "song-recordings": _song_recordings,
    "album-editions": _album_editions,
    "album-types": _album_types,
    "album-years": _album_years,
    "single-lookups": _single_lookups,
    "artist-lookup": _artist_lookup,
    "live-albums": _live_albums,
    "artist-suggest": _artist_suggest,
    "album-suggest": _album_suggest,
    "artist-verify": _artist_verify,
    "album-verify": _album_verify,
    "vinyl-check": _vinyl_check,
}


def start(kind: str, limit: int, jobs: dict, jobs_lock, job_id: str, params: dict | None = None) -> str | None:
    """Starts a sweep on its own thread, reporting through the server's jobs dict (same
    lines/done/returncode shape the refresh log uses, plus progress/cancel). Returns an error
    string instead if one is already running or the kind is unknown."""
    global _active_job
    if kind not in SWEEPS:
        return f"unknown sweep {kind!r}"
    with _active_lock:
        if _active_job and not jobs.get(_active_job, {}).get("done", True):
            return "Another sweep is already running — wait for it or cancel it first."
        _active_job = job_id
    with jobs_lock:
        jobs[job_id] = {"lines": [], "done": False, "returncode": None, "kind": f"sweep:{kind}",
                        "backup": None, "decision": None, "progress": [0, limit], "cancel": False}

    def log(line):
        with jobs_lock:
            jobs[job_id]["lines"].append(line + "\n")

    def progress(done, total):
        with jobs_lock:
            jobs[job_id]["progress"] = [done, total]

    def cancelled():
        with jobs_lock:
            return jobs[job_id]["cancel"]

    def run():
        code = 0
        try:
            SWEEPS[kind](limit, log, progress, cancelled, **(params or {}))
        except Exception as exc:
            log(f"Sweep failed: {exc}")
            code = 1
        with jobs_lock:
            jobs[job_id]["done"] = True
            jobs[job_id]["returncode"] = code

    threading.Thread(target=run, daemon=True).start()
    return None
