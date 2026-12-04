"""The Import inbox: everything an import run created or couldn't place with certainty
(import_events, written by common.get_or_create_* during a Last.fm / setlist.fm pull), for review.

Kinds: new_artist / new_album / new_song, edition_linked (an album edition attached to an album --
only the by-name ones reach the inbox; exact MusicBrainz links are recorded as already reviewed),
unresolved_release, mbid_clash (the source says this is the same thing as another row), suspect
(detail.reason says why). From a Discogs import (entity_type 'vinyl'): new_holding (a record added, and
the album it was filed under), holding_changed (the export differs from your copy: apply or keep) and
holding_missing (a record of yours the export no longer lists). From the cover step of a Last.fm import
(etl/cover_step.py, entity_type 'cover', entity_id = the album): new_cover, a cover fetched into
covers/.pending/ -- accepting it puts it in place, "Wrong cover" sets it aside and marks the album
cover-rejected so no import fetches it again. Reviewing only ever sets reviewed_at; fixes go through the normal merge
engine, so they show in the activity feed and undo like any other merge."""
import json
from collections import defaultdict

import covers

from rapidfuzz import fuzz, process

import dupes
import mbcache
import merge
import releases
import singles
from api.core import ApiError, read_conn, route, write_tx
from common import WRONG_MBID_MARK, credit_mismatch, release_group_for
from titles import base_key, normalize_artist_name

TABLE = {"artist": "artists", "album": "albums", "song": "songs"}
TABS = {
    "artists": "(e.entity_type = 'artist')",
    "albums": "(e.entity_type = 'album')",
    "songs": "(e.entity_type = 'song')",
    "vinyl": "(e.entity_type = 'vinyl')",
    "covers": "(e.entity_type = 'cover')",
    "other": "(e.entity_type IS NULL OR e.entity_type NOT IN ('artist', 'album', 'song', 'vinyl', 'cover'))",
}
LIMIT = 300
COVER_REJECTED = "cover-rejected"   # the same mark Albums > Covers uses: not this cover


def _in(ids) -> str:
    return ",".join("?" * len(ids))


def settle_gone(c) -> None:
    """Items whose artist/album/song has since been merged away or deleted are settled -- whatever
    was done to it was the review."""
    for et, table in {**TABLE, "vinyl": "vinyl_holdings"}.items():
        c.execute(f"UPDATE import_events SET reviewed_at = datetime('now') WHERE reviewed_at IS NULL AND entity_type = ? "
                  f"AND entity_id IS NOT NULL AND entity_id NOT IN (SELECT id FROM {table})", (et,))
    # A waiting cover whose album was merged away, or got a cover (or "none") some other way meanwhile:
    # settled, and its file dropped -- nothing would ever use it.
    stale = [r[0] for r in c.execute("""SELECT e.entity_id FROM import_events e LEFT JOIN albums al ON al.id = e.entity_id
                                         WHERE e.reviewed_at IS NULL AND e.entity_type = 'cover' AND (al.id IS NULL OR al.cover_status IS NOT NULL)""")]
    if stale:
        c.execute(f"UPDATE import_events SET reviewed_at = datetime('now') WHERE reviewed_at IS NULL AND entity_type = 'cover' "
                  f"AND entity_id IN ({_in(stale)})", stale)
        for album_id in stale:
            covers.drop_pending(album_id)


# A "Check" item that several imports raised is one question: counted and shown once (see _collapse_repeats).
ITEM_KEY = ("CASE WHEN e.kind = 'suspect' AND json_extract(e.detail_json, '$.reason') = 'artist-mbid-differs' THEN 's:' || coalesce(e.entity_type, '') || ':' || coalesce(e.entity_id, '') || ':' "
            "|| coalesce(json_extract(e.detail_json, '$.reason'), '') || ':' || coalesce(json_extract(e.detail_json, '$.mbid'), '') "
            "ELSE e.id END")


def pending_counts(c) -> dict:
    counts = {tab: 0 for tab in TABS}
    for tab, where in TABS.items():
        counts[tab] = c.execute(f"SELECT count(DISTINCT {ITEM_KEY}) FROM import_events e WHERE e.reviewed_at IS NULL AND {where}").fetchone()[0]
    return counts


def _has_stale(c) -> bool:
    for et, table in {**TABLE, "vinyl": "vinyl_holdings"}.items():
        if c.execute(f"SELECT 1 FROM import_events WHERE reviewed_at IS NULL AND entity_type = ? "
                     f"AND entity_id IS NOT NULL AND entity_id NOT IN (SELECT id FROM {table}) LIMIT 1", (et,)).fetchone():
            return True
    return c.execute("""SELECT 1 FROM import_events e LEFT JOIN albums al ON al.id = e.entity_id
                        WHERE e.reviewed_at IS NULL AND e.entity_type = 'cover'
                          AND (al.id IS NULL OR al.cover_status IS NOT NULL) LIMIT 1""").fetchone() is not None


def _ensure_settled():
    with read_conn() as c:
        if not _has_stale(c):
            return
    with write_tx() as c:
        settle_gone(c)


@route("GET", "/api/imports/summary")
def summary(req):
    _ensure_settled()
    with read_conn() as c:
        runs = c.execute("SELECT r.id, r.source, r.started_at, r.finished_at, r.summary_json, "
                         "(SELECT count(*) FROM import_events e WHERE e.run_id = r.id AND e.reviewed_at IS NULL) "
                         "FROM import_runs r ORDER BY r.id DESC LIMIT 30").fetchall()
        return {"pending": pending_counts(c),
                "runs": [{"id": i, "source": s, "startedAt": a, "finishedAt": f, "summary": json.loads(j) if j else None, "pending": p}
                         for i, s, a, f, j, p in runs]}


# -- Enrichment --------------------------------------------------------------------------------

def _plays(c, col: str, ids) -> dict[int, int]:
    ids = list({i for i in ids if i})
    if not ids:
        return {}
    return dict(c.execute(f"SELECT {col}, count(*) FROM scrobbles WHERE {col} IN ({_in(ids)}) GROUP BY {col}", ids).fetchall())


def _artists(c, ids) -> dict[int, dict]:
    ids = list({i for i in ids if i})
    if not ids:
        return {}
    plays = _plays(c, "artist_id", ids)
    return {i: {"artistId": i, "name": n, "mbid": m, "plays": plays.get(i, 0)}
            for i, n, m in c.execute(f"SELECT id, name, mbid FROM artists WHERE id IN ({_in(ids)})", ids)}


def _albums(c, ids) -> dict[int, dict]:
    ids = list({i for i in ids if i})
    if not ids:
        return {}
    plays = _plays(c, "album_id", ids)
    out = {i: {"albumId": i, "title": t, "year": y, "mbid": m, "artistId": a, "artistName": an, "plays": plays.get(i, 0), "releases": []}
           for i, t, y, m, a, an in c.execute(f"SELECT al.id, al.title, al.year, al.mbid, ar.id, ar.name FROM albums al "
                                               f"JOIN artists ar ON ar.id = al.artist_id WHERE al.id IN ({_in(ids)})", ids)}
    for aid, rel in c.execute(f"SELECT album_id, release_mbid FROM album_releases WHERE album_id IN ({_in(ids)}) ORDER BY id", ids):
        out[aid]["releases"].append(rel)
    return out


def _songs(c, ids) -> dict[int, dict]:
    ids = list({i for i in ids if i})
    if not ids:
        return {}
    plays = _plays(c, "song_id", ids)
    return {i: {"songId": i, "title": t, "mbid": m, "artistId": a, "artistName": an, "albumId": al, "albumTitle": alt, "plays": plays.get(i, 0)}
            for i, t, m, a, an, al, alt in c.execute(
                f"SELECT s.id, s.title, s.mbid, ar.id, ar.name, al.id, al.title FROM songs s JOIN artists ar ON ar.id = s.artist_id "
                f"LEFT JOIN albums al ON al.id = s.album_id WHERE s.id IN ({_in(ids)})", ids)}


PROFILE = {"artist": _artists, "album": _albums, "song": _songs, "cover": _albums}


def _artist_hints(c, items) -> None:
    """Existing artists with a near-identical name (a new "Motorhead" beside "Motörhead")."""
    new = [it for it in items if it["kind"] == "new_artist" and it["entity"]]
    if not new:
        return
    rows = c.execute("SELECT id, name FROM artists").fetchall()
    ids, names = [r[0] for r in rows], [normalize_artist_name(r[1]) for r in rows]
    hint_ids = defaultdict(list)
    for it in new:
        me = it["entityId"]
        for _, score, idx in process.extract(normalize_artist_name(it["entity"]["name"]), names, scorer=fuzz.ratio, score_cutoff=87, limit=6):
            if ids[idx] != me:
                hint_ids[me].append((ids[idx], round(score)))
    prof = _artists(c, [i for v in hint_ids.values() for i, _ in v])
    for it in new:
        it["hints"] = [{**prof[i], "score": s} for i, s in hint_ids.get(it["entityId"], []) if i in prof]


def _title_hints_words(title: str) -> list[str]:
    return [w for w in base_key(title).split() if w not in ("the", "a", "an")]


def _title_contains(a: str, b: str) -> bool:
    """One album title's words are all, in order, inside the other's (and it's a real title, not "Live")."""
    wa, wb = _title_hints_words(a), _title_hints_words(b)
    short, long_ = (wa, wb) if len(wa) <= len(wb) else (wb, wa)
    if not short or len(short) == len(long_) or len("".join(short)) < 5:
        return False
    n = len(short)
    return any(long_[i:i + n] == short for i in range(len(long_) - n + 1))


def _title_hints(c, items, kind, table) -> None:
    """Same artist, same base title (a new "Vol 4 (Remaster)" beside "Vol. 4")."""
    new = [it for it in items if it["kind"] == kind and it["entity"]]
    by_artist = defaultdict(list)
    for it in new:
        by_artist[it["entity"]["artistId"]].append(it)
    hint_ids, reasons = {}, {}
    for artist_id, its in by_artist.items():
        rows = c.execute(f"SELECT id, title FROM {table} WHERE artist_id = ?", (artist_id,)).fetchall()
        keyed = defaultdict(list)
        for i, t in rows:
            keyed[base_key(t)].append(i)
        for it in its:
            hint_ids[it["entityId"]] = [i for i in keyed.get(base_key(it["entity"]["title"]), []) if i != it["entityId"]]
            if table == "songs":   # and the near-matches the duplicates queue would pair it with ("Total Hate '95")
                for i, why in dupes.near_titles(it["entity"]["title"], [r for r in rows if r[0] != it["entityId"] and r[0] not in hint_ids[it["entityId"]]]):
                    hint_ids[it["entityId"]].append(i)
                    reasons[i] = why
            else:   # and an album whose title holds the other's whole ("MTV Unplugged" / "Unplugged") -- a hint only
                for i, t in rows:
                    if i != it["entityId"] and i not in hint_ids[it["entityId"]] and _title_contains(it["entity"]["title"], t):
                        hint_ids[it["entityId"]].append(i)
                        reasons[i] = "contains"
    prof = PROFILE[kind.split("_")[1]](c, [i for v in hint_ids.values() for i in v])
    for it in new:
        it["hints"] = [{**prof[i], **({"why": reasons[i]} if i in reasons else {})} for i in hint_ids.get(it["entityId"], []) if i in prof]


def _single_hints(c, items) -> None:
    """A new album that is really a lead single of an album you have (singles.py) -- folding it
    in (Workbench / Albums > Singles) also routes the single's future plays to the album."""
    new = {it["entityId"]: it for it in items if it["kind"] == "new_album" and it["entity"]}
    if not new:
        return
    artist_ids = sorted({it["entity"]["artistId"] for it in new.values()})
    for x in singles.find_singles(c, artist_ids=artist_ids, album_ids=list(new)):
        if x["kind"] != "fold":                                        # a single with B-sides is a release of its own
            continue
        new[x["singleId"]]["single"] = {"albumId": x["target"]["albumId"], "title": x["target"]["title"], "artistId": x["artistId"]}
        new[x["singleId"]]["warning"] = (f"Looks like a single from “{x['target']['title']}” — fold it in from the Workbench or "
                                         f"Albums › Singles rather than accepting it as an album.")


def _flag_doubtful_artists(c, items) -> None:
    """A new artist whose imported MBID MusicBrainz itself contradicts (an edition of theirs is
    credited to a different artist) -- Last.fm's artist ids are occasionally just wrong."""
    new = {it["entityId"]: it for it in items if it["kind"] == "new_artist" and it["entity"]}
    if not new:
        return
    for artist_id, detail in c.execute(
            f"SELECT json_extract(detail_json, '$.artistId'), detail_json FROM import_events WHERE kind = 'suspect' AND reviewed_at IS NULL "
            f"AND json_extract(detail_json, '$.reason') = 'release-credited-elsewhere' AND json_extract(detail_json, '$.artistId') IN ({_in(new)})",
            list(new)):
        rg = json.loads(detail).get("releaseGroup") or {}
        new[artist_id]["warning"] = (f"MusicBrainz credits one of their editions to “{rg.get('artistCredit') or 'another artist'}” — "
                                     f"the MBID the import gave this artist may be wrong (see the Check item).")


def _collapse_repeats(items) -> list:
    """The same "Check" raised by several imports (each Last.fm pull re-sees the same mismatch) is shown
    once, newest first, carrying every event id in `sameIds` so one decision settles them all."""
    out, seen = [], {}
    for it in items:
        d = it["detail"]
        key = (it["entityType"], it["entityId"], d.get("reason"), d.get("mbid")) if it["kind"] == "suspect" and d.get("reason") == "artist-mbid-differs" else None
        if key and key in seen:
            first = seen[key]
            first["sameIds"].append(it["id"])
            first["sources"] = sorted(set(first["sources"]) | {it["source"]})
            first["firstAt"] = it["at"]
            continue
        it["sameIds"], it["sources"], it["firstAt"] = [it["id"]], [it["source"]], it["at"]
        if key:
            seen[key] = it
        out.append(it)
    return out


def _mb_artist_cached(mbid):
    """MusicBrainz's name / disambiguation for an artist id, only if already cached (never fetches)."""
    if not mbid:
        return None
    found, a = mbcache.peek(f"lookup:artist:{mbid}")
    return _mb_artist_view(a) if found and a else None


def _mb_artist_view(a) -> dict:
    return {"mbid": a.get("mbid"), "name": a.get("name"), "disambiguation": a.get("disambiguation") or "",
            "type": a.get("type"), "country": a.get("country")}


def _artist_id_sides(items) -> None:
    for it in items:
        if it["kind"] == "suspect" and it["detail"].get("reason") == "artist-mbid-differs":
            it["theirs"] = _mb_artist_cached(it["detail"].get("mbid"))
            it["yours"] = _mb_artist_cached(it["entity"]["mbid"] if it["entity"] else it["detail"].get("localMbid"))


def _is_clean(it) -> bool:
    """Pre-ticked for bulk accept: nothing here suggests it's anything but what it says."""
    if it["kind"] in ("new_artist", "new_album", "new_song"):
        return not it["hints"] and not it.get("warning")
    if it["kind"] == "new_holding":
        return True  # its new album / artist (if any) are their own items
    if it["kind"] == "edition_linked":
        e = it["entity"]
        return bool(e and e["mbid"] and e["mbid"] == it["detail"].get("releaseGroup"))
    if it["kind"] == "new_cover":   # still the id it was fetched by; the picture itself is what you're checking
        e = it["entity"]
        return bool(e and e["mbid"] and e["mbid"] == it["detail"].get("mbid") and it.get("hasFile"))
    return False


@route("GET", "/api/imports/inbox")
def inbox(req):
    tab = req.str("tab") or "artists"
    if tab not in TABS:
        raise ApiError("unknown tab", 404)
    reviewed = req.str("reviewed") == "1"
    _ensure_settled()
    with read_conn() as c:
        rows = c.execute(
            f"SELECT e.id, e.run_id, r.source, e.kind, e.entity_type, e.entity_id, e.detail_json, e.created_at, e.reviewed_at "
            f"FROM import_events e JOIN import_runs r ON r.id = e.run_id "
            f"WHERE {TABS[tab]} AND e.reviewed_at IS {'NOT' if reviewed else ''} NULL ORDER BY e.id DESC LIMIT ?", (LIMIT,)).fetchall()
        items = [{"id": i, "runId": run, "source": src, "kind": k, "entityType": et, "entityId": eid, "detail": json.loads(d or "{}"),
                  "at": at, "reviewedAt": rv, "hints": []} for i, run, src, k, et, eid, d, at, rv in rows]
        # everything each item mentions, profiled in one query per type
        want = defaultdict(set)
        for it in items:
            if it["entityType"] in PROFILE and it["entityId"]:
                want[it["entityType"]].add(it["entityId"])
            d = it["detail"]
            if it["kind"] == "mbid_clash" and d.get("holderId"):
                want[it["entityType"]].add(d["holderId"])
            if d.get("artistId"):
                want["artist"].add(d["artistId"])
            if d.get("albumId"):
                want["album"].add(d["albumId"])
        prof = {t: PROFILE[t](c, ids) for t, ids in want.items()}
        for it in items:
            it["entity"] = prof.get(it["entityType"], {}).get(it["entityId"])
            d = it["detail"]
            if it["kind"] == "mbid_clash":
                it["holder"] = prof.get(it["entityType"], {}).get(d.get("holderId"))
            if d.get("artistId"):
                it["artist"] = prof["artist"].get(d["artistId"])
        _artist_hints(c, items)
        _flag_doubtful_artists(c, items)
        _title_hints(c, items, "new_album", "albums")
        _title_hints(c, items, "new_song", "songs")
        _single_hints(c, items)
        items = _collapse_repeats(items)
        _artist_id_sides(items)
        for it in items:
            if it["kind"] == "new_cover":
                it["hasFile"] = covers.pending_path(it["entityId"]).is_file() if not it["reviewedAt"] else covers.has_local_cover(it["entityId"])
            it["clean"] = _is_clean(it)
        items.sort(key=lambda it: (it["clean"], -it["id"]))  # the ones needing a decision first; bulk-tickable after
        total = c.execute(f"SELECT count(DISTINCT {ITEM_KEY}) FROM import_events e WHERE {TABS[tab]} AND e.reviewed_at IS {'NOT' if reviewed else ''} NULL").fetchone()[0]
        out = {"items": items, "total": total, "pending": pending_counts(c)}
        if tab == "covers":
            out["storage"] = {**covers.storage(), "small": covers.SMALL, "full": covers.FULL, "fullSizePlays": covers.FULL_SIZE_PLAYS}
        return out


# -- Actions -----------------------------------------------------------------------------------

@route("POST", "/api/imports/review", mutating=True)
def review(req):
    ids = [int(i) for i in (req.body.get("ids") or [])]
    if not ids:
        raise ApiError("ids is required")
    with write_tx() as c:
        n = c.execute(f"UPDATE import_events SET reviewed_at = datetime('now') WHERE reviewed_at IS NULL AND id IN ({_in(ids)})", ids).rowcount
    return {"reviewed": n, "undo": {"kind": "inbox", "id": ids}}


@route("POST", "/api/imports/accept", mutating=True)
def accept(req):
    """"Accept ticked": each item as its kind means it. A "Changed on Discogs" item is applied (Discogs' values onto
    your record, journaled) -- accepting it never means "keep mine", which has its own button. A new cover is put in
    place. Everything else is marked reviewed. One undo for the lot."""
    ids = [int(i) for i in (req.body.get("ids") or [])]
    if not ids:
        raise ApiError("ids is required")
    undo, applied, placed, moved_covers = [], 0, 0, []
    try:
        with write_tx() as c:
            rows = c.execute(f"SELECT id, kind, entity_id, detail_json FROM import_events WHERE reviewed_at IS NULL AND id IN ({_in(ids)})", ids).fetchall()
            # Apply DB-only holding edits first so a validation failure never leaves cover files moved on disk.
            for event_id, kind, entity_id, detail in rows:
                if kind == "holding_changed":
                    changes = {f: v[1] for f, v in json.loads(detail).get("changes", {}).items()}
                    if changes:
                        edit = merge.edit_entity(c, "vinyl", entity_id, changes, "Discogs import: changed on Discogs")
                        if edit["editId"]:
                            undo.append({"kind": "edit", "id": edit["editId"]})
                            applied += 1
            for event_id, kind, entity_id, detail in rows:
                if kind == "new_cover":
                    if covers.accept_pending(c, entity_id):
                        moved_covers.append(entity_id)
                        undo.append({"kind": "cover", "id": entity_id})
                        placed += 1
            settled = [r[0] for r in rows]
            if settled:
                c.execute(f"UPDATE import_events SET reviewed_at = datetime('now') WHERE id IN ({_in(settled)})", settled)
                undo.append({"kind": "inbox", "id": settled})
    except Exception:
        for album_id in moved_covers:
            src = covers.COVERS_DIR / f"{int(album_id)}.jpg"
            if src.is_file():
                covers.PENDING_DIR.mkdir(parents=True, exist_ok=True)
                src.replace(covers.pending_path(album_id))
        raise
    return {"reviewed": len(settled), "applied": applied, "covers": placed, "undo": {"kind": "batch", "id": undo}}


def unreview(c, ids) -> int:
    return c.execute(f"UPDATE import_events SET reviewed_at = NULL WHERE id IN ({_in(ids)})", list(ids)).rowcount


@route("POST", "/api/imports/reject-cover", mutating=True)
def reject_cover(req):
    """A new cover that's wrong: set aside, the album marked cover-rejected (no import fetches it again; the
    Albums > Covers tab moves on to another album too), and the item settled. One undo."""
    event_id = req.int("eventId", required=True)
    with write_tx() as c:
        row = c.execute("SELECT kind, entity_id, reviewed_at FROM import_events WHERE id = ? AND entity_type = 'cover'", (event_id,)).fetchone()
        if not row or row[0] != "new_cover":
            raise ApiError("that item isn't a new cover", 404)
        if row[2]:
            raise ApiError("already reviewed", 409)
        album_id = row[1]
        undo = []
        name = covers.reject_pending(album_id)
        if name:
            undo.append({"kind": "cover", "id": album_id, "file": name})
        cur = c.execute("INSERT OR IGNORE INTO review_marks (entity_type, entity_id, mark) VALUES ('album', ?, ?)", (album_id, COVER_REJECTED))
        if cur.rowcount:
            undo.append({"kind": "mark", "id": cur.lastrowid})
        c.execute("UPDATE import_events SET reviewed_at = datetime('now') WHERE id = ?", (event_id,))
        undo.append({"kind": "inbox", "id": [event_id]})
    return {"albumId": album_id, "undo": {"kind": "batch", "id": undo}}


@route("POST", "/api/imports/apply-holding", mutating=True)
def apply_holding(req):
    """A "Changed on Discogs" item: copy the export's values onto your record (journaled, undoable) and
    settle the item. `fields` (optional) applies only some of them."""
    event_id = req.int("eventId", required=True)
    only = set(req.body.get("fields") or [])
    with write_tx() as c:
        row = c.execute("SELECT kind, entity_id, detail_json, reviewed_at FROM import_events WHERE id = ? AND entity_type = 'vinyl'", (event_id,)).fetchone()
        if not row or row[0] != "holding_changed":
            raise ApiError("that item isn't a Discogs change", 404)
        changes = {f: v[1] for f, v in json.loads(row[2]).get("changes", {}).items() if not only or f in only}
        if not changes:
            raise ApiError("nothing to apply")
        edit = merge.edit_entity(c, "vinyl", row[1], changes, "Discogs import: changed on Discogs")
        reviewed = c.execute("UPDATE import_events SET reviewed_at = datetime('now') WHERE id = ? AND reviewed_at IS NULL", (event_id,)).rowcount
    undo = ([{"kind": "edit", "id": edit["editId"]}] if edit["editId"] else []) + ([{"kind": "inbox", "id": [event_id]}] if reviewed else [])
    return {"holdingId": row[1], "applied": list(edit["changes"]), "undo": {"kind": "batch", "id": undo}}


@route("POST", "/api/imports/resolve-release", mutating=True)
def resolve_release(req):
    """Politely look up one unresolved_release Inbox item on MusicBrainz (paced <=1 req/s, cached
    in mb_cache, network outside any write transaction) and apply the result safely:
      - not on MusicBrainz -> updates why so it won't claim a future import will retry it;
      - credited to another artist -> settles this item and raises release-credited-elsewhere;
      - release group already held by another album -> settles this item and raises mbid_clash
        so the user can review and merge;
      - clean match -> links album_releases, sets albums.mbid via merge.edit_entity if NULL
        (journaled & undoable), and settles all open unresolved_release items for that release."""
    event_id = req.int("eventId", required=True)
    with read_conn() as c:
        row = c.execute(
            "SELECT e.run_id, r.source, e.kind, e.entity_type, e.entity_id, e.detail_json, e.reviewed_at "
            "FROM import_events e JOIN import_runs r ON r.id = e.run_id WHERE e.id = ?", (event_id,),
        ).fetchone()
        if not row or row[2] != "unresolved_release":
            raise ApiError("that item isn't an unresolved release", 404)
        if row[6]:
            raise ApiError("already reviewed", 409)
        run_id, source, _kind, _et, album_id, detail_raw, _rev = row
        detail = json.loads(detail_raw or "{}")
        release_mbid = (detail.get("release") or "").strip()
        if not release_mbid:
            raise ApiError("that item has no release MBID to look up", 400)
        al = c.execute("SELECT id, artist_id, title, mbid FROM albums WHERE id = ?", (album_id,)).fetchone() if album_id else None
        if not al:
            raise ApiError("that album has since been merged or removed", 404)
        cached_rg = release_group_for(c, release_mbid)

    # Network lookup outside any write transaction (releases.resolve throttles <=1 req/s and caches in mb_cache).
    if cached_rg is False:
        from common import connect as db_connect
        net_conn = db_connect()
        try:
            rg = releases.resolve(net_conn, release_mbid)
        except Exception as exc:
            raise ApiError(f"MusicBrainz lookup failed: {exc}", 502)
        finally:
            net_conn.close()
    else:
        rg = cached_rg

    with write_tx() as c:
        al = c.execute("SELECT id, artist_id, title, mbid FROM albums WHERE id = ?", (album_id,)).fetchone()
        if not al:
            raise ApiError("that album has since been merged or removed", 404)
        _, artist_id, album_title, album_mbid = al
        open_ids = [r[0] for r in c.execute(
            "SELECT id FROM import_events WHERE kind = 'unresolved_release' AND reviewed_at IS NULL "
            "AND json_extract(detail_json, '$.release') = ?", (release_mbid,),
        )]
        if not open_ids:
            raise ApiError("already reviewed", 409)

        if not rg:
            new_detail = json.dumps({**detail, "why": "not on MusicBrainz"})
            c.execute(f"UPDATE import_events SET detail_json = ? WHERE id IN ({_in(open_ids)})", [new_detail, *open_ids])
            return {"status": "not_found", "release": release_mbid, "albumId": album_id, "albumTitle": album_title}

        other = credit_mismatch(c, artist_id, release_mbid)
        if other:
            c.execute(f"UPDATE import_events SET reviewed_at = datetime('now') WHERE id IN ({_in(open_ids)})", open_ids)
            if not c.execute("SELECT 1 FROM import_events WHERE kind = 'suspect' AND json_extract(detail_json, '$.release') = ?",
                             (release_mbid,)).fetchone():
                c.execute(
                    "INSERT INTO import_events (run_id, kind, entity_type, entity_id, detail_json) VALUES (?, 'suspect', 'artist', ?, ?)",
                    (run_id, artist_id, json.dumps({
                        "reason": "release-credited-elsewhere", "release": release_mbid,
                        "title": detail.get("title") or album_title, "artistId": artist_id, "releaseGroup": other,
                    })),
                )
            return {"status": "credit_mismatch", "release": release_mbid, "albumId": album_id, "albumTitle": album_title,
                    "releaseGroup": other}

        holder = c.execute("SELECT id, title FROM albums WHERE mbid = ? AND id != ?", (rg, album_id)).fetchone()
        if holder:
            c.execute(f"UPDATE import_events SET reviewed_at = datetime('now') WHERE id IN ({_in(open_ids)})", open_ids)
            c.execute(
                "INSERT INTO import_events (run_id, kind, entity_type, entity_id, detail_json) VALUES (?, 'mbid_clash', 'album', ?, ?)",
                (run_id, album_id, json.dumps({"mbid": rg, "holderId": holder[0]})),
            )
            return {"status": "clash", "release": release_mbid, "releaseGroup": rg, "albumId": album_id, "albumTitle": album_title,
                    "holderId": holder[0], "holderTitle": holder[1]}

        if album_mbid and album_mbid != rg:
            c.execute(f"UPDATE import_events SET reviewed_at = datetime('now') WHERE id IN ({_in(open_ids)})", open_ids)
            c.execute(
                "INSERT INTO import_events (run_id, kind, entity_type, entity_id, detail_json) VALUES (?, 'edition_linked', 'album', ?, ?)",
                (run_id, album_id, json.dumps({"release": release_mbid, "releaseGroup": rg,
                                               "title": detail.get("title") or album_title, "how": "title"})),
            )
            return {"status": "different_mbid", "release": release_mbid, "releaseGroup": rg,
                    "albumId": album_id, "albumTitle": album_title, "albumMbid": album_mbid}

        c.execute("INSERT OR IGNORE INTO album_releases (release_mbid, album_id, title, source) VALUES (?, ?, ?, ?)",
                  (release_mbid, album_id, detail.get("title") or album_title, source))
        undo = []
        mbid_set = False
        if not album_mbid:
            edit = merge.edit_entity(c, "album", album_id, {"mbid": rg}, "inbox: resolved release on MusicBrainz")
            if edit["editId"]:
                undo.append({"kind": "edit", "id": edit["editId"]})
                mbid_set = True
        c.execute(f"UPDATE import_events SET reviewed_at = datetime('now') WHERE id IN ({_in(open_ids)})", open_ids)
        undo.append({"kind": "inbox", "id": open_ids})
    return {"status": "resolved", "release": release_mbid, "releaseGroup": rg, "albumId": album_id,
            "albumTitle": album_title, "mbidSet": mbid_set, "undo": {"kind": "batch", "id": undo}}


@route("POST", "/api/imports/merge", mutating=True)
def merge_into(req):
    """Merge the item's artist/album/song into an existing one (a hint, or an mbid clash's holder),
    and settle the item. `otherId` instead keeps the item's own (new) one and merges that existing one
    into it -- e.g. the new plain "Bathory Aria" absorbing "Bathory Aria - Remixed and Remastered".
    Undoable as one batch from the toast."""
    event_id = req.int("eventId", required=True)
    keep_id, other_id = req.int("keepId"), req.int("otherId")
    if bool(keep_id) == bool(other_id):
        raise ApiError("give keepId (merge the new one into it) or otherId (merge it into the new one)")
    with write_tx() as c:
        row = c.execute("SELECT entity_type, entity_id FROM import_events WHERE id = ?", (event_id,)).fetchone()
        if not row or row[0] not in TABLE or not row[1]:
            raise ApiError("that item has nothing to merge", 404)
        entity_type, item_id = row
        absorbed_id, keep_id = (item_id, keep_id) if keep_id else (other_id, item_id)
        if absorbed_id == keep_id:
            raise ApiError("can't merge something into itself")
        fn = {"artist": merge.merge_artists, "album": merge.merge_albums, "song": merge.merge_songs}[entity_type]
        result = fn(c, absorbed_id, keep_id)
        settled = [r[0] for r in c.execute("SELECT id FROM import_events WHERE reviewed_at IS NULL AND entity_type = ? AND entity_id = ?",
                                           (entity_type, absorbed_id))]
        if other_id:   # the item's own entity survives: this item is settled by the merge too
            settled += [i for (i,) in c.execute("SELECT id FROM import_events WHERE id = ? AND reviewed_at IS NULL", (event_id,))]
        c.execute(f"UPDATE import_events SET reviewed_at = datetime('now') WHERE id IN ({_in(settled)})", settled)
    return {**result, "undo": {"kind": "batch", "id": [{"kind": "merge", "id": result["logId"]}, {"kind": "inbox", "id": settled}]}}


# -- "Same name, different MusicBrainz artist" ----------------------------------------------------

EVIDENCE_LIMIT = 300


def _open_same(c, event_id: int):
    """The item and every open copy of it (the same check raised by other imports)."""
    row = c.execute("SELECT kind, entity_type, entity_id, detail_json FROM import_events WHERE id = ?", (event_id,)).fetchone()
    if not row or row[0] != "suspect" or json.loads(row[3]).get("reason") != "artist-mbid-differs":
        raise ApiError("that item isn't an artist id check", 404)
    detail = json.loads(row[3])
    ids = [r[0] for r in c.execute(
        "SELECT id FROM import_events WHERE reviewed_at IS NULL AND kind = 'suspect' AND entity_type = 'artist' AND entity_id = ? "
        "AND json_extract(detail_json, '$.reason') = 'artist-mbid-differs' AND json_extract(detail_json, '$.mbid') = ?",
        (row[2], detail["mbid"]))]
    return row[2], detail, ids


@route("GET", "/api/imports/artist-id-evidence")
def artist_id_evidence(req):
    """What the other id was attached to: the Last.fm plays and setlist.fm gigs (as headliner, or as the
    artist of a song covered) that carried it, from the raw import rows. Plus both ids as MusicBrainz
    describes them -- a lookup each, cached, through the paced client."""
    event_id = req.int("eventId", required=True)
    sides_only = req.str("sidesOnly") == "1"
    with read_conn() as c:
        artist_id, d, _ = _open_same(c, event_id)
        me = c.execute("SELECT name, mbid FROM artists WHERE id = ?", (artist_id,)).fetchone()
        if not me:
            raise ApiError("that artist has since been merged or removed", 404)
        mbid = d["mbid"]
        plays, gigs, your_plays = [], [], 0
        if not sides_only:
            seen = set()
            if c.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'staging_listenbrainz_rows'").fetchone():
                for raw in c.execute("SELECT raw_json FROM staging_listenbrainz_rows WHERE instr(raw_json, ?) > 0 ORDER BY id DESC", (mbid,)):
                    r = json.loads(raw[0])
                    tm = r.get("track_metadata") or {}
                    ai = tm.get("additional_info") or {}
                    mm = tm.get("mbid_mapping") or {}
                    ambids = (ai.get("artist_mbids") or []) or (mm.get("artist_mbids") or [])
                    uts = r.get("listened_at")
                    if (ambids[0] if ambids else None) != mbid or not uts or ("lb", uts) in seen:
                        continue
                    seen.add(("lb", uts))
                    plays.append({"uts": int(uts), "track": tm.get("track_name"), "album": tm.get("release_name") or None})
            for raw in c.execute("SELECT raw_json FROM staging_lastfm_rows WHERE instr(raw_json, ?) > 0 ORDER BY id DESC", (mbid,)):
                r = json.loads(raw[0])
                uts = (r.get("date") or {}).get("uts")
                if (r.get("artist") or {}).get("mbid") != mbid or not uts or ("lfm", uts) in seen:
                    continue
                seen.add(("lfm", uts))
                plays.append({"uts": int(uts), "track": r.get("name"), "album": (r.get("album") or {}).get("#text") or None})
            plays.sort(key=lambda p: -p["uts"])
            seen = set()
            for raw in c.execute("SELECT raw_json FROM staging_setlistfm_rows WHERE instr(raw_json, ?) > 0 ORDER BY id DESC", (mbid,)):
                r = json.loads(raw[0])
                if r.get("id") in seen:
                    continue
                seen.add(r.get("id"))
                headliner = (r.get("artist") or {}).get("mbid") == mbid
                songs, as_named = [], None
                for st in ((r.get("sets") or {}).get("set") or []):
                    for song in st.get("song") or []:
                        cover = song.get("cover") or {}
                        if cover.get("mbid") == mbid:
                            songs.append(song.get("name") + (" (tape)" if song.get("tape") else ""))
                            as_named = as_named or cover.get("disambiguation")
                if not headliner and not songs:
                    continue
                raw_date = r.get("eventDate") or ""
                dparts = raw_date.split("-")
                date_str = f"{dparts[2]}-{dparts[1]}-{dparts[0]}" if len(dparts) == 3 else raw_date
                venue = r.get("venue") or {}
                gigs.append({"date": date_str, "headliner": (r.get("artist") or {}).get("name"), "asHeadliner": headliner,
                             "songs": songs, "venue": venue.get("name"), "city": (venue.get("city") or {}).get("name"),
                             "url": r.get("url"), "setlistfmSays": (r.get("artist") or {}).get("disambiguation") if headliner else as_named})
            gigs.sort(key=lambda g: g["date"], reverse=True)
            your_plays = c.execute("SELECT count(*) FROM scrobbles WHERE artist_id = ?", (artist_id,)).fetchone()[0]
    sides = {}
    for side, m in (("theirs", mbid), ("yours", me[1])):
        try:
            a = mbcache.artist(m) if m else None
            sides[side] = _mb_artist_view(a) if a else None
        except Exception:   # MusicBrainz unreachable: the plays still help
            sides[side] = _mb_artist_cached(m)
    if sides_only:
        return {**sides, "artistName": me[0]}
    return {**sides, "artistName": me[0], "yourPlays": your_plays, "playCount": len(plays), "plays": plays[:EVIDENCE_LIMIT], "gigs": gigs}


@route("POST", "/api/imports/artist-id", mutating=True)
def decide_artist_id(req):
    """Settle a "same name, different MusicBrainz artist" check one way or the other (all its copies):
      keep   -- your id is right, the import's is wrong: remembered as wrong for this artist so imports
                stop raising it. Nothing moves (those plays/gigs were filed under your artist already).
      switch -- your id is wrong: the artist takes the import's id (journaled edit), and your old id is
                remembered as wrong in turn, since a source may still send it.
    "Both are this artist" is the existing MusicBrainz alias (/api/artists/mb-alias) + /review."""
    event_id, decision = req.int("eventId", required=True), req.str("decision")
    if decision not in ("keep", "switch"):
        raise ApiError("decision must be keep or switch")
    undo = []
    with write_tx() as c:
        artist_id, d, ids = _open_same(c, event_id)
        if not ids:
            raise ApiError("already decided", 409)
        name, local = c.execute("SELECT name, mbid FROM artists WHERE id = ?", (artist_id,)).fetchone()
        wrong = d["mbid"]
        if decision == "switch":
            if not local or local == d["mbid"]:
                raise ApiError(f"{name} already has that id")
            try:
                edit = merge.edit_entity(c, "artist", artist_id, {"mbid": d["mbid"]}, f"inbox: {d.get('source') or 'import'}'s artist id was right")
            except merge.MergeError as exc:
                if exc.code == "mbid_conflict":
                    raise ApiError(f"“{exc.conflict['name']}” in your library already has that id — merge the two artists instead.", 409)
                raise
            if edit["editId"]:
                undo.append({"kind": "edit", "id": edit["editId"]})
            c.execute("UPDATE suggestions SET status = CASE WHEN mbid = ? THEN 'accepted' ELSE 'rejected' END, decided_at = datetime('now') "
                      "WHERE entity_type = 'artist' AND entity_id = ? AND status = 'pending'", (d["mbid"], artist_id))
            c.execute("DELETE FROM review_marks WHERE entity_type = 'artist' AND entity_id = ? AND mark IN ('verified:artist-mbid', ?)",
                      (artist_id, WRONG_MBID_MARK + d["mbid"]))
            wrong = local
        cur = c.execute("INSERT OR IGNORE INTO review_marks (entity_type, entity_id, mark) VALUES ('artist', ?, ?)",
                        (artist_id, WRONG_MBID_MARK + wrong))
        if cur.rowcount:
            undo.append({"kind": "mark", "id": cur.lastrowid})
        c.execute(f"UPDATE import_events SET reviewed_at = datetime('now') WHERE id IN ({_in(ids)})", ids)
        undo.append({"kind": "inbox", "id": ids})
    return {"artistId": artist_id, "name": name, "mbid": d["mbid"] if decision == "switch" else local, "undo": {"kind": "batch", "id": undo}}
