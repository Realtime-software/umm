/* A state machine (umm/modules/fsm.py), any of them: the state it is in, how
   long for, and its settings, the SET lines of its file.  One with settings
   called camera, cause and area acts on what the cameras' observer reports
   (media/camera): its tab asks the observer how it is set, shows that, offers
   its areas, and says when a choice can never come to anything.  One with a
   setting called who sends to the notify agent, and is offered its people.
   One that does so when a camera stops working has the settings camera, tell
   and who.  With EACH in its file, and that setting empty, it is a machine for each
   camera, say: the tab shows those that are not in the first state. */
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
        <p class="states"></p><div class="each"></div><p class="hint since"></p></div>`);
      cards.appendChild(run);
      const $ = s => run.querySelector(s);
      const ago = s => s < 90 ? `${Math.max(0, Math.round(s))} seconds` : s < 5400 ? `${Math.round(s / 60)} minutes`
        : s < 129600 ? `${Math.round(s / 3600)} hours` : `${Math.round(s / 86400)} days`;
      const every = () => Array.isArray(doc.each);     // a machine for each value now
      const eachOf = () => (doc.settings.find(s => s.each) || {}).name || '';
      const since = () => {
        if (every()) {
          $('.each').innerHTML = doc.each.map(x => `<p style="margin:4px 0">${esc(eachOf()[0].toUpperCase() + eachOf().slice(1))} ${esc(x.value)} <span class="pill on">${esc(x.state)}</span> <span class="hint">for ${ago(Date.now() / 1000 - x.since)}</span></p>`).join('');
          $('.since').textContent = `Each ${eachOf()} has a state of its own: ${doc.each.length ? 'any other' : 'every one'} is in ${doc.states[0]}.`;
          return;
        }
        $('.each').innerHTML = ''; $('.since').textContent = doc.since ? `In this state for ${ago(Date.now() / 1000 - doc.since)}.` : ''; };

      const set = h(`<div class="card wide" hidden><h3>Settings</h3><p class="d obs" hidden></p><div class="fields"></div><p class="warn" role="status" hidden style="color:var(--danger)"></p><div class="trouble" role="status" hidden style="color:var(--danger)"></div>
        <div class="br"><button class="btn p save">Change the settings</button><span class="res" role="status"></span></div>
        <p class="hint">Changes are saved too, in umm.local.conf on the computer it runs on.</p></div>`);
      cards.appendChild(set);
      const RECORD = {both: 'When the Observer reports something', off: 'Never', always: 'Always'};
      const boxes = () => [...set.querySelectorAll('[data-set]')];
      function form() {
        set.hidden = !doc.settings.length;
        const shape = JSON.stringify(doc.settings.map(s => [s.name, s.allowed, s.about]));
        if (shape !== drawn) {
          drawn = shape;
          set.querySelector('.fields').innerHTML = doc.settings.map((s, i) => `<div class="field">
            <label for="fs${i}">${esc(s.about || s.name)}</label>${s.allowed.length
              ? `<select id="fs${i}" data-set="${esc(s.name)}">${s.allowed.map(v => `<option value="${esc(v)}">${esc(s.name === 'cause' && records() && RECORD[v] || (v ? v[0].toUpperCase() + v.slice(1) : '(empty)'))}</option>`).join('')}</select>`
              : `<input id="fs${i}" class="mono" data-set="${esc(s.name)}" ${s.number ? 'type="number" min="0" step="any"' : ''}>`}</div>`).join('');
        } else if (set.contains(document.activeElement) || busy) return;   // not under someone's hands
        for (const b of boxes()) {
          const v = doc.settings.find(s => s.name === b.dataset.set).value;
          if (b.dataset.set === 'area') areas(v); else if (b.dataset.set === 'camera' && eachCamera()) cameras(v); else if (b.dataset.set === 'who') people(v); else if (b.dataset.set === 'with') others(v); else b.value = v;
        }
        observer();
      }

      // ── the cameras' observer, for a machine that acts on its reports ─────
      const OBS = 5513;
      let cams = null;                                // what the cameras say
      const records = () => /camera_control/.test(doc.file || '');   // it has them recorded
      let seen = null, asked = 0;                     // its last answer, and when it was first asked
      const box = name => boxes().find(b => b.dataset.set === name);
      const watching = () => ['camera', 'cause'].every(n => doc.settings.some(s => s.name === n));
      const ofDown = () => ['camera', 'tell', 'who'].every(n => doc.settings.some(s => s.name === n));
      const eachCamera = () => doc.settings.some(s => s.name === 'camera' && s.each);
      const anyCamera = () => eachCamera() && box('camera').value === '';
      const known = () => [...new Set([...(cams ? cams.numbers() : []), ...(seen ? seen.cameras.map(c => Number(c.camera == null ? c : c.camera)) : [])])]
        .filter(n => n > 0).sort((a, b) => a - b);
      // the cameras it acts on, as far as they are known
      const chosen = () => anyCamera() ? known() : [Number(box('camera').value)];
      const cameras = value => choices('camera', value, true, () => [['', 'Every camera'], ...known().map(n => [String(n), `Camera ${n}`])], 'not seen yet');
      // a camera's own watches, or if it has none, those for every camera
      function reportsOf(cause, n) {
        if (seen && ((seen.ignored || []).includes(n) || (seen.skipped || []).some(k => k.camera === n && k.cause === cause))) return [];
        const all = (seen ? seen.watches : []).filter(w => w.cause === cause);
        const own = all.filter(w => w.camera === n);
        return own.length ? own : all.filter(w => w.camera === null);
      }
      // the same for all it acts on, an area of several cameras once
      function reports(cause) {
        const from = source();
        const found = from.length ? from.flatMap(n => reportsOf(cause, n)) : reportsOf(cause, null);
        return found.filter((w, i) => found.findIndex(x => x.area === w.area) === i);
      }
      // whose reports they are: another camera's, for one recorded with it
      const source = () => box('with') && box('with').value ? [Number(box('with').value)] : chosen();
      const others = value => choices('with', value, known().length > 0, () => [['', 'Its own'],
        ...known().filter(n => n !== Number(box('camera').value)).map(n => [String(n), `Camera ${n}`])], 'not seen yet');
      // the area: a list once the observer has said what it has, else a box to type in
      const areas = value => choices('area', value, watching() && !!seen, () => [['', 'Anywhere'],
        ...reports('movement').map(w => [w.area, w.area])], "not one of the Observer's");
      // a setting as a list of what there is, or while that is not known a box to type in
      function choices(name, value, known, list, stranger) {
        const old = box(name);
        if (!old) return;
        const all = known ? list() : [], made = JSON.stringify([known, all, value]);
        if (old.dataset.made === made) { old.value = value; return; }
        const b = document.createElement(known ? 'select' : 'input');
        b.id = old.id; b.dataset.set = name; b.dataset.made = made;
        if (known) {
          for (const [v, text] of all) b.add(new Option(text, v));
          if (value && !all.some(a => a[0] === value)) b.add(new Option(`${value} (${stranger})`, value));
        } else b.className = 'mono';
        old.replaceWith(b); b.value = value;
      }

      // ── the notify agent, for a machine that tells someone ────────────────
      const NOTIFY = 22;
      let post = null;                                // its last answer
      const people = value => choices('who', value, !!post && Object.keys(post.recipients).length > 0, () => {
        const names = Object.keys(post.recipients);
        return [...names, ...(names.length > 1 ? [names.join(', ')] : [])].map(n => [n, n]);
      }, 'not in notify.local.conf');
      function cannotTell() {
        const who = box('who').value.split(',').map(n => n.trim().toLowerCase()).filter(Boolean);
        if (!post) return ['The Notify agent has not answered, so nobody can be told. Start it.'];
        if (!Object.keys(post.recipients).length)
          return ['Nobody can be told yet: put them in notify.local.conf, on the Manager\'s Files page, and restart the Notify agent.'];
        if (!who.length) return ['Choose who to tell.'];
        const lost = who.filter(n => !post.recipients[n]), mute = who.filter(n => post.recipients[n] && !post.recipients[n].via.length);
        return [lost.length && `${lost.join(', ')}: not in notify.local.conf.`,
                mute.length && `${mute.join(', ')}: no way to reach them is set up in notify.local.conf.`].filter(Boolean);
      }
      function observer() {
        const says = set.querySelector('.obs'), warn = set.querySelector('.warn');
        const trouble = set.querySelector('.trouble');
        if (ofDown()) {
          says.hidden = trouble.hidden = true;
          cams = cams || UMM.cameras(ctx, observer);
          if (box('camera') !== document.activeElement) cameras(box('camera').value);
          const tell = box('tell').value, late = asked && Date.now() - asked > 3000, bad = [];
          if (tell !== 'off' && late) {
            if (!seen) bad.push('The Observer has not answered, and it is what says a camera has stopped working. Start it.');
            else if (!seen.on) bad.push('The Observer is stopped, and it is what says a camera has stopped working: start it on its tab.');
            if (tell !== 'alarm') bad.push(...cannotTell());
          }
          warn.hidden = !bad.length; warn.textContent = bad.join(' ');
          return;
        }
        if (!watching()) { says.hidden = warn.hidden = trouble.hidden = true; return; }
        cams = cams || UMM.cameras(ctx, observer);
        if (eachCamera() && box('camera') !== document.activeElement) cameras(box('camera').value);
        const any = anyCamera(), cause = box('cause').value, area = box('area') ? box('area').value : '';
        const idle = cause === 'off' || cause === 'always', from = source();
        const on = any ? 'any camera' : `camera ${from[0]}`;
        const moves = reports('movement'), sounds = reports('sound');
        const quiet = !seen && (!asked || Date.now() - asked < 3000);     // give it time to answer
        const list = n => { const m = reportsOf('movement', n), s = reportsOf('sound', n);
          return [m.length && 'movement in ' + m.map(w => `${w.area} (${w.trigger})`).join(', '),
                  s.length && `sound (${s[0].trigger})`].filter(Boolean).join('; ') || 'nothing'; };
        says.hidden = false;
        says.textContent = (records() ? 'Whatever the Observer reports is recorded: movement or sound, where and how much, are set on its tab. ' : 'The triggers are set on the Observer\'s tab, not here. ') + (quiet ? '' : !seen ? 'It has not said how it is set.'
          : from.length > 1 && new Set(from.map(list)).size === 1 ? `On each camera it reports ${list(from[0])}.`
          : from.map(n => `On camera ${n} it reports ${list(n)}.`).join(' '));
        const both = cause === 'both', why = [];
        if (cause === 'always') says.textContent = 'Always recorded: what the Observer reports makes no difference here.';
        if (!idle && !quiet) {
          if (!seen) why.push('The Observer has not answered, so nothing may be reported. Start it; or if it is on another computer, the bridge may not be passing its messages on.');
          else {
            if (!seen.on) why.push('The Observer is stopped: nothing is reported until it is started on its tab.');
            if (cause === 'movement' && !moves.length) why.push(`The Observer is not watching for movement on ${on}.`);
            else if (cause !== 'sound' && area && !moves.some(w => w.area === area))
              why.push(`The Observer has no area called ${area} on ${on}, so movement will never do anything here.`);
            if (cause === 'sound' && !sounds.length) why.push(`The Observer is not listening for sound on ${on}.`);
            if (both && !moves.length && !sounds.length) why.push(`The Observer is not watching ${on} for anything.`);
          }
        }
        if (cause !== 'off' && !quiet && box('who')) why.push(...cannotTell());
        warn.hidden = !why.length; warn.textContent = why.join(' ');
        // the camera itself: off, or sending what cannot be recorded or heard
        const bad = cause === 'off' ? [] : chosen().map(n => [n, cams.trouble(n, {record: records(),
          ...(cause === 'always' || from[0] !== chosen()[0] ? {} : {sound: cause === 'sound' || (both && reportsOf('sound', n).length > 0),
            either: both && reportsOf('movement', n).length > 0})})]);
        UMM.cameraWarning(trouble, cams, bad.filter(b => b[1].length));
      }
      set.addEventListener('input', e => {
        if (e.target.dataset.set === 'camera' && watching() && box('area')) areas(box('area').value);
        observer();
      });
      let listening = false;
      function askObserver() {
        if (!watching() && !ofDown()) return;
        if (!asked) asked = Date.now();
        const alsoNotify = () => { if (box('who')) ctx.send(`${NOTIFY},103`); };
        if (listening) { ctx.send(`${OBS},105`); alsoNotify(); return; }
        listening = true;
        if (box('who')) ctx.subscribe(NOTIFY, 104, [], msg => {
          let d; try { d = JSON.parse(msg.get('JSON') || '{}'); } catch { return; }
          post = {recipients: d.recipients || {}, at: Date.now()};
          const b = box('who');
          if (b && b !== document.activeElement) people(b.value);
          observer();
        }).then(alsoNotify);
        ctx.subscribe(OBS, 106, [], msg => {
          let d; try { d = JSON.parse(msg.get('JSON') || '{}'); } catch { return; }
          seen = {watches: d.watches || [], cameras: d.cameras || [], ignored: d.ignored || [], skipped: d.skipped || [], on: msg.get('Char', 1112) !== 'off', at: Date.now()};
          const a = box('area');
          if (a && a !== document.activeElement) areas(a.value);
          const w = box('with');
          if (w && w !== document.activeElement) others(w.value);
          observer();
        }).then(() => ctx.send(`${OBS},105`));
      }
      let busy = false, answered = null;
      set.querySelector('.save').onclick = async () => {
        const res = set.querySelector('.res');
        const bad = boxes().find(b => b.value.includes('"') || (b.type === 'number' && b.dataset.set !== 'with' && (b.value === '' || Number(b.value) < 0)));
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
        if (post && Date.now() - post.at > 15000) post = null;
        if (++turns % 3 === 0) askObserver(); }, 2000);

      const more = h('<details class="raw"><summary>Its other messages, and its log</summary></details>');
      el.appendChild(more); ctx.generic(more);
    },
  });
})();
