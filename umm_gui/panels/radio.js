/* The radio example's agents (examples/radio): capture, player, transcriber
   and clip agent.  Every message of theirs names its fields with a meta word,
   numbered as in examples/radio/radio.conf. */
(() => {
  const META = {index: 4, seq: 1100, duration: 1101, bitrate: 1102, codec: 1103, title: 1104,
                text: 11, word: 1107, before: 1108, after: 1109, station: 1110,
                state: 1112, stationName: 1113};
  // the message's sender is its origin (attach_id is the page's own attach)
  const fromThis = (ctx, msg) => String(msg.origin).split('.').pop() === String(ctx.agent.attach_id);
  const header = (ctx, extra = '') => ctx.h(`<div><h1>${ctx.esc(ctx.agent.name)}</h1>
    <p class="sub">${ctx.esc(ctx.cap ? ctx.cap.description : '')}${extra}<br><code>mtype ${ctx.agent.mtype}</code></p></div>`);
  const players = ctx => ctx.agents().map(a => ({a, cap: ctx.capOf(a)}))
                             .filter(p => p.cap && p.cap.what === 'RadioPlayer');
  const more = ctx => {
    const d = ctx.h('<details class="raw"><summary>Its other messages, and its log</summary></details>');
    ctx.el.appendChild(d); ctx.generic(d);
  };

  UMM.panel({
    name: 'radiocapture', what: ['RadioCapture'], handles: [102, 103, 104, 106],
    render(ctx) {
      const {el, h, esc, agent} = ctx;
      const M = agent.mtype;
      el.appendChild(header(ctx));
      const cards = h('<div class="cards"></div>'); el.appendChild(cards);
      const q = v => '"' + String(v).replace(/"/g, '%22') + '"';
      const RECENT = 'umm-radio-recent';
      const recent = () => { try { return JSON.parse(localStorage.getItem(RECENT) || '[]'); } catch { return []; } };
      const remember = u => { try { localStorage.setItem(RECENT, JSON.stringify([u, ...recent().filter(x => x !== u)].slice(0, 10))); } catch {} };
      const stations = new Map();          // number -> {state, url, name, title, last, fmt}

      const list = h(`<div class="card wide"><h3>Stations</h3>
        <p class="d">One agent captures every station. Each has a number: its chunks carry it, and the player,
        transcriber and clips go by it. Listen changes a station's source, Stop ends it, and the others carry on;
        add another at the foot.</p>
        <datalist id="cu-recent"></datalist>
        <div class="rows"><p class="hint">Asking the agent…</p></div></div>`);
      cards.appendChild(list);
      const rows = list.querySelector('.rows');

      const add = h(`<div style="border-top:.5px solid var(--border);padding-top:10px;margin-top:2px">
        <h3 style="font-size:12px">Add a station</h3>
        <div class="fr"><div class="field" style="flex:5"><label for="nu">Stream or playlist URL (MP3 or AAC)</label>
          <input id="nu" class="mono" list="cu-recent" placeholder="https://stream.example.com/live.mp3"></div>
          <div class="field"><label for="nn">Station number</label><input id="nn" class="mono"></div>
          <div class="field"><label for="nc">Chunk (s)</label><input id="nc" class="mono" value="10"></div></div>
        <p class="hint" style="margin:-4px 0 6px">The list that opens in the address box is only the stations you have
        used on this computer. To find others, use Find a station below.</p>
        <div class="br"><button class="btn p" id="add-go">Listen</button><span class="res"></span></div>
        <div class="line keep" hidden style="white-space:pre-wrap"></div>
        <p class="hint keephint" hidden>That lasts until the agent restarts. To have the agent listen to these stations every time
        it starts, put the lines above in umm.local.conf: they replace the station in umm.conf.</p></div>`);
      list.appendChild(add);

      const find = h(`<div style="border-top:.5px solid var(--border);padding-top:10px;margin-top:10px">
        <h3 style="font-size:12px">Find a station</h3>
        <p class="hint" style="margin-bottom:6px">Searches the Radio Browser directory (radio-browser.info) through the
        capture agent, most listened-to first, and lists only stations it can play: MP3 or AAC streams, not HLS.
        Give a name, a country, or both; with neither, the most listened-to stations anywhere.</p>
        <div class="fr"><div class="field" style="flex:4;margin:0"><label for="sq">Name, or part of it</label><input id="sq" placeholder="BBC, jazz, Triple J…"></div>
          <div class="field" style="flex:2;margin:0"><label for="sc">Country</label><input id="sc" list="sc-list" placeholder="any"></div>
          <div class="br" style="margin:0;align-self:flex-end"><button class="btn">Search</button></div></div>
        <datalist id="sc-list">${['Australia', 'New Zealand', 'United Kingdom', 'Ireland', 'United States', 'Canada', 'South Africa',
          'India', 'Germany', 'France', 'Netherlands', 'Spain', 'Italy', 'Japan'].map(c => `<option value="${c}"></option>`).join('')}</datalist>
        <div class="found" style="margin-top:6px"></div></div>`);
      list.appendChild(find);
      const found = find.querySelector('.found'), sq = find.querySelector('#sq'), sc = find.querySelector('#sc');
      let asked = '', askedIn = '';
      const doSearch = async () => {
        asked = sq.value.trim(); askedIn = sc.value.trim();
        found.innerHTML = '<span class="hint">Searching…</span>';
        const r = await ctx.send(`${M},106` + (asked ? ` Char[text] ${q(asked)}` : '') + (askedIn ? ` Char[country] ${q(askedIn)}` : ''));
        if (!r.ok) ctx.result(found, r);
      };
      find.querySelector('button').onclick = doSearch;
      sq.onkeydown = sc.onkeydown = e => { if (e.key === 'Enter') doSearch(); };
      ctx.subscribe(M, 107, [], msg => {
        if (!fromThis(ctx, msg)) return;
        let doc = {}; try { doc = JSON.parse(msg.get('JSON') || '{}'); } catch { return; }
        if (doc.query !== asked || (doc.country || '') !== askedIn) return;   // an older search
        if (doc.error) { found.innerHTML = `<span class="res err">${esc(doc.error)}</span>`; return; }
        const st = doc.stations || [];
        if (!st.length) { found.innerHTML = '<span class="hint">No playable station found. Try part of the name, another spelling, or the country\'s two-letter code (AU, GB).</span>'; return; }
        found.innerHTML = `<p class="hint" style="margin:0 0 4px">${st.length} station${st.length === 1 ? '' : 's'}, most listened-to first</p>`;
        const t = h(`<table class="tbl"><thead><tr><th>Station</th><th>Where</th><th>Format</th><th></th></tr></thead><tbody></tbody></table>`);
        for (const x of st) {
          const tr = h(`<tr><td>${esc(x.name)}${x.homepage ? ` <a href="${esc(x.homepage)}" target="_blank" rel="noopener" class="hint">site</a>` : ''}</td>
            <td>${esc(x.country || x.countrycode || '')}${x.language ? ` <span class="hint">${esc(x.language)}</span>` : ''}</td>
            <td class="mono">${esc(x.codec)}${x.bitrate ? ' ' + esc(x.bitrate) : ''}</td>
            <td style="white-space:nowrap"><button class="btn sm p">Listen</button></td></tr>`);
          tr.querySelector('button').onclick = async () => {
            const n = Number(add.querySelector('#nn').value.trim()) || nextFree();
            await listen(n, x.url, 10, add.querySelector('.res'));
          };
          t.querySelector('tbody').appendChild(tr);
        }
        found.appendChild(t);
      });
      const nextFree = () => { let n = 1; while (stations.has(n) && stations.get(n).state !== 'stopped') n++; return n; };

      async function listen(station, url, secs, res) {
        if (!url) return ctx.result(res, {ok: false, msg: 'Give the stream or playlist URL'});
        const line = `${M},102 Int[index] ${station} Char[url] ${q(url)}` + (secs && secs !== 10 ? ` Int[duration-ms] ${Math.round(secs * 1000)}` : '');
        const r = await ctx.send(line);
        ctx.result(res, r);
        if (r.ok) {
          remember(url); drawRecent();
          const keep = add.querySelector('.keep'); keep.hidden = false;
          // every station it is listening to, this one included, one Listen a line
          const urls = new Map([...stations].filter(([n, st]) => n > 0 && st.url && st.state !== 'stopped')
                                            .map(([n, st]) => [n, st.url]));
          urls.set(station, url);
          keep.textContent = '[startup.radio-capture]\n' + [...urls].sort((a, b) => a[0] - b[0])
            .map(([n, u]) => `Radio,Listen Int[index] ${n} Char[url] ${q(u)}`).join('\n');
          add.querySelector('.keephint').hidden = false;
        }
        return r;
      }
      const drawRecent = () => { list.querySelector('#cu-recent').innerHTML = recent().map(u => `<option value="${esc(u)}"></option>`).join(''); };
      drawRecent();
      add.querySelector('button').onclick = async () => {
        const v = id => add.querySelector(id).value.trim();
        const n = Number(v('#nn')) || nextFree();
        const r = await listen(n, v('#nu'), Number(v('#nc')) || 10, add.querySelector('.res'));
        if (r && r.ok) { add.querySelector('#nu').value = ''; add.querySelector('#nn').value = ''; }
      };

      function draw() {
        const nums = [...stations.keys()].filter(n => n > 0).sort((x, y) => x - y);
        add.querySelector('#nn').placeholder = String(nextFree());
        if (!nums.length) { rows.innerHTML = '<p class="hint">No stations yet: add one below.</p>'; return; }
        rows.innerHTML = '';
        for (const n of nums) {
          const st = stations.get(n);
          const card = h(`<div style="border-top:.5px solid var(--border);padding:8px 0">
            <div class="br" style="margin:0 0 4px"><b>Station ${n}</b>
              <span class="pill${st.state === 'listening' ? ' on' : (/^failed/.test(st.state) ? ' warn' : '')}">${esc(st.state)}</span>
              <span class="hint">${esc(st.name || '')}${st.title ? ' · ' + esc(st.title) : ''}</span></div>
            <div class="fr"><div class="field" style="flex:5;margin:0"><input class="mono u" list="cu-recent" aria-label="Station ${n} URL" value="${esc(st.url || '')}"></div>
              <div class="br" style="margin:0"><button class="btn sm p go">Listen</button><button class="btn sm d stop">Stop</button></div></div>
            <div class="hint mono">${esc(st.last || '')}${st.fmt ? ' · ' + esc(st.fmt) : ''}</div>
            <span class="res"></span></div>`);
          const res = card.querySelector('.res');
          card.querySelector('.go').onclick = () => listen(n, card.querySelector('.u').value.trim(), 10, res);
          card.querySelector('.stop').onclick = async () => ctx.result(res, await ctx.send(`${M},103 Int[index] ${n}`));
          rows.appendChild(card);
        }
      }
      let drawPending = false;
      const later = () => { if (!drawPending) { drawPending = true; setTimeout(() => { drawPending = false; draw(); }, 150); } };
      ctx.subscribe(M, 105, [], msg => {
        if (!fromThis(ctx, msg)) return;
        const n = Number(msg.get('Int', META.index));  // fields arrive as text
        if (!n) { later(); return; }                  // station 0: the agent has none yet
        const st = stations.get(n) || {};
        Object.assign(st, {state: msg.get('Char', META.state) || '', url: msg.get('Char', 2) || '',
                           name: msg.get('Char', META.stationName) || ''});
        if (msg.get('Char', META.title)) st.title = msg.get('Char', META.title);
        stations.set(n, st); later();
      }).then(() => ctx.send(`${M},104`));
      ctx.subscribe(M, 101, [], msg => {
        if (!fromThis(ctx, msg)) return;
        const n = Number(msg.get('Int', META.index)), st = stations.get(n) || {state: 'listening'};
        st.title = msg.get('Char', META.title) || st.title;
        st.last = `chunk ${msg.get('Int', META.seq)} at ${msg.ts}`;
        st.fmt = `${msg.get('Char', META.codec)} ${msg.get('Int', META.bitrate)} kbit/s`;
        stations.set(n, st);
        const row = [...rows.children].find(c => c.querySelector('b') && c.querySelector('b').textContent === `Station ${n}`);
        if (row) { row.querySelector('.hint.mono').textContent = `${st.last} · ${st.fmt}`; } else later();
      });
      more(ctx);
    },
  });

  UMM.panel({
    name: 'radioplayer', what: ['RadioPlayer'],
    render(ctx) {
      const {el, h, esc} = ctx;
      el.appendChild(header(ctx));
      // the player names itself as localhost; a console opened from another
      // computer reaches it by the console's own host name instead
      let url = ctx.cap && ctx.cap.instance;
      if (url && /^http:\/\/localhost[:/]/.test(url) && !['localhost', '127.0.0.1', '::1', '[::1]'].includes(location.hostname))
        url = url.replace('localhost', location.hostname);
      const card = h(`<div class="cards"><div class="card wide"><h3>Listen</h3>
        ${url ? `<p class="d">One page for every station: choose one on it, or open a station's own link.</p>
          <audio controls preload="none" style="width:100%"></audio>
          <div class="br links"><span class="hint">Asking which stations there are…</span></div>`
              : '<p class="hint">This player has no web page (it was started with --http 0).</p>'}
        </div></div>`);
      el.appendChild(card);
      if (!url) return;
      const audio = card.querySelector('audio'), links = card.querySelector('.links');
      // its own play button plays the first station (the player's /stream);
      // Play station N switches.  preload=none: nothing is fetched until play
      let stream = `${url}stream`, stale = false, tunedAt = 0;
      const tune = () => { tunedAt = Date.now(); audio.src = stream + (stream.includes('?') ? '&' : '?') + 't=' + Date.now(); };
      tune();
      // a live stream paused and played again would go on from where it
      // stopped: start again from now instead
      audio.onpause = () => { if (Date.now() - tunedAt > 1000) stale = true; };   // not the pause a new src makes
      audio.onplay = () => { if (stale) { stale = false; tune(); audio.play(); } };
      audio.onerror = () => {
        links.insertAdjacentHTML('afterbegin', `<span class="res err" style="margin-right:8px">The player could not be reached or has no station yet.</span>`);
        setTimeout(() => { const e = links.querySelector('.res.err'); if (e) e.remove(); }, 6000);
      };
      const seen = new Set();
      const draw = () => {
        const nums = [...seen].sort((a, b) => a - b);
        links.innerHTML = nums.length ? '' : '<span class="hint">No station is being captured.</span>';
        for (const n of nums) {
          const b = h(`<span class="br" style="margin:0 8px 0 0"><button class="btn sm">Play station ${n}</button>
            <a class="btn sm" href="${esc(url)}?station=${n}" target="_blank" rel="noopener">Its page</a></span>`);
          b.querySelector('button').onclick = () => { stream = `${url}stream?station=${n}`; stale = false; tune(); audio.play(); };
          links.appendChild(b);
        }
      };
      ctx.subscribe(5500, 105, [], msg => {
        const n = Number(msg.get('Int', META.index)), state = msg.get('Char', META.state) || '';
        if (!n) return;
        if (state === 'stopped') seen.delete(n); else seen.add(n);
        draw();
      }).then(() => ctx.send('5500,104'));
      // the stations the player itself is hearing: the capture agent may be on
      // another router (its chunks brought over a bridge), so its states are not here
      const fromPlayer = async () => {
        try {
          const st = await (await fetch(`${url}status`, {cache: 'no-store'})).json();
          let changed = false;
          for (const s of st.stations || []) {
            const n = Number(s.key);
            if (n > 0 && !seen.has(n)) { seen.add(n); changed = true; }
          }
          if (changed || !seen.size) draw();
        } catch {
          if (!seen.size) links.innerHTML = `<span class="hint">The player's page (${esc(url)}) does not answer from this browser.</span>`;
        }
      };
      fromPlayer();
      const timer = setInterval(() => { if (document.body.contains(card)) fromPlayer(); else clearInterval(timer); }, 5000);
    },
  });

  UMM.panel({
    name: 'radiotranscriber', what: ['RadioTranscriber'],
    render(ctx) {
      const {el, h, esc} = ctx;
      el.appendChild(header(ctx, ctx.cap && ctx.cap.instance ? ` Model: <code>${esc(ctx.cap.instance)}</code>.` : ''));
      const card = h(`<div class="card wide"><h3>What is being said</h3>
        <div class="fr"><div class="field"><label for="tq">Highlight a word</label><input id="tq" placeholder="Australia"></div></div>
        <div class="log" style="max-height:420px" aria-live="polite"><div class="t">The next transcript appears here, a few seconds after its chunk.</div></div></div>`);
      el.appendChild(card);
      const log = card.querySelector('.log'), q = card.querySelector('#tq');
      const lines = [];
      const mark = text => {
        const w = q.value.trim();
        if (!w) return esc(text);
        const re = new RegExp(w.replace(/[.*+?^${}()|[\]\\]/g, '\\$&'), 'gi');
        return esc(text).replace(re, m => `<mark>${m}</mark>`);
      };
      const draw = () => {
        if (!lines.length) return;
        log.innerHTML = lines.map(l => `<div><span class="t">${esc(l.ts)}</span><span class="n">${esc(l.station)}·${esc(l.seq)}</span>${mark(l.text || '(nothing said)')}</div>`).join('');
        log.scrollTop = log.scrollHeight;
      };
      q.oninput = draw;
      ctx.subscribe(5501, 101, [], msg => {
        if (!fromThis(ctx, msg)) return;
        lines.push({ts: msg.ts, station: msg.get('Int', META.index), seq: msg.get('Int', META.seq), text: msg.get('Char', META.text)});
        if (lines.length > 300) lines.shift();
        draw();
      });
      more(ctx);
    },
  });

  UMM.panel({
    name: 'radioclipper', what: ['RadioClipper'], handles: [101, 102, 103],
    render(ctx) {
      const {el, h, esc, agent} = ctx;
      const C = agent.mtype;
      el.appendChild(header(ctx));
      const cards = h('<div class="cards"></div>'); el.appendChild(cards);

      const add = h(`<div class="card"><h3>Wait for a word</h3>
        <p class="d">Each time it is said, the audio from before it to after it goes to whoever listens for the clip's number.
        A clip can wait for several words: add each one with the same number.</p>
        <div class="fr"><div class="field" style="flex:3"><label for="cw">Word or words</label><input id="cw" placeholder="Australia"></div>
          <div class="field"><label for="cn">Clip number</label><input id="cn" class="mono" value="7"></div></div>
        <div class="fr"><div class="field"><label for="cb">Seconds before</label><input id="cb" class="mono" value="30"></div>
          <div class="field"><label for="ca">Seconds after</label><input id="ca" class="mono" value="60"></div>
          <div class="field"><label for="cs">Station (empty = all)</label><input id="cs" class="mono"></div></div>
        <div class="br"><button class="btn p" id="cw-go">Add the word</button><span class="res"></span></div>
        <p class="hint" style="margin-top:8px">To hear a clip:<br><code class="cmd">python3 -m examples.radio.player --clip 7 --http 8901</code><br>then open http://localhost:8901/</p></div>`);
      cards.appendChild(add);
      const v = id => add.querySelector(id).value.trim();
      add.querySelector('#cn').oninput = () => { add.querySelector('.cmd').textContent = `python3 -m examples.radio.player --clip ${v('#cn') || 'N'} --http 8901`; };
      add.querySelector('button').onclick = async () => {
        const res = add.querySelector('.res');
        if (!v('#cw')) return ctx.result(res, {ok: false, msg: 'Write the word to wait for'});
        let line = `${C},101 Int[index] ${v('#cn')} Char[1107] "${v('#cw').replace(/"/g, "'")}" Int[1108] ${v('#cb') || 0} Int[1109] ${v('#ca') || 0}`;
        if (v('#cs')) line += ` Int[1110] ${v('#cs')}`;
        const r = await ctx.send(line);
        ctx.result(res, r);
        if (r.ok) add.querySelector('#cw').value = '';
        setTimeout(ask, 400);
      };
      add.querySelector('#cw').onkeydown = e => { if (e.key === 'Enter') add.querySelector('button').click(); };

      const list = h(`<div class="card"><h3>Clips and their words</h3>
        <table class="tbl"><thead><tr><th>Clip</th><th>Word</th><th>Before / after</th><th>Matches</th><th></th></tr></thead>
        <tbody><tr><td colspan="5" class="hint">Asking…</td></tr></tbody></table>
        <div class="br"><button class="btn sm">Ask again</button></div></div>`);
      cards.appendChild(list);
      const body = list.querySelector('tbody');
      const ask = () => ctx.send(`${C},103`);
      list.querySelector('.br button').onclick = ask;
      ctx.subscribe(C, 104, [], msg => {
        let doc = {}; try { doc = JSON.parse(msg.get('JSON') || '{}'); } catch {}
        const clips = Array.isArray(doc) ? doc : (doc.clips || []);
        if (first && (doc.recent || []).length) {       // matches from before the tab opened
          log.innerHTML = ''; first = false;
          for (const m of doc.recent) addMatch(m.time, m.clip, m.station, m.word, m.text);
        }
        body.innerHTML = clips.length ? '' : '<tr><td colspan="5" class="hint">None.</td></tr>';
        const q = w => '"' + String(w).replace(/"/g, "'") + '"';
        let last = null;
        for (const c of clips) {
          if (c.clip !== last) {                     // a clip's heading row: stop all its words
            last = c.clip;
            const n = clips.filter(x => x.clip === c.clip).length;
            const head = h(`<tr><td class="mono"><b>${esc(c.clip)}</b></td>
              <td colspan="2" class="hint">${n} word${n === 1 ? '' : 's'}${c.sending && c.sending.length ? ' <span class="pill on">sending</span>' : ''}</td>
              <td></td><td><button class="btn sm d">Stop clip</button></td></tr>`);
            head.querySelector('button').onclick = async () => { await ctx.send(`${C},102 Int[index] ${c.clip}`); setTimeout(ask, 300); };
            body.appendChild(head);
          }
          const tr = h(`<tr><td></td><td>${esc(c.word)}${c.station != null ? ` <span class="pill">station ${esc(c.station)}</span>` : ''}</td>
            <td class="mono">${esc(c.before)} s / ${esc(c.after)} s</td>
            <td>${esc(c.matches)}</td>
            <td><button class="btn sm">Remove</button></td></tr>`);
          tr.querySelector('button').onclick = async () => {
            await ctx.send(`${C},102 Int[index] ${c.clip} Char[1107] ${q(c.word)}`); setTimeout(ask, 300);
          };
          body.appendChild(tr);
        }
      }).then(ask);

      const matches = h(`<div class="card wide"><h3>Matches</h3>
        <div class="log" aria-live="polite"><div class="t">When a word is said, it appears here.</div></div></div>`);
      cards.appendChild(matches);
      const log = matches.querySelector('.log');
      let first = true;
      function addMatch(time, clip, station, word, text) {
        log.appendChild(h(`<div><span class="t">${esc(time)}</span><span class="n">clip ${esc(clip)} · station ${esc(station)}</span>
          <b>${esc(word)}</b>: ${esc(text)}</div>`));
        log.scrollTop = log.scrollHeight;
      }
      ctx.subscribe(C, 107, [], msg => {
        if (first) { log.innerHTML = ''; first = false; }
        addMatch(msg.ts, msg.get('Int', META.index), msg.get('Int', META.station), msg.get('Char', META.word), msg.get('Char', META.text));
        setTimeout(ask, 300);
      });
      more(ctx);
    },
  });
})();
