/* The camera recorder (media/camera/recorder.py): each camera, whether it is
   being recorded and whether it is being saved, Record and Stop by hand, and
   the settings.  The recordings themselves are on the recording viewer's tab.  Fields
   are named by the meta words in media/camera/camera.conf. */
(() => {
  const META = {state: 1112};
  const why = c => c.cause === 'movement' ? 'movement' + (c.area && c.area !== 'picture' ? ` in ${c.area}` : '')
    : c.cause === 'hand' ? 'by hand' : c.cause;

  UMM.panel({
    name: 'camerarecorder', what: ['CameraRecorder'], handles: [101, 102, 103, 104],
    render(ctx) {
      const {el, h, esc, agent} = ctx;
      const M = agent.mtype;
      el.appendChild(h(`<div><h1>${esc(agent.name)}</h1>
        <p class="sub">${esc(ctx.cap ? ctx.cap.description : 'Records cameras')}<br><code>mtype ${M}</code></p></div>`));
      const cards = h('<div class="cards"></div>'); el.appendChild(cards);
      let doc = {cameras: [], settings: {}}, at = Date.now();

      const run = h(`<div class="card wide"><h3>Cameras <span class="pill st">asking…</span></h3>
        <p class="d">It records when it is told to: from here, or by whatever controls it. A recording starts a few
        seconds before that.</p>
        <table class="tbl"><thead><tr><th>Camera</th><th>Now</th><th>Length</th><th>Size</th><th></th></tr></thead><tbody></tbody></table>
        <div class="trouble" role="status" hidden style="color:var(--danger)"></div><p class="hint note" role="status"></p>
        <div class="br"><button class="btn see">Recordings</button><span class="res"></span></div></div>`);
      cards.appendChild(run);
      const $ = s => run.querySelector(s);
      const viewer = () => [...document.querySelectorAll('.ag')].find(r => r.offsetParent && /mtype 5518\b/.test(r.textContent));
      $('.see').onclick = () => {
        const r = viewer();
        if (!r) return ctx.result($('.res'), {ok: false, msg: 'the recording viewer plays them: start recording-viewer'});
        r.click();
      };
      $('tbody').onclick = async e => {
        const b = e.target.closest('button'); if (!b) return;
        ctx.result($('.res'), await ctx.send(`${M},${b.dataset.do} Int[index] ${b.dataset.cam}`
          + (b.dataset.do === '101' ? ' Char[cause] "hand"' : '')));
      };
      const now = c => c.state === 'recording' ? `Recording (${why(c)})${c.saved ? '' : ', not yet seen to be saved'}`
        : c.state === 'waiting' ? 'Waiting for the camera'
        : c.live ? 'Ready' : c.codec === 'jpeg' ? 'Sends JPEG: only H.264 can be recorded' : 'Not sending';
      const length = c => { if (c.state !== 'recording') return '';
        const s = Math.round(c.seconds + (Date.now() - at) / 1000); return `${Math.floor(s / 60)}:${String(s % 60).padStart(2, '0')}`; };
      function table() {
        $('tbody').innerHTML = doc.cameras.map(c => { const busy = c.state !== 'ready';
          return `<tr><td>${esc(c.camera)}</td><td>${esc(now(c))}</td><td class="mono" data-len="${esc(c.camera)}">${length(c)}</td>
            <td class="mono">${c.state === 'recording' ? (c.kb / 1000).toFixed(1) + ' MB' : ''}</td>
            <td><button class="btn sm${busy ? ' d' : ' p'}" data-do="${busy ? 102 : 101}" data-cam="${esc(c.camera)}"
              ${!busy && !c.live ? 'disabled' : ''}>${busy ? 'Stop' : 'Record'}</button></td></tr>`; }).join('')
          || '<tr><td colspan="5" class="hint">No camera yet: start one, sending H.264.</td></tr>';
      }

      const set = h(`<div class="card wide"><h3>Settings</h3>
        <div class="fr"><div class="field"><label for="rp">Start this long before (s)</label><input id="rp" class="mono" type="number" min="0" max="60"></div>
          <div class="field"><label for="rm">Longest recording (min)</label><input id="rm" class="mono" type="number" min="1" max="60"></div></div>
        <p class="hint">It holds that many seconds of each camera in memory. A longer recording goes on as another.
          How many recordings are kept is set where they are kept: on the RecordingFiles tab.</p>
        <div class="br"><button class="btn p save">Change the settings</button><span class="res"></span></div>
        <p class="hint">Changes are saved too, in umm.local.conf on the computer the recorder runs on.</p></div>`);
      cards.appendChild(set);
      const f = s => set.querySelector(s);
      f('.save').onclick = async () => {
        const fields = `Int[pre] ${f('#rp').value} Int[minutes] ${f('#rm').value}`;
        const answer = await ctx.send(`${M},103 ${fields}`);
        ctx.result(f('.res'), answer);
        if (!answer.ok) return;
        const kept = await ctx.keep([103], [`CameraRecorder,Settings ${fields}`]);
        ctx.result(f('.res'), kept.ok ? {ok: true, msg: `in use now, and ${kept.msg}`} : kept);
      };

      // a camera it can never record, said before anything tells it to
      const cams = UMM.cameras(ctx, trouble);
      function trouble() {
        UMM.cameraWarning($('.trouble'), cams, cams.numbers().map(n => [n, cams.trouble(n, {record: true}).filter(w => /JPEG/.test(w))])
          .filter(([, why]) => why.length));
      }
      ctx.subscribe(M, 105, [], msg => {
        try { doc = JSON.parse(msg.get('JSON') || '{}'); } catch { return; }
        at = Date.now();
        const busy = msg.get('Char', META.state) === 'recording';
        $('.st').textContent = busy ? 'recording' : 'ready'; $('.st').className = 'pill st' + (busy ? ' on' : '');
        $('.note').textContent = /sends JPEG/.test(doc.note) ? '' : doc.note || ''; table();
        if (!set.contains(document.activeElement)) { f('#rp').value = doc.settings.pre; f('#rm').value = doc.settings.minutes; }
      }).then(() => ctx.send(`${M},104`));
      const tick = setInterval(() => { if (!el.isConnected) return clearInterval(tick);
        for (const c of doc.cameras) { const td = $(`[data-len="${c.camera}"]`); if (td) td.textContent = length(c); } }, 1000);
      const ask = setInterval(() => { if (!el.isConnected) return clearInterval(ask);
        if (!document.hidden) ctx.send(`${M},104`); }, 5000);

      const more = h('<details class="raw"><summary>Its other messages, and its log</summary></details>');
      el.appendChild(more); ctx.generic(more);
    },
  });
})();
