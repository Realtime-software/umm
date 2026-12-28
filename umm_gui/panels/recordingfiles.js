/* The recordings as files (media/camera/files.py): whether it is saving one now,
   the latest, what it has, where, and how much it keeps.  Fields are named by the meta words in media/camera/camera.conf. */
(() => {
  const size = b => b < 1e6 ? `${Math.round(b / 1e3)} KB` : b < 1e9 ? `${(b / 1e6).toFixed(1)} MB` : `${(b / 1e9).toFixed(2)} GB`;
  const long = s => { s = Math.max(0, Math.round(s)); return `${Math.floor(s / 60)}:${String(s % 60).padStart(2, '0')}`; };
  const why = r => r.cause === 'movement' ? 'movement' + (r.area && r.area !== 'picture' ? ` in ${r.area}` : '')
    : r.cause === 'hand' ? 'started by hand' : r.cause === 'always' ? 'always recorded' : r.cause;
  const when = t => { const d = new Date(t * 1000), time = d.toLocaleTimeString();
    return d.toDateString() === new Date().toDateString() ? `today at ${time}` : `${d.toLocaleDateString()} at ${time}`; };

  UMM.panel({
    name: 'recordingfiles', what: ['RecordingFiles'], handles: [101, 102],
    render(ctx) {
      const {el, h, esc, agent} = ctx;
      const M = agent.mtype;
      el.appendChild(h(`<div><h1>${esc(agent.name)}</h1>
        <p class="sub">${esc(ctx.cap ? ctx.cap.description : 'Keeps recordings as files')}<br><code>mtype ${M}</code></p></div>`));
      const cards = h('<div class="cards"></div>'); el.appendChild(cards);

      const run = h(`<div class="card wide"><h3>Now <span class="pill st">asking…</span></h3>
        <div class="now"></div>
        <h3 style="margin-top:14px">Latest file</h3>
        <p class="d late">asking…</p><p class="hint mono name" style="overflow-wrap:anywhere"></p>
        <div class="br"><button class="btn see">Play recordings</button><span class="res"></span></div></div>`);
      cards.appendChild(run);
      const viewer = () => [...document.querySelectorAll('.ag')].find(r => r.offsetParent && /mtype 5518\b/.test(r.textContent));
      run.querySelector('.see').onclick = () => {
        const r = viewer();
        if (!r) return ctx.result(run.querySelector('.res'), {ok: false, msg: 'the recording viewer plays them: start recording-viewer'});
        r.click();
      };
      let busy = [], at = 0;
      const text = (r, s) => [`Camera ${r.camera}`, when(r.start), why(r), long(s), size(r.bytes)].filter(Boolean).join(' · ');
      function showNow() {
        run.querySelector('.now').innerHTML = busy.length
          ? busy.map(r => `<p class="d">${esc(text(r, r.ms / 1000 + (Date.now() - at) / 1000))}</p><p class="hint mono" style="overflow-wrap:anywhere">${esc(r.file)}</p>`).join('')
          : '<p class="d">Nothing is being recorded.</p>';
      }
      function status(d) {
        busy = d.now || []; at = Date.now();
        const pill = run.querySelector('.st');
        pill.textContent = busy.length ? 'Recording' : 'Not recording'; pill.className = 'pill st' + (busy.length ? ' on' : '');
        showNow();
        const r = d.latest;
        run.querySelector('.late').textContent = r ? text(r, r.ms / 1000) : busy.length ? 'The one being recorded is the first.' : 'None yet.';
        run.querySelector('.name').textContent = r ? r.file : '';
      }

      const has = h(`<div class="card wide"><h3>What it has <span class="pill st">asking…</span></h3>
        <p class="d what"></p><p class="d alw" hidden></p><p class="hint note" role="status"></p>
        <p class="hint">Each recording is a file of its own, in a folder for its day, which any player opens.
          They can be copied or moved away, and put back, while it runs.</p></div>`);
      cards.appendChild(has);

      const set = h(`<div class="card wide"><h3>Settings</h3>
        <div class="field"><label for="ff">Folder, on the computer it runs on</label><input id="ff" class="mono" type="text" spellcheck="false"></div>
        <div class="fr"><div class="field"><label for="fd">Keep for (days)</label><input id="fd" class="mono" type="number" min="0"></div>
          <div class="field"><label for="fg">And at most (GB)</label><input id="fg" class="mono" type="number" min="0"></div>
          <div class="field"><label for="fa">Cameras always recorded: at most (GB)</label><input id="fa" class="mono" type="number" min="0"></div></div>
        <p class="hint">The oldest are deleted, for good, beyond either; 0 is no limit. A camera that is always recorded has
          a limit of its own, so it never pushes out the others' recordings: it fills about 17 GB a day at the usual settings. Another folder starts with
          what is in it: recordings already made stay where they are.</p>
        <div class="br"><button class="btn p save">Change the settings</button><span class="res"></span></div>
        <p class="hint">Changes are saved too, in umm.local.conf on that computer.</p></div>`);
      cards.appendChild(set);
      const f = s => set.querySelector(s);
      f('.save').onclick = async () => {
        const folder = f('#ff').value.trim();
        if (!folder || folder.includes('"')) return ctx.result(f('.res'), {ok: false, msg: 'give a folder, without "'});
        const fields = `Char[folder] "${folder}" Int[days] ${f('#fd').value || 0} Int[gb] ${f('#fg').value || 0} Int[always-gb] ${f('#fa').value || 0}`;
        const answer = await ctx.send(`${M},101 ${fields}`);
        ctx.result(f('.res'), answer);
        if (!answer.ok) return;
        const kept = await ctx.keep([101], [`${agent.name === 'RecordingFiles' ? 'RecordingFiles,Settings' : `${M},101`} ${fields}`]);
        ctx.result(f('.res'), kept.ok ? {ok: true, msg: `in use now, and ${kept.msg}`} : kept);
      };

      ctx.subscribe(M, 103, [], msg => {
        let d; try { d = JSON.parse(msg.get('JSON') || '{}'); } catch { return; }
        const n = d.recordings;
        status(d);
        has.querySelector('.st').textContent = `${n} recording${n === 1 ? '' : 's'}`;
        has.querySelector('.what').textContent = n ? `${size(d.bytes)}, the oldest from ${new Date(d.oldest * 1000).toLocaleString()}.`
          : 'Nothing yet.';
        const a = d.always || {}, hours = a.hours;
        has.querySelector('.alw').hidden = !a.recordings;
        has.querySelector('.alw').textContent = a.recordings ? `Of that, ${size(a.bytes)} is of cameras that are always recorded`
          + (hours ? `, which is kept for about ${hours < 48 ? `${Math.round(hours)} hours` : `${Math.round(hours / 24)} days`} at the present settings.` : '.') : '';
        has.querySelector('.note').textContent = d.note || (d.deletes ? '' : 'It deletes nothing until it is given its settings.');
        if (!set.contains(document.activeElement)) {
          f('#ff').value = d.settings.folder; f('#fd').value = d.settings.days; f('#fg').value = d.settings.gb; f('#fa').value = d.settings.always_gb == null ? '' : d.settings.always_gb;
        }
      }).then(() => ctx.send(`${M},102`));
      let turns = 0;
      const ask = setInterval(() => { if (!el.isConnected) return clearInterval(ask);
        if (busy.length) showNow();                 // its length goes on
        if (++turns % 5 === 0 && !document.hidden) ctx.send(`${M},102`); }, 1000);

      const more = h('<details class="raw"><summary>Its other messages, and its log</summary></details>');
      el.appendChild(more); ctx.generic(more);
    },
  });
})();
