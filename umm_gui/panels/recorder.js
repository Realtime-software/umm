/* The recorder agent (examples/radio/recorder.py): what it keeps, the files it
   is writing, the latest it saved, and how long it keeps them. */
(() => {
  const META = {index: 4, file: 1131, days: 1132, minutes: 1133, duration: 1101};

  UMM.panel({
    name: 'recorder', what: ['Recorder'], handles: [101, 102, 103, 104, 105, 106],
    render(ctx) {
      const {el, h, esc, agent} = ctx;
      const M = agent.mtype;
      el.appendChild(h(`<div><h1>${esc(agent.name)}</h1>
        <p class="sub">${esc(ctx.cap ? ctx.cap.description : 'Recorder')}<br><code>mtype ${M}</code></p></div>`));
      const cards = h('<div class="cards"></div>'); el.appendChild(cards);
      let doc = {};

      const keep = h(`<div class="card wide"><h3>Keeping</h3>
        <p class="d folder">Asking the agent…</p>
        <table class="tbl"><thead><tr><th>Station or clip</th><th>Files</th><th>Writing now</th><th></th></tr></thead>
        <tbody></tbody></table>
        <div class="fr" style="margin-top:10px">
          <div class="field"><label for="ks">Station</label><input id="ks" class="mono" value="100"></div>
          <div class="field"><label for="km">Minutes a file (a radio station)</label><input id="km" class="mono" value="60"></div>
          <div class="field"><label for="kc">or a clip</label><input id="kc" class="mono" placeholder="7"></div></div>
        <div class="br"><button class="btn p add">Keep</button><span class="res"></span></div>
        <div class="line keepline" style="white-space:pre-wrap"></div>
        <p class="hint">That lasts until the agent restarts. To keep these every time, put the lines above in umm.local.conf.
        The microphone's recordings are a file each; a radio station is cut into files of its minutes.</p></div>`);
      cards.appendChild(keep);
      const body = keep.querySelector('tbody'), res = keep.querySelector('.res');
      keep.querySelector('.add').onclick = async () => {
        const v = id => keep.querySelector(id).value.trim();
        const line = v('#kc') ? `${M},103 Int[index] ${v('#kc')}`
                              : `${M},101 Int[index] ${v('#ks')}` + (v('#km') ? ` Int[${META.minutes}] ${v('#km')}` : '');
        ctx.result(res, await ctx.send(line));
      };

      const old = h(`<div class="card"><h3>Old files</h3>
        <p class="d">Delete files older than this many days (0 keeps them until you delete them). Only its own files
        (.mp3, .aac, .txt, .srt) in its folder are deleted.</p>
        <div class="fr"><div class="field"><label for="od">Days</label><input id="od" class="mono" value="0"></div></div>
        <div class="br"><button class="btn p">Set</button><span class="res"></span></div></div>`);
      cards.appendChild(old);
      old.querySelector('button').onclick = async () =>
        ctx.result(old.querySelector('.res'), await ctx.send(`${M},105 Int[${META.days}] ${old.querySelector('#od').value.trim() || 0}`));

      const saved = h(`<div class="card wide"><h3>Saved lately</h3>
        <table class="tbl"><thead><tr><th>File</th><th>Length</th></tr></thead><tbody>
        <tr class="none"><td colspan="2" class="hint">Nothing yet.</td></tr></tbody></table></div>`);
      cards.appendChild(saved);
      const sbody = saved.querySelector('tbody');
      const secs = s => s >= 60 ? `${Math.floor(s / 60)} min ${Math.round(s % 60)} s` : `${Number(s).toFixed(1)} s`;

      function draw() {
        keep.querySelector('.folder').innerHTML = `Saving in <code>${esc(doc.dir || '?')}</code>` +
          (doc.days ? `, keeping files ${esc(doc.days)} days.` : ', keeping files until you delete them.');
        old.querySelector('#od').value = doc.days || 0;
        body.innerHTML = '';
        const writing = doc.writing || [];
        const lines = [];
        for (const s of doc.stations || []) {
          const w = writing.find(x => x.station === s.station);
          const tr = h(`<tr><td class="mono">station ${esc(s.station)}</td>
            <td>${s.mic ? 'a file each recording' : `${esc(s.minutes)} min a file`}</td>
            <td class="mono">${w ? esc(w.file) + ' · ' + secs(w.seconds) : '–'}</td>
            <td><button class="btn sm d">Drop</button></td></tr>`);
          tr.querySelector('button').onclick = async () => ctx.result(res, await ctx.send(`${M},102 Int[index] ${s.station}`));
          body.appendChild(tr);
          lines.push(`Recorder,Keep Int[index] ${s.station}` + (s.minutes !== 60 ? ` Int[minutes] ${s.minutes}` : ''));
        }
        for (const c of doc.clips || []) {
          const w = writing.find(x => x.clip === c);
          const tr = h(`<tr><td class="mono">clip ${esc(c)}</td><td>a file each clip</td>
            <td class="mono">${w ? esc(w.file) : '–'}</td><td><button class="btn sm d">Drop</button></td></tr>`);
          tr.querySelector('button').onclick = async () => ctx.result(res, await ctx.send(`${M},104 Int[index] ${c}`));
          body.appendChild(tr);
          lines.push(`Recorder,KeepClip Int[index] ${c}`);
        }
        if (!body.children.length) body.appendChild(h('<tr><td colspan="4" class="hint">Nothing: Keep a station below.</td></tr>'));
        if (doc.days) lines.push(`Recorder,Settings Int[days] ${doc.days}`);
        keep.querySelector('.keepline').textContent = lines.length ? `[startup.radio-recorder]\n${lines.join('\n')}` : '';
        sbody.innerHTML = '';
        for (const r of doc.recent || []) sbody.appendChild(h(`<tr><td class="mono">${esc(r.file)}</td><td class="mono">${secs(r.seconds)}</td></tr>`));
        if (!sbody.children.length) sbody.appendChild(h('<tr class="none"><td colspan="2" class="hint">Nothing yet.</td></tr>'));
      }
      ctx.subscribe(M, 107, [], msg => { try { doc = JSON.parse(msg.get('JSON') || '{}'); } catch { return; } draw(); })
        .then(() => ctx.send(`${M},106`));
      ctx.subscribe(M, 108, [], () => ctx.send(`${M},106`));   // a file saved: ask again

      const more = h('<details class="raw"><summary>Its other messages, and its log</summary></details>');
      el.appendChild(more); ctx.generic(more);
    },
  });
})();
