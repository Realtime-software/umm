/* The cameras' observer (media/camera/observer.py): what it sees, small and
   grey, with the parts that have changed; the areas it watches, drawn on that
   picture; each one's level against its trigger; and what has started and
   ended while the tab is open.  Fields are named by the meta words in
   media/camera/camera.conf. */
(() => {
  const META = {index: 4, state: 1112, trigger: 1115, level: 1125, cause: 1128, why: 1129,
                duration: 1101, area: 1213, active: 1218};
  const WHY = {quiet: '', stopped: ', stopped', lost: ', camera lost', changed: ', watch changed'};
  const bytes = b64 => Uint8Array.from(atob(b64), c => c.charCodeAt(0));

  UMM.panel({
    name: 'observer', what: ['Observer'], handles: [101, 102, 103, 104, 105, 107, 109, 110],
    render(ctx) {
      const {el, h, esc, agent} = ctx;
      const M = agent.mtype;
      el.appendChild(h(`<div><h1>${esc(agent.name)}</h1>
        <p class="sub">${esc(ctx.cap ? ctx.cap.description : 'Observer')}<br><code>mtype ${M}</code></p></div>`));
      const cards = h('<div class="cards"></div>'); el.appendChild(cards);
      let doc = {watches: [], cameras: []}, on = true, cur = null, view = null, draft = null;
      let first = Number(new URLSearchParams(location.search).get('camera')) || null;
      const levels = new Map(), active = new Set();
      const q = v => '"' + String(v).replace(/"/g, '%22') + '"';
      const key = (cam, cause, area) => `${cam}|${cause}|${area}`;

      // ── what it sees ──────────────────────────────────────────────────────
      const see = h(`<div class="card wide"><h3>What it sees <span class="pill st">asking…</span></h3>
        <p class="d">The parts that count as moving are red. To watch only part of the picture, drag across it.</p>
        <div class="fr"><div class="field"><label for="oc">Camera</label><select id="oc"></select></div>
          <div class="field" style="flex:3"><p class="hint about" style="margin:18px 0 0"></p></div></div>
        <canvas class="pic" width="640" height="360" style="display:block;width:100%;max-width:640px;background:#000;
          border-radius:6px;cursor:crosshair;touch-action:none" aria-label="What the observer sees"></canvas>
        <div class="bars" style="max-width:640px;margin-top:8px"></div>
        <div class="br" style="margin-top:8px"><button class="btn p go">Start</button><button class="btn d stop">Stop</button>
          <span class="res"></span></div><div class="trouble" role="status" hidden style="color:var(--danger)"></div>
        <p class="hint note"></p></div>`);
      cards.appendChild(see);
      // the camera shown is told to be listened to, and sends no sound
      const cams = UMM.cameras(ctx, trouble);
      function trouble() {
        const why = cur === null || !watches('sound').length ? [] : cams.trouble(cur, {sound: true}).filter(w => !/is off|not sending sound/.test(w));
        UMM.cameraWarning(S('.trouble'), cams, why.length ? [[cur, ['It listens for sound, but: ' + why.join(' ')]]] : []);
      }
      const S = s => see.querySelector(s), canvas = S('canvas'), g = canvas.getContext('2d');
      S('.go').onclick = async () => ctx.result(S('.res'), await ctx.send(`${M},109`));
      S('.stop').onclick = async () => ctx.result(S('.res'), await ctx.send(`${M},110`));
      S('#oc').onchange = () => { cur = Number(S('#oc').value); view = null; draft = null; drawn(); redraw(); };

      const isWhole = a => a.across === 100 && a.down === 100;
      const called = w => w.cause === 'sound' ? 'Sound' : w.area === 'picture' && isWhole(w) ? 'Whole picture' : w.area;

      // a camera's own watches, or if it has none, everyone's
      function watches(cause) {
        if ((doc.ignored || []).includes(cur) || (doc.skipped || []).some(k => k.camera === cur && k.cause === cause)) return [];
        const all = doc.watches.filter(w => w.cause === cause), own = all.filter(w => w.camera === cur);
        return own.length ? own : all.filter(w => w.camera === null);
      }

      function draw() {
        const W = canvas.width, H = canvas.height;
        g.fillStyle = '#000'; g.fillRect(0, 0, W, H);
        if (view && view.grey) {
          const small = document.createElement('canvas'); small.width = view.width; small.height = view.height;
          const sg = small.getContext('2d'), im = sg.createImageData(view.width, view.height), px = bytes(view.grey);
          for (let i = 0; i < px.length; i++) { im.data[4 * i] = im.data[4 * i + 1] = im.data[4 * i + 2] = px[i]; im.data[4 * i + 3] = 255; }
          sg.putImageData(im, 0, 0); g.drawImage(small, 0, 0, W, H);
          if (view.changed) {
            const c = bytes(view.changed), cw = W / view.columns, ch = H / view.rows;
            g.fillStyle = 'rgba(230,60,50,.45)';
            for (let i = 0; i < view.columns * view.rows; i++)
              if (c[i >> 3] & (128 >> (i & 7))) g.fillRect((i % view.columns) * cw, Math.floor(i / view.columns) * ch, cw + .5, ch + .5);
          }
        } else {
          g.fillStyle = '#98a1b3'; g.font = '15px system-ui'; g.textAlign = 'center';
          g.fillText(cur === null ? 'No camera yet: start one' : 'Waiting for a picture…', W / 2, H / 2);
        }
        const box = (a, colour, name, dash) => {
          const x = a.x * W / 100, y = a.y * H / 100, w = a.across * W / 100, ht = a.down * H / 100;
          g.setLineDash(dash || []); g.lineWidth = 3; g.strokeStyle = colour; g.strokeRect(x + 1.5, y + 1.5, w - 3, ht - 3);
          if (!name) return;
          g.font = '600 14px system-ui'; g.textAlign = 'left'; g.fillStyle = colour;
          g.fillRect(x, y, g.measureText(name).width + 12, 21); g.fillStyle = '#fff'; g.fillText(name, x + 6, y + 15);
        };
        for (const w of watches('movement'))
          box(w, active.has(key(cur, 'movement', w.area)) ? '#d9362b' : '#159a6d', called(w));
        if (draft) box(draft, '#e0a800', '', [8, 5]);
        g.setLineDash([]);
      }

      function bars() {
        const all = [...watches('movement'), ...watches('sound')], host = S('.bars');
        host.innerHTML = cur === null ? '' : all.map(w => {
          const k = key(cur, w.cause, w.area), v = levels.get(k), busy = active.has(k);
          return `<div style="display:flex;align-items:center;gap:8px;font-size:12px;margin:3px 0">
            <span style="width:110px;overflow:hidden;text-overflow:ellipsis">${esc(called(w))}</span>
            <span style="position:relative;flex:1;height:14px;border-radius:4px;background:var(--surface2);overflow:hidden">
              <span style="position:absolute;top:0;bottom:0;left:0;width:${Math.min(100, v || 0)}%;background:${busy ? 'var(--danger)' : 'var(--accent)'}"></span>
              <span style="position:absolute;top:0;bottom:0;width:2px;left:${w.trigger}%;background:var(--text)"></span></span>
            <span class="mono" style="width:120px">${v === undefined ? '–' : v} / ${w.trigger}${busy ? ' active' : ''}</span></div>`;
        }).join('') || '<p class="hint">It is watching nothing on this camera.</p>';
      }

      // ── choosing an area ──────────────────────────────────────────────────
      let from = null;
      const at = e => { const r = canvas.getBoundingClientRect();
        return [Math.max(0, Math.min(100, Math.round((e.clientX - r.left) * 100 / r.width))),
                Math.max(0, Math.min(100, Math.round((e.clientY - r.top) * 100 / r.height)))]; };
      canvas.addEventListener('pointerdown', e => { from = at(e); try { canvas.setPointerCapture(e.pointerId); } catch {} });
      canvas.addEventListener('pointermove', e => {
        if (!from) return;
        const [x, y] = at(e), a = {x: Math.min(x, from[0]), y: Math.min(y, from[1]),
                                   across: Math.abs(x - from[0]), down: Math.abs(y - from[1])};
        if (a.across >= 3 && a.down >= 3) { draft = a; drawn(); draw(); }
      });
      for (const end of ['pointerup', 'pointercancel']) canvas.addEventListener(end, () => { from = null; });

      const set = h(`<div class="card wide"><h3>What sets it off</h3>
        <p class="d does" role="status"></p>
        <div class="new" hidden style="border:1px solid var(--accent);border-radius:8px;padding:10px 12px;margin:8px 0">
          <p style="margin:0 0 6px"><b>Watch only the area you have drawn?</b> <span class="hint where"></span></p>
          <div class="fr"><div class="field"><label for="oa">Its name</label><input id="oa" maxlength="40"></div></div>
          <div class="br"><button class="btn p add">Watch this area</button><button class="btn undo">Cancel</button></div></div>
        <div class="which" hidden>
          <p style="margin:12px 0 4px"><label style="font-size:15px"><input type="checkbox" data-cause="movement"> <b>Movement</b> sets it off</label></p>
          <div data-rows="movement" style="margin-left:24px"></div>
          <p style="margin:16px 0 4px"><label style="font-size:15px"><input type="checkbox" data-cause="sound"> <b>Sound</b> sets it off</label></p>
          <div data-rows="sound" style="margin-left:24px"></div>
          <p class="hint" style="margin-left:24px"><span class="mic"></span> <button class="btn sm cam">Open the Camera tab</button></p>
        </div>
        <p class="hint">The trigger is the black mark on the bar above. Set it a little over where the bar goes when nothing is happening.</p>
        <div class="br"><span class="res"></span></div>
        <details class="raw"><summary>Every camera, and what is saved</summary>
          <p class="hint every"></p>
          <div class="br"><button class="btn sm all">Use this camera's triggers for every camera</button> <button class="btn sm none">Forget those for every camera</button></div>
          <div class="line keep" style="white-space:pre-wrap"></div>
          <p class="hint">Changes are saved in umm.local.conf on the computer the observer runs on, so it starts with them next time.</p></details></div>`);
      cards.appendChild(set);
      const F = s => set.querySelector(s), res = F('.res');
      // send a change, then keep what the observer says it now watches
      let keepNext = false;
      const go = async (...lines) => {
        for (const l of lines) {
          const answer = await ctx.send(l);
          ctx.result(res, answer);
          if (!answer.ok) return;
        }
        await new Promise(r => setTimeout(r, 400));   // its answer to this one, not an earlier state
        keepNext = true; ctx.send(`${M},105`);
      };
      const keptLines = () => [...(doc.watches.length ? doc.watches.map(line) : ['Observer,Forget']),
        ...(doc.skipped || []).map(k => `Observer,Skip Int[index] ${k.camera} Char[cause] "${k.cause}"`)];
      async function keep() {
        keepNext = false;
        const kept = await ctx.keep([101, 102, 103, 118], keptLines());
        ctx.result(res, kept.ok ? {ok: true, msg: `in use now, and ${kept.msg}`} : kept);
      }
      const line = w => (w.cause === 'sound' ? `Observer,Listen` : `Observer,Watch`)
        + (w.camera === null ? '' : ` Int[index] ${w.camera}`)
        + (w.cause === 'sound' ? '' : ` Char[area] ${q(w.area)} Int[x] ${w.x} Int[y] ${w.y} Int[across] ${w.across} Int[down] ${w.down}`)
        + ` Int[trigger] ${w.trigger} Int[countdown] ${w.countdown}`;
      const where = a => isWhole(a) ? 'the whole picture'
        : `${a.across}% \u00d7 ${a.down}% of the picture, from ${a.x}% across and ${a.y}% down`;
      const onlyThis = cause => doc.watches.filter(w => w.cause === cause && w.camera === cur);
      const skipped = cause => (doc.skipped || []).some(k => k.camera === cur && k.cause === cause);
      const unskip = cause => skipped(cause) ? [`Observer,Skip Int[index] ${cur} Char[cause] "${cause}" Bool[on] false`] : [];
      const forget = w => `Observer,Forget Char[cause] "${w.cause}"` + (w.camera === null ? '' : ` Int[index] ${w.camera}`)
        + (w.cause === 'sound' ? '' : ` Char[area] ${q(w.area)}`);
      // an area being drawn: asked about where it is seen, by its name
      function drawn() {
        const box = F('.new'), was = box.hidden; box.hidden = !draft; if (!draft) return;
        F('.where').textContent = `It is ${where(draft)}.`;
        if (was) { let n = 1; while (onlyThis('movement').some(w => w.area === `area ${n}`)) n++; F('#oa').value = `area ${n}`; }
      }
      // the sound is the camera's: its microphone is chosen there, not here
      const mics = new Map();                         // camera -> its microphone, '' if it sends no sound
      function micText() {
        const mic = mics.get(cur);
        F('.mic').textContent = cur === null ? 'The sound comes from the camera, once one is running.'
          : mic === undefined ? `The sound comes from camera ${cur}, with the microphone chosen on its own tab.`
          : mic === '' ? `Camera ${cur} is not sending sound. On its tab, send as H.264 and turn Sound on.`
          : `The sound comes from camera ${cur}'s microphone: ${mic === 'default' ? "its computer's default" : mic}. To change it, use the Camera tab.`;
        F('.cam').hidden = !cameraRow();
      }
      const cameraRow = () => [...document.querySelectorAll('.ag')].find(r => r.offsetParent && /mtype 5510\b/.test(r.textContent));
      F('.cam').onclick = () => { const b = cur === null ? null : cams.button(cur), r = cameraRow(); if (b) b.click(); else if (r) r.click(); };
      ctx.subscribe(5510, 106, [], msg => {
        try {
          const s = JSON.parse(msg.get('JSON') || '{}').settings || {};
          mics.set(Number(msg.get('Int', META.index)), s.sound && s.codec === 'h264' ? s.mic || 'default' : '');
        } catch { return; }
        micText();
      }).then(() => ctx.send('5510,105'));
      F('.which').onchange = e => {
        const cause = e.target.dataset.cause; if (!cause) return;      // a trigger's number, below it
        const key = `Int[index] ${cur} Char[cause] "${cause}"`;
        if (!e.target.checked) return go(`Observer,Skip ${key}`);
        // with no trigger for it at all, it gets the usual one
        const has = doc.watches.some(w => w.cause === cause && (w.camera === cur || w.camera === null));
        go(has ? `Observer,Skip ${key} Bool[on] false` : `Observer,${cause === 'sound' ? 'Listen' : 'Watch'} Int[index] ${cur}`);
      };
      F('.undo').onclick = () => { draft = null; drawn(); draw(); };
      F('.add').onclick = async () => {
        if (cur === null || !draft) return;
        const a = {cause: 'movement', camera: cur, area: F('#oa').value.trim() || 'area 1', ...draft, countdown: 2,
                   trigger: (watches('movement')[0] || {trigger: 40}).trigger};
        // only what is inside it counts then: the whole picture is no longer watched
        const whole = onlyThis('movement').filter(w => isWhole(w) && w.area !== a.area);
        draft = null; drawn();
        await go(line(a), ...whole.map(forget), ...unskip('movement'));
      };
      const wholePicture = () => {
        const own = onlyThis('movement'), t = (watches('movement')[0] || {trigger: 40, countdown: 2});
        return go(line({cause: 'movement', camera: cur, area: 'picture', x: 0, y: 0, across: 100, down: 100, trigger: t.trigger, countdown: t.countdown}),
          ...own.filter(w => w.area !== 'picture').map(forget));
      };
      F('.all').onclick = () => {
        const now = [...watches('movement'), ...watches('sound')].map(w => ({...w, camera: null}));
        const old = doc.watches.filter(w => w.camera === null && !now.some(n => n.cause === w.cause && (n.cause === 'sound' || n.area === w.area)));
        if (now.length) go(...now.map(line), ...old.map(forget)); else ctx.result(res, {ok: false, msg: 'nothing sets this camera off'});
      };
      F('.none').onclick = () => go(...doc.watches.filter(w => w.camera === null).map(forget));
      // what the reports do: each camera's CameraControl says what it is recorded for
      const APP = new URLSearchParams(location.search).get('app') === '1', controls = new Map(), asked = new Set();
      function findControls() {
        for (const a of ctx.agents()) if (/^CameraControl\b/.test(a.name) && a.mtype > 0 && !asked.has(a.mtype)) {
          asked.add(a.mtype);
          ctx.subscribe(a.mtype, 104, [], msg => {
            let d; try { d = JSON.parse(msg.get('JSON') || '{}'); } catch { return; }
            controls.set(a.mtype, Object.fromEntries((d.settings || []).map(s => [s.name, s.value]))); doesText();
          }).then(() => ctx.send(`${a.mtype},103`));
        }
      }
      function doesText() {
        const c = [...controls.values()].find(c => Number(c.camera) === cur), p = F('.does');
        const change = APP ? 'Change that under When to record.' : "Change that on its CameraControl's tab.";
        p.hidden = !c; if (!c) return;
        p.textContent = c.cause === 'always' ? `Camera ${cur} is always recorded, whatever is reported. ${change}`
          : c.cause === 'off' ? `Camera ${cur} is never recorded, whatever is reported. ${change}`
          : c.with && Number(c.with) !== cur ? `Camera ${cur} is recorded when something happens on camera ${c.with}, not for what is reported here. ${change}`
          : `Camera ${cur} is recorded when any of these happens.`;
      }
      // movement and sound, on or off for the camera shown
      function ticks() {
        const out = cur === null || (doc.ignored || []).includes(cur);
        F('.which').hidden = cur === null; set.querySelector('h3').textContent = cur === null ? 'What sets it off' : `What sets off camera ${cur}`;
        for (const cause of ['movement', 'sound']) { const i = F(`[data-cause=${cause}]`); i.checked = watches(cause).length > 0; i.disabled = out; }
        table();
      }
      const drawnRows = {};
      function rows1(cause) {
        const host = F(`[data-rows=${cause}]`), all = watches(cause);
        if (host.contains(document.activeElement) && document.activeElement.tagName === 'INPUT') return;    // being typed in
        const own = cause === 'movement' && all.some(w => !isWhole(w));
        const html = !all.length ? `<p class="hint">${cause === 'sound' ? 'Sound never starts a recording. It is still recorded with the picture, if the camera sends it.' : 'Movement never starts a recording.'}</p>`
          : all.map((w, i) => `<div style="display:flex;align-items:center;gap:10px;flex-wrap:wrap;margin:5px 0">
              ${cause === 'sound' ? '' : `<span style="min-width:120px" title="${esc(where(w))}">${esc(called(w))}</span>`}
              <label>Trigger <input class="mono" type="number" min="1" max="100" style="width:70px" data-i="${i}" data-n="trigger" value="${w.trigger}"></label>
              <label>Ends after <input class="mono" type="number" min="0" max="3600" style="width:70px" data-i="${i}" data-n="countdown" value="${w.countdown}"> s of quiet</label>
              ${cause === 'movement' && all.length > 1 ? `<button class="btn sm" data-drop="${i}">Remove</button>` : ''}</div>`).join('')
            + (own ? '<p class="hint">Only movement in there counts. <button class="btn sm" data-whole>Watch the whole picture</button></p>' : '');
        if (drawnRows[cause] === html) return;
        drawnRows[cause] = html; host.innerHTML = html;
      }
      function table() {
        rows1('movement'); rows1('sound');
        const all = doc.watches.filter(w => w.camera === null);
        F('.every').textContent = all.length ? 'A camera with no triggers of its own uses these: '
          + all.map(w => `${called(w)} ${w.trigger}`).join(', ') + '.' : 'A camera with no triggers of its own is not watched.';
        F('.none').hidden = !all.length; F('.all').disabled = cur === null;
        F('.keep').textContent = '[startup.observer]\n' + keptLines().join('\n');
      }
      for (const cause of ['movement', 'sound']) {
        const host = F(`[data-rows=${cause}]`);
        host.addEventListener('change', e => {
          const i = e.target.dataset.i, n = e.target.dataset.n; if (n === undefined) return;
          const v = Math.round(Number(e.target.value)), low = n === 'trigger' ? 1 : 0, high = n === 'trigger' ? 100 : 3600;
          if (!e.target.value.trim() || !(v >= low && v <= high)) {
            e.target.value = watches(cause)[i][n]; return ctx.result(res, {ok: false, msg: `from ${low} to ${high}`}); }
          // those for every camera become this one's own, all of them, or the rest would no longer count
          const all = watches(cause);
          go(...all.map((w, j) => j === Number(i) ? {...w, [n]: v, camera: cur} : {...w, camera: cur})
            .filter((w, j) => j === Number(i) || all[j].camera === null).map(line));
        });
        host.addEventListener('focusout', () => setTimeout(() => { if (el.isConnected) { drawnRows[cause] = null; rows1(cause); } }, 1500));
        host.onclick = e => {
          const b = e.target.closest('button'); if (!b) return;
          if (b.dataset.whole !== undefined) return wholePicture();
          const all = watches(cause), w = all[b.dataset.drop];
          if (w) go(...(w.camera === null ? all.filter(x => x !== w).map(x => line({...x, camera: cur})) : [forget(w)]));
        };
      }

      // ── what has happened ─────────────────────────────────────────────────
      const log = h(`<div class="card wide"><h3>What has happened</h3><p class="d">While this tab is open, newest first.</p>
        <table class="tbl"><thead><tr><th>When</th><th>Camera</th><th>What</th><th>Highest level</th><th>Lasted</th></tr></thead>
        <tbody><tr class="none"><td colspan="5" class="hint">Nothing yet.</td></tr></tbody></table></div>`);
      cards.appendChild(log);
      const rows = new Map(), body = log.querySelector('tbody');
      function row(cells) {
        const none = body.querySelector('.none'); if (none) none.remove();
        const tr = h(`<table><tbody><tr>${cells.map(c => `<td>${esc(c)}</td>`).join('')}</tr></tbody></table>`).querySelector('tr');
        body.prepend(tr); while (body.rows.length > 50) body.lastElementChild.remove();
        return tr;
      }
      const event = msg => [msg.get('Int', META.index), msg.get('Char', META.cause), msg.get('Char', META.area)];
      const what = (cause, area) => cause === 'sound' ? 'Sound' : `Movement in ${area}`;
      ctx.subscribe(M, 112, [], msg => {
        const e = event(msg), k = key(...e); active.add(k);
        rows.set(k, row([msg.ts || '', e[0], what(e[1], e[2]), msg.get('Int', META.level), 'going on']));
        bars(); draw();
      });
      ctx.subscribe(M, 113, [], msg => {
        const e = event(msg), k = key(...e), tr = rows.get(k); active.delete(k); rows.delete(k);
        const s = (Number(msg.get('Int', META.duration)) / 1000).toFixed(1) + ' s' + (WHY[msg.get('Char', META.why)] || '');
        if (tr) { tr.cells[3].textContent = msg.get('Int', META.level); tr.cells[4].textContent = s; }
        else row([msg.ts || '', e[0], what(e[1], e[2]), msg.get('Int', META.level), s]);
        bars(); draw();
      });
      ctx.subscribe(M, 114, [], msg => row([msg.ts || '', msg.get('Int', META.index), `Camera lost: ${msg.get('Char', META.why)}`, '', '']));
      ctx.subscribe(M, 115, [], msg => row([msg.ts || '', msg.get('Int', META.index), 'Camera back', '', '']));
      ctx.subscribe(M, 111, [], msg => { levels.set(key(...event(msg)), msg.get('Int', META.level)); bars(); });

      // ── its state, and its picture ────────────────────────────────────────
      function redraw() { doesText(); ticks(); cameraText(); bars(); draw(); }
      function cameraText() {
        micText(); trouble();
        const c = doc.cameras.find(c => c.camera === cur);
        S('.about').textContent = c ? `${c.state === 'live' ? `${c.width}×${c.height}, ${c.codec === 'h264' ? 'H.264' : 'JPEG'}, ${c.sound ? 'with sound' : 'no sound'}`
          : c.state === 'lost' ? 'Lost: nothing is coming from it' : 'Off'}`
          + ((doc.ignored || []).includes(cur) ? '. Left out: it is recorded some other way, so it is not watched for anything (UMM Surveillance, Settings, When to record)' : '') : '';
      }
      ctx.subscribe(M, 106, [], msg => {
        on = msg.get('Char', META.state) !== 'off';
        try { doc = JSON.parse(msg.get('JSON') || '{}'); } catch { return; }
        S('.st').textContent = on ? 'on' : 'off'; S('.st').className = 'pill st' + (on ? ' on' : '');
        S('.go').disabled = on; S('.stop').disabled = !on;
        S('.go').textContent = on ? 'Running' : 'Start'; S('.go').classList.toggle('p', !on);
        S('.note').textContent = [doc.note, doc.dropped ? `${doc.dropped} skipped: this machine is not keeping up` : ''].filter(Boolean).join('. ');
        // the camera the page was opened for (UMM Surveillance's Settings), once
        if (first !== null && doc.cameras.some(c => c.camera === first)) { cur = first; first = null; }
        if (!doc.cameras.some(c => c.camera === cur)) cur = (doc.cameras.find(c => c.state === 'live') || doc.cameras[0] || {camera: null}).camera;
        S('#oc').innerHTML = doc.cameras.map(c => `<option value="${esc(c.camera)}"${c.camera === cur ? ' selected' : ''}>Camera ${esc(c.camera)}</option>`).join('')
          || '<option>none yet</option>';
        active.clear();
        for (const c of doc.cameras) for (const a of c.active)
          active.add(a === 'sound' ? key(c.camera, 'sound', 'sound') : key(c.camera, 'movement', a.replace(/^movement in /, '')));
        redraw();
        if (keepNext) keep();
      }).then(() => ctx.send(`${M},105`));
      ctx.subscribe(M, 108, [], msg => {
        if (Number(msg.get('Int', META.index)) !== cur) return;
        try { view = JSON.parse(msg.get('JSON') || '{}'); } catch { return; }
        if (view.width) canvas.height = Math.round(canvas.width * view.height / view.width);
        draw();
      });
      const timer = setInterval(() => {
        if (!el.isConnected) return clearInterval(timer);
        findControls();
        const c = doc.cameras.find(c => c.camera === cur);
        if (on && !document.hidden && c && c.state === 'live') ctx.send(`${M},107 Int[index] ${cur}`);
      }, 1000);
      draw(); doesText(); findControls();

      const more = h('<details class="raw"><summary>Its other messages, and its log</summary></details>');
      el.appendChild(more); ctx.generic(more);
    },
  });
})();
