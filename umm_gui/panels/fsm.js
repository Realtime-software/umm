/* A state machine (umm/modules/fsm.py), any of them: the state it is in, how
   long for, and its settings, the SET lines of its file. */
(() => {
  UMM.panel({
    name: 'fsm', what: ['FSM'], handles: [103, 105],
    render(ctx) {
      const {el, h, esc, agent} = ctx;
      const M = agent.mtype;
      el.appendChild(h(`<div><h1>${esc(agent.name)}</h1>
        <p class="sub">A state machine: in each state it waits for certain messages, sends others, and moves to the next.
        <br><code>mtype ${M}</code> <span class="file"></span></p></div>`));
      const cards = h('<div class="cards"></div>'); el.appendChild(cards);
      let doc = {states: [], settings: []}, now = '', drawn = '';

      const run = h(`<div class="card wide"><h3>State <span class="pill st">asking…</span></h3>
        <p class="states"></p><p class="hint since"></p></div>`);
      cards.appendChild(run);
      const $ = s => run.querySelector(s);
      const ago = s => s < 90 ? `${Math.max(0, Math.round(s))} seconds` : s < 5400 ? `${Math.round(s / 60)} minutes`
        : s < 129600 ? `${Math.round(s / 3600)} hours` : `${Math.round(s / 86400)} days`;
      const since = () => { $('.since').textContent = doc.since ? `In this state for ${ago(Date.now() / 1000 - doc.since)}.` : ''; };

      const set = h(`<div class="card wide" hidden><h3>Settings</h3><div class="fields"></div>
        <div class="br"><button class="btn p save">Change the settings</button><span class="res" role="status"></span></div>
        <p class="hint">Changes are saved too, in umm.local.conf on the computer it runs on.</p></div>`);
      cards.appendChild(set);
      const boxes = () => [...set.querySelectorAll('[data-set]')];
      function form() {
        set.hidden = !doc.settings.length;
        const shape = JSON.stringify(doc.settings.map(s => [s.name, s.allowed, s.about]));
        if (shape !== drawn) {
          drawn = shape;
          set.querySelector('.fields').innerHTML = doc.settings.map((s, i) => `<div class="field">
            <label for="fs${i}">${esc(s.about || s.name)}</label>${s.allowed.length
              ? `<select id="fs${i}" data-set="${esc(s.name)}">${s.allowed.map(v => `<option value="${esc(v)}">${esc(v || '(empty)')}</option>`).join('')}</select>`
              : `<input id="fs${i}" class="mono" data-set="${esc(s.name)}" ${s.number ? 'type="number" min="0" step="any"' : ''}>`}</div>`).join('');
        } else if (set.contains(document.activeElement) || busy) return;   // not under someone's hands
        for (const b of boxes()) b.value = doc.settings.find(s => s.name === b.dataset.set).value;
      }
      let busy = false, answered = null;
      set.querySelector('.save').onclick = async () => {
        const res = set.querySelector('.res');
        const bad = boxes().find(b => b.value.includes('"') || (b.type === 'number' && (b.value === '' || Number(b.value) < 0)));
        if (bad) return ctx.result(res, {ok: false, msg: `${bad.labels[0].textContent}: ` + (bad.type === 'number' ? 'a number, 0 or more' : 'no quotes, please')});
        const line = b => `Char[name] "${b.dataset.set}" Char[value] "${b.value}"`;
        const want = Object.fromEntries(boxes().map(b => [b.dataset.set, b.value]));
        busy = true;
        try {
          const told = new Promise(resolve => { answered = resolve; setTimeout(() => resolve(null), 4000); });
          const sent = await ctx.send(`${M},105 ${boxes().map(line).join(' ')}`);
          if (!sent.ok) return ctx.result(res, sent);
          const d = await told;
          if (!d) return ctx.result(res, {ok: false, msg: 'It did not answer'});
          if (d.note) return ctx.result(res, {ok: false, msg: d.note});
          if (d.settings.some(s => s.value !== want[s.name])) return ctx.result(res, {ok: false, msg: 'It has not changed them'});
          ctx.result(res, {ok: true, msg: 'changed'});
          const kept = await ctx.keep([105], boxes().map(b => `${ctx.typeText(M, 105)} ${line(b)}`));
          ctx.result(res, kept.ok ? {ok: true, msg: `in use now, and ${kept.msg}`} : kept);
        } finally { busy = false; answered = null; }
      };

      ctx.subscribe(M, 104, [], msg => {
        now = msg.get('Char', 8) || '';
        try { doc = Object.assign({states: [], settings: []}, JSON.parse(msg.get('JSON') || '{}')); } catch { return; }
        if (answered) answered(doc);
        $('.st').textContent = now; $('.st').className = 'pill st on';
        el.querySelector('.file').textContent = doc.file ? `· ${doc.file}` : '';
        $('.states').innerHTML = doc.states.map(s => `<span class="pill${s === now ? ' on' : ''}">${esc(s)}</span>`).join(' ');
        since(); form();
      }).then(() => ctx.send(`${M},103`));
      const ask = setInterval(() => { if (!el.isConnected) return clearInterval(ask);
        if (!document.hidden && !busy) ctx.send(`${M},103`); }, 2000);

      const more = h('<details class="raw"><summary>Its other messages, and its log</summary></details>');
      el.appendChild(more); ctx.generic(more);
    },
  });
})();
