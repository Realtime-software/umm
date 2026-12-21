/* The camera example (examples/camera): the camera's picture (through a
   running viewer), Start / Stop / Snapshot, and its settings; and the viewer's
   own tab.  Fields are named by the meta words in examples/camera/camera.conf. */
(() => {
  const META = {index: 4, seq: 1100, state: 1112, device: 1124, width: 1201, fps: 1203,
                quality: 1204, camera: 1205};
  const WIDTHS = [320, 640, 960, 1280, 1920];

  // a viewer names itself as localhost; a console opened from another
  // computer reaches it by the console's own host name instead
  const reach = url => (url && /^http:\/\/localhost[:/]/.test(url) &&
    !['localhost', '127.0.0.1', '::1', '[::1]'].includes(location.hostname))
    ? url.replace('localhost', location.hostname) : url;
  const viewers = ctx => ctx.agents().map(a => ctx.capOf(a))
                            .filter(c => c && c.what === 'CameraViewer' && c.instance)
                            .map(c => reach(c.instance));

  UMM.panel({
    name: 'camera', what: ['Camera'], handles: [102, 103, 104, 105, 107],
    render(ctx) {
      const {el, h, esc, agent} = ctx;
      const M = agent.mtype;
      el.appendChild(h(`<div><h1>${esc(agent.name)}</h1>
        <p class="sub">${esc(ctx.cap ? ctx.cap.description : 'Camera')}<br><code>mtype ${M}</code></p></div>`));
      const cards = h('<div class="cards"></div>'); el.appendChild(cards);
      let settings = {}, state = 'off', cameras = [];

      // ── the picture and the controls ──────────────────────────────────────
      const run = h(`<div class="card wide"><h3>Camera <span class="pill st">asking…</span></h3>
        <p class="d">The camera is open only while it sends frames, or for a moment to take a snapshot.
        The picture comes through a viewer agent (runumm start camera starts one).</p>
        <div class="pic" style="background:#000;border-radius:6px;overflow:hidden;min-height:120px;display:flex;
          align-items:center;justify-content:center;color:#98a1b3;font-size:12px;margin:4px 0 6px"></div>
        <p class="hint stats" style="margin:0 0 6px"></p>
        <div class="br"><button class="btn p go">Start</button><button class="btn d stop">Stop</button>
          <button class="btn snap">Take a snapshot</button><span class="res"></span></div>
        <p class="hint note"></p></div>`);
      cards.appendChild(run);
      const pill = run.querySelector('.st'), pic = run.querySelector('.pic'), res = run.querySelector('.res');
      let shown = '';
      // the viewer's own page, without its heading: it shows JPEG and H.264 alike
      function picture() {
        const v = viewers(ctx)[0], cam = settings.camera ?? 1;
        const want = v && state === 'on' ? `${v}?camera=${cam}&embed` : '';
        if (want === shown) return;
        shown = want;
        pic.innerHTML = want ? `<iframe title="The camera's picture" src="${esc(want)}"
            style="display:block;width:100%;aspect-ratio:16/9;border:0"></iframe>`
          : `<span>${v ? (state === 'on' ? '' : 'The camera is off: Start to see its picture.')
                       : 'No viewer is running: start one (runumm start camera-viewer) to see the picture here.'}</span>`;
      }
      const go = async line => ctx.result(res, await ctx.send(line));
      run.querySelector('.go').onclick = () => go(`${M},102`);
      run.querySelector('.stop').onclick = () => go(`${M},103`);
      run.querySelector('.snap').onclick = () => go(`${M},107`);

      // the latest snapshot, from the viewer, which receives the Picture too
      const snaps = h(`<div class="card"><h3>Snapshots</h3>
        <p class="d">Pictures taken while this tab is open. A Picture message goes to whoever asked; the viewer keeps the latest.</p>
        <div class="shot"><p class="hint">None yet.</p></div></div>`);
      cards.appendChild(snaps);
      ctx.subscribe(M, 108, [], msg => {
        const v = viewers(ctx)[0], cam = msg.get('Int', META.index) ?? 1;
        const shot = snaps.querySelector('.shot');
        shot.innerHTML = v ? `<a href="${esc(v)}frame.jpg?camera=${cam}" target="_blank" rel="noopener">
          <img alt="Snapshot" style="display:block;width:100%;height:auto;border-radius:4px" src="${esc(v)}frame.jpg?camera=${cam}&t=${Date.now()}"></a>
          <p class="hint">${esc(msg.ts || '')} · ${esc(msg.get('Int', META.width))}×${esc(msg.get('Int', 1202))} · click to open it</p>`
          : `<p class="hint">A picture came at ${esc(msg.ts || '')}; start a viewer to see it here.</p>`;
      });

      // ── settings ──────────────────────────────────────────────────────────
      const set = h(`<div class="card wide"><h3>Settings</h3>
        <p class="d">Change them while it runs, and it reopens the camera with them. Test is a moving test picture that needs no camera.</p>
        <datalist id="cam-devs"></datalist>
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
        f('#kb').value = settings.bitrate ?? 1500; codecShow();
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
        return s;
      }
      function codecShow() {
        const h264 = f('#kc').value === 'h264';
        set.querySelectorAll('.hv').forEach(x => x.style.display = h264 ? '' : 'none');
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
        cameras = doc.cameras || cameras;
        pill.textContent = state;
        pill.className = 'pill st' + (state === 'on' ? ' on' : state === 'starting' ? ' warn' : '');
        run.querySelector('.note').textContent = doc.note || '';
        run.querySelector('.stats').textContent = state === 'on'
          ? `Frame ${msg.get('Int', META.seq)} · ${doc.fps || '–'} fps · ${doc.kbps ? Math.round(doc.kbps / 8) + ' KB/s' : '–'}`
            + (settings.codec === 'h264' ? ` · H.264 (${doc.encoder || '?'}), ${doc.segments || 0} segments` : ' · JPEG')
            + (doc.dropped ? ` · ${doc.dropped} dropped (the router was behind)` : '') : '';
        if (state === 'on' && shown && !shown.includes(`camera=${settings.camera ?? 1}&`)) shown = 'x';   // the camera number changed
        picture();
        if (first || !set.contains(document.activeElement)) fill();
      }).then(() => ctx.send(`${M},105`));
      // ask again now and then while it runs, for its rate
      const timer = setInterval(() => {
        if (!el.isConnected) return clearInterval(timer);
        if (state === 'on') ctx.send(`${M},105`);
        picture();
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
      const card = h(`<div class="cards"><div class="card wide"><h3>Watch</h3>
        ${url ? `<p class="d">Its page shows every camera that sends to it; choose one there.</p>
          <div class="br"><a class="btn p" href="${esc(url)}" target="_blank" rel="noopener">Open the viewer's page</a></div>
          <div class="cams hint" style="margin-top:6px">Asking which cameras there are…</div>`
              : '<p class="hint">This viewer has no web page.</p>'}</div></div>`);
      el.appendChild(card);
      if (!url) return;
      const cams = card.querySelector('.cams');
      const poll = async () => {
        if (!el.isConnected) return;
        try {
          const s = await (await fetch(`${url}status`)).json();
          cams.innerHTML = s.cameras.length ? s.cameras.map(c =>
            `<a href="${esc(url)}?camera=${c.key}" target="_blank" rel="noopener">Camera ${c.key}</a>: ${c.width}×${c.height}, ${c.fps} fps, ${c.frames} received`
            + (c.age < 5 ? '' : `, last ${Math.round(c.age)} s ago`)).join('<br>')
            : 'No camera has sent it anything yet.';
        } catch { cams.textContent = 'The viewer\'s page could not be reached.'; }
        setTimeout(poll, 3000);
      };
      poll();
    },
  });
})();
