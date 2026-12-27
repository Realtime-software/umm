/* A state machine (umm/modules/fsm.py), any of them: the state it is in, how
   long for, and its settings, the SET lines of its file.  One with settings
   called camera, cause and area acts on what the cameras' observer reports
   (media/camera): its tab asks the observer how it is set, shows that, offers
   its areas, and says when a choice can never come to anything. */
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

      const set = h(`<div class="card wide" hidden><h3>Settings</h3><p class="d obs" hidden></p><div class="fields"></div><p class="warn" role="status" hidden style="color:var(--danger)"></p>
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
              ? `<select id="fs${i}" data-set="${esc(s.name)}">${s.allowed.map(v => `<option value="${esc(v)}">${esc(v ? v[0].toUpperCase() + v.slice(1) : '(empty)')}</option>`).join('')}</select>`
              : `<input id="fs${i}" class="mono" data-set="${esc(s.name)}" ${s.number ? 'type="number" min="0" step="any"' : ''}>`}</div>`).join('');
        } else if (set.contains(document.activeElement) || busy) return;   // not under someone's hands
        for (const b of boxes()) {
          const v = doc.settings.find(s => s.name === b.dataset.set).value;
          if (b.dataset.set === 'area') areas(v); else b.value = v;
        }
        observer();
      }

      // ── the cameras' observer, for a machine that acts on its reports ─────
      const OBS = 5513;
      let seen = null, asked = 0;                     // its last answer, and when it was first asked
      const box = name => boxes().find(b => b.dataset.set === name);
      const watching = () => ['camera', 'cause', 'area'].every(n => doc.settings.some(s => s.name === n));
      // a camera's own watches, or if it has none, those for every camera
      function reports(cause) {
        const all = (seen ? seen.watches : []).filter(w => w.cause === cause);
        const own = all.filter(w => w.camera === Number(box('camera').value));
        return own.length ? own : all.filter(w => w.camera === null);
      }
      // the area: a list once the observer has said what it has, else a box to type in
      function areas(value) {
        const old = box('area');
        if (!old || !watching()) { if (old) old.value = value; return; }
        const names = reports('movement').map(w => w.area), made = JSON.stringify([!!seen, names, value]);
        if (old.dataset.made === made) { old.value = value; return; }
        const b = document.createElement(seen ? 'select' : 'input');
        b.id = old.id; b.dataset.set = 'area'; b.dataset.made = made;
        if (seen) {
          const add = (v, text) => b.add(new Option(text, v));
          add('', 'Anywhere');
          for (const n of names) add(n, n);
          if (value && !names.includes(value)) add(value, `${value} (not one of the Observer's)`);
        } else b.className = 'mono';
        old.replaceWith(b); b.value = value;
      }
      function observer() {
        const says = set.querySelector('.obs'), warn = set.querySelector('.warn');
        if (!watching()) { says.hidden = warn.hidden = true; return; }
        const n = box('camera').value, cause = box('cause').value, area = box('area').value;
        const moves = reports('movement'), sounds = reports('sound');
        const cam = seen && seen.cameras.find(c => c.camera === Number(n));
        const quiet = !seen && (!asked || Date.now() - asked < 3000);     // give it time to answer
        const list = [moves.length && 'movement in ' + moves.map(w => `${w.area} (${w.trigger})`).join(', '),
                      sounds.length && `sound (${sounds[0].trigger})`].filter(Boolean).join('; ');
        says.hidden = false;
        says.textContent = 'The triggers are set on the Observer\'s tab, not here. ' + (quiet ? '' : !seen ? 'It has not said how it is set.'
          : `On camera ${n} it reports ${list || 'nothing'}.`);
        const both = cause === 'both', why = [];
        if (cause !== 'off' && !quiet) {
          if (!seen) why.push('The Observer has not answered, so nothing may be reported. Start it; or if it is on another computer, the bridge may not be passing its messages on.');
          else {
            if (!seen.on) why.push('The Observer is stopped: nothing is reported until it is started on its tab.');
            if (cause === 'movement' && !moves.length) why.push(`The Observer is not watching for movement on camera ${n}.`);
            else if (cause !== 'sound' && area && !moves.some(w => w.area === area))
              why.push(`The Observer has no area called ${area} on camera ${n}, so movement will never do anything here.`);
            if (cause === 'sound' && !sounds.length) why.push(`The Observer is not listening for sound on camera ${n}.`);
            else if (cause !== 'movement' && sounds.length && cam && cam.state === 'live' && !cam.sound)
              why.push(`Camera ${n} is not sending sound${both && moves.length && !why.length ? ', so only movement can be reported' : ''}: turn it on on the Camera tab.`);
            if (both && !moves.length && !sounds.length) why.push(`The Observer is not watching camera ${n} for anything.`);
          }
        }
        warn.hidden = !why.length; warn.textContent = why.join(' ');
      }
      set.addEventListener('input', e => {
        if (e.target.dataset.set === 'camera' && watching() && box('area')) areas(box('area').value);
        observer();
      });
      let listening = false;
      function askObserver() {
        if (!watching()) return;
        if (!asked) asked = Date.now();
        if (listening) return void ctx.send(`${OBS},105`);
        listening = true;
        ctx.subscribe(OBS, 106, [], msg => {
          let d; try { d = JSON.parse(msg.get('JSON') || '{}'); } catch { return; }
          seen = {watches: d.watches || [], cameras: d.cameras || [], on: msg.get('Char', 1112) !== 'off', at: Date.now()};
          const a = box('area');
          if (a && a !== document.activeElement) areas(a.value);
          observer();
        }).then(() => ctx.send(`${OBS},105`));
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
        if (!asked) askObserver();
      }).then(() => ctx.send(`${M},103`));
      let turns = 0;
      const ask = setInterval(() => { if (!el.isConnected) return clearInterval(ask);
        if (document.hidden || busy) return;
        ctx.send(`${M},103`);
        if (seen && Date.now() - seen.at > 15000) seen = null;      // it no longer answers
        if (++turns % 3 === 0) askObserver(); }, 2000);

      const more = h('<details class="raw"><summary>Its other messages, and its log</summary></details>');
      el.appendChild(more); ctx.generic(more);
    },
  });
})();
