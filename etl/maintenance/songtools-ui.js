// Songs > Splits / Tracklists / Wrong album. See api/songtools.py.

const sgRow = (m) => `<span class="sg-row${m.setlistCount && !m.scrobbleCount ? " live-only" : ""}" title="${esc(m.albumTitle || "no album")}">${esc(m.title)}
  <i>${m.scrobbleCount ? plural(m.scrobbleCount, "play") : ""}${m.scrobbleCount && m.setlistCount ? " · " : ""}${m.setlistCount ? `<b class="livedot">●</b> ${plural(m.setlistCount, "show")}` : ""}</i>
  ${(m.tags || []).map((t) => `<span class="badge warn">${esc(t)}</span>`).join("")}</span>`;

// -- Splits ------------------------------------------------------------------------------------
function mountSplits(outer, { basket } = {}) {
  outer.innerHTML = `<div data-role="variants"></div><div data-role="splits"></div>`;
  const vroot = outer.querySelector("[data-role='variants']"), root = outer.querySelector("[data-role='splits']");
  // live / remix / demo recordings that were merged into the studio song -- ticked to un-merge
  async function loadVariants() {
    const { ok, data } = await api("/api/songs/variant-merges");
    if (!ok || !data.count) { vroot.innerHTML = ""; return; }
    vroot.innerHTML = `<p class="meta" style="margin:0 0 4px">A live, remix or demo recording is a different track from the studio song — merged into it, its plays and shows disappear inside the studio one. These merges folded one into a plain song; the ticked ones are un-merged back into their own song (with their plays and shows), each on its own.</p>
      <div data-role="list"></div>`;
    mountTickList(vroot.querySelector("[data-role='list']"), data.items.map((x) => ({
      id: x.logId, ticked: !x.gone && x.tags.includes("live"), // a "2004 Remix" is often just the remaster -- your call
      cells: [`<b>${esc(x.absorbed)}</b><div class="meta">${esc(x.artist || "")}${x.album ? ` · ${esc(x.album)}` : ""}</div>`,
        `${x.tags.map((t) => `<span class="badge accent">${esc(t)}</span>`).join(" ")}<div class="meta">${plural(x.plays, "play")}${x.shows ? ` · ${plural(x.shows, "show")}` : ""}</div>`,
        x.gone ? `<span class="meta">“${esc(x.canonical)}” was merged away since — undo that first</span>`
          : `<b>${esc(x.canonical)}</b><div class="meta">${esc(x.canonicalAlbum || "")} · merged ${esc(String(x.mergedAt).slice(0, 10))}</div>`],
    })), {
      head: `Live, demo & remix versions merged into studio songs <span class="meta">${fmtNum(data.count)}</span>`,
      cols: ["Merged-away recording", "Kind", "Merged into"],
      buttons: [["unmerge", "Un-merge ticked", "good"], ...(basket ? [["split", "Split out ticked instead"]] : [])],
      onAction: async (act, ids) => {
        // Split out: for a merge whose undo is blocked ("undo that first" / a later change depends
        // on it). Takes the version's plays + shows back out by the text they arrived under, into
        // the basket -- dry-run like everything else before it's applied.
        if (act === "split") {
          const byId = new Map(data.items.map((x) => [x.logId, x]));
          let queued = 0;
          const skipped = [];
          for (const id of ids) {
            const x = byId.get(id);
            if (!x.holderId || !x.rawTitles.length) { skipped.push(x.absorbed); continue; }
            basket.add(`split:${x.logId}`, { type: "splitSong", songId: x.holderId, rawTitles: x.rawTitles, title: x.absorbed, mergeLogId: x.logId },
              `Split “<b>${esc(x.absorbed)}</b>” back out (${esc(x.rawTitles.map((r) => `“${r}”`).join(", "))}) — expect ${plural(x.plays, "play")}${x.shows ? `, ${plural(x.shows, "show")}` : ""}`);
            queued++;
          }
          toast(`${plural(queued, "split")} queued — review & apply from the bar below${skipped.length ? ` · can't split ${skipped.map(esc).join(", ")} (its plays are spread over several songs now)` : ""}`, { error: !queued });
          return;
        }
        const { ok: ok2, data: d2 } = await api("/api/songs/undo-variant-merges", { ids });
        if (!ok2) { toast(esc(d2.message), { error: true, timeout: 9000 }); return; }
        const failed = d2.failed.length ? ` · ${plural(d2.failed.length, "couldn't be undone", "couldn't be undone")}: ${d2.failed.map((f) => esc(f.error)).join("; ")}` : "";
        toast(`${plural(d2.undone.length, "recording")} un-merged${failed}`, { undo: d2.undo ? { ...d2.undo, onUndone: () => { loadVariants(); load(); } } : undefined, error: !d2.undone.length, timeout: failed ? 12000 : undefined });
        notifyChanged(); loadVariants(); load();
      },
    });
  }
  async function load() {
    root.innerHTML = `<div class="empty">Loading…</div>`;
    const { ok, data } = await api("/api/songs/splits");
    if (!ok) { root.innerHTML = `<div class="empty">${esc(data.message)}</div>`; return; }
    if (!data.count) { root.innerHTML = `<div class="empty">No splits — every track's live plays and scrobbles are on the same song.</div>`; return; }
    root.innerHTML = `<p class="meta" style="margin:16px 0 4px">These tracks have their live sightings on one song row (setlist.fm's plain title) and their scrobbles on another (a remaster, a "feat." spelling…). Merging each into one fixes every live count, dot and stat for it. The ${data.clean} where every row is the same recording are ticked; ones with a live, remix or demo version are left for you.</p>
      <div data-role="list"></div>`;
    mountTickList(root.querySelector("[data-role='list']"), data.splits.map((x, i) => ({
      id: i, ticked: x.clean,
      cells: [`<b>${esc(x.baseTitle)}</b><div class="meta">${esc(x.artistName)}</div>`,
        `<div class="sg-rows">${x.members.map(sgRow).join("")}</div>`,
        `→ <b>${esc(x.members.find((m) => m.songId === x.primary).title)}</b><div class="meta">${plural(x.plays, "play")} · ${plural(x.shows, "show")}</div>`],
    })), {
      head: `Live ↔ scrobbled splits <span class="meta">${fmtNum(data.count)}</span>`,
      cols: ["Track", "Its song rows", "Merged into"],
      buttons: [["merge", "Merge ticked", "good"]],
      onAction: async (_act, idx) => {
        const items = idx.flatMap((i) => data.splits[i].absorbed.map((a) => ({ type: "merge", absorbedId: a, canonicalId: data.splits[i].primary })));
        const { ok: ok2, data: d2 } = await api("/api/songs/apply", { items });
        if (!ok2) { toast(esc(d2.message), { error: true, timeout: 9000 }); return; }
        toast(`${plural(idx.length, "track")} merged (${plural(d2.applied, "song row")})`, { undo: { kind: "batch", id: d2.undo } });
        notifyChanged(); load();
      },
    });
  }
  return { load: () => { loadVariants(); return load(); } };
}

// -- Tracklists --------------------------------------------------------------------------------
function mountTracklists(root) {
  root.innerHTML = `<div class="card tl-fetch">
      <div class="toolbar"><span><b>Original tracklists from MusicBrainz</b> for albums not on vinyl <span class="meta" data-role="tl-status"></span></span>
        <span class="spacer" style="flex:1"></span>
        <label>Next <input type="number" data-role="tl-limit" value="200" min="1" max="1000" style="width:80px" /> albums</label>
        <button class="primary" data-role="tl-start">Fetch tracklists</button></div>
      <div data-role="tl-sweep"></div>
      <p class="meta" style="margin:8px 0 0">The album as first released (its earliest official release), most played first, ~2 requests each — so remaster and deluxe extras show as bonus tracks on the site's album pages. Vinyl albums use your own pressing instead.</p>
    </div>
    <div class="card tl-fetch">
      <div class="toolbar"><span><b>Song lengths</b> <span class="meta" data-role="len-status"></span></span>
        <span class="spacer" style="flex:1"></span>
        <label>Next <input type="number" data-role="len-limit" value="2000" min="0" max="20000" style="width:90px" /> from ListenBrainz</label>
        <button class="small" data-role="len-recheck" hidden></button>
        <button class="primary" data-role="len-start">Fetch lengths</button></div>
      <div data-role="len-sweep"></div>
      <p class="meta" style="margin:8px 0 0">From the tracklists you already have (MusicBrainz and your pressings) for every song, then ListenBrainz recording metadata for the rest (batched 50 per request). New ListenBrainz plays also bring their duration directly. Lets the site show listening time and running times, and mark tracks of 30 seconds or less as “too short to scrobble”. Lengths are information only: nothing is merged or renamed.</p>
    </div>
    <div class="card flush disco-shell">
      <div class="disco-top"><input type="search" class="search-box" data-role="filter" placeholder="Filter albums…" />
        <select data-role="source"><option value="vinyl">Your vinyl</option><option value="all">Vinyl + MusicBrainz tracklists</option></select>
        <label class="meta"><input type="checkbox" data-role="reviewed" /> show reviewed</label><span class="meta" data-role="total"></span></div>
      <div class="disco-body">
        <aside class="disco-side"><div class="side-head"><h3>Your vinyl</h3><span class="mono meta" data-role="count"></span></div>
          <div class="side-list" data-role="queue"><div class="meta" style="padding:8px 10px">Loading…</div></div></aside>
        <div class="disco-main" data-role="view"><div class="empty">Pick a record: its pressing's tracklist, line by line — the song rows behind each track, and anything filed under the album that isn't on it.</div></div>
      </div></div>`;
  const $ = (r) => root.querySelector(`[data-role='${r}']`);
  let queue = [], current = null;
  async function loadStatus() {
    const { ok, data } = await api("/api/songs/tracklist-status");
    if (!ok) return;
    $("tl-status").textContent = `· ${fmtNum(data.fetched)} fetched · ${fmtNum(data.toFetch)} to go${data.onEditionId ? ` · ${fmtNum(data.onEditionId)} waiting on Albums › Editions` : ""}`;
    $("tl-start").disabled = !data.toFetch;
  }
  $("tl-start").addEventListener("click", async (e) => {
    e.target.disabled = true;
    await runSweep($("tl-sweep"), "album-tracklists", parseInt($("tl-limit").value, 10) || 200);
    loadStatus(); loadQueue();
  });
  async function loadLengths() {
    const { ok, data } = await api("/api/songs/length-status");
    const rc = $("len-recheck");
    if (!ok || !data.available) { $("len-status").textContent = "· restart the maintenance server to add the length columns"; $("len-start").disabled = true; if (rc) rc.hidden = true; return; }
    const pct = data.plays ? Math.round(100 * data.playsKnown / data.plays) : 0;
    $("len-status").textContent = `· ${fmtNum(data.known)} of ${fmtNum(data.songs)} songs · ${pct}% of your plays · ${fmtNum(data.toLookUp)} to look up`;
    if (rc) {
      rc.hidden = !data.noneWithMbid;
      rc.textContent = `Re-check ${fmtNum(data.noneWithMbid)} with MBID`;
      rc.disabled = false;
    }
  }
  $("len-recheck")?.addEventListener("click", async () => {
    const rc = $("len-recheck");
    rc.disabled = true;
    const { ok, data } = await api("/api/songs/recheck-none-lengths", {});
    if (!ok) { toast(esc(data.message), { error: true }); rc.disabled = false; return; }
    toast(`${plural(data.cleared, "song")} queued back into “Fetch lengths”`);
    loadLengths();
  });
  $("len-start").addEventListener("click", async (e) => {
    e.target.disabled = true;
    await runSweep($("len-sweep"), "song-lengths", Math.max(0, parseInt($("len-limit").value, 10) || 0));
    e.target.disabled = false;
    loadLengths();
  });
  loadLengths();
  $("source").addEventListener("change", () => loadQueue());
  async function loadQueue() {
    loadStatus();
    const qs = new URLSearchParams({ ...($("reviewed").checked ? { showReviewed: "1" } : {}), source: $("source").value });
    const { ok, data } = await api(`/api/songs/tracklist-queue?${qs}`);
    if (!ok) return;
    queue = data.items;
    renderQueue();
  }
  function renderQueue() {
    const q = $("filter").value.trim().toLowerCase();
    const list = queue.filter((a) => !q || `${a.artistName} ${a.title}`.toLowerCase().includes(q));
    $("count").textContent = fmtNum(list.length);
    $("total").textContent = `${fmtNum(queue.filter((a) => a.toMerge || a.extra).length)} with something to do`;
    $("queue").innerHTML = list.map((a) => `<div class="q-row${a.albumId === current ? " current" : ""}" data-id="${a.albumId}">
      <span>${esc(a.title)}<div class="meta">${esc(a.artistName)}${a.vinyl ? "" : " · MusicBrainz"}</div></span>
      <span class="n">${a.toMerge ? `${a.toMerge} ⇄` : ""}${a.toMerge && a.extra ? " · " : ""}${a.extra ? `${a.extra} +` : ""}${!a.toMerge && !a.extra ? "✓" : ""}</span></div>`).join("");
    $("queue").querySelectorAll(".q-row").forEach((r) => r.addEventListener("click", () => open(+r.dataset.id)));
  }
  $("filter").addEventListener("input", renderQueue);
  $("reviewed").addEventListener("change", loadQueue);

  async function open(albumId) {
    current = albumId;
    renderQueue();
    const view = $("view");
    view.innerHTML = `<div class="empty">Loading…</div>`;
    const { ok, data } = await api(`/api/songs/tracklist?albumId=${albumId}`);
    if (!ok || current !== albumId) return;
    const a = data.album;
    view.innerHTML = `<div class="tl-head"><div><h2>${esc(a.title)}</h2><div class="meta"><a href="/albums.html#discography/${a.artistId}">${esc(a.artistName)}</a>${a.year ? ` · ${a.year}` : ""} ${a.mbid ? mbLink("album", a.mbid) : ""}</div></div>
        <span class="spacer" style="flex:1"></span>
        <button class="small" data-role="merge" disabled>Merge ticked tracks</button>
        <button class="small good" data-role="done">${a.reviewed ? "Reviewed ✓" : "Mark album reviewed"}</button></div>
      <table class="ed-table tl-table"><thead><tr><th></th><th>#</th><th>Track (this pressing)</th><th>Your song rows</th><th class="num">Plays</th></tr></thead><tbody>
      ${data.lines.map((ln, i) => `<tr class="${ln.rows.length ? "" : "no-song"}">
        <td>${ln.rows.length > 1 ? `<input type="checkbox" data-line="${i}" ${ln.clean ? "checked" : ""} />` : ""}</td>
        <td class="mono meta">${esc(ln.position || "")}</td>
        <td>${esc(ln.title)}${ln.how === "close title" ? ` <span class="badge" title="Matched despite a different spelling">close title</span>` : ln.how === "recording id" ? ` <span class="badge ok" title="Same MusicBrainz recording">recording id</span>`
          : ln.how === "matched by hand" ? ` <span class="badge accent">matched by hand</span> <button class="small" data-unlink="${i}" title="Back to matching by title">Un-match</button>` : ""}</td>
        <td>${ln.rows.length > 1 ? `<div class="sg-rows">${ln.rows.map((r) => r.songId === ln.primary
            ? `<label class="tl-pick"><span class="tl-keep" title="The others merge into this row">⇐</span>${sgRow(r)}</label>`
            : `<label class="tl-pick"><input type="checkbox" data-row="${i}" data-song="${r.songId}" ${ln.clean ? "checked" : ""} />${sgRow(r)}</label>`).join("")}</div>`
          : ln.rows.length ? `<div class="sg-rows">${ln.rows.map(sgRow).join("")}</div>` : `<span class="meta">no song — never played or seen live</span>`}</td>
        <td class="num">${ln.plays || ""}${ln.shows ? ` <b class="livedot" title="${plural(ln.shows, "show")}">●</b>` : ""}</td></tr>`).join("")}
      </tbody></table>
      ${data.wrongAlbum.length ? `<div class="tl-sec"><h3>Filed here by mistake?</h3>${data.wrongAlbum.map((w) => wrongAlbumHtml(w)).join("")}</div>` : ""}
      ${data.extra.length ? `<div class="tl-sec"><h3>Filed under this album, not on this pressing <span class="meta">${data.extra.length}</span></h3>
        <p class="meta">Usually bonus tracks from a deluxe or digital edition — fine where they are. A song another of your records lists is marked, in case it's really from there. If one <i>is</i> a track here under another name, put it on that track: onto a track with songs it merges into them; onto an empty one it's matched to it.</p>
        ${data.extra.map((e, x) => `<div class="tl-extra"><span class="grow">${sgRow(e)}${e.homes.length ? ` <span class="badge accent">on your ${e.homes.map((h) => `<a href="/albums.html#discography/${a.artistId}">${esc(h.title)}</a>`).join(", ")}</span>` : ""}</span>
          <select class="small" data-extra="${x}"><option value="">Put on track…</option>${data.lines.map((ln, i) => `<option value="${i}">${esc([ln.position, ln.title].filter(Boolean).join(" · "))}${ln.rows.length ? ` — merge into “${esc(ln.rows.find((r) => r.songId === ln.primary).title)}”` : " — no song yet"}</option>`).join("")}</select></div>`).join("")}</div>` : ""}`;
    // the line's box ticks / unticks all its rows; untick a row (a live version) to leave it out
    const boxes = () => [...view.querySelectorAll("input[data-line]")];
    const rowBoxes = (i) => [...view.querySelectorAll(`input[data-row="${i}"]`)];
    const sync = (e) => {
      const t = e && e.target;
      if (t && t.dataset.line) rowBoxes(t.dataset.line).forEach((r) => { r.checked = t.checked; });
      boxes().forEach((b) => {
        const rs = rowBoxes(b.dataset.line), n = rs.filter((r) => r.checked).length;
        b.checked = n > 0; b.indeterminate = n > 0 && n < rs.length;
      });
      const n = boxes().filter((b) => b.checked).length; view.querySelector("[data-role='merge']").disabled = !n; view.querySelector("[data-role='merge']").textContent = n ? `Merge ${n} ticked track${n === 1 ? "" : "s"}` : "Merge ticked tracks"; };
    view.onchange = (e) => (e.target.dataset.extra !== undefined ? putOnTrack(e.target) : sync(e)); // one handler: view is reused across albums
    sync();
    view.querySelector("[data-role='merge']").addEventListener("click", async () => {
      const items = [...view.querySelectorAll("input[data-row]:checked")]
        .map((r) => ({ type: "merge", absorbedId: +r.dataset.song, canonicalId: data.lines[+r.dataset.row].primary }));
      const { ok: ok2, data: d2 } = await api("/api/songs/apply", { items });
      if (!ok2) { toast(esc(d2.message), { error: true, timeout: 9000 }); return; }
      toast(`${esc(a.title)}: ${plural(d2.applied, "song row")} merged`, { undo: { kind: "batch", id: d2.undo } });
      notifyChanged(); loadQueue(); openNext(albumId);
    });
    // an extra song that IS one of the tracks, under another name: merge it into the track's songs,
    // or -- an empty track -- match it to the track (track_links)
    async function putOnTrack(sel) {
      if (sel.value === "") return;
      const e = data.extra[+sel.dataset.extra], ln = data.lines[+sel.value];
      sel.disabled = true;
      const { ok: ok2, data: d2 } = ln.rows.length
        ? await api("/api/songs/apply", { items: [{ type: "merge", absorbedId: e.songId, canonicalId: ln.primary }] })
        : await api("/api/songs/track-link", { albumId, title: ln.title, songId: e.songId });
      if (!ok2) { toast(esc(d2.message), { error: true, timeout: 9000 }); sel.disabled = false; sel.value = ""; return; }
      toast(ln.rows.length ? `“${esc(e.title)}” merged into “${esc(ln.rows.find((r) => r.songId === ln.primary).title)}”` : `“${esc(e.title)}” is now ${esc(ln.position || "")} “${esc(ln.title)}”`,
        { undo: d2.undo ? { ...(ln.rows.length ? { kind: "batch", id: d2.undo } : d2.undo), onUndone: () => { open(albumId); loadQueue(); } } : undefined });
      notifyChanged(); open(albumId); loadQueue();
    }
    view.querySelectorAll("[data-unlink]").forEach((b) => b.addEventListener("click", async () => {
      const ln = data.lines[+b.dataset.unlink];
      const { ok: ok2, data: d2 } = await api("/api/songs/track-link", { albumId, title: ln.title, songId: null });
      if (!ok2) { toast(esc(d2.message), { error: true }); return; }
      toast(`“${esc(ln.title)}” un-matched`, d2.undo ? { undo: d2.undo } : {});
      notifyChanged(); open(albumId); loadQueue();
    }));
    view.querySelector("[data-role='done']").addEventListener("click", async () => {
      const { ok: ok2, data: d2 } = await api("/api/songs/tracklist-reviewed", { albumId });
      if (!ok2) { toast(esc(d2.message), { error: true }); return; }
      toast(`${esc(a.title)} marked reviewed`, d2.undo ? { undo: d2.undo } : {});
      loadQueue(); openNext(albumId);
    });
    wireWrongAlbum(view, () => { open(albumId); loadQueue(); });
  }
  // after a merge or a review: on to the next album with something to do (or stay put if none)
  function openNext(albumId) {
    const next = queue.find((x) => x.albumId !== albumId && !x.reviewed && (x.toMerge || x.extra));
    open(next ? next.albumId : albumId);
  }
  return { load: loadQueue, open };
}

// -- Wrong album -------------------------------------------------------------------------------
function wrongAlbumHtml(w) {
  const evidence = w.split
    ? (w.numbered ? `The album it's filed under is numbered differently — “${esc(w.rawTitle)}” isn't “${esc(w.fromTitle)}”.`
      : `“${esc(w.rawTitle)}” doesn't look like “${esc(w.fromTitle)}”, and there's no album of that name in your library.`)
    : `${w.onTarget} of ${plural(w.songs, "song")} ${w.onTarget === 1 ? "is" : "are"} on your “${esc(w.toTitle)}”${w.hereHasTracklist ? `, ${w.onHere} on this pressing's tracklist` : ""}.`;
  const action = w.split ? `Split into its own album “${esc(w.toTitle)}”` : `Move ${plural(w.plays, "play")} to “${esc(w.toTitle)}”`;
  return `<div class="review-item wa-item" data-wa='${esc(JSON.stringify({ from: w.fromAlbumId, to: w.toAlbumId, raw: w.rawTitle, split: w.split, title: w.toTitle }))}'>
    <div class="row"><div>
      ${w.strong ? `<span class="badge high">strong</span> ` : w.numbered ? `<span class="badge medium">numbered differently</span> ` : ""}
      <b>${plural(w.plays, "play")}</b> that arrived as <b>“${esc(w.rawTitle)}”</b> are filed under <b>${esc(w.fromTitle)}</b>
      <div class="meta">${evidence}${w.mergedIn ? ` They came in with an album merge on ${esc(w.mergedIn.at.slice(0, 10))}.` : ""}</div>
      ${w.sample?.length ? `<div class="meta">e.g. ${w.sample.map(esc).join(" · ")}</div>` : ""}
    </div>
    <div class="actions">${keyBtn("m", action, "good", 'data-role="wa-go"')}${keyBtn("x", "It's fine here", "", 'data-role="wa-ok"')}${keyBtn("s", "Skip", "", 'data-role="wa-skip"')}</div></div></div>`;
}
function wireWrongAlbum(host, onDone, keys) {
  host.querySelectorAll(".wa-item").forEach((item) => {
    const w = JSON.parse(item.dataset.wa);
    item.querySelector("[data-role='wa-go']").addEventListener("click", async (e) => {
      e.currentTarget.disabled = true;
      const res = w.split ? await api("/api/songs/split-plays", { albumId: w.from, rawTitle: w.raw, title: w.title })
        : await api("/api/songs/move-plays", { fromAlbumId: w.from, toAlbumId: w.to, rawTitle: w.raw });
      if (!res.ok) { toast(esc(res.data.message), { error: true, timeout: 9000 }); e.currentTarget.disabled = false; return; }
      toast(w.split ? `Split out as “${esc(res.data.title)}” — ${plural(res.data.scrobbles, "play")}` : `${plural(res.data.scrobbles, "play")} moved to “${esc(w.title)}”${res.data.aliases ? " · future imports follow" : ""}`,
        { undo: res.data.undo });
      notifyChanged();
      keys ? keys.advance(item) : onDone();
    });
    item.querySelector("[data-role='wa-ok']").addEventListener("click", async () => {
      const res = await api("/api/songs/wrong-album-ok", { albumId: w.from, rawTitle: w.raw });
      if (!res.ok) { toast(esc(res.data.message), { error: true }); return; }
      toast("Remembered — won't be suggested again", res.data.undo ? { undo: res.data.undo, timeout: 5000 } : {});
      keys ? keys.advance(item) : onDone();
    });
    item.querySelector("[data-role='wa-skip']").addEventListener("click", () => (keys ? keys.skip(item) : null));
  });
}
function mountWrongAlbums(root) {
  let keys = null;
  async function load() {
    root.innerHTML = `<div class="empty">Loading…</div>`;
    const { ok, data } = await api("/api/songs/wrong-albums");
    if (!ok) { root.innerHTML = `<div class="empty">${esc(data.message)}</div>`; return; }
    const strong = data.groups.filter((g) => g.strong || g.numbered || !g.split);
    const look = data.groups.filter((g) => !(g.strong || g.numbered || !g.split));
    root.innerHTML = `<p class="meta" style="margin:0 0 10px">Plays that arrived under another album's name but are filed under this one — usually an old album merge into the wrong album. Moving them also re-points the import alias, so future plays land right. Nothing moves until you say; everything can be undone.</p>
      <div class="kbd-help"><span><kbd>j</kbd>/<kbd>k</kbd> move</span><span><kbd>m</kbd> move / split</span><span><kbd>x</kbd> it's fine here</span><span><kbd>s</kbd> skip</span></div>
      <div data-role="list">
      ${strong.length ? `<h3 class="wa-h">Likely misfiled <span class="meta">${strong.length}</span></h3>${strong.map(wrongAlbumHtml).join("")}` : ""}
      ${look.length ? `<h3 class="wa-h">Worth a look <span class="meta">${look.length} — often just a deluxe or anniversary edition's name, fine where it is</span></h3>${look.map(wrongAlbumHtml).join("")}` : ""}
      ${data.groups.length ? "" : `<div class="empty">Nothing looks misfiled.</div>`}</div>`;
    keys = mountReviewKeys(root.querySelector("[data-role='list']"));
    wireWrongAlbum(root, load, keys);
  }
  document.addEventListener("mc:undone", () => { if (root.offsetParent !== null) load(); });
  return { load };
}

// -- Reviewed duplicate scrobbles --------------------------------------------------------------
function mountDupScrobbles(root, { basket, setCount }) {
  let minDelta = 0, maxDelta = 5, q = "", offset = 0, loaded = [];

  async function load(more = false) {
    if (!more) {
      offset = 0;
      loaded = [];
      root.innerHTML = `<div class="empty">Scanning for near-simultaneous plays…</div>`;
    }
    const qs = new URLSearchParams({ minDelta, maxDelta, limit: 150, offset, ...(q ? { q } : {}) });
    const { ok, data } = await api(`/api/songs/duplicate-scrobbles?${qs}`);
    if (!ok) { root.innerHTML = `<div class="status-line error">${esc(data.message)}</div>`; return; }
    setCount?.(data.within5 || null);
    loaded = more ? loaded.concat(data.items) : data.items;
    paint(data);
  }

  function paint(data) {
    root.innerHTML = `
      <p class="sec-note" style="margin-top:0">Plays of the same song within seconds of each other (often dual-scrobbling glitches from 2018–19). Nothing is ever pre-ticked or removed without your review: tick the duplicate plays to remove, queue them, and check the dry run first.</p>
      <div class="toolbar" style="margin-bottom:10px">
        <div class="chips">
          <button class="chip filter-chip" data-win="5" aria-pressed="${maxDelta === 5}">Within 5 seconds <span class="meta">${fmtNum(data.within5)}</span></button>
          <button class="chip filter-chip" data-win="30" aria-pressed="${minDelta === 6}">6–30 seconds <span class="meta">${fmtNum(data.within30)}</span></button>
        </div>
        <input type="search" data-role="q" placeholder="Filter artist or song…" value="${esc(q)}" style="min-width:200px" />
        <span class="spacer" style="flex:1"></span>
        <button class="small" data-role="tick-all"${loaded.length ? "" : " disabled"}>Tick visible (${fmtNum(loaded.length)})</button>
        <button class="small" data-role="untick-all" disabled>Untick all</button>
        <button class="small good" data-role="queue" disabled>Queue ticked (0)</button>
      </div>
      ${loaded.length ? `<div class="table-scroll"><table class="data">
        <thead><tr><th></th><th>Delta</th><th>Song &amp; artist</th><th>Keep (earlier play)</th><th>Duplicate to remove (later play)</th></tr></thead>
        <tbody>
          ${loaded.map((r) => `<tr>
            <td><input type="checkbox" data-dup="${r.dup.id}" aria-label="Remove scrobble ${r.dup.id}" /></td>
            <td class="mono meta nowrap">${r.deltaSeconds}s</td>
            <td><b>${esc(r.songTitle)}</b><div class="meta"><a href="/workbench.html?id=${r.artistId}">${esc(r.artistName)}</a></div></td>
            <td><div class="mono">${esc(r.keep.playedAt)}</div><div class="meta">${esc(r.keep.source)} · ${esc(r.keep.rawArtist)} — ${esc(r.keep.rawTrack)}${r.keep.rawAlbum ? ` · <i>${esc(r.keep.rawAlbum)}</i>` : ""}</div></td>
            <td><div class="mono">${esc(r.dup.playedAt)}</div><div class="meta">${esc(r.dup.source)} · ${esc(r.dup.rawArtist)} — ${esc(r.dup.rawTrack)}${r.dup.rawAlbum ? ` · <i>${esc(r.dup.rawAlbum)}</i>` : ""}</div></td>
          </tr>`).join("")}
        </tbody>
      </table></div>` : `<div class="empty">No duplicate scrobbles in this window${q ? ` matching “${esc(q)}”` : ""}.</div>`}
      ${loaded.length < data.total ? `<div style="text-align:center; padding:12px"><button class="small" data-role="more">Show more <span class="meta">${fmtNum(loaded.length)} of ${fmtNum(data.total)}</span></button></div>` : ""}`;

    const boxes = () => [...root.querySelectorAll("input[data-dup]")];
    const sync = () => {
      const checked = boxes().filter((b) => b.checked);
      root.querySelector("[data-role='untick-all']").disabled = !checked.length;
      const qBtn = root.querySelector("[data-role='queue']");
      qBtn.disabled = !checked.length;
      qBtn.textContent = `Queue ticked (${fmtNum(checked.length)})`;
    };
    root.querySelectorAll("[data-win]").forEach((b) => b.addEventListener("click", () => {
      if (b.dataset.win === "5") { minDelta = 0; maxDelta = 5; } else { minDelta = 6; maxDelta = 30; }
      load();
    }));
    let qTimer = null;
    root.querySelector("[data-role='q']").addEventListener("input", (e) => {
      clearTimeout(qTimer);
      q = e.target.value.trim();
      qTimer = setTimeout(() => load(), 200);
    });
    root.querySelector("[data-role='tick-all']").addEventListener("click", () => { boxes().forEach((b) => { b.checked = true; }); sync(); });
    root.querySelector("[data-role='untick-all']").addEventListener("click", () => { boxes().forEach((b) => { b.checked = false; }); sync(); });
    root.addEventListener("change", (e) => { if (e.target.dataset.dup) sync(); });
    root.querySelector("[data-role='queue']").addEventListener("click", () => {
      const ids = boxes().filter((b) => b.checked).map((b) => +b.dataset.dup);
      if (!ids.length) return;
      basket.add(
        `ds:${minDelta}-${maxDelta}:${ids[0]}:${ids.length}`,
        { type: "deleteScrobbles", scrobbleIds: ids, reason: `remove ${ids.length} duplicate scrobble(s) (${minDelta}-${maxDelta}s)` },
        `Remove ${plural(ids.length, "duplicate scrobble")} (${minDelta}–${maxDelta}s window)`,
      );
      toast(`${plural(ids.length, "scrobble")} queued — Review & apply checks before removing`);
    });
    root.querySelector("[data-role='more']")?.addEventListener("click", () => { offset += 150; load(true); });
  }

  document.addEventListener("mc:changed", () => { if (root.offsetParent !== null) load(); });
  document.addEventListener("mc:undone", () => { if (root.offsetParent !== null) load(); });
  return { load };
}
