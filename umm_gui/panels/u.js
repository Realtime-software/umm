/* U's panel: what the interpreter is doing now (running, watching,
   waiting, about to run again), and when each program started.  It asks
   Status when the tab opens and again whenever U says a program started,
   finished, stopped, is to be run again, was halted or went on watching, so
   it keeps up without asking every few seconds.  Each program has a Halt
   button, and a box for Run whenever U starts, which is kept in
   umm.local.conf by the supervisor of U's machine.  Then the generic forms
   (Run, Halt, Status, AtStart) and its log. */
UMM.panel({
  name: 'u',
  what: ['U'],
  handles: [],
  render(ctx) {
    const {el, agent, h, esc} = ctx;
    const N = agent.mtype;
    el.appendChild(h(`<div><h1>${esc(agent.name)}</h1>
      <p class="sub">${ctx.cap ? esc(ctx.cap.description) : ''}<br><code>mtype ${N}</code></p></div>`));
    const card = h(`<div class="card wide"><h3>Now</h3>
      <table class="tbl"><tbody class="now"><tr><td class="hint">Asking U…</td></tr></tbody></table>
      <p class="hint when"></p>
      <div class="res"></div>
      <p class="hint boot" style="display:none">U runs the ticked programs each time it starts. To have U itself start
      with UMM, put <code>[agent.u-interpreter]</code> and <code>after = supervisor</code> in umm.local.conf
      (the U Guide, section 2.5).</p></div>`);
    el.appendChild(card);
    const body = card.querySelector('.now');
    const since = {};                       // program -> when it started, as this page saw it
    const ended = {};                       // program -> how it ended, for those seen here
    let atStart = [], busy = false;
    const unq = v => String(v == null ? '' : v).replace(/^"([\s\S]*)"$/, '$1');   // Char values come quoted
    const chars = (msg, n) => msg.fields.filter(f => f.type === 'Char' && (f.metaName === n || f.meta === n))
                                        .map(f => unq(f.value));
    const pill = (cls, text) => `<span class="pill ${cls}" style="white-space:nowrap">${text}</span>`;
    const fileTLVs = names => names.map(n => `Char[file] "${n}"`).join(' ');

    const show = (running, watching, waiting, again) => {
      const rows = [], listed = new Set();
      const row = (cls, word, name, hint, halt) => {
        if (listed.has(name)) return;
        listed.add(name);
        rows.push(`<tr><td>${pill(cls, word)}</td><td class="mono">${esc(name)}</td><td class="hint">${hint}</td>
          <td><label class="hint" style="white-space:nowrap"><input type="checkbox" class="boot-box" data-p="${esc(name)}"
            ${atStart.includes(name) ? 'checked' : ''} ${busy ? 'disabled' : ''}> Run whenever U starts</label></td>
          <td>${halt ? `<button class="btn sm halt" style="white-space:nowrap" data-p="${esc(name)}">Halt</button>` : ''}</td></tr>`);
      };
      const from = n => since[n] ? 'since ' + esc(since[n]) : '';
      if (running) row('on', 'running', running, from(running), true);
      for (const w of watching)
        row('on', 'watching', w, (from(w) ? from(w) + ' · ' : '') + 'until Halt', true);
      for (const a of again) row('warn', 'restarting', a, esc(ended[a] || ''), true);
      if (waiting) rows.push(`<tr><td>${pill('', 'waiting')}</td><td colspan="4">${waiting} program${waiting === 1 ? '' : 's'} queued</td></tr>`);
      for (const p of new Set([...Object.keys(ended), ...atStart]))
        row('', ended[p] ? (ended[p].startsWith('finished') ? 'finished' : 'stopped') : 'not running', p,
            esc((ended[p] || '').replace(/^(finished|stopped),? ?/, '')), false);
      if (!rows.length) rows.push('<tr><td class="hint" colspan="5">Nothing running or watching. Run a program with the Run form below.</td></tr>');
      body.innerHTML = rows.join('');
      card.querySelector('.boot').style.display = atStart.length ? '' : 'none';
      card.querySelector('.when').textContent = 'Updated at ' + new Date().toTimeString().slice(0, 8);
    };
    const ask = () => ctx.send(`${N},115`);
    const res = card.querySelector('.res');

    body.addEventListener('click', async ev => {
      const b = ev.target.closest('.halt');
      if (b) { const r = await ctx.send(`${N},113 ${fileTLVs([b.dataset.p])}`); if (!r.ok) ctx.result(res, r); }
    });
    body.addEventListener('change', async ev => {
      const box = ev.target.closest('.boot-box');
      if (!box || busy) return;
      const p = box.dataset.p, on = box.checked;
      const want = atStart.filter(n => n !== p).concat(on ? [p] : []);
      busy = true;                          // one change at a time: each sends the whole list
      body.querySelectorAll('.boot-box').forEach(x => x.disabled = true);
      // kept first: U only notes it, so what is ticked is what will happen
      const who = agent.name === 'U' ? 'U,AtStart' : `${N},117`;
      const kept = await ctx.keep([117], [`${who} ${fileTLVs(want)}`.trim()]);
      if (kept.ok) await ctx.send(`${N},117 ${fileTLVs(want)} Bool[run] false`);
      busy = false;
      ctx.result(res, kept.ok ? {ok: true, msg: `${p} ${on ? 'will run' : 'will no longer run'} whenever U starts`}
                              : {ok: false, msg: kept.msg.replace('In use, but not saved', 'Not saved')});
      setTimeout(ask, 200);
    });

    ctx.subscribe(N, 116, [], msg => {
      const file = chars(msg, 'file')[0] || '';
      const w = chars(msg, 'watching');
      const waiting = parseInt((msg.fields.find(f => f.type === 'Int') || {}).value || '0', 10);
      atStart = chars(msg, 'at-start');
      show(file, w, waiting, chars(msg, 'restarting'));
    }).then(ask);
    for (const st of [101, 105]) {          // Started, Watching: note when it began
      ctx.subscribe(N, st, [], msg => {
        const f = chars(msg, 'file')[0];
        if (f && st === 101) { since[f] = msg.ts; delete ended[f]; }
        setTimeout(ask, 200);
      });
    }
    for (const st of [102, 103, 106])       // Finished, Stopped, Restarting
      ctx.subscribe(N, st, [], msg => {
        const f = chars(msg, 'file')[0], why = chars(msg, 'text')[0];
        if (f) ended[f] = st === 102 ? `finished at ${msg.ts}` : st === 103 ? `stopped, ${why || ''}` : why || '';
        setTimeout(ask, 200);
      });
    ctx.subscribe(N, 114, [], () => setTimeout(ask, 200));    // Halted

    const more = h('<div></div>');
    el.appendChild(more); ctx.generic(more, false);
  },
});
