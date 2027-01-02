/* The camera example (media/camera): the camera's tab (Start / Stop /
   Snapshot, what it is sending, its settings) and the viewer's tab, which
   shows the pictures it receives.  The camera's tab shows no picture: the
   camera sends its messages to whoever wants them, and the viewer is one of
   those.  Fields are named by the meta words in media/camera/camera.conf. */
(() => {
  const num = (value, otherwise) => value == null ? otherwise : value;
  const META = {index: 4, seq: 1100, state: 1112, device: 1124, width: 1201, fps: 1203,
                quality: 1204, camera: 1205};
  // what a camera is called, as label_of in media/camera/common.py
  const labelOf = doc => { const d = String((doc.settings || {}).device || '').trim();
    return d === 'test' ? 'test picture' : !d || d === 'default' || d.startsWith('/dev/') || /^\d+$/.test(d) ? '' : d; };
  const WIDTHS = [320, 640, 960, 1280, 1920];

  // a viewer names itself as localhost; a console opened from another
  // computer reaches it by the console's own host name instead
  const reach = url => (url && /^http:\/\/localhost[:/]/.test(url) &&
    !['localhost', '127.0.0.1', '::1', '[::1]'].includes(location.hostname))
    ? url.replace('localhost', location.hostname) : url;

  // What stops a camera from being recorded or listened to, for the tabs of
  // the agents that depend on it.  They hear every camera's CameraState; a
  // recorder is one that is running (mtype 5514).
  UMM.cameras = (ctx, changed) => {
    const seen = new Map(), asked = Date.now();       // camera number -> what it said last
    const live = o => ctx.agents().some(a => a.attach_id === o.id);
    ctx.subscribe(5510, 106, [], msg => {
      let d; try { d = JSON.parse(msg.get('JSON') || '{}'); } catch { return; }
      seen.set(Number(msg.get('Int', META.index)), {state: msg.get('Char', META.state) || 'off',
        id: Number(String(msg.origin || '').split('.').pop()), codec: (d.settings || {}).codec,
        sound: (d.settings || {}).sound, mic: d.sound || {}});
      changed();
    }).then(() => ctx.send('5510,105'));
    setTimeout(changed, 3200);
    const recording = () => ctx.agents().some(a => a.mtype === 5514);
    return {
      recording,
      ask: () => ctx.send('5510,105'),
      numbers: () => [...seen.keys()].sort((a, b) => a - b),
      // why camera n cannot be {record: recorded, sound: listened to}: sentences
      trouble(n, needs) {
        const o = seen.get(Number(n)), why = [];
        if (!o) { if (Date.now() - asked > 3000) why.push(`No camera ${n} has answered. Start it, or check its Camera number.`); return why; }
        if (o.state === 'off') why.push(`Camera ${n} is off.`);
        const jpeg = o.codec !== 'h264';
        if (needs.record && jpeg) why.push(`Camera ${n} sends JPEG pictures, which can't be recorded: set it to send as H.264.`);
        if (needs.sound && jpeg) why.push(needs.record ? 'JPEG pictures carry no sound either.' : `Camera ${n} sends JPEG pictures, which carry no sound: set it to send as H.264, with sound.`);
        else if (needs.sound && !o.sound) why.push(needs.either ? `Camera ${n} is not sending sound, so only movement can be reported.` : `Camera ${n} is not sending sound: turn Sound on.`);
        else if (needs.sound && o.mic.state === 'failed') why.push(o.mic.missing ? `Camera ${n}'s microphone is not connected: plug it in, or choose another.` : `Camera ${n}'s microphone is not working: the Camera tab says why.`);
        return why;
      },
      // a button to that camera's tab, or null if it is on another router
      button(n) {
        const o = seen.get(Number(n)); if (!o || !live(o)) return null;
        const b = ctx.h(`<button class="btn sm" style="margin-left:6px">Open camera ${ctx.esc(n)}'s tab</button>`);
        b.onclick = () => ctx.open(o.id);
        return b;
      },
    };
  };
  // sentences in a warning line, with a button to each camera's tab
  UMM.cameraWarning = (into, cams, list) => {
    const made = JSON.stringify(list); if (into.dataset.made === made) return;
    into.dataset.made = made; into.replaceChildren(); into.hidden = !list.length;
    for (const [n, why] of list) {
      const p = document.createElement('div'); p.style.margin = '4px 0'; p.textContent = why.join(' ');
      const b = cams.button(n); if (b) p.append(b);
      into.append(p);
    }
  };

  UMM.panel({
    name: 'camera', what: ['Camera'], handles: [102, 103, 104, 105, 107],
    render(ctx) {
      const {el, h, esc, agent} = ctx;
      const M = agent.mtype;
      el.appendChild(h(`<div><h1>${esc(agent.name)}</h1>
        <p class="sub">${esc(ctx.cap ? ctx.cap.description : 'Camera')}<br><code>mtype ${M}</code></p></div>`));
      const cards = h('<div class="cards"></div>'); el.appendChild(cards);
      let settings = {}, state = 'off', again = false, cameras = [], mics = [], network = [];
      // Every camera on the router receives what is sent to a camera, and this
      // tab hears every camera's CameraState: so each message says whom it is
      // for, Char[to] "Camera@mac-mini", and only its own agent's are shown.
      let me = '', node = '', wanted = ctx.node || '';
      const others = new Map();                       // attach id -> {name, node, number, state}
      const from = msg => Number(String(msg.origin || '').split('.').pop());
      const mine = msg => agent.attach_id == null || from(msg) === agent.attach_id;
      const same = (a, b) => a.toLowerCase() === b.toLowerCase();
      const to = () => me ? ` Char[to] "${me}"` : '';
      const where = h('<p class="hint" style="margin:0"></p>');
      el.firstElementChild.appendChild(where);
      where.addEventListener('click', e => {
        const a = e.target.closest('a[data-id]'); if (a) { e.preventDefault(); ctx.open(Number(a.dataset.id)); }
      });
      function cameraNames() {
        const live = new Set(ctx.agents().map(a => a.attach_id));
        for (const id of [...others.keys()]) if (!live.has(id)) others.delete(id);
        const n = num(settings.camera, 1), name = o => `camera ${o.number}${o.label ? ', ' + o.label + ',' : ''}${o.node ? ' on ' + o.node : ''}`;
        const twins = [...others.values()].filter(o => o.number === n);
        where.innerHTML = `This is <b>${esc(name({number: n, node, label: labelOf({settings})}))}</b>.`
          + (others.size ? ' Others: ' + [...others].map(([id, o]) =>
              `<a href="#" data-id="${id}">${esc(name(o))}</a>${o.state === 'off' ? ' (off)' : ''}`).join(', ') + '.' : '')
          + (twins.length ? `<br><b>${esc(twins.map(o => o.name + (o.node ? ' on ' + o.node : '')).join(' and '))} ${twins.length > 1 ? 'are' : 'is'}
              camera ${n} too</b>, so their pictures and recordings are mixed up: give this one another Camera number, below.` : '');
      }

      // ── the controls ──────────────────────────────────────────────────────
      const run = h(`<div class="card wide"><h3>Camera <span class="pill st">asking…</span></h3>
        <p class="d">The camera is open only while it sends, or for a moment to take a snapshot.
        It sends its pictures as messages to whoever wants them: to see them, open a viewer's tab
        (runumm start camera starts one with the camera).</p>
        <p class="hint stats" style="margin:0 0 6px"></p>
        <p class="hint heard" style="margin:0 0 6px"></p>
        <div class="br"><button class="btn p go">Start</button><button class="btn d stop">Stop</button>
          <button class="btn snap">Take a snapshot</button><span class="res"></span></div>
        <p class="jpeg" role="status" hidden style="color:var(--danger);margin:8px 0 0">A recorder is running, but it can't record
          this camera: it sends JPEG pictures, not H.264. <button class="btn sm" style="margin-left:6px">Send H.264 instead</button></p>
        <p class="hint note"></p><p class="hint shot"></p></div>`);
      cards.appendChild(run);
      const pill = run.querySelector('.st'), res = run.querySelector('.res');
      const go = async line => ctx.result(res, await ctx.send(line));
      // the button to press next is the solid one, and the other is greyed
      function buttons() {
        const start = run.querySelector('.go'), stop = run.querySelector('.stop'), off = state === 'off';
        start.disabled = !off; stop.disabled = off && !again;   // Stop ends the trying again
        start.textContent = off ? (again ? 'Try now' : 'Start') : state === 'starting' ? 'Starting…' : 'Running';
        start.classList.toggle('p', off); stop.classList.toggle('on', !off);
      }
      run.querySelector('.go').onclick = () => go(`${M},102${to()}`);
      run.querySelector('.stop').onclick = () => go(`${M},103${to()}`);
      run.querySelector('.snap').onclick = () => go(`${M},107${to()}`);
      // a snapshot's Picture comes back to whoever asked: say it came
      ctx.subscribe(M, 108, [], msg => {
        if (!mine(msg)) return;
        run.querySelector('.shot').textContent = `Snapshot received at ${msg.ts || 'now'}: `
          + `${msg.get('Int', META.width)}×${msg.get('Int', 1202)}. A viewer shows the latest.`;
      });

      // ── settings ──────────────────────────────────────────────────────────
      const set = h(`<div class="card wide"><h3>Settings</h3>
        <p class="d">Change them while it runs, and it reopens the camera with them. Test is a moving test picture that needs no camera.</p>
        <div class="fr">
          <div class="field" style="flex:3"><label for="kd">Camera</label><select id="kd"></select>
            <input id="kd-other" class="mono" aria-label="The camera's name" placeholder="its name" style="display:none;margin-top:4px"></div>
          <div class="field"><label for="kw">Width</label><select id="kw">${WIDTHS.map(w => `<option value="${w}">${w}</option>`).join('')}</select></div>
          <div class="field"><label for="kf">Frames a second</label><input id="kf" class="mono" type="number" min="1" max="30"></div>
          <div class="field"><label for="kq">JPEG quality</label><input id="kq" class="mono" type="number" min="1" max="100"></div>
          <div class="field"><label for="kn">Camera number</label><input id="kn" class="mono" type="number" min="0"></div>
        </div>
        <div class="fr">
          <div class="field"><label for="kc">Send as</label><select id="kc"><option value="jpeg">JPEG pictures</option>
            <option value="h264">H.264 video</option></select></div>
          <div class="field hv"><label for="ks">Segment (ms)</label><input id="ks" class="mono" type="number" min="250" max="10000"></div>
          <div class="field hv"><label for="kb">Bitrate (kbit/s)</label><input id="kb" class="mono" type="number" min="100" max="20000"></div>
          <div class="field jq" style="flex:3"><p class="hint" style="margin:18px 0 0">JPEG: a whole picture each frame, little delay, any agent can use it.
            H.264: about a tenth of the size, a second or two behind.</p></div>
        </div>
        <div class="fr hv">
          <div class="field"><label for="ka">Sound</label><select id="ka"><option value="">No sound</option>
            <option value="1">With sound</option></select></div>
          <div class="field mv" style="flex:3"><label for="km">Microphone</label><select id="km"></select>
            <input id="km-other" class="mono" aria-label="The microphone's name" placeholder="its name" style="display:none;margin-top:4px"></div>
        </div>
        <div class="br"><button class="btn p save">Change the settings</button><span class="res"></span></div>
        <p class="hint netted" style="margin:6px 0 0"></p>
        <p class="hint unsent" style="display:none">Not in use yet: press Change the settings.</p>
        <div class="line keep" style="white-space:pre-wrap"></div>
        <p class="hint">Change the settings also saves them, in umm.local.conf on the computer the camera agent runs on, so it
        starts with them next time. To have the camera start by itself as well, add a Camera,Start line under these there.</p></div>`);
      cards.appendChild(set);
      const f = id => set.querySelector(id);
      const q = v => '"' + String(v).replace(/"/g, '%22') + '"';
      // The camera and the microphone are chosen from a list of what the camera
      // agent found, with a box for a name that is not in it.
      const OTHER = '\u0001other';
      let dirty = false;      // changed here, and not sent yet: leave it alone
      function choices(id, found, words, now) {
        const sel = f(id), names = ['default', ...found.filter(n => n !== 'default' && n !== 'test'), 'test'];
        const keep = now == null ? sel.value : now;
        if (keep && keep !== OTHER && !names.includes(keep)) names.splice(1, 0, keep);
        const list = JSON.stringify(names.map(n => words[n] || n));
        if (sel.dataset.list !== list) {      // only when it differs: it may be open
          sel.replaceChildren(...names.map(n => new Option(words[n] || n, n)), new Option('Another, by name…', OTHER));
          sel.dataset.list = list;
        }
        sel.value = keep || 'default';
      }
      const chosen = id => f(id).value === OTHER ? f(id + '-other').value.trim() : f(id).value;
      const isNet = name => network.some(n => same(n, String(name || '')));
      function lists(all) {
        const named = Object.fromEntries(network.map(n => [n, `${n} (network camera)`]));
        const now = all ? settings.device || 'default' : null;
        choices('#kd', [...cameras, ...network], {...named, default: 'The default camera', test: 'Test picture (no camera)'},
                now && network.find(n => same(n, now)) || now);
        ears(all);
      }
      // "default" is a network camera's own sound, and else the computer's microphone
      function ears(all) {
        choices('#km', mics, {default: isNet(chosen('#kd')) ? "The camera's own sound" : 'The default microphone',
                              test: 'Test sound (a beep each second)'}, all ? settings.mic || 'default' : null);
      }
      function fill() {
        lists(true);
        const w = String(num(settings.width, 1280));
        if (![...f('#kw').options].some(o => o.value === w)) f('#kw').append(new Option(w, w));
        f('#kw').value = w;
        f('#kf').value = num(settings.fps, 10); f('#kq').value = num(settings.quality, 75);
        f('#kn').value = num(settings.camera, 1);
        f('#kc').value = settings.codec || 'jpeg'; f('#ks').value = num(settings.segment, 1000);
        f('#kb').value = num(settings.bitrate, 1500); f('#ka').value = settings.sound ? '1' : ''; codecShow();
        keepLine();
      }
      function line() {
        const v = id => f(id).value.trim();
        let s = `Camera,Settings Int[width] ${v('#kw')} Int[fps] ${v('#kf')} Int[quality] ${v('#kq')}`;
        const device = chosen('#kd') || 'default';
        if (device !== 'default' || (settings.device || 'default') !== 'default') s += ` Char[device] ${q(device)}`;
        if (v('#kn') && (v('#kn') !== '1' || num(settings.camera, 1) !== 1)) s += ` Int[camera] ${v('#kn')}`;
        if (v('#kc') === 'h264') s += ` Char[codec] "h264" Int[duration-ms] ${v('#ks')} Int[bitrate] ${v('#kb')}`;
        else if (settings.codec === 'h264') s += ` Char[codec] "jpeg"`;
        if (v('#kc') === 'h264' && (v('#ka') || settings.sound)) {
          s += ` Bool[sound] ${v('#ka') ? 'true' : 'false'}`;
          const mic = chosen('#km') || 'default';
          if (mic !== 'default' || (settings.mic || 'default') !== 'default') s += ` Char[mic] ${q(mic)}`;
        }
        return s;
      }
      function codecShow() {
        const h264 = f('#kc').value === 'h264';
        set.querySelectorAll('.hv').forEach(x => x.style.display = h264 ? '' : 'none');
        set.querySelector('.mv').style.display = f('#ka').value ? '' : 'none';
        for (const id of ['#kd', '#km']) f(id + '-other').style.display = f(id).value === OTHER ? '' : 'none';
        set.querySelector('.unsent').style.display = dirty ? '' : 'none';
      }
      function keepLine() { set.querySelector('.keep').textContent = `[startup.camera]\n${line()}`; }
      run.querySelector('.jpeg button').onclick = () => { f('#kc').value = 'h264'; changed(); f('.save').click(); };
      const changed = () => { dirty = true; ears(false); codecShow(); keepLine(); };
      set.addEventListener('input', changed);
      set.addEventListener('change', changed);
      f('.save').onclick = async () => {
        const asked = line(), answer = await ctx.send(asked + to());
        dirty = !(answer && answer.ok); codecShow();
        ctx.result(set.querySelector('.res'), answer);
        if (!answer.ok) return;
        const kept = await ctx.keep([104], [asked], node);
        ctx.result(set.querySelector('.res'), kept.ok ? {ok: true, msg: `in use now, and ${kept.msg}`} : kept);
      };

      // ── what it says ──────────────────────────────────────────────────────
      ctx.subscribe(M, 106, [], msg => {
        let doc = {}; try { doc = JSON.parse(msg.get('JSON') || '{}'); } catch {}
        if (!mine(msg)) {
          others.set(from(msg), {label: labelOf(doc), name: doc.name || 'Another', node: doc.node || '', state: msg.get('Char', META.state),
                                 number: Number(msg.get('Int', META.index))});
          // the UMM Manager asked for the camera on that machine, not this one
          if (wanted && node && doc.node && same(doc.node, wanted) && !same(node, wanted)
              && (doc.name || '') === agent.name) return ctx.open(from(msg));
          return cameraNames();
        }
        state = msg.get('Char', META.state) || 'off';
        try { again = !!JSON.parse(msg.get('JSON') || '{}').again; } catch { again = false; }
        node = doc.node || ''; me = doc.name ? doc.name + (node ? '@' + node : '') : '';
        if (wanted && node && !same(node, wanted)) {
          const o = [...others].find(([, o]) => same(o.node, wanted) && o.name === agent.name);
          if (o) return ctx.open(o[0]);
        }
        const first = !Object.keys(settings).length;
        settings = doc.settings || settings;
        cameras = doc.cameras || cameras; mics = doc.mics || mics; network = doc.network || [];
        set.querySelector('.netted').textContent = (network.length ? '' : 'For a network camera, name it, with its address and password, '
          + 'in cameras.local.conf, on the Manager\'s Files page' + (node ? ` on ${node}` : '') + ': it is then in this list. ')
          + (doc.network_note ? doc.network_note + '.' : '');
        pill.textContent = state;
        pill.className = 'pill st' + (state === 'on' ? ' on' : state === 'starting' ? ' warn' : '');
        buttons(); cameraNames();
        run.querySelector('.jpeg').hidden = settings.codec === 'h264' || !ctx.agents().some(a => a.mtype === 5514);
        run.querySelector('.note').textContent = doc.note ? doc.note + (doc.again ? '. It is tried again by itself, until you press Stop.' : '') : '';
        run.querySelector('.stats').textContent = state === 'on'
          ? `Frame ${msg.get('Int', META.seq)} · ${doc.fps || '–'} fps · ${doc.kbps ? Math.round(doc.kbps / 8) + ' KB/s' : '–'}`
            + (settings.codec === 'h264' ? ` · H.264 (${doc.encoder || '?'}), ${doc.segments || 0} segments` : ' · JPEG')
            + (doc.dropped ? ` · ${doc.dropped} dropped (the router was behind)` : '') : '';
        const snd = doc.sound || {}, heard = run.querySelector('.heard');
        heard.textContent = state === 'off' ? ''
          : snd.state === 'on' ? (snd.level ? `Sound level ${snd.level} (0 is silence, 100 the loudest)`
              : 'Sound on, but completely silent: check that the microphone is not muted, and that UMM is allowed to use it.')
          : snd.state === 'starting' ? (isNet(settings.device) && (settings.mic || 'default') === 'default' ? "Waiting for the camera's sound…" : 'Opening the microphone…')
          : snd.why ? `No sound: ${snd.why}` : '';
        if (first || (!dirty && !set.contains(document.activeElement))) fill(); else lists(false);
      }).then(() => ctx.send(`${M},105`));
      // ask again now and then while it runs, for its rate
      const timer = setInterval(() => {
        if (!el.isConnected) return clearInterval(timer);
        if (state !== 'off') ctx.send(`${M},105${to()}`);
      }, 5000);

      const more = h('<details class="raw"><summary>Its other messages, and its log</summary></details>');
      el.appendChild(more); ctx.generic(more);
    },
  });

  UMM.panel({
    name: 'cameraviewer', what: ['CameraViewer'],
    render(ctx) {
      const {el, h, esc} = ctx;
      const url = reach(ctx.cap && ctx.cap.instance);
      el.appendChild(h(`<div><h1>${esc(ctx.agent.name)}</h1>
        <p class="sub">${esc(ctx.cap ? ctx.cap.description : '')}<br><code>mtype ${ctx.agent.mtype}</code></p></div>`));
      const card = h(`<div class="cards"><div class="card wide"><h3>Watching <span class="pill which">—</span></h3>
        ${url ? `<div class="pick br" style="margin:4px 0 8px" hidden></div><div class="pic" style="background:#000;border-radius:6px;overflow:hidden;min-height:120px;display:flex;
            align-items:center;justify-content:center;color:#98a1b3;font-size:12px;margin:4px 0 6px"><span>Waiting for a camera or a video…</span></div>
          <div class="cams hint">Asking what there is to watch…</div>
          <p class="hint" style="margin-top:6px">What it receives from every camera and video. <b>Listen</b>, in the picture, is for hearing it here: it makes no difference to what is recorded, or to what sets a camera off.
            <a class="out" href="${esc(url)}" target="_blank" rel="noopener">Open it in a browser</a>
            to watch it on its own, or from another computer.</p>`
              : '<p class="hint">This viewer has no web page.</p>'}</div></div>`);
      el.appendChild(card);
      if (!url) return;
      const cams = card.querySelector('.cams'), pic = card.querySelector('.pic');
      const which = card.querySelector('.which'), out = card.querySelector('.out');
      let chosen = null, shown = '';
      function show(key, name) {
        chosen = String(key);
        const want = `${url}?camera=${encodeURIComponent(chosen)}&embed`;
        if (want === shown) return;
        shown = want;
        which.textContent = name;
        out.href = `${url}?camera=${encodeURIComponent(chosen)}`;
        pic.innerHTML = `<div style="position:relative;width:100%;padding-top:56.25%"><iframe title="${esc(name)}" allow="autoplay"
            src="${esc(want)}" style="position:absolute;top:0;left:0;width:100%;height:100%;border:0"></iframe></div>`;
      }
      card.addEventListener('click', e => {
        const b = e.target.closest('button[data-cam]');
        if (b) { show(b.dataset.cam, b.textContent); list(poll.list || []); return; }
        const a = e.target.closest('a[data-cam]');
        if (a) { e.preventDefault(); show(a.dataset.cam, a.textContent); poll.list && list(poll.list); }
      });
      const pick = card.querySelector('.pick');
      function list(cs) {
        const now = cs.find(c => String(c.key) === chosen);
        if (now) which.textContent = now.name;
        // more than one: a button for each, above the picture
        const html = cs.length < 2 ? '' : cs.map(c => `<button class="btn${String(c.key) === chosen ? ' p' : ''}" data-cam="${esc(c.key)}" aria-pressed="${String(c.key) === chosen}">${esc(c.name)}</button>`).join('');
        if (pick.dataset.of !== html) { pick.dataset.of = html; pick.innerHTML = html; pick.hidden = !html; }
        cams.innerHTML = cs.map(c => {
          const tag = String(c.key) === chosen ? `<b>${esc(c.name)}</b>`
            : `<a href="#" data-cam="${esc(c.key)}">${esc(c.name)}</a>`;
          if (!c.codec) return `${tag}: ${c.off ? 'turned off there' : 'shown when you choose it'}`;
          return `${tag}: ${c.file ? esc(c.file) + (c.state ? ` (${esc(c.state)})` : '') + ', ' : ''}${c.codec === 'h264' ? 'H.264' : 'JPEG'}, ${c.width}×${c.height}, ${c.codec === 'h264' ? c.kbs + ' KB/s' : c.fps + ' fps'}, `
            + `${c.frames} received` + (c.age < 5 ? '' : `, last ${Math.round(c.age)} s ago`);
        }).join('<br>');
      }
      const poll = async () => {
        if (!el.isConnected) return;
        try {
          const s = await (await fetch(`${url}status`)).json();
          poll.list = s.cameras;
          if (s.cameras.length) {
            if (chosen === null || !s.cameras.some(c => String(c.key) === chosen)) {
              const c = s.cameras.find(c => c.age < 5) || s.cameras[0]; show(c.key, c.name); }
            list(s.cameras);
          } else cams.textContent = 'No camera or video has sent it anything yet.';
        } catch { cams.textContent = 'The viewer\'s page could not be reached.'; }
        setTimeout(poll, 3000);
      };
      poll();
      const more = h('<details class="raw"><summary>Its other messages, and its log</summary></details>');
      el.appendChild(more); ctx.generic(more);
    },
  });
})();
