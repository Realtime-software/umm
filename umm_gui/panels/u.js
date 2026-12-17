/* U's panel: what the interpreter is doing now (running, watching,
   waiting), and when each program started.  It asks Status when the tab
   opens and again whenever U says a program started, finished, stopped,
   was halted or went on watching, so it keeps up without asking every few
   seconds.  Then the generic forms (Run, Halt, Status) and its log. */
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
      <p class="hint when"></p></div>`);
    el.appendChild(card);
    const body = card.querySelector('.now');
    const since = {};                       // program -> when it started, as this page saw it
    const unq = v => String(v == null ? '' : v).replace(/^"([\s\S]*)"$/, '$1');   // Char values come quoted
    const chars = (msg, n) => msg.fields.filter(f => f.type === 'Char' && (f.metaName === n || f.meta === n))
                                        .map(f => unq(f.value));
    const pill = (cls, text) => `<span class="pill ${cls}">${text}</span>`;

    const show = (running, watching, waiting) => {
      const rows = [];
      if (running) rows.push(`<tr><td>${pill('on', 'running')}</td><td class="mono">${esc(running)}</td><td class="hint">${since[running] ? 'since ' + esc(since[running]) : ''}</td></tr>`);
      for (const w of watching)
        rows.push(`<tr><td>${pill('on', 'watching')}</td><td class="mono">${esc(w)}</td><td class="hint">${since[w] ? 'since ' + esc(since[w]) : ''} · its on blocks and start blocks go on until Halt</td></tr>`);
      if (waiting) rows.push(`<tr><td>${pill('', 'waiting')}</td><td colspan="2">${waiting} program${waiting === 1 ? '' : 's'} queued</td></tr>`);
      if (!rows.length) rows.push('<tr><td class="hint" colspan="3">Nothing running or watching. Run a program with the Run form below.</td></tr>');
      body.innerHTML = rows.join('');
      card.querySelector('.when').textContent = 'Updated at ' + new Date().toTimeString().slice(0, 8);
    };
    const ask = () => ctx.send(`${N},115`);

    ctx.subscribe(N, 116, [], msg => {
      const file = chars(msg, 'file')[0] || '';
      const w = chars(msg, 'watching');
      const waiting = parseInt((msg.fields.find(f => f.type === 'Int') || {}).value || '0', 10);
      show(file, w, waiting);
    }).then(ask);
    for (const st of [101, 105]) {          // Started, Watching: note when it began
      ctx.subscribe(N, st, [], msg => {
        const f = chars(msg, 'file')[0];
        if (f && st === 101) since[f] = msg.ts;
        setTimeout(ask, 200);
      });
    }
    for (const st of [102, 103, 114])       // Finished, Stopped, Halted
      ctx.subscribe(N, st, [], () => setTimeout(ask, 200));

    const more = h('<div></div>');
    el.appendChild(more); ctx.generic(more, false);
  },
});
