"""Cross-cutting endpoints: landing-page counts, the activity feed + undo, suggestion
accept/reject, background sweeps, review marks and publish status."""
import json
import uuid

import merge
import suggest
from api.core import ApiError, read_conn, route, write_tx
from common import DB_OVERRIDDEN, DB_PATH, ROOT, citadel_origins

PUBLIC_DB = ROOT / "site" / "public" / "music.sqlite"

# Set by server.py at startup -- the same jobs dict /status/<id> reads from.
JOBS: dict = {}
JOBS_LOCK = None


@route("GET", "/api/overview")
def overview(req):
    import album_years
    with read_conn() as c:
        one = lambda sql: c.execute(sql).fetchone()[0]  # noqa: E731
        tables = {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        al_cols = {r[1] for r in c.execute("PRAGMA table_info(albums)")}
        so_cols = {r[1] for r in c.execute("PRAGMA table_info(songs)")}
        rt_expr = "coalesce(sum(al.release_type IS NOT NULL), 0)" if "release_type" in al_cols else "0"
        len_expr = "coalesce(sum(so.length_ms IS NOT NULL), 0)" if "length_ms" in so_cols else "0"
        cov_row = c.execute(
            f"""SELECT count(*),
                       coalesce(sum(ar.mbid IS NOT NULL), 0),
                       coalesce(sum(al.mbid IS NOT NULL), 0),
                       coalesce(sum(al.year IS NOT NULL), 0),
                       {rt_expr},
                       coalesce(sum(al.cover_status = 'ok'), 0),
                       {len_expr}
                FROM scrobbles s
                LEFT JOIN artists ar ON ar.id = s.artist_id
                LEFT JOIN albums al ON al.id = s.album_id
                LEFT JOIN songs so ON so.id = s.song_id"""
        ).fetchone()
        genre_cov = one(
            "SELECT count(*) FROM scrobbles s WHERE s.album_id IS NOT NULL AND EXISTS (SELECT 1 FROM album_genres ag WHERE ag.album_id = s.album_id)"
        ) if "album_genres" in tables else 0
        vinyl_cov = one(
            """SELECT count(*) FROM scrobbles s WHERE s.album_id IN (
                   SELECT album_id FROM vinyl_holdings
                   UNION SELECT part_album_id FROM album_parts WHERE album_id IN (SELECT album_id FROM vinyl_holdings)
               )"""
        ) if "album_parts" in tables else one(
            "SELECT count(*) FROM scrobbles s WHERE EXISTS (SELECT 1 FROM vinyl_holdings vh WHERE vh.album_id = s.album_id)"
        )
        live_cov = one(
            "SELECT count(*) FROM scrobbles s WHERE s.song_id IS NOT NULL AND EXISTS (SELECT 1 FROM setlist_songs ss WHERE ss.song_id = s.song_id)"
        )
        return {
            "artists": {
                "missingMbid": one("SELECT count(DISTINCT artist_id) FROM scrobbles sc JOIN artists ar ON ar.id = sc.artist_id WHERE ar.mbid IS NULL"),
                "pendingSuggestions": one("SELECT count(DISTINCT s.entity_id) FROM suggestions s JOIN artists ar ON ar.id = s.entity_id "
                                         "WHERE s.entity_type = 'artist' AND s.status = 'pending' AND ar.mbid IS NULL"),
                "total": one("SELECT count(*) FROM artists"),
            },
            "vinyl": {
                "total": one("SELECT count(*) FROM vinyl_holdings"),
                "missingAlbumMbid": one("SELECT count(*) FROM vinyl_holdings vh JOIN albums al ON al.id = vh.album_id WHERE al.mbid IS NULL AND NOT EXISTS (SELECT 1 FROM album_parts ap WHERE ap.album_id = al.id)"),
                "missingCover": one("SELECT count(*) FROM vinyl_holdings vh JOIN albums al ON al.id = vh.album_id WHERE coalesce(al.cover_status, '') != 'ok'"),
            },
            "albums": {
                "total": one("SELECT count(*) FROM albums"),
                "missingMbid": one("SELECT count(*) FROM albums al WHERE al.mbid IS NULL AND NOT EXISTS (SELECT 1 FROM album_parts ap WHERE ap.album_id = al.id)"),
                "merged": one("SELECT count(*) FROM merge_log WHERE entity_type = 'album' AND undone_at IS NULL"),
                "cachedYearsReady": len(album_years.plan(c)),
            },
            "imports": {
                "pending": one("SELECT count(*) FROM import_events WHERE reviewed_at IS NULL"),
                "lastRun": one("SELECT max(started_at) FROM import_runs"),
            },
            "songs": {
                "total": one("SELECT count(*) FROM songs"),
                # live songs with no album and no "no-album" mark -- an upper bound on the Live to-do list
                "liveTodo": one("SELECT count(DISTINCT s.id) FROM setlist_songs ss JOIN songs s ON s.id = ss.song_id WHERE s.album_id IS NULL "
                                "AND NOT EXISTS (SELECT 1 FROM review_marks m WHERE m.entity_type = 'song' AND m.entity_id = s.id AND m.mark LIKE 'no-album:%')"),
                "setlistOnly": one("SELECT count(*) FROM songs s WHERE EXISTS (SELECT 1 FROM setlist_songs x WHERE x.song_id = s.id) "
                                   "AND NOT EXISTS (SELECT 1 FROM scrobbles c WHERE c.song_id = s.id)"),
            },
            "coverage": {
                "totalPlays": cov_row[0],
                "artistMbid": cov_row[1],
                "albumMbid": cov_row[2],
                "year": cov_row[3],
                "releaseType": cov_row[4],
                "cover": cov_row[5],
                "length": cov_row[6],
                "genre": genre_cov,
                "vinyl": vinyl_cov,
                "live": live_cov,
            },
        }


@route("GET", "/api/history")
def history(req):
    limit = min(req.int("limit", 40), 200)
    entity_type = req.str("entityType") or None
    where = "WHERE entity_type = ?" if entity_type else ""
    args = (entity_type,) if entity_type else ()
    with read_conn() as c:
        merges = c.execute(
            f"SELECT id, entity_type, absorbed_name, canonical_name, absorbed_mbid, rows_moved_json, merged_at, undone_at, undo_json IS NOT NULL, batch_id "
            f"FROM merge_log {where} ORDER BY id DESC LIMIT ?", (*args, limit)).fetchall()
        edits = c.execute(
            f"SELECT id, entity_type, entity_id, entity_name, changes_json, reason, created_at, undone_at, batch_id FROM edit_log {where} ORDER BY id DESC LIMIT ?",
            (*args, limit)).fetchall()
    items = [{
        "kind": "merge", "id": r[0], "entityType": r[1], "absorbedName": r[2], "canonicalName": r[3], "absorbedMbid": r[4],
        "rowsMoved": json.loads(r[5]), "at": r[6], "undoneAt": r[7], "undoable": bool(r[8]) and not r[7], "batchId": r[9],
    } for r in merges] + [{
        "kind": "edit", "id": r[0], "entityType": r[1], "entityId": r[2], "name": r[3], "changes": json.loads(r[4]),
        "reason": r[5], "at": r[6], "undoneAt": r[7], "undoable": not r[7], "batchId": r[8],
    } for r in edits]
    items.sort(key=lambda i: i["at"], reverse=True)
    items = items[:limit]
    # reviewed batches (api/batch.py): the page shows each as one undoable step with its merges and
    # edits under it. Unfiltered, every recent batch (some are only marks / dismissals); filtered to
    # an entity type, the ones with something of that type in view.
    in_view = {i["batchId"] for i in items if i["batchId"]}
    with read_conn() as c:
        rows = c.execute("SELECT id, label, summary_json, created_at, undone_at FROM batches ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
    batches = [{"batchId": r[0], "label": r[1], "actions": json.loads(r[2] or "{}").get("actions"), "at": r[3], "undoneAt": r[4]}
               for r in rows if not entity_type or r[0] in in_view]
    return {"items": items, "batches": batches}


@route("POST", "/api/history/undo", mutating=True)
def undo(req):
    kind = req.str("kind")
    ids = req.body.get("ids")
    if kind == "merge" and isinstance(ids, list) and ids:
        # A group merge (several albums into one) undone as one action: newest first, since
        # each later merge may depend on the earlier ones' state -- all or nothing.
        results = []
        with write_tx() as c:
            for log_id in sorted((int(i) for i in ids), reverse=True):
                r = merge.undo_merge(c, log_id)
                c.execute("UPDATE suggestions SET status = 'pending', decided_at = NULL WHERE entity_type = ? AND entity_id = ? AND status != 'pending'",
                          (r["entityType"], r["restoredId"]))
                results.append(r)
        return {"undone": results, "restoredName": ", ".join(r["restoredName"] for r in results)}
    if kind == "edit" and isinstance(ids, list) and ids:
        # A reviewed bulk action (e.g. "link these 40 pressings") undone as one, newest first.
        results = []
        with write_tx() as c:
            for edit_id in sorted((int(i) for i in ids), reverse=True):
                r = merge.undo_edit(c, edit_id)
                reason = c.execute("SELECT reason FROM edit_log WHERE id = ?", (edit_id,)).fetchone()[0] or ""
                if reason.startswith("suggestion:"):
                    c.execute("UPDATE suggestions SET status = 'pending', decided_at = NULL WHERE id = ?", (int(reason.split(":")[1]),))
                results.append(r)
        return {"undone": results, "name": plural_names([r["name"] for r in results])}
    if kind == "batchv2":  # a workbench / queue batch (api/batch.py): undone whole, all or nothing
        from api.batch import undo_batch
        return undo_batch(req.int("id", required=True))
    if kind == "batch":
        # A mixed reviewed batch (merges + edits + marks, e.g. a whole artist's live songs),
        # undone together, newest first.
        items = req.body.get("items") or []
        with write_tx() as c:
            for it in reversed(items):
                k = it.get("kind")
                i = None if isinstance(it.get("id"), list) else int(it.get("id"))
                if k == "merge":
                    r = merge.undo_merge(c, i)
                    c.execute("UPDATE suggestions SET status = 'pending', decided_at = NULL WHERE entity_type = ? AND entity_id = ? AND status != 'pending'",
                              (r["entityType"], r["restoredId"]))
                elif k == "edit":
                    merge.undo_edit(c, i)
                elif k == "mark":
                    c.execute("DELETE FROM review_marks WHERE id = ?", (i,))
                elif k == "inbox":
                    from api.imports import unreview
                    unreview(c, it["id"] if isinstance(it["id"], list) else [it["id"]])
                elif k == "cover":   # an Inbox cover decision: back to waiting for review
                    import covers
                    try:
                        covers.return_to_pending(c, i, it.get("file"))
                    except ValueError as exc:
                        raise ApiError(str(exc))
                else:
                    raise ApiError(f"unknown batch item kind {k!r}")
        return {"undone": len(items), "name": f"{len(items)} change{'' if len(items) == 1 else 's'}"}
    if kind == "remerge":  # undo "un-merge these live versions": fold them back in
        pairs = req.body.get("ids") or []  # [{absorbedId, canonicalId}]
        with write_tx() as c:
            for p in pairs:
                merge.merge_songs(c, int(p["absorbedId"]), int(p["canonicalId"]))
        return {"undone": len(pairs), "name": f"{len(pairs)} song{'' if len(pairs) == 1 else 's'}"}
    if kind == "mbalias":  # undo "also releases as"
        from api.artists import remove_mb_alias
        with write_tx() as c:
            name = remove_mb_alias(c, req.int("id", required=True))
        return {"undone": 1, "name": name or "alias"}
    if kind == "inbox":  # items marked reviewed in the Import inbox go back to pending
        from api.imports import unreview
        with write_tx() as c:
            n = unreview(c, [int(i) for i in (ids or [req.int("id", required=True)])])
        return {"undone": n, "name": f"{n} inbox item{'' if n == 1 else 's'}"}
    if kind == "mark":
        with write_tx() as c:
            row = c.execute("SELECT entity_type, entity_id, mark FROM review_marks WHERE id = ?", (req.int("id", required=True),)).fetchone()
            c.execute("DELETE FROM review_marks WHERE id = ?", (req.int("id"),))
        return {"undone": 1, "name": row[2] if row else "mark"}
    item_id = req.int("id", required=True)
    with write_tx() as c:
        if kind == "merge":
            result = merge.undo_merge(c, item_id)
            # The restored row's decided suggestions go back to pending -- it's live again.
            c.execute("UPDATE suggestions SET status = 'pending', decided_at = NULL WHERE entity_type = ? AND entity_id = ? AND status != 'pending'",
                      (result["entityType"], result["restoredId"]))
        elif kind == "edit":
            result = merge.undo_edit(c, item_id)
            reason = c.execute("SELECT reason FROM edit_log WHERE id = ?", (item_id,)).fetchone()[0] or ""
            if reason.startswith("suggestion:"):
                parts = reason.split(":")
                c.execute("UPDATE suggestions SET status = 'pending', decided_at = NULL WHERE id = ?", (int(parts[1]),))
                if len(parts) >= 3:
                    other_ids = [int(x) for x in parts[2].split(",") if x.strip()]
                    if other_ids:
                        c.execute(f"UPDATE suggestions SET status = 'pending', decided_at = NULL WHERE id IN ({','.join('?' * len(other_ids))})", other_ids)
                else:
                    # legacy edit_log entry without explicit auto-rejected ids
                    c.execute("UPDATE suggestions SET status = 'pending', decided_at = NULL WHERE entity_type = ? AND entity_id = ?",
                              (result["entityType"], result["entityId"]))
        else:
            raise ApiError("kind must be 'merge' or 'edit'")
    return result


def plural_names(names: list[str]) -> str:
    return names[0] if len(names) == 1 else f"{len(names)} items"


# -- Suggestions -----------------------------------------------------------------------------

@route("POST", "/api/suggestions/decide", mutating=True)
def decide_suggestion(req):
    sid, action = req.int("id", required=True), req.str("action")
    if action not in ("accept", "reject"):
        raise ApiError("action must be 'accept' or 'reject'")
    with write_tx() as c:
        row = c.execute("SELECT entity_type, entity_id, mbid, status FROM suggestions WHERE id = ?", (sid,)).fetchone()
        if not row:
            raise ApiError("suggestion not found", 404)
        entity_type, entity_id, mbid, status = row
        if status != "pending":
            raise ApiError(f"already {status}", 409)
        if entity_type == "vinyl" and action == "accept":
            raise ApiError("Vinyl pressing links are accepted via /api/vinyl/link-release.")
        if action == "reject":
            c.execute("UPDATE suggestions SET status = 'rejected', decided_at = datetime('now') WHERE id = ?", (sid,))
            return {"id": sid, "status": "rejected"}
        other_ids = [r[0] for r in c.execute(
            "SELECT id FROM suggestions WHERE entity_type = ? AND entity_id = ? AND id != ? AND status = 'pending'",
            (entity_type, entity_id, sid),
        )]
        reason = f"suggestion:{sid}:{','.join(map(str, other_ids))}"
        try:
            edit = merge.edit_entity(c, entity_type, entity_id, {"mbid": mbid}, reason)
        except merge.MergeError as exc:
            if exc.code == "mbid_conflict":
                raise ApiError(str(exc), 409, "mbid_conflict", conflict=exc.conflict, entityId=entity_id)
            raise
        c.execute("UPDATE suggestions SET status = 'accepted', decided_at = datetime('now') WHERE id = ?", (sid,))
        if other_ids:
            c.execute(f"UPDATE suggestions SET status = 'rejected', decided_at = datetime('now') WHERE id IN ({','.join('?' * len(other_ids))})", other_ids)
    return {"id": sid, "status": "accepted", "editId": edit["editId"]}


# -- Sweeps ----------------------------------------------------------------------------------

@route("POST", "/api/sweeps/start")
def start_sweep(req):
    kind = req.str("kind")
    # edition lookups are one request each and cache for good -- a bigger batch is fine there
    limit = max(1, min(req.int("limit", 50), 1000 if kind in ("album-editions", "album-types", "song-recordings", "album-tracklists", "artist-about", "album-years", "single-lookups") else 300 if kind == "pressings" else 100 if kind == "covers-inbox" else 200))
    job_id = uuid.uuid4().hex
    params = {}
    if req.body.get("artistId"):
        params["artist_id"] = int(req.body["artistId"])
    err = suggest.start(kind, limit, JOBS, JOBS_LOCK, job_id, params)
    if err:
        raise ApiError(err, 409)
    return {"jobId": job_id}


@route("POST", "/api/sweeps/cancel")
def cancel_sweep(req):
    job_id = req.str("jobId")
    with JOBS_LOCK:
        job = JOBS.get(job_id)
        if not job or "cancel" not in job:
            raise ApiError("unknown sweep", 404)
        job["cancel"] = True
    return {"cancelled": True}


# -- Review marks ----------------------------------------------------------------------------

@route("POST", "/api/review/mark", mutating=True)
def review_mark(req):
    entity_type, entity_id, mark = req.str("entityType"), req.int("entityId", required=True), req.str("mark")
    if entity_type not in ("artist", "album", "song") or not mark:
        raise ApiError("entityType (artist|album|song) and mark are required")
    with write_tx() as c:
        if req.body.get("remove"):
            c.execute("DELETE FROM review_marks WHERE entity_type = ? AND entity_id = ? AND mark = ?", (entity_type, entity_id, mark))
        else:
            c.execute("INSERT OR IGNORE INTO review_marks (entity_type, entity_id, mark) VALUES (?, ?, ?)", (entity_type, entity_id, mark))
    return {"ok": True}


# -- Publish ---------------------------------------------------------------------------------

@route("GET", "/api/publish-status")
def publish_status(req):
    working = DB_PATH.stat().st_mtime
    public = PUBLIC_DB.stat().st_mtime if PUBLIC_DB.exists() else 0
    return {"unpublished": working > public + 1, "disabled": DB_OVERRIDDEN, "citadelOrigins": citadel_origins(),
            "reason": "test instance (MUSIC_DB_PATH override) -- publishing disabled" if DB_OVERRIDDEN else None}
