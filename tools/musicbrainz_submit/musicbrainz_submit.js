/* --- START OF FILE musicbrainz_submit.js --- */
/**
 * Intelli-Tagger Studio: MusicBrainz Submit
 * v2 (2026-11-16): album pass. Choose an album; Intelli-Tagger Studio checks
 * MusicBrainz (what's already there, which artist each name is, which
 * instrument names exist); the rest are selected checkboxes grouped by
 * relationship; "Open in MusicBrainz" sends up to 25 to the release's
 * relationship editor, where the user clicks "Enter edit".
 * 2026-12-07: credits for single tracks are sent too. The server gathers
 * them into one row per person and relationship (c.track, c.keys = every
 * logged credit in the row, c.recs / c.track_list = the tracks once the
 * check has confirmed them by title, c.track_pending until then).
 * 2026-12-07 (John's live test): the search ignores accents; warning notes
 * sit in a box on the page colour; credits the user decided not to send are
 * listed under "Set aside by you" with "Put back".
 * 2026-12-13: writing credits for single tracks go to the track's song
 * (c.songs: per track, the song and whether sending links the track to it
 * and/or adds the writer; a chooser when several songs fit equally). The
 * lists of credits not sent are grouped by reason, each reason said once.
 * The tool's script loads once per page; init() runs on every visit.
 */
window.intellitagger = window.intellitagger || {};

window.intellitagger.musicbrainz_submit = {
    BATCH: 25,
    SORT_KEY: 'mbs-sort',
    PAGE: 50,               // albums drawn at a time (John, 2026-12-05)
    limit: 50,              // how many of the matching albums are drawn now
    albums: new Map(),      // mf_id -> {data, li}; li is made when the album is first drawn
    currentId: null,        // mf_id of the album that is open
    loading: false,         // the list is loading or being checked for changes
    current: null,          // {album, credits}
    checking: false,
    batch: null,            // {token, timer}
    keepHere: new Set(),    // credits deselected since the album was opened: they stay in place until it is opened again

    url: (action) => `/run_tool_logic/musicbrainz_submit/${action}`,

    post: async function (action, body) {
        const res = await fetch(this.url(action), {
            method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body || {})
        });
        let data = {};
        try { data = await res.json(); } catch (e) { /* not JSON */ }
        if (!res.ok || data.status === 'error') throw new Error(data.message || `the server answered ${res.status}`);
        return data;
    },

    init: function () {
        const $ = (id) => document.getElementById(id);
        this.albums = new Map();
        this.current = null;
        this.currentId = null;
        this.limit = this.PAGE;
        let sort = 'most';
        try { sort = localStorage.getItem(this.SORT_KEY) || 'most'; } catch (e) { /* storage blocked */ }
        $('mbs-sort').value = ['most', 'alpha', 'newest'].includes(sort) ? sort : 'most';

        // A new search, order or skipped choice starts again at the first 50.
        const fromTop = (announce) => {
            this.limit = this.PAGE;
            $('mbs-list-outer').scrollTop = 0;
            this.applyView(announce);
        };
        $('mbs-search').addEventListener('input', () => fromTop());
        $('mbs-show-skipped').addEventListener('change', () => fromTop());
        $('mbs-sort').addEventListener('change', () => {
            try { localStorage.setItem(this.SORT_KEY, $('mbs-sort').value); } catch (e) { /* storage blocked */ }
            fromTop(true);
        });
        $('mbs-more').addEventListener('click', () => this.showMore());
        $('mbs-list').addEventListener('click', (e) => {
            const btn = e.target.closest('.mbs-album-btn');
            // Choosing an album (even the one already open) opens it afresh:
            // credits deselected earlier move to "Set aside by you".
            if (btn && !this.batch && !this.checking) this.keepHere = new Set();
            if (btn) this.openAlbum(btn.dataset.id);
        });
        $('mbs-form').addEventListener('submit', (e) => { e.preventDefault(); this.openInMusicBrainz(); });
        $('mbs-form').addEventListener('change', (e) => this.onFormChange(e));
        $('mbs-form').addEventListener('click', (e) => {
            const b = e.target.closest('button[data-select-all]');
            if (b) { this.selectAll(b); return; }
            const aside = e.target.closest('button[data-aside]');
            if (aside) { this.decide(aside.dataset.aside, false); return; }
            const back = e.target.closest('button[data-back]');
            if (back) this.decide(back.dataset.back, true);
        });
        $('mbs-check').addEventListener('click', () => this.runCheck());
        $('mbs-skip').addEventListener('click', () => this.toggleSkip());
        this.loadAlbums();
        this.loadStats();
        // Left while a MusicBrainz window was open: carry on with it here.
        if (this.batch) {
            if (this.batch.last) this.showBatch(this.batch.last);
            clearTimeout(this.batch.timer);
            this.pollBatch();
        }
    },

    // --- YOUR MUSICBRAINZ STATS -------------------------------------------

    /** The user's own MusicBrainz numbers under the opening text (John,
     *  2026-12-16), read from their public profile. Hidden when no user name
     *  is set in Settings, and once an album is open (the panel's text is
     *  replaced). Not announced: it's reference information, not a result. */
    loadStats: async function () {
        const box = document.getElementById('mbs-stats');
        if (!box) return;
        let d;
        try {
            d = await this.post('stats');
        } catch (e) {
            d = { error: e.message };
        }
        const list = document.getElementById('mbs-stats-list');
        if (!list || !box.isConnected) return;
        if (!d.error && !d.user) { box.hidden = true; return; }
        const heading = document.getElementById('mbs-stats-h');
        if (d.error) {
            heading.textContent = 'Your MusicBrainz Stats';
            const p = document.createElement('p');
            p.className = 'mbs-stats-error';
            p.textContent = `Your MusicBrainz stats couldn't be read: ${d.error}`;
            list.replaceWith(p);
            p.id = 'mbs-stats-list';
            box.hidden = false;
            return;
        }
        const when = d.read_at ? new Date(d.read_at) : new Date();
        heading.textContent = `Your MusicBrainz Stats: ${when.toLocaleDateString(undefined, { dateStyle: 'long' })}`;
        const e = d.edits || {};
        const n = (v) => v || '0';
        const plural = (count, one, many) => `${count} ${count === '1' ? one : many}`;
        const kinds = { 'Artist': ['artist', 'artists'], 'Cover art': ['cover art', 'cover art'], 'Label': ['label', 'labels'],
                        'Release': ['release', 'releases'], 'Release group': ['release group', 'release groups'],
                        'Recording': ['recording', 'recordings'], 'Work': ['song', 'songs'] };
        const added = (d.added || []).map(([k, v]) => {
            const [one, many] = kinds[k] || [k.toLowerCase(), k.toLowerCase()];
            return plural(v, one, many);
        }).join(', ');
        const rows = [
            ['Last 24 hours', n(e['Last 24 hours'])],
            ['Total edits', `${n(e['Total'])} (${n(e['Accepted'])} accepted, ${n(e['Auto-edits'])} auto-edits)`],
            ['Applied', n(e['Total applied'])],
            ['Open', n(e['Open'])],
            ['Voted down / failed / cancelled', `${n(e['Voted down'])} / ${n(e['Failed'])} / ${n(e['Cancelled'])}`],
        ];
        if (added) rows.push(['Added', added]);
        const dl = document.createElement('dl');
        dl.id = 'mbs-stats-list';
        for (const [label, value] of rows) {
            const row = document.createElement('div');
            const dt = document.createElement('dt');
            dt.textContent = `${label}: `;
            const dd = document.createElement('dd');
            dd.textContent = value;
            if (value.length > 16) dd.className = 'is-long';
            row.append(dt, dd);
            dl.append(row);
        }
        list.replaceWith(dl);
        // The rank badge: the worst the user's place can be (the server's
        // _top_percent explains why). Shown only when it could be worked out.
        const rank = document.getElementById('mbs-rank');
        if (rank) {
            const pct = d.top_percent;
            rank.hidden = typeof pct !== 'number';
            if (!rank.hidden) {
                const line = (text, cls) => Object.assign(document.createElement('span'), { textContent: text, className: cls || '' });
                const figure = `${pct.toLocaleString(undefined, { maximumFractionDigits: 1 })}%`;
                rank.replaceChildren(line('Your Contributions Place You In The Top '), line(figure, 'mbs-rank-figure'), line(' Of MusicBrainz Editors'));
            }
        }
        box.hidden = false;
    },

    // --- ALBUM LIST ---------------------------------------------------------

    /** Measured 2026-12-05 with 1,207 albums: drawing the rows takes a few
     *  milliseconds. The wait John saw was the server rebuilding its credit
     *  queue after the library changed. So the server is first asked for a
     *  quick answer: if it has to rebuild, it sends the list as last shown,
     *  which goes on screen at once ("Checking for changes…"), and the
     *  up-to-date list replaces it when the rebuild is done. */
    loadAlbums: async function () {
        const $ = (id) => document.getElementById(id);
        const seq = this.loadSeq = (this.loadSeq || 0) + 1;
        const started = performance.now();
        this.setLoading(true);
        // Still nothing after 5 seconds: say why, so the wait doesn't look hung.
        const slow = setTimeout(() => {
            if (seq === this.loadSeq && this.loading && !this.albums.size && $('mbs-album-count')) {
                $('mbs-album-count').textContent = 'Loading the albums… Still working: the list is rebuilt after the library changes, which can take a minute.';
            }
        }, 5000);
        let data;
        try {
            data = await this.post('albums', { quick: true });
            if (!data.fresh) {
                if (seq === this.loadSeq && $('mbs-list') && !this.albums.size && data.albums.length) this.setAlbums(data.albums);
                data = await this.post('albums');
            }
        } catch (err) {
            clearTimeout(slow);
            if (seq !== this.loadSeq || !$('mbs-album-count')) return;
            this.setLoading(false);
            if (this.albums.size) this.applyView();
            const text = `The albums couldn't be loaded: ${err.message}`;
            $('mbs-album-count').textContent = this.albums.size ? `${$('mbs-album-count').textContent} ${text}` : text;
            window.MFAnnounce(`Error: ${text}`, { urgent: true });
            return;
        }
        clearTimeout(slow);
        if (seq !== this.loadSeq || !$('mbs-list')) return;   // a newer load took over, or the tool was left
        this.setLoading(false);
        this.setAlbums(data.albums);
        // After a wait long enough to notice, tell screen reader users it's over.
        if (performance.now() - started > 1500) window.MFAnnounce(`Album list ready. ${$('mbs-album-count').textContent}`);
    },

    setLoading: function (on) {
        this.loading = on;
        const bar = document.getElementById('mbs-list-progress');
        if (bar) bar.classList.toggle('is-on', on);
    },

    /** Takes a list from the server. Rows already drawn are kept and updated. */
    setAlbums: function (albums) {
        const keep = new Map();
        albums.forEach((a) => {
            const old = this.albums.get(a.mf_id);
            if (old && old.li) this.fillAlbumItem(old.li, a);
            keep.set(a.mf_id, { data: a, li: old ? old.li : null });
        });
        this.albums.forEach((v, id) => { if (!keep.has(id) && v.li) v.li.remove(); });
        this.albums = keep;
        this.applyView();
    },

    albumItem: function (a) {
        const li = document.createElement('li');
        const btn = document.createElement('button');
        btn.type = 'button';
        btn.className = 'mbs-album-btn';
        btn.dataset.id = a.mf_id;
        if (a.mf_id === this.currentId) btn.setAttribute('aria-current', 'true');
        const title = document.createElement('span');
        title.className = 'mbs-a-title';
        const artist = document.createElement('span');
        artist.className = 'mbs-a-artist';
        const count = document.createElement('span');
        count.className = 'mbs-a-count';
        btn.append(title, artist, count);
        li.append(btn);
        this.fillAlbumItem(li, a);
        return li;
    },

    fillAlbumItem: function (li, a) {
        const btn = li.firstElementChild;
        btn.querySelector('.mbs-a-title').textContent = a.album;
        btn.querySelector('.mbs-a-artist').textContent = a.artist;
        const bits = [];
        // Until MusicBrainz has been checked, many of these may already be there.
        if (a.to_send) bits.push(a.checked ? `${a.to_send} to send` : `${a.to_send} to check`);
        if (a.waiting) bits.push(`${a.waiting} waiting`);
        if (a.skipped) bits.push('skipped');
        btn.querySelector('.mbs-a-count').textContent = bits.join(', ');
    },

    applyView: function (announceSort) {
        const $ = (id) => document.getElementById(id);
        const list = $('mbs-list');
        if (!list) return;
        // Accents are ignored, so "Seguin" finds "Séguin" (John, 2026-12-07).
        const plain = (t) => (t || '').normalize('NFD').replace(/\p{M}/gu, '').toLocaleLowerCase();
        const q = plain($('mbs-search').value.trim());
        const showSkipped = $('mbs-show-skipped').checked;
        const sort = $('mbs-sort').value;
        const rows = [...this.albums.values()];
        const cmpText = (x, y) => x.localeCompare(y, undefined, { sensitivity: 'base' });
        rows.sort((x, y) => {
            const a = x.data, b = y.data;
            if (sort === 'alpha') return cmpText(a.artist, b.artist) || cmpText(a.album, b.album);
            if (sort === 'newest') return (b.newest || '').localeCompare(a.newest || '') || cmpText(a.artist, b.artist);
            return (b.to_send - a.to_send) || cmpText(a.artist, b.artist);
        });
        // Search, order and skipped work on every album; only the first
        // `limit` of the matches are in the page. The totals count them all.
        const found = rows.filter(({ data: a }) => !q || plain(a.album).includes(q) || plain(a.artist).includes(q));
        const matches = found.filter(({ data: a }) => showSkipped || !a.skipped);
        // Skipped albums that match the search but are hidden: said in the
        // status line, so a search never looks as if it missed them.
        const hidden = q ? found.length - matches.length : 0;
        const total = matches.length;
        const credits = matches.reduce((n, { data: a }) => n + a.to_send, 0);
        const drawn = matches.slice(0, this.limit);
        const keep = new Set(drawn);
        rows.forEach((v) => { if (v.li && !keep.has(v)) v.li.remove(); });
        // moveBefore keeps focus on a row that moves, but only works on rows already in the page.
        const canMove = Object.hasOwn(Element.prototype, 'moveBefore');
        drawn.forEach((v) => {
            if (!v.li) v.li = this.albumItem(v.data);
            if (canMove && v.li.isConnected) list.moveBefore(v.li, null); else list.append(v.li);
        });
        const shown = drawn.length;
        let empty = list.querySelector('.mbs-list-empty');
        if (!shown && !(this.loading && !this.albums.size)) {
            if (!empty) {
                empty = document.createElement('li');
                empty.className = 'mbs-list-empty';
                list.append(empty);
            }
            empty.textContent = this.albums.size ? 'No albums match.' : 'Nothing to send: MusicBrainz has every credit Intelli-Tagger Studio found.';
        } else if (empty) {
            empty.remove();
        }
        const left = total - shown;
        $('mbs-more-row').hidden = left <= 0;
        if (left > 0) {
            const n = Math.min(this.PAGE, left);
            $('mbs-more').textContent = `Show ${n} more album${n === 1 ? '' : 's'}`;
        }
        const order = { most: 'most credits first', alpha: 'artist A to Z', newest: 'newest first' }[sort];
        const count = left > 0 ? `Showing ${shown} of ${total} albums.` : `${total} album${total === 1 ? '' : 's'}.`;
        let text = `${count} ${credits} credit${credits === 1 ? '' : 's'} MusicBrainz may not have.`;
        if (hidden) text += ` ${hidden} skipped album${hidden === 1 ? ' also matches' : 's also match'}: select "Show skipped albums" to see ${hidden === 1 ? 'it' : 'them'}.`;
        text += ` Order: ${order}.`;
        if (this.loading) text = this.albums.size ? `${text} Checking for changes…` : 'Loading the albums…';
        $('mbs-album-count').textContent = text;
        if (announceSort) window.MFAnnounce(text);
    },

    /** The next 50 matching albums. Focus moves to the first new one, so a
     *  keyboard or screen reader user carries on from where the list ended
     *  (the button itself moves down, or goes when nothing is left). */
    showMore: function () {
        const list = document.getElementById('mbs-list');
        const before = list.querySelectorAll('.mbs-album-btn').length;
        this.limit += this.PAGE;
        this.applyView();
        const btns = list.querySelectorAll('.mbs-album-btn');
        if (btns[before]) btns[before].focus();
        window.MFAnnounce(document.getElementById('mbs-album-count').textContent.split(' Order:')[0]);
    },

    markCurrent: function (mfId) {
        this.currentId = mfId;
        this.albums.forEach((v, id) => {
            if (!v.li) return;
            const btn = v.li.firstElementChild;
            if (id === mfId) btn.setAttribute('aria-current', 'true'); else btn.removeAttribute('aria-current');
        });
    },

    // --- ONE ALBUM ----------------------------------------------------------

    openAlbum: async function (mfId, { focusHeading = true } = {}) {
        const $ = (id) => document.getElementById(id);
        if (this.checking || this.batch) {
            window.MFAnnounce(this.batch ? 'Finish with the MusicBrainz window first.' : 'Wait for the check to finish.');
            return;
        }
        this.markCurrent(mfId);
        const seq = this.openSeq = (this.openSeq || 0) + 1;
        let data;
        try { data = await this.post('album', { mf_id: mfId }); }
        catch (err) {
            if (seq !== this.openSeq || !$('mbs-body')) return;
            $('mbs-album-h').textContent = 'This album couldn\'t be opened';
            $('mbs-album-sub').textContent = err.message;
            return;
        }
        // Another album was chosen meanwhile, or the tool was left.
        if (seq !== this.openSeq || !$('mbs-body') || this.checking) return;
        this.current = data;
        this.render();
        if (focusHeading) $('mbs-album-h').focus();
        // Check when never checked, when sent credits may have arrived, or when
        // an instrument name couldn't be checked last time.
        const again = data.credits.some((c) => c.status === 'sent' || (c.status === 'pending' && c.relationship.sendable
            && (c.track_pending || (c.relationship.kind === 'instrument' && !c.relationship.instrument_known))));
        if (!data.album.checked_at || again) this.runCheck();
    },

    /** Sorts the album's credits into what the screen shows. */
    sortCredits: function (credits) {
        const g = { send: [], waiting: [], there: [], tracks: [], no: [], aside: [] };
        credits.forEach((c) => {
            // Decided against by the user: listed apart, with "Put back".
            // One deselected just now stays where it is until the album is
            // opened again, so nothing moves under the pointer.
            if (c.status === 'dismissed' && !this.keepHere.has(c.key)) { g.aside.push(c); return; }
            if (c.status === 'sent') { g.waiting.push(c); return; }
            if (c.status === 'on_mb' || c.status === 'submitted') { g.there.push(c); return; }
            if (!c.relationship.sendable) { (c.relationship.why === 'tracks' ? g.tracks : g.no).push(c); return; }
            g.send.push(c);
        });
        return g;
    },

    /** Artist MBID to send with, or null while the user still has to choose. */
    artistFor: function (c) {
        if (c.artist_mbid) return c.artist_mbid;
        const m = c.artist_match;
        return m && m.status === 'exact' ? m.mbid : null;
    },

    ready: function (c, checked) {
        if (!checked) return false;
        if (c.relationship.kind === 'instrument' && !c.relationship.instrument_known) return false;
        if (c.track && (c.track_pending || !c.recs || !c.recs.length)) return false;   // its tracks aren't confirmed
        if (c.song_pick) return false;   // a track's song is still to be chosen
        if (c.link_only) return true;    // only the track's link to its song is sent: no artist needed
        return !!this.artistFor(c);
    },

    /** "tracks 3, 7" for the lists of credits that aren't being sent. */
    tracksNote: function (c) {
        if (!c.track || !c.tracks) return '';
        return `${c.tracks.includes(',') || c.tracks.includes(' to ') ? 'tracks' : 'track'} ${c.tracks}`;
    },

    /** For a track credit that isn't sent: its tracks by MusicBrainz's own
     *  numbers and titles when the check could confirm them, otherwise the
     *  source's own words ("A5"). */
    whichTracks: function (c) {
        const list = c.track_list || [];
        if (list.length === 1) return `track ${list[0].n}: ${list[0].title}`;
        if (list.length) return `tracks ${list.map((x) => `${x.n}. ${x.title}`).join('; ')}`;
        return c.tracks ? `source says ${c.tracks}` : '';
    },

    render: function () {
        const $ = (id) => document.getElementById(id);
        const { album, credits } = this.current;
        const checked = !!album.checked_at;
        $('mbs-album-h').textContent = album.album;
        $('mbs-album-sub').textContent = album.artist;
        $('mbs-check').hidden = false;
        $('mbs-skip').hidden = false;
        $('mbs-skip').textContent = album.skipped ? 'Stop skipping this album' : 'Skip this album';

        const body = $('mbs-body');
        const keepBatch = $('mbs-batch');
        body.replaceChildren();
        if (keepBatch) body.append(keepBatch);
        const log = document.createElement('div');
        log.id = 'mbs-check-log';
        log.className = 'mf-ev-log';
        body.append(log);

        const g = this.sortCredits(credits);
        if (!checked) {
            const p = document.createElement('p');
            p.className = 'mbs-intro';
            p.textContent = 'Checking MusicBrainz before anything can be sent…';
            body.append(p);
        }

        // Selected checkboxes, grouped by relationship. Each group with more
        // than one credit gets Select all / Deselect all (John, 2026-11-17).
        const groups = new Map();
        g.send.forEach((c) => {
            // Credits for single tracks sit in their own group, so a credit for
            // the whole release is never mistaken for one (and Select all
            // acts on one kind at a time).
            const base = c.relationship.kind === 'instrument' ? 'Instruments' : c.relationship.label;
            const label = c.track ? `${base}, on single tracks` : base;
            if (!groups.has(label)) groups.set(label, []);
            groups.get(label).push(c);
        });
        groups.forEach((list, label) => {
            const fs = document.createElement('fieldset');
            fs.className = 'mbs-group';
            fs.dataset.group = label;
            const lg = document.createElement('legend');
            lg.textContent = `${label} (${list.length})`;
            fs.append(lg);
            if (list.length > 1) fs.append(this.selectAllButton(label));
            list.forEach((c) => fs.append(this.creditRow(c, checked)));
            body.append(fs);
            this.syncSelectAll(fs);
        });
        if (checked && !g.send.length) {
            const p = document.createElement('p');
            p.className = 'mbs-intro';
            p.textContent = 'Nothing left to send for this album.';
            body.append(p);
        }

        this.asideList(body, g.aside);
        this.otherList(body, 'Waiting for MusicBrainz', g.waiting, (c) => [`${c.relationship.label}: ${c.name}`, this.tracksNote(c)],
            'Sent from Intelli-Tagger Studio. MusicBrainz shows them once the edit is accepted (edits by newer editors are voted on for up to a week); Intelli-Tagger Studio checks each time you open the album.');
        this.otherList(body, 'Already on MusicBrainz', g.there, (c) => [`${c.relationship.label || c.role}: ${c.name}`,
            [this.tracksNote(c), c.status === 'submitted' ? 'added by you' : ''].filter(Boolean).join(', ')]);
        // Grouped by reason: each reason is said once, above the credits it
        // applies to (John, 2026-12-13: the same sentence on 17 lines).
        const reason = (c) => c.relationship.reason;
        this.otherList(body, 'Only on some tracks', g.tracks,
            (c) => [`${c.relationship.label}: ${c.name}`, this.whichTracks(c)],
            'Credits for certain tracks that can\'t be sent, grouped by the reason.', reason);
        this.otherList(body, 'Can\'t be sent', g.no, (c) => [`${c.relationship.label}: ${c.name}`, ''],
            'Grouped by the reason.', reason);
        $('mbs-foot').hidden = false;
        this.updateFoot();
    },

    creditRow: function (c, checked) {
        const row = document.createElement('div');
        row.className = 'mbs-credit';
        const id = `mbs-c-${Math.random().toString(36).slice(2, 10)}`;
        const box = document.createElement('input');
        box.type = 'checkbox';
        box.id = id;
        box.dataset.key = c.key;
        box.checked = c.status === 'pending' && c.mb_check !== 'similar' && c.mb_check !== 'others' && !c.source_elsewhere;
        const label = document.createElement('label');
        label.htmlFor = id;
        label.textContent = c.relationship.kind === 'instrument'
            ? `${c.name}: ${c.relationship.instrument_known ? c.relationship.instrument : c.relationship.label}`
            : c.name;
        const meta = document.createElement('span');
        meta.className = 'mbs-meta';
        const own = c.provenance === 'Intelli-Tagger Studio (Manual)' || c.provenance === 'Submitter Confirmed';
        const bits = [own ? c.source : `From ${c.source}`];
        if (c.role && c.relationship.kind !== 'instrument' && c.role.toLowerCase() !== c.relationship.label.toLowerCase()) bits.push(`credited as "${c.role}"`);
        meta.textContent = bits.join(', ');
        row.append(box, label, meta);
        const descs = [meta];
        if (c.relationship.credited_kind) {
            const k = document.createElement('span');
            k.className = 'mbs-meta';
            k.textContent = `Sent as ${c.relationship.label.toLowerCase()}: MusicBrainz lists the song as having no lyrics.`;
            row.append(k);
            descs.push(k);
        }
        if (c.songs && c.songs.length) {
            // Writing credits: what sending does on each track's song.
            c.songs.forEach((s) => row.append(this.songLine(c, s, descs)));
        } else if (c.track && c.track_list && c.track_list.length) {
            // Which tracks, by MusicBrainz's own numbers and titles, so the
            // match can be checked at a glance before anything is sent.
            const t = document.createElement('span');
            t.className = 'mbs-meta mbs-tracks';
            const n = c.track_list.length;
            t.textContent = n === 1
                ? `On track ${c.track_list[0].n}: ${c.track_list[0].title}`
                : `On ${n} tracks: ${c.track_list.map((x) => `${x.n}. ${x.title}`).join('; ')}`;
            row.append(t);
            descs.push(t);
        }
        if (c.source_elsewhere) {
            const n = this.note('The page you confirmed this with looks like a different release: ', descs);
            const a = document.createElement('a');
            a.href = c.verified_source_url;
            a.textContent = c.verified_source_url;
            a.target = '_blank';
            a.rel = 'noreferrer';
            n.append(a, '. Select it only if this credit is right for this album too.');
            row.append(n);
        }

        if (checked) {
            const m = c.artist_match;
            if (c.mb_check === 'similar') {
                const where = !c.track ? 'on this release' : (c.recs && c.recs.length > 1 ? 'on one of these tracks, or on the whole release' : 'on this track, or on the whole release');
                row.append(this.note(`MusicBrainz already credits this person ${where}${c.mb_has ? ` (${c.mb_has})` : ''}. Select it only if this is a different credit.`, descs));
            }
            if (c.mb_check === 'others') {
                // Discogs often credits whoever arranged an old song as its writer.
                row.append(this.note(`On MusicBrainz, ${c.mb_has}. Select this only if ${c.name} also wrote the song itself, not just this version of it.`, descs));
            }
            if (c.relationship.kind === 'instrument' && !c.relationship.instrument_known) {
                row.append(this.note('MusicBrainz\'s instrument list couldn\'t be checked for this one. Check MusicBrainz again.', descs));
            }
            if (c.track && c.track_pending) {
                row.append(this.note('Its tracks haven\'t been confirmed yet. Check MusicBrainz again.', descs));
            }
            if (c.link_only) {
                // nothing to choose: the song already credits this writer
            } else if (!this.artistFor(c)) {
                if (m && m.options && m.options.length) {
                    row.append(this.artistPicker(c, m, descs));
                } else {
                    row.append(this.note(m && m.status === 'error'
                        ? 'MusicBrainz couldn\'t be searched for this name. Check MusicBrainz again later.'
                        : 'MusicBrainz has no artist by this name, so it can\'t be sent yet.', descs));
                }
            } else if (c.artist_chosen) {
                const p = document.createElement('span');
                p.className = 'mbs-meta';
                p.textContent = `MusicBrainz artist: ${c.artist_name || 'chosen by you'}`;
                row.append(p);
                descs.push(p);
            }
        }
        // A credit that starts deselected has no "no" to record: deselecting
        // an empty checkbox does nothing. This button is that "no".
        if ((checked && (c.mb_check === 'similar' || c.mb_check === 'others')) || c.source_elsewhere) {
            if (c.status === 'pending') {
                const text = c.source_elsewhere ? 'Do not submit to MusicBrainz'
                    : c.mb_check === 'others' ? 'Do not submit to MusicBrainz' : 'Do not submit to MusicBrainz';
                row.append(this.quietButton(text, this.creditName(c), 'aside', c.key));
            }
        }
        descs.forEach((d, i) => { if (!d.id) d.id = `${id}-d${i}`; });
        box.setAttribute('aria-describedby', descs.map((d) => d.id).join(' '));
        return row;
    },

    /** One track of a writing credit: its song on MusicBrainz and what
     *  sending does there, or a choice when several songs fit equally. */
    songLine: function (c, s, descs) {
        const track = `Track ${s.n} “${s.title}”`;
        if (s.pick) {
            const wrap = document.createElement('span');
            wrap.className = 'mbs-pick';
            const sid = `mbs-s-${Math.random().toString(36).slice(2, 10)}`;
            const lab = document.createElement('label');
            lab.htmlFor = sid;
            lab.className = 'mbs-need';
            lab.textContent = `${track}: more than one song on MusicBrainz fits. Which one is it?`;
            const sel = document.createElement('select');
            sel.id = sid;
            sel.dataset.song = s.rec;
            const first = document.createElement('option');
            first.value = '';
            first.textContent = 'Choose the song';
            sel.append(first);
            s.options.forEach((o) => {
                const opt = document.createElement('option');
                opt.value = o.id;
                opt.textContent = [o.title, o.dis, o.writers ? `credits ${o.writers}` : ''].filter(Boolean).join(', ');
                sel.append(opt);
            });
            const none = document.createElement('option');
            none.value = 'none';
            none.textContent = 'None of these: don\'t link it';
            sel.append(none);
            wrap.append(lab, sel);
            descs.push(lab);
            return wrap;
        }
        const t = document.createElement('span');
        t.className = 'mbs-meta mbs-tracks';
        const a = document.createElement('a');
        a.href = `https://musicbrainz.org/work/${s.work}`;
        a.target = '_blank';
        a.rel = 'noreferrer';
        a.textContent = `“${s.song_title}”${s.dis ? ` (${s.dis})` : ''}`;
        const has = s.writers ? `, which credits ${s.writers}` : ', which credits no writers yet';
        if (s.link && s.add) t.append(`${track}: links it to the song `, a, `${has}, and adds this credit there.`);
        else if (s.link) t.append(`${track}: links it to the song `, a, ', which already credits this writer.');
        else t.append(`${track}: adds this credit to its song `, a, '.');
        descs.push(t);
        return t;
    },

    creditName: function (c) {
        const what = c.relationship.kind === 'instrument'
            ? (c.relationship.instrument_known ? c.relationship.instrument : c.relationship.label)
            : c.relationship.label;
        return `${c.name}, ${what}`;
    },

    /** A quiet outlined button. `who` is added for screen readers, so twenty
     *  "Put back" buttons are told apart. */
    quietButton: function (text, who, action, key) {
        const b = document.createElement('button');
        b.type = 'button';
        b.className = 'mbs-quiet-btn';
        b.dataset[action] = key;
        const hidden = document.createElement('span');
        hidden.className = 'mf-visually-hidden';
        hidden.textContent = `: ${who}`;
        b.append(text, hidden);
        return b;
    },

    /** "Set aside by you": credits the user decided not to send (John,
     *  2026-12-07). COGA: a decision made is shown as made, in one place,
     *  and can be undone there. */
    asideList: function (body, list) {
        if (!list.length) return;
        const d = document.createElement('details');
        d.className = 'mbs-other';
        d.id = 'mbs-aside';
        const s = document.createElement('summary');
        s.textContent = `Set aside by you (${list.length})`;
        const p = document.createElement('p');
        p.textContent = 'You chose not to send these. They stay here until you put them back.';
        const ul = document.createElement('ul');
        ul.className = 'mbs-aside-list';
        list.forEach((c) => {
            const li = document.createElement('li');
            const text = document.createElement('span');
            text.textContent = `${c.relationship.label || c.role}: ${c.name}`;
            const note = this.tracksNote(c);
            if (note) {
                const w = document.createElement('span');
                w.className = 'mbs-why';
                w.textContent = ` (${note})`;
                text.append(w);
            }
            li.append(text, this.quietButton('Put back', this.creditName(c), 'back', c.key));
            ul.append(li);
        });
        d.append(s, p, ul);
        body.append(d);
    },

    /** "Same credit: don't send" (set aside) and "Put back". The screen is
     *  drawn again, so focus is put somewhere sensible by hand. */
    decide: async function (key, send) {
        const c = this.current && this.current.credits.find((x) => x.key === key);
        if (!c) return;
        try { await this.post('set_credit', { keys: c.keys || [key], send }); }
        catch (err) { window.MFAnnounce(`Error: that choice wasn't saved: ${err.message}`, { urgent: true }); return; }
        const boxes = () => [...document.querySelectorAll('#mbs-body input[type="checkbox"][data-key]')];
        const at = boxes().findIndex((b) => b.dataset.key === key);
        const wasOpen = !!document.querySelector('#mbs-aside[open]');
        c.status = send ? 'pending' : 'dismissed';
        this.keepHere.delete(key);
        this.render();
        const aside = document.getElementById('mbs-aside');
        if (aside && (wasOpen && send)) aside.open = true;
        if (send) {
            const box = boxes().find((b) => b.dataset.key === key);
            if (box) box.focus();
            window.MFAnnounce(`${this.creditName(c)}: put back.`);
        } else {
            const next = boxes()[Math.min(at, boxes().length - 1)];
            if (at >= 0 && next) next.focus(); else if (aside) aside.querySelector('summary').focus();
            window.MFAnnounce(`${this.creditName(c)}: set aside. It is listed under "Set aside by you".`);
        }
        this.loadAlbums();
    },

    /** One button per group. Both labels sit in the same grid cell (the
     *  unused one invisible), so the button never changes size when its
     *  label flips. The group's name is added for screen readers, so ten
     *  "Select all" buttons are told apart. */
    selectAllButton: function (label) {
        const b = document.createElement('button');
        b.type = 'button';
        b.className = 'mbs-select-all';
        b.dataset.selectAll = '';
        const on = document.createElement('span');
        on.className = 'mbs-sa-select';
        on.textContent = 'Select all';
        const off = document.createElement('span');
        off.className = 'mbs-sa-deselect';
        off.textContent = 'Deselect all';
        const who = document.createElement('span');
        who.className = 'mf-visually-hidden';
        who.textContent = ` ${label} credits`;
        b.append(on, off, who);
        return b;
    },

    /** Shows "Deselect all" when every credit in the group is selected. */
    syncSelectAll: function (fs) {
        const b = fs.querySelector('button[data-select-all]');
        if (!b) return;
        const boxes = [...fs.querySelectorAll('input[type="checkbox"][data-key]')];
        const all = boxes.length > 0 && boxes.every((x) => x.checked);
        b.classList.toggle('is-all', all);
        b.querySelector('.mbs-sa-select').setAttribute('aria-hidden', String(all));
        b.querySelector('.mbs-sa-deselect').setAttribute('aria-hidden', String(!all));
    },

    selectAll: async function (b) {
        const fs = b.closest('fieldset.mbs-group');
        const boxes = [...fs.querySelectorAll('input[type="checkbox"][data-key]')];
        const send = !b.classList.contains('is-all');
        const changed = boxes.filter((x) => x.checked !== send);
        changed.forEach((x) => { x.checked = send; });
        this.syncSelectAll(fs);
        this.updateFoot();
        const n = boxes.length;
        window.MFAnnounce(`${send ? 'Selected' : 'Deselected'} all ${n} ${fs.dataset.group} credit${n === 1 ? '' : 's'}.`);
        if (!changed.length) return;
        try {
            const rows = new Map((this.current ? this.current.credits : []).map((c) => [c.key, c]));
            await this.post('set_credit', { keys: changed.flatMap((x) => (rows.get(x.dataset.key) || {}).keys || [x.dataset.key]), send });
            const keys = new Set(changed.map((x) => x.dataset.key));
            (this.current ? this.current.credits : []).forEach((c) => {
                if (!keys.has(c.key)) return;
                c.status = send ? 'pending' : 'dismissed';
                this.keepHere.add(c.key);
            });
        } catch (err) {
            window.MFAnnounce(`Error: that choice wasn't saved: ${err.message}`, { urgent: true });
        }
    },

    note: function (text, descs) {
        // "Check:" in words, so the note doesn't depend on its colour alone.
        const p = document.createElement('span');
        p.className = 'mbs-need';
        p.textContent = `Check: ${text}`;
        descs.push(p);
        return p;
    },

    artistPicker: function (c, m, descs) {
        const wrap = document.createElement('span');
        wrap.className = 'mbs-pick';
        const sid = `mbs-p-${Math.random().toString(36).slice(2, 10)}`;
        const lab = document.createElement('label');
        lab.htmlFor = sid;
        lab.className = 'mbs-need';
        lab.textContent = m.status === 'ambiguous'
            ? 'More than one MusicBrainz artist has this name. Which one?'
            : 'No exact match on MusicBrainz. Is it one of these?';
        const sel = document.createElement('select');
        sel.id = sid;
        sel.dataset.pick = c.key;
        const first = document.createElement('option');
        first.value = '';
        first.textContent = 'Choose the artist';
        sel.append(first);
        m.options.forEach((o) => {
            const opt = document.createElement('option');
            opt.value = o.mbid;
            opt.dataset.name = o.name;
            opt.textContent = [o.name, o.disambiguation, o.country].filter(Boolean).join(', ');
            sel.append(opt);
        });
        const none = document.createElement('option');
        none.value = 'none';
        none.textContent = 'None of these: don\'t send';
        sel.append(none);
        wrap.append(lab, sel);
        descs.push(lab);
        return wrap;
    },

    /** A collapsed list of credits that aren't being sent. With `reasonOf`,
     *  the credits are grouped by reason: each reason is one paragraph, the
     *  credits it applies to listed under it (most common reason first). */
    otherList: function (body, title, list, line, help, reasonOf) {
        if (!list.length) return;
        const d = document.createElement('details');
        d.className = 'mbs-other';
        const s = document.createElement('summary');
        s.textContent = `${title} (${list.length})`;
        d.append(s);
        if (help) {
            const p = document.createElement('p');
            p.textContent = help;
            d.append(p);
        }
        const listOf = (items) => {
            const ul = document.createElement('ul');
            items.forEach((c) => {
                const [main, why] = line(c);
                const li = document.createElement('li');
                li.append(main);
                if (why) {
                    const w = document.createElement('span');
                    w.className = 'mbs-why';
                    w.textContent = ` (${why})`;
                    li.append(w);
                }
                ul.append(li);
            });
            return ul;
        };
        if (!reasonOf) {
            d.append(listOf(list));
        } else {
            const groups = Map.groupBy(list, (c) => reasonOf(c) || '');
            [...groups].sort((a, b) => b[1].length - a[1].length).forEach(([why, items]) => {
                if (why) {
                    const p = document.createElement('p');
                    p.className = 'mbs-reason';
                    p.textContent = why;
                    d.append(p);
                }
                d.append(listOf(items));
            });
        }
        body.append(d);
    },

    /** The selected credits that can go now, in screen order. */
    sendable: function () {
        if (!this.current || !this.current.album.checked_at) return [];
        const byKey = new Map(this.current.credits.map((c) => [c.key, c]));
        return [...document.querySelectorAll('#mbs-body input[type="checkbox"][data-key]')]
            .map((b) => ({ c: byKey.get(b.dataset.key), on: b.checked }))
            .filter(({ c, on }) => c && this.ready(c, on))
            .map(({ c }) => c);
    },

    updateFoot: function () {
        const $ = (id) => document.getElementById(id);
        if (!$('mbs-open') || !this.current) return;
        const ready = this.sendable();
        const selected = document.querySelectorAll('#mbs-body input[type="checkbox"][data-key]:checked').length;
        const n = Math.min(this.BATCH, ready.length);
        $('mbs-open').disabled = !n || this.checking || !!this.batch;
        $('mbs-open').textContent = ready.length > n ? `Open in MusicBrainz (${n} of ${ready.length})` : 'Open in MusicBrainz';
        let note;
        if (!this.current.album.checked_at) note = 'Checking MusicBrainz first.';
        else if (!ready.length) note = selected ? 'None of the selected credits can be sent yet (see the notes beside them).' : 'Nothing is selected.';
        else {
            note = `${ready.length} credit${ready.length === 1 ? '' : 's'} ready to send`;
            if (ready.length > n) note += `; MusicBrainz gets ${n} at a time`;
            const wait = selected - ready.length;
            if (wait > 0) note += `; ${wait} selected can't be sent yet (see the note${wait === 1 ? '' : 's'} beside ${wait === 1 ? 'it' : 'them'})`;
            note += '.';
        }
        $('mbs-foot-note').textContent = note;
    },

    onFormChange: async function (e) {
        const t = e.target;
        if (t.matches('input[type="checkbox"][data-key]')) {
            const fs = t.closest('fieldset.mbs-group');
            if (fs) this.syncSelectAll(fs);
            this.updateFoot();
            const c = this.current && this.current.credits.find((x) => x.key === t.dataset.key);
            try { await this.post('set_credit', { keys: (c && c.keys) || [t.dataset.key], send: t.checked }); }
            catch (err) { window.MFAnnounce(`Error: that choice wasn't saved: ${err.message}`, { urgent: true }); }
            if (c) { c.status = t.checked ? 'pending' : 'dismissed'; this.keepHere.add(c.key); }
            return;
        }
        if (t.matches('select[data-song]')) {
            // The song is the track's, so the choice applies to every credit
            // on that track: the album is checked again with it.
            if (!t.value || !this.current) return;
            try {
                await this.post('set_song', { mf_id: this.current.album.mf_id, rec: t.dataset.song, work: t.value });
            } catch (err) {
                window.MFAnnounce(`Error: that choice wasn't saved: ${err.message}`, { urgent: true });
                return;
            }
            window.MFAnnounce(t.value === 'none' ? 'Song not linked. Checking the album again.' : 'Song chosen. Checking the album again.');
            const box = t.closest('.mbs-credit')?.querySelector('input[type="checkbox"]');
            this.focusAfterCheck = box ? box.dataset.key : null;
            await this.runCheck();
            return;
        }
        if (t.matches('select[data-pick]')) {
            const key = t.dataset.pick;
            const c = this.current && this.current.credits.find((x) => x.key === key);
            if (!c || !t.value) return;
            try {
                if (t.value === 'none') {
                    await this.post('set_credit', { keys: c.keys || [key], send: false });
                    c.status = 'dismissed';
                    this.keepHere.add(c.key);
                    const box = t.closest('.mbs-credit').querySelector('input[type="checkbox"]');
                    box.checked = false;
                    const fs = box.closest('fieldset.mbs-group');
                    if (fs) this.syncSelectAll(fs);
                    window.MFAnnounce(`${c.name} won't be sent.`);
                } else {
                    const name = t.selectedOptions[0].dataset.name || '';
                    await this.post('set_artist', { keys: c.keys || [key], mbid: t.value, name });
                    c.artist_mbid = t.value; c.artist_name = name; c.artist_chosen = true;
                    const row = t.closest('.mbs-credit');
                    const fresh = this.creditRow(c, true);
                    row.replaceWith(fresh);
                    fresh.querySelector('input[type="checkbox"]').focus();
                    window.MFAnnounce(`${c.name}: artist chosen.`);
                }
            } catch (err) {
                window.MFAnnounce(`Error: that choice wasn't saved: ${err.message}`, { urgent: true });
            }
            this.updateFoot();
        }
    },

    // --- CHECK MUSICBRAINZ --------------------------------------------------

    runCheck: async function () {
        if (this.checking || !this.current) return;
        const $ = (id) => document.getElementById(id);
        const mfId = this.current.album.mf_id;
        this.checking = true;
        $('mbs-check').disabled = true;
        $('mbs-skip').disabled = true;
        $('mbs-progress').hidden = false;
        $('mbs-foot-note').hidden = true;   // the progress takes its place in the pinned bar
        this.setProgress(0, 'Checking MusicBrainz: starting…');
        this.updateFoot();
        const log = $('mbs-check-log');
        if (log) log.replaceChildren();
        try {
            const res = await fetch(this.url('check'), {
                method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ mf_id: mfId })
            });
            if (res.status === 409) throw new Error((await res.json()).message);
            await window.MFEvents.read(res, {
                log,
                onSignal: (name, data) => { if (name === 'progress') this.setProgress(data.percent, data.label); }
            });
        } catch (err) {
            window.MFEvents.render($('mbs-check-log'), { kind: 'error', text: `The check stopped: ${err.message}` });
            window.MFAnnounce(`Error: the check stopped: ${err.message}`, { urgent: true });
        } finally {
            this.checking = false;
            // The tool may have been left mid-check: look the screen up again.
            if ($('mbs-body')) {
                $('mbs-progress').hidden = true;
                $('mbs-foot-note').hidden = false;
                $('mbs-check').disabled = false;
                $('mbs-skip').disabled = false;
                const kept = $('mbs-check-log') ? [...$('mbs-check-log').childNodes] : [];
                if (this.current && this.current.album.mf_id === mfId) {
                    try {
                        this.current = await this.post('album', { mf_id: mfId });
                        this.render();
                        $('mbs-check-log').append(...kept);
                        // After choosing a song: back to that credit (its row
                        // may have moved, e.g. to "Already on MusicBrainz").
                        if (this.focusAfterCheck) {
                            const box = document.querySelector(`#mbs-body input[type="checkbox"][data-key="${CSS.escape(this.focusAfterCheck)}"]`);
                            (box || $('mbs-album-h')).focus();
                            this.focusAfterCheck = null;
                        }
                    } catch (e) { /* keep what's shown */ }
                }
                this.loadAlbums();
            }
        }
    },

    setProgress: function (percent, label) {
        const pct = Math.max(0, Math.min(100, Number(percent) || 0));
        const bar = document.getElementById('mbs-progress-bar');
        const fill = document.getElementById('mbs-progress-fill');
        const text = document.getElementById('mbs-progress-label');
        if (fill) fill.style.width = `${pct}%`;
        if (text && label) text.textContent = label;
        if (bar) {
            bar.setAttribute('aria-valuenow', String(Math.round(pct)));
            if (label) bar.setAttribute('aria-valuetext', `${label} (${Math.round(pct)}%)`);
        }
    },

    toggleSkip: async function () {
        if (!this.current) return;
        const a = this.current.album;
        try { await this.post('skip_album', { mf_id: a.mf_id, skip: !a.skipped }); }
        catch (err) { window.MFAnnounce(`Error: ${err.message}`, { urgent: true }); return; }
        a.skipped = !a.skipped;
        const entry = this.albums.get(a.mf_id);
        if (entry) { entry.data.skipped = a.skipped; if (entry.li) this.fillAlbumItem(entry.li, entry.data); }
        document.getElementById('mbs-skip').textContent = a.skipped ? 'Stop skipping this album' : 'Skip this album';
        window.MFAnnounce(a.skipped ? `${a.album} skipped. It's hidden from the list unless "Show skipped albums" is selected.` : `${a.album} is back in the list.`);
        this.applyView();
    },

    // --- SEND A BATCH -------------------------------------------------------

    openInMusicBrainz: async function () {
        if (this.batch || this.checking || !this.current) return;
        const $ = (id) => document.getElementById(id);
        const items = this.sendable().slice(0, this.BATCH);
        if (!items.length) return;
        $('mbs-open').disabled = true;
        let b;
        try {
            b = await this.post('batch', { mf_id: this.current.album.mf_id, keys: items.map((c) => c.key) });
            const res = await fetch('/open_mb_relationship_seed_window', {
                method: 'POST', headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ url: b.url, script: b.script, title: b.title, token: b.token })
            });
            if (!res.ok) throw new Error('the MusicBrainz window couldn\'t be opened');
        } catch (err) {
            window.MFAnnounce(`Error: ${err.message}`, { urgent: true });
            this.updateFoot();
            return;
        }
        this.batch = { token: b.token, count: b.count, names: new Map(items.map((c) => [c.key, `${c.relationship.kind === 'instrument' ? c.relationship.instrument : c.relationship.label}: ${c.name}`])) };
        this.showBatch({ results: {}, finished: false });
        window.MFAnnounce(`MusicBrainz is opening in another window. Intelli-Tagger Studio adds ${b.count} credit${b.count === 1 ? '' : 's'} there.`);
        this.pollBatch();
    },

    pollBatch: async function () {
        if (!this.batch) return;
        let s;
        try { s = await this.post('batch_status', { token: this.batch.token }); }
        catch (e) { s = null; }
        if (!this.batch) return;
        if (s) {
            this.batch.last = s;
            this.showBatch(s);
            if (s.finished && !this.batch.announced) {
                this.batch.announced = true;
                const ok = Object.values(s.results).filter((r) => r.ok).length;
                window.MFAnnounce(`${ok} of ${s.count} added in the MusicBrainz window. Check them there, click "Enter edit", then close that window.`);
            }
            // Closed: ask, if this screen is showing; otherwise ask on return (init).
            if (s.closed && document.getElementById('mbs-entered')) { this.askEntered(s); return; }
        }
        this.batch.timer = setTimeout(() => this.pollBatch(), 1500);
    },

    showBatch: function (s) {
        let box = document.getElementById('mbs-batch');
        const body = document.getElementById('mbs-body');
        if (!body) return;
        if (!box) {
            box = document.createElement('section');
            box.id = 'mbs-batch';
            box.setAttribute('aria-labelledby', 'mbs-batch-h');
            body.prepend(box);
        }
        const ok = Object.entries(s.results).filter(([, r]) => r.ok);
        const bad = Object.entries(s.results).filter(([, r]) => !r.ok);
        const h = document.createElement('h3');
        h.id = 'mbs-batch-h';
        h.textContent = 'MusicBrainz window';
        const p = document.createElement('p');
        p.textContent = s.finished
            ? `Added ${ok.length} of ${this.batch.count}. Check them and the edit note there, click "Enter edit", then close that window.`
            : `Adding ${this.batch.count} credits there: ${ok.length + bad.length} done so far. The window can take a few seconds to load.`;
        box.replaceChildren(h, p);
        if (bad.length) {
            const p2 = document.createElement('p');
            p2.textContent = 'Couldn\'t be added (they stay here, selected):';
            const ul = document.createElement('ul');
            bad.forEach(([k, r]) => {
                const li = document.createElement('li');
                li.textContent = `${this.batch.names.get(k) || k}${r.message ? ` (${r.message})` : ''}`;
                ul.append(li);
            });
            box.append(p2, ul);
        }
    },

    askEntered: function (s) {
        const dlg = document.getElementById('mbs-entered');
        const ok = Object.values(s.results).filter((r) => r.ok).length;
        const finish = async (entered) => {
            const token = this.batch.token;
            let marked = 0;
            try { marked = (await this.post('batch_done', { token, entered })).marked; } catch (e) { /* batch gone */ }
            clearTimeout(this.batch.timer);
            this.batch = null;
            document.getElementById('mbs-batch')?.remove();
            window.MFAnnounce(entered
                ? `${marked} credit${marked === 1 ? '' : 's'} marked as waiting for MusicBrainz.`
                : 'Nothing was recorded as sent.');
            if (this.current && document.getElementById('mbs-body')) this.openAlbum(this.current.album.mf_id, { focusHeading: false });
        };
        if (!ok || !dlg) { finish(false); return; }
        document.getElementById('mbs-entered-text').textContent =
            `The MusicBrainz window is closed. Intelli-Tagger Studio added ${ok} credit${ok === 1 ? '' : 's'} there, but can't see whether the edit was entered.`;
        dlg.addEventListener('close', () => finish(dlg.returnValue === 'yes'), { once: true });
        dlg.returnValue = '';
        dlg.showModal();
    }
};
/* --- END OF FILE musicbrainz_submit.js --- */
