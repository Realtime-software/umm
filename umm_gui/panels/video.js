/* The video agent (media/video): choose a file, play, pause, jump about in it,
   and its settings.  It shows no picture: a viewer does (the CameraViewer's
   tab, or its web page).  Fields are named by the meta words in
   media/video/video.conf. */
(() => {
  const num = (value, otherwise) => value == null ? otherwise : value;
  const META = {index: 4, state: 1112, file: 1131, position: 1209, length: 1210};
  const WIDTHS = [320, 640, 960, 1280, 1920];
  const clock = ms => { const s = Math.max(0, Math.floor(ms / 1000)), h = Math.floor(s / 3600);
    const two = n => String(n).padStart(2, '0');
    return (h ? h + ':' + two(Math.floor(s / 60) % 60) : Math.floor(s / 60)) + ':' + two(s % 60); };

  UMM.panel({
    name: 'video', what: ['Video'], handles: [102, 103, 104, 105, 106, 107],
    render(ctx) {
      const {el, h, esc, agent} = ctx;
      const M = agent.mtype;
      el.appendChild(h(`<div><h1>${esc(agent.name)}</h1>
        <p class="sub">${esc(ctx.cap ? ctx.cap.description : 'Video')}<br><code>mtype ${M}</code></p></div>`));
      const cards = h('<div class="cards"></div>'); el.appendChild(cards);
      let settings = {}, state = '', files = null, file = '', pos = 0, len = 0, at = 0, dragging = false;
      const q = v => '"' + String(v).replace(/%/g, '%25').replace(/"/g, '%22') + '"';

      const run = h(`<div class="card wide"><h3>Play <span class="pill st">asking…</span></h3>
        <p class="d">It sends the video as messages to whoever wants them: to watch, open a viewer's tab
        (runumm start video starts one with it).</p>
        <div class="fr"><div class="field" style="flex:1"><label for="vf">File</label><select id="vf"></select></div></div>
        <p class="hint where" style="margin:0 0 6px"></p>
        <div class="fr" style="align-items:center"><input class="bar" type="range" min="0" max="1000" value="0"
            aria-label="Place in the video" style="flex:1" disabled><span class="hint time"
            style="font-variant-numeric:tabular-nums;min-width:7em;text-align:right">–</span></div>
        <div class="br"><button class="btn p go">Play</button><button class="btn hold">Pause</button>
          <button class="btn d stop">Stop</button><span class="res"></span></div>
        <p class="hint stats"></p><p class="hint note"></p></div>`);
      cards.appendChild(run);
      const $ = s => run.querySelector(s), res = $('.res'), pick = $('#vf'), bar = $('.bar');
      const go = async line => ctx.result(res, await ctx.send(line));
      const active = () => ['playing', 'paused', 'starting'].includes(state);
      function buttons() {
        const other = active() && pick.value && pick.value !== file, paused = state === 'paused';
        $('.go').textContent = other ? 'Play this one' : paused ? 'Go on' : active() ? 'Playing' : 'Play';
        $('.go').disabled = !pick.value || (active() && !paused && !other);
        $('.go').classList.toggle('p', !$('.go').disabled);
        $('.hold').disabled = !active() || paused; $('.stop').disabled = !active();
        bar.disabled = !active() || !len;
      }
      function place() {
        const now = state === 'playing' ? Math.min(pos + Date.now() - at, len || Infinity) : pos;
        if (!dragging) bar.value = len ? Math.round(now / len * 1000) : 0;
        $('.time').textContent = active() ? `${clock(dragging ? bar.value / 1000 * len : now)} / ${len ? clock(len) : '?'}` : '–';
      }
      $('.go').onclick = () => go(state === 'paused' && pick.value === file ? `${M},102`
        : `${M},102 Char[file] ${q(pick.value)}`);
      $('.hold').onclick = () => go(`${M},103`);
      $('.stop').onclick = () => go(`${M},104`);
      pick.onchange = buttons;
      bar.oninput = () => { dragging = true; place(); };
      bar.onchange = () => { dragging = false; pos = Math.round(bar.value / 1000 * len); at = Date.now();
        go(`${M},105 Int[position-ms] ${pos}`); };

      const set = h(`<div class="card wide"><h3>Settings</h3>
        <p class="d">Changed while it plays, it goes on from the same place with them.</p>
        <div class="fr">
          <div class="field"><label for="vw">Width, at most</label><select id="vw">${WIDTHS.map(w => `<option value="${w}">${w}</option>`).join('')}</select></div>
          <div class="field"><label for="vb">Bitrate (kbit/s)</label><input id="vb" class="mono" type="number" min="100" max="5000"></div>
          <div class="field"><label for="vn">Video number</label><input id="vn" class="mono" type="number" min="0"></div>
          <div class="field"><label for="vl">When it ends</label><select id="vl"><option value="false">Stop</option><option value="true">Play it again</option></select></div>
        </div>
        <div class="br"><button class="btn p save">Change the settings</button><span class="res"></span></div>
        <div class="line keep" style="white-space:pre-wrap"></div>
        <p class="hint">The settings last until the agent restarts. To keep them, put the lines above in umm.local.conf.</p></div>`);
      cards.appendChild(set);
      const f = id => set.querySelector(id);
      const line = () => `Video,Settings Int[width] ${f('#vw').value} Int[bitrate] ${f('#vb').value} `
        + `Int[index] ${f('#vn').value} Bool[loop] ${f('#vl').value}`;
      const keep = () => { f('.keep').textContent = `[startup.video]\n${line()}`; };
      function fill() {
        const w = String(num(settings.width, 1280));
        if (![...f('#vw').options].some(o => o.value === w)) f('#vw').append(new Option(w, w));
        f('#vw').value = w; f('#vb').value = num(settings.bitrate, 2500);
        f('#vn').value = num(settings.index, 1); f('#vl').value = String(!!settings.loop); keep();
      }
      set.addEventListener('input', keep); set.addEventListener('change', keep);
      f('.save').onclick = async () => ctx.result(f('.res'), await ctx.send(line()));

      ctx.subscribe(M, 108, [], msg => {
        state = msg.get('Char', META.state) || 'stopped';
        let doc = {}; try { doc = JSON.parse(msg.get('JSON') || '{}'); } catch {}
        const was = file, chosen = pick.value;
        file = msg.get('Char', META.file) || '';
        pos = Number(msg.get('Int', META.position) || 0); len = Number(msg.get('Int', META.length) || 0);
        at = Date.now();
        settings = doc.settings || settings;
        if (JSON.stringify(doc.files) !== JSON.stringify(files)) {
          files = doc.files || [];
          pick.innerHTML = files.map(n => `<option value="${esc(n)}">${esc(n)}</option>`).join('');
          if (files.includes(chosen)) pick.value = chosen;
          else if (files.includes(file)) pick.value = file;
        }
        if (file && file !== was && files.includes(file)) pick.value = file;
        $('.where').textContent = files.length ? `The files in ${doc.folder}` + (files.length >= 200 ? ' (the first 200)' : '')
          : `No videos in ${doc.folder}: put some there and they are listed here.`;
        const pill = $('.st'); pill.textContent = state;
        pill.className = 'pill st' + (state === 'playing' ? ' on' : state === 'starting' || state === 'paused' ? ' warn' : '');
        $('.stats').textContent = active() ? `${file} · ${doc.sound ? 'with sound' : 'no sound in the file'} · `
          + `${doc.kbps ? Math.round(doc.kbps / 8) + ' KB/s' : '–'} · ${doc.encoder || '–'}` : '';
        $('.note').textContent = doc.note || '';
        buttons(); place();
        if (!set.contains(document.activeElement)) fill();
      }).then(() => ctx.send(`${M},107`));
      const tick = setInterval(() => { if (!el.isConnected) return clearInterval(tick); place(); }, 500);
      const ask = setInterval(() => { if (!el.isConnected) return clearInterval(ask); ctx.send(`${M},107`); }, 5000);

      const more = h('<details class="raw"><summary>Its other messages, and its log</summary></details>');
      el.appendChild(more); ctx.generic(more);
    },
  });
})();
