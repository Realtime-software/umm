/* The recorder agent (examples/radio/recorder.py): what it keeps, the files it
   is writing, the latest it saved, and how long it keeps them. */
(() => {
  const META = {index: 4, file: 1131, days: 1132, minutes: 1133, duration: 1101, clip: 1134, ok: 1135, text: 11, folder: 1136};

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

      const nm = h(`<div class="card"><h3>Name the next file</h3>
        <p class="d">Gives the next file of a station (or clip) a name of your own, inside the recorder's folder; a
        subfolder too, as <code>garden/fox</code>. A recording going on keeps its name, and the one after the named file is named as usual again.</p>
        <div class="fr"><div class="field"><label for="ns">Station</label><input id="ns" class="mono" value="100"></div>
          <div class="field"><label for="nc2">or a clip</label><input id="nc2" class="mono" placeholder=""></div></div>
        <div class="fr"><div class="field" style="flex:3"><label for="nn">Name (without .mp3)</label>
          <input id="nn" class="mono" placeholder="garden/fox"></div></div>
        <div class="br"><button class="btn p">Name it</button><span class="res"></span></div></div>`);
      cards.appendChild(nm);
      nm.querySelector('button').onclick = async () => {
        const v = id => nm.querySelector(id).value.trim();
        const r = nm.querySelector('.res');
        const q = x => '"' + String(x).replace(/"/g, '%22') + '"';
        const who = v('#nc2') ? `Int[${META.clip}] ${v('#nc2')}` : `Int[index] ${v('#ns')}`;
        const sent = await ctx.send(`${M},109 ${who} Char[${META.file}] ${q(v('#nn'))}`);
        if (!sent.ok) ctx.result(r, sent); else { r.className = 'res'; r.textContent = 'asking…'; }
      };
      ctx.subscribe(M, 110, [], msg => {
        const ok = String(msg.get('Bool', META.ok)) === 'true';
        ctx.result(nm.querySelector('.res'), {ok, msg: msg.get('Char', META.text) || ''});
      });

      const old = h(`<div class="card"><h3>Folder and old files</h3>
        <p class="d">Where it saves, from the next file on (<code>~</code> is the home folder), inside <code class="within"></code>,
        the limit set when it started. And how many days to keep files (0 keeps them until you delete them): only its own
        files (.mp3, .aac, .txt, .srt) in its folder are deleted.</p>
        <div class="fr"><div class="field" style="flex:3"><label for="of">Folder</label><input id="of" class="mono"></div>
          <div class="field"><label for="od">Days</label><input id="od" class="mono" value="0"></div></div>
        <div class="br"><button class="btn p">Set</button><span class="res"></span></div></div>`);
      cards.appendChild(old);
      old.querySelector('button').onclick = async () => {
        const q = x => '"' + String(x).replace(/"/g, '%22') + '"';
        const f = old.querySelector('#of').value.trim(), d = old.querySelector('#od').value.trim() || 0;
        const r = old.querySelector('.res');
        const sent = await ctx.send(`${M},105` + (f ? ` Char[${META.folder}] ${q(f)}` : '') + ` Int[${META.days}] ${d}`);
        if (!sent.ok) ctx.result(r, sent); else { r.className = 'res'; r.textContent = 'asking…'; }
      };
      ctx.subscribe(M, 111, [], msg => {
        const ok = String(msg.get('Bool', META.ok)) === 'true';
        ctx.result(old.querySelector('.res'), {ok, msg: msg.get('Char', META.text) || ''});
      });

      const saved = h(`<div class="card wide"><h3>Saved lately</h3>
        <table class="tbl"><thead><tr><th>File</th><th>Length</th></tr></thead><tbody>
        <tr class="none"><td colspan="2" class="hint">Nothing yet.</td></tr></tbody></table></div>`);
      cards.appendChild(saved);
      const sbody = saved.querySelector('tbody');
      const secs = s => s >= 60 ? `${Math.floor(s / 60)} min ${Math.round(s % 60)} s` : `${Number(s).toFixed(1)} s`;

      function draw() {
        keep.querySelector('.folder').innerHTML = `Saving in <code>${esc(doc.dir || '?')}</code>` +
          (doc.days ? `, keeping files ${esc(doc.days)} days.` : ', keeping files until you delete them.');
        if (!old.contains(document.activeElement)) {
          old.querySelector('#od').value = doc.days || 0;
          old.querySelector('#of').value = doc.dir || '';
        }
        old.querySelector('.within').textContent = doc.within || '';
        body.innerHTML = '';
        const writing = doc.writing || [];
        const names = doc.names || [];
        const lines = [];
        for (const s of doc.stations || []) {
          const w = writing.find(x => x.station === s.station);
          const tr = h(`<tr><td class="mono">station ${esc(s.station)}</td>
            <td>${s.mic ? 'a file each recording' : `${esc(s.minutes)} min a file`}</td>
            <td class="mono">${w ? esc(w.file) + ' · ' + secs(w.seconds) : '–'}${(n => n ? `<br><span class="hint">next: ${esc(n.file)}</span>` : '')(names.find(x => x.station === s.station))}</td>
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
        lines.unshift(`Recorder,Settings Char[folder] "${doc.dir || ''}"` + (doc.days ? ` Int[days] ${doc.days}` : ''));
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
