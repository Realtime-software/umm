/* The recordings as files (media/camera/files.py): what it has, where, and how
   much it keeps.  Fields are named by the meta words in media/camera/camera.conf. */
(() => {
  const size = b => b < 1e6 ? `${Math.round(b / 1e3)} KB` : b < 1e9 ? `${(b / 1e6).toFixed(1)} MB` : `${(b / 1e9).toFixed(2)} GB`;

  UMM.panel({
    name: 'recordingfiles', what: ['RecordingFiles'], handles: [101, 102],
    render(ctx) {
      const {el, h, esc, agent} = ctx;
      const M = agent.mtype;
      el.appendChild(h(`<div><h1>${esc(agent.name)}</h1>
        <p class="sub">${esc(ctx.cap ? ctx.cap.description : 'Keeps recordings as files')}<br><code>mtype ${M}</code></p></div>`));
      const cards = h('<div class="cards"></div>'); el.appendChild(cards);

      const has = h(`<div class="card wide"><h3>What it has <span class="pill st">asking…</span></h3>
        <p class="d what"></p><p class="hint note" role="status"></p>
        <p class="hint">Each recording is a file of its own, in a folder for its day, which any player opens.
          They can be copied or moved away, and put back, while it runs.</p></div>`);
      cards.appendChild(has);

      const set = h(`<div class="card wide"><h3>Settings</h3>
        <div class="field"><label for="ff">Folder, on the computer it runs on</label><input id="ff" class="mono" type="text" spellcheck="false"></div>
        <div class="fr"><div class="field"><label for="fd">Keep for (days)</label><input id="fd" class="mono" type="number" min="0"></div>
          <div class="field"><label for="fg">And at most (GB)</label><input id="fg" class="mono" type="number" min="0"></div></div>
        <p class="hint">The oldest are deleted, for good, beyond either; 0 is no limit. Another folder starts with
          what is in it: recordings already made stay where they are.</p>
        <div class="br"><button class="btn p save">Change the settings</button><span class="res"></span></div>
        <p class="hint">Changes are saved too, in umm.local.conf on that computer.</p></div>`);
      cards.appendChild(set);
      const f = s => set.querySelector(s);
      f('.save').onclick = async () => {
        const folder = f('#ff').value.trim();
        if (!folder || folder.includes('"')) return ctx.result(f('.res'), {ok: false, msg: 'give a folder, without "'});
        const fields = `Char[folder] "${folder}" Int[days] ${f('#fd').value || 0} Int[gb] ${f('#fg').value || 0}`;
        const answer = await ctx.send(`${M},101 ${fields}`);
        ctx.result(f('.res'), answer);
        if (!answer.ok) return;
        const kept = await ctx.keep([101], [`${agent.name === 'RecordingFiles' ? 'RecordingFiles,Settings' : `${M},101`} ${fields}`]);
        ctx.result(f('.res'), kept.ok ? {ok: true, msg: `in use now, and ${kept.msg}`} : kept);
      };

      ctx.subscribe(M, 103, [], msg => {
        let d; try { d = JSON.parse(msg.get('JSON') || '{}'); } catch { return; }
        const n = d.recordings;
        has.querySelector('.st').textContent = `${n} recording${n === 1 ? '' : 's'}`;
        has.querySelector('.what').textContent = n ? `${size(d.bytes)}, the oldest from ${new Date(d.oldest * 1000).toLocaleString()}.`
          : 'Nothing yet.';
        has.querySelector('.note').textContent = d.note || (d.deletes ? '' : 'It deletes nothing until it is given its settings.');
        if (!set.contains(document.activeElement)) {
          f('#ff').value = d.settings.folder; f('#fd').value = d.settings.days; f('#fg').value = d.settings.gb;
        }
      }).then(() => ctx.send(`${M},102`));
      const ask = setInterval(() => { if (!el.isConnected) return clearInterval(ask);
        if (!document.hidden) ctx.send(`${M},102`); }, 5000);

      const more = h('<details class="raw"><summary>Its other messages, and its log</summary></details>');
      el.appendChild(more); ctx.generic(more);
    },
  });
})();
