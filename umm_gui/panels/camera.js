/* The camera example (media/camera): the camera's tab (Start / Stop /
   Snapshot, what it is sending, its settings) and the viewer's tab, which
   shows the pictures it receives.  The camera's tab shows no picture: the
   camera sends its messages to whoever wants them, and the viewer is one of
   those.  Fields are named by the meta words in media/camera/camera.conf. */
(() => {
  const META = {index: 4, seq: 1100, state: 1112, device: 1124, width: 1201, fps: 1203,
                quality: 1204, camera: 1205};
  const WIDTHS = [320, 640, 960, 1280, 1920];

  // a viewer names itself as localhost; a console opened from another
  // computer reaches it by the console's own host name instead
  const reach = url => (url && /^http:\/\/localhost[:/]/.test(url) &&
    !['localhost', '127.0.0.1', '::1', '[::1]'].includes(location.hostname))
    ? url.replace('localhost', location.hostname) : url;

  UMM.panel({
    name: 'camera', what: ['Camera'], handles: [102, 103, 104, 105, 107],
    render(ctx) {
      const {el, h, esc, agent} = ctx;
      const M = agent.mtype;
      el.appendChild(h(`<div><h1>${esc(agent.name)}</h1>
        <p class="sub">${esc(ctx.cap ? ctx.cap.description : 'Camera')}<br><code>mtype ${M}</code></p></div>`));
      const cards = h('<div class="cards"></div>'); el.appendChild(cards);
      let settings = {}, state = 'off', cameras = [], mics = [];

      // ── the controls ──────────────────────────────────────────────────────
      const run = h(`<div class="card wide"><h3>Camera <span class="pill st">asking…</span></h3>
        <p class="d">The camera is open only while it sends, or for a moment to take a snapshot.
        It sends its pictures as messages to whoever wants them: to see them, open a viewer's tab
        (runumm start camera starts one with the camera).</p>
        <p class="hint stats" style="margin:0 0 6px"></p>
        <p class="hint heard" style="margin:0 0 6px"></p>
        <div class="br"><button class="btn p go">Start</button><button class="btn d stop">Stop</button>
          <button class="btn snap">Take a snapshot</button><span class="res"></span></div>
        <p class="hint note"></p><p class="hint shot"></p></div>`);
      cards.appendChild(run);
      const pill = run.querySelector('.st'), res = run.querySelector('.res');
      const go = async line => ctx.result(res, await ctx.send(line));
      // the button to press next is the solid one, and the other is greyed
      function buttons() {
        const start = run.querySelector('.go'), stop = run.querySelector('.stop'), off = state === 'off';
        start.disabled = !off; stop.disabled = off;
        start.textContent = off ? 'Start' : state === 'starting' ? 'Starting…' : 'Running';
        start.classList.toggle('p', off); stop.classList.toggle('on', !off);
      }
      run.querySelector('.go').onclick = () => go(`${M},102`);
      run.querySelector('.stop').onclick = () => go(`${M},103`);
      run.querySelector('.snap').onclick = () => go(`${M},107`);
      // a snapshot's Picture comes back to whoever asked: say it came
      ctx.subscribe(M, 108, [], msg => {
        run.querySelector('.shot').textContent = `Snapshot received at ${msg.ts || 'now'}: `
          + `${msg.get('Int', META.width)}×${msg.get('Int', 1202)}. A viewer shows the latest.`;
      });

      // ── settings ──────────────────────────────────────────────────────────
      const set = h(`<div class="card wide"><h3>Settings</h3>
        <p class="d">Change them while it runs, and it reopens the camera with them. Test is a moving test picture that needs no camera.</p>
        <datalist id="cam-devs"></datalist><datalist id="cam-mics"></datalist>
        <div class="fr">
          <div class="field" style="flex:3"><label for="kd">Camera</label><input id="kd" class="mono" list="cam-devs" placeholder="default"></div>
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
          <div class="field mv" style="flex:3"><label for="km">Microphone</label><input id="km" class="mono" list="cam-mics" placeholder="default"></div>
        </div>
        <div class="br"><button class="btn p save">Change the settings</button><span class="res"></span></div>
        <div class="line keep" style="white-space:pre-wrap"></div>
        <p class="hint">The settings last until the agent restarts. To keep them, put the lines above in umm.local.conf:
        they replace the ones in umm.conf. Add a Camera,Start line to start it every time.</p></div>`);
      cards.appendChild(set);
      const f = id => set.querySelector(id);
      const q = v => '"' + String(v).replace(/"/g, '%22') + '"';
      function fill() {
        f('#kd').value = settings.device || 'default';
        const w = String(settings.width ?? 1280);
        if (![...f('#kw').options].some(o => o.value === w)) f('#kw').append(new Option(w, w));
        f('#kw').value = w;
        f('#kf').value = settings.fps ?? 10; f('#kq').value = settings.quality ?? 75;
        f('#kn').value = settings.camera ?? 1;
        f('#kc').value = settings.codec || 'jpeg'; f('#ks').value = settings.segment ?? 1000;
        f('#kb').value = settings.bitrate ?? 1500; f('#ka').value = settings.sound ? '1' : ''; f('#km').value = settings.mic || 'default'; codecShow();
        set.querySelector('#cam-mics').innerHTML = ['default', 'test', ...mics]
          .map(c => `<option value="${esc(c)}"></option>`).join('');
        set.querySelector('#cam-devs').innerHTML = ['default', 'test', ...cameras]
          .map(c => `<option value="${esc(c)}"></option>`).join('');
        keepLine();
      }
      function line() {
        const v = id => f(id).value.trim();
        let s = `Camera,Settings Int[width] ${v('#kw')} Int[fps] ${v('#kf')} Int[quality] ${v('#kq')}`;
        if (v('#kd') && v('#kd') !== 'default') s += ` Char[device] ${q(v('#kd'))}`;
        if (v('#kn') && v('#kn') !== '1') s += ` Int[camera] ${v('#kn')}`;
        if (v('#kc') === 'h264') s += ` Char[codec] "h264" Int[duration-ms] ${v('#ks')} Int[bitrate] ${v('#kb')}`;
        else if (settings.codec === 'h264') s += ` Char[codec] "jpeg"`;
        if (v('#kc') === 'h264' && (v('#ka') || settings.sound)) {
          s += ` Bool[sound] ${v('#ka') ? 'true' : 'false'}`;
          const mic = v('#km') || 'default';
          if (mic !== 'default' || (settings.mic || 'default') !== 'default') s += ` Char[mic] ${q(mic)}`;
        }
        return s;
      }
      function codecShow() {
        const h264 = f('#kc').value === 'h264';
        set.querySelectorAll('.hv').forEach(x => x.style.display = h264 ? '' : 'none');
        set.querySelector('.mv').style.display = f('#ka').value ? '' : 'none';
      }
      function keepLine() { set.querySelector('.keep').textContent = `[startup.camera]\n${line()}`; }
      set.addEventListener('input', () => { codecShow(); keepLine(); });
      set.addEventListener('change', () => { codecShow(); keepLine(); });
      f('.save').onclick = async () => ctx.result(set.querySelector('.res'), await ctx.send(line()));

      // ── what it says ──────────────────────────────────────────────────────
      ctx.subscribe(M, 106, [], msg => {
        state = msg.get('Char', META.state) || 'off';
        let doc = {}; try { doc = JSON.parse(msg.get('JSON') || '{}'); } catch {}
        const first = !Object.keys(settings).length;
        settings = doc.settings || settings;
        cameras = doc.cameras || cameras; mics = doc.mics || mics;
        pill.textContent = state;
        pill.className = 'pill st' + (state === 'on' ? ' on' : state === 'starting' ? ' warn' : '');
        buttons();
        run.querySelector('.note').textContent = doc.note || '';
        run.querySelector('.stats').textContent = state === 'on'
          ? `Frame ${msg.get('Int', META.seq)} · ${doc.fps || '–'} fps · ${doc.kbps ? Math.round(doc.kbps / 8) + ' KB/s' : '–'}`
            + (settings.codec === 'h264' ? ` · H.264 (${doc.encoder || '?'}), ${doc.segments || 0} segments` : ' · JPEG')
            + (doc.dropped ? ` · ${doc.dropped} dropped (the router was behind)` : '') : '';
        const snd = doc.sound || {}, heard = run.querySelector('.heard');
        heard.textContent = state === 'off' ? ''
          : snd.state === 'on' ? (snd.level ? `Sound level ${snd.level} (0 is silence, 100 the loudest)`
              : 'Sound on, but completely silent: check that the microphone is not muted, and that UMM is allowed to use it.')
          : snd.state === 'starting' ? 'Opening the microphone…'
          : snd.why ? `No sound: ${snd.why}` : '';
        if (first || !set.contains(document.activeElement)) fill();
      }).then(() => ctx.send(`${M},105`));
      // ask again now and then while it runs, for its rate
      const timer = setInterval(() => {
        if (!el.isConnected) return clearInterval(timer);
        if (state !== 'off') ctx.send(`${M},105`);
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
        ${url ? `<div class="pic" style="background:#000;border-radius:6px;overflow:hidden;min-height:120px;display:flex;
            align-items:center;justify-content:center;color:#98a1b3;font-size:12px;margin:4px 0 6px"><span>Waiting for a camera or a video…</span></div>
          <div class="cams hint">Asking what there is to watch…</div>
          <p class="hint" style="margin-top:6px">What it receives from every camera and video. If a video has no sound, press Turn the sound on in the picture.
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
        pic.innerHTML = `<iframe title="${esc(name)}" allow="autoplay" src="${esc(want)}"
            style="display:block;width:100%;aspect-ratio:16/9;border:0"></iframe>`;
      }
      cams.addEventListener('click', e => {
        const a = e.target.closest('a[data-cam]');
        if (a) { e.preventDefault(); show(a.dataset.cam, a.textContent); poll.list && list(poll.list); }
      });
      function list(cs) {
        cams.innerHTML = cs.map(c => {
          const tag = String(c.key) === chosen ? `<b>${esc(c.name)}</b>`
            : `<a href="#" data-cam="${esc(c.key)}">${esc(c.name)}</a>`;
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
