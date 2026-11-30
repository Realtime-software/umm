/* The radio example's agents (examples/radio): capture, player, transcriber
   and clip agent.  Every message of theirs names its fields with a meta word,
   numbered as in examples/radio/radio.conf. */
(() => {
  const META = {index: 4, seq: 1100, duration: 1101, bitrate: 1102, codec: 1103, title: 1104,
                text: 1106, word: 1107, before: 1108, after: 1109, station: 1110,
                state: 1112, stationName: 1113};
  // the message's sender is its origin (attach_id is the page's own attach)
  const fromThis = (ctx, msg) => String(msg.origin).split('.').pop() === String(ctx.agent.attach_id);
  const header = (ctx, extra = '') => ctx.h(`<div><h1>${ctx.esc(ctx.agent.name)}</h1>
    <p class="sub">${ctx.esc(ctx.cap ? ctx.cap.description : '')}${extra}<br><code>mtype ${ctx.agent.mtype}</code></p></div>`);
  const players = ctx => ctx.agents().map(a => ({a, cap: ctx.capOf(a)}))
                             .filter(p => p.cap && p.cap.what === 'RadioPlayer');
  const more = ctx => {
    const d = ctx.h('<details class="raw"><summary>Every message it takes, and its log</summary></details>');
    ctx.el.appendChild(d); ctx.generic(d);
  };

  UMM.panel({
    name: 'radiocapture', what: ['RadioCapture'],
    render(ctx) {
      const {el, h, esc, agent} = ctx;
      const M = agent.mtype;
      el.appendChild(header(ctx));
      const cards = h('<div class="cards"></div>'); el.appendChild(cards);
      let station = null, current = '';

      const src = h(`<div class="card wide"><h3>Source</h3>
        <p class="d">An internet radio stream or playlist (MP3 or AAC). Listening to a new one stops the old;
        the player, transcriber and clips carry on with the new station.</p>
        <div class="fr"><div class="field" style="flex:5"><label for="cu">Stream or playlist URL</label>
          <input id="cu" class="mono" list="cu-recent" placeholder="https://stream.example.com/live.mp3"></div>
          <div class="field"><label for="cc">Chunk (seconds)</label><input id="cc" class="mono" value="10"></div></div>
        <datalist id="cu-recent"></datalist>
        <div class="br"><button class="btn p go">Listen</button><button class="btn d stop">Stop</button>
          <span class="res"></span></div>
        <div class="line keep" hidden></div>
        <p class="hint keephint" hidden>That lasts until the agent restarts. To make it the agent's source every time it
        starts, put the line above in its section of umm.local.conf.</p></div>`);
      cards.appendChild(src);
      const url = src.querySelector('#cu'), res = src.querySelector('.res');
      const RECENT = 'umm-radio-recent';
      const recent = () => { try { return JSON.parse(localStorage.getItem(RECENT) || '[]'); } catch { return []; } };
      const remember = u => { try { localStorage.setItem(RECENT, JSON.stringify([u, ...recent().filter(x => x !== u)].slice(0, 10))); } catch {} drawRecent(); };
      const drawRecent = () => { src.querySelector('#cu-recent').innerHTML = recent().map(u => `<option value="${esc(u)}"></option>`).join(''); };
      drawRecent();
      const q = v => '"' + String(v).replace(/"/g, '%22') + '"';
      src.querySelector('.go').onclick = async () => {
        const u = url.value.trim();
        if (!u) return ctx.result(res, {ok: false, msg: 'Give the stream or playlist URL'});
        if (station == null) return ctx.result(res, {ok: false, msg: 'The agent has not said which station it is yet'});
        const secs = Number(src.querySelector('#cc').value) || 10;
        const line = `${M},102 Int[index] ${station} Char[url] ${q(u)}` + (secs !== 10 ? ` Int[duration-ms] ${Math.round(secs * 1000)}` : '');
        const r = await ctx.send(line);
        ctx.result(res, r);
        if (r.ok) {
          remember(u);
          const keep = src.querySelector('.keep'); keep.hidden = false;
          keep.textContent = `[agent.radio-capture]\nstartup_msg = Radio,Listen Int[index] ${station} Char[url] ${q(u)}`;
          keep.style.whiteSpace = 'pre-wrap';
          src.querySelector('.keephint').hidden = false;
        }
      };
      url.onkeydown = e => { if (e.key === 'Enter') src.querySelector('.go').click(); };
      src.querySelector('.stop').onclick = async () => {
        if (station == null) return;
        ctx.result(res, await ctx.send(`${M},103 Int[index] ${station}`));
      };

      const now = h(`<div class="card wide"><h3>On air</h3>
        <table class="tbl"><tbody>
          <tr><th>State</th><td class="state">asking…</td></tr>
          <tr><th>Source</th><td class="mono url">-</td></tr>
          <tr><th>Station</th><td class="name">-</td></tr>
          <tr><th>Now playing</th><td class="title">-</td></tr>
          <tr><th>Last chunk</th><td class="mono last">-</td></tr>
          <tr><th>Format</th><td class="mono fmt">-</td></tr>
        </tbody></table>
        <div class="br listen"></div></div>`);
      cards.appendChild(now);
      const listen = now.querySelector('.listen');
      const ps = players(ctx);
      listen.innerHTML = ps.length
        ? ps.map(p => p.cap.instance ? `<a class="btn" href="${esc(p.cap.instance)}" target="_blank" rel="noopener">Listen: ${esc(p.a.name)}</a>` : '').join('')
        : '<span class="hint">No player is running: <code>./runumm start radio-player</code></span>';
      const set = (cls, v) => { now.querySelector('.' + cls).textContent = v; };
      ctx.subscribe(M, 105, [], msg => {
        if (!fromThis(ctx, msg)) return;
        station = msg.get('Int', META.index);
        const state = msg.get('Char', META.state) || '';
        current = msg.get('Char', 2) || '';
        now.querySelector('.state').innerHTML = `<span class="pill${state === 'listening' ? ' on' : (/^failed/.test(state) ? ' warn' : '')}">${esc(state)}</span>`;
        set('url', current || '-');
        set('name', msg.get('Char', META.stationName) || '-');
        if (msg.get('Char', META.title)) set('title', msg.get('Char', META.title));
        if (!url.value && current) url.value = current;
      }).then(() => ctx.send(`${M},104`));
      let count = 0;
      ctx.subscribe(M, 101, [], msg => {
        if (!fromThis(ctx, msg)) return;
        count++;
        const g = (t, m) => msg.get(t, m);
        set('title', g('Char', META.title) || '(the station sends no title)');
        set('last', `chunk ${g('Int', META.seq)} at ${msg.ts}, ${(g('Int', META.duration) / 1000).toFixed(1)} s · ${count} since this page opened`);
        set('fmt', `${g('Char', META.codec)} ${g('Int', META.bitrate)} kbit/s`);
      });
      more(ctx);
    },
  });

  UMM.panel({
    name: 'radioplayer', what: ['RadioPlayer'],
    render(ctx) {
      const {el, h, esc} = ctx;
      el.appendChild(header(ctx));
      const url = ctx.cap && ctx.cap.instance;
      el.appendChild(h(`<div class="cards"><div class="card wide"><h3>Listen</h3>
        ${url ? `<audio controls preload="none" src="${esc(url)}stream" style="width:100%"></audio>
          <div class="br"><a class="btn" href="${esc(url)}" target="_blank" rel="noopener">Open its page, with the transcript</a></div>`
              : '<p class="hint">This player has no web page (it was started with --http 0).</p>'}
        </div></div>`));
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
    name: 'radioclipper', what: ['RadioClipper'],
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
        <div class="br"><button class="btn p">Add the word</button><span class="res"></span></div>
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
        let clips = []; try { clips = JSON.parse(msg.get('JSON') || '[]'); } catch {}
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
      ctx.subscribe(C, 107, [], msg => {
        if (first) { log.innerHTML = ''; first = false; }
        log.appendChild(h(`<div><span class="t">${esc(msg.ts)}</span><span class="n">clip ${esc(msg.get('Int', META.index))}</span>
          <b>${esc(msg.get('Char', META.word))}</b>: ${esc(msg.get('Char', META.text))}</div>`));
        log.scrollTop = log.scrollHeight;
        setTimeout(ask, 300);
      });
      more(ctx);
    },
  });
})();
