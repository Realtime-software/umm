/* The command console (umm/modules/cmd_console.py): run a command on the
   umm_cmd agents of any machine on the router, and read what each one sends
   back.  The console agent keeps the requests, so they are here again when
   the page is opened later. */
(() => {
  UMM.panel({
    name: 'cmd_console', what: ['CommandConsole'], handles: [101, 102, 103, 104, 105, 106, 107, 108, 109, 110, 111],
    render(ctx) {
      const {el, h, esc, agent} = ctx;
      const M = agent.mtype;
      let doc = {commanders: [], requests: [], folder: '', within: ''};
      let lastRes = null;                       // where Done's answer goes
      const open = {};                          // request -> machine -> open or not

      el.appendChild(h(`<div><h1>${esc(agent.name)}</h1>
        <p class="sub">${esc(ctx.cap ? ctx.cap.description : 'Command console')}<br><code>mtype ${M}</code></p></div>`));
      const cards = h('<div class="cards"></div>'); el.appendChild(cards);

      // ── run ────────────────────────────────────────────────────────────────
      const run = h(`<div class="card wide"><h3>Run a command</h3>
        <div class="fr">
          <div class="field" style="flex:2"><label for="cc_to">On</label><select id="cc_to" class="mono"></select></div>
          <div class="field" style="flex:5"><label for="cc_cmd">Command</label>
            <input id="cc_cmd" class="mono" list="cc_pats" placeholder="uptime" autocomplete="off"><datalist id="cc_pats"></datalist></div>
          <div class="field" style="flex:1"><label for="cc_t">Time limit (s)</label><input id="cc_t" class="mono" placeholder="600"></div></div>
        <div class="br"><button class="btn p go">Run</button><button class="btn look">Look again</button><span class="res"></span></div>
        <p class="hint allowed"></p></div>`);
      cards.appendChild(run);
      const to = run.querySelector('#cc_to'), cmd = run.querySelector('#cc_cmd');
      const runRes = run.querySelector('.res');

      function groups() {
        const by = {};
        for (const c of doc.commanders) (by[c.mtype] = by[c.mtype] || []).push(c);
        return by;
      }
      function drawTargets() {
        const by = groups(), was = to.value;
        to.innerHTML = '';
        for (const [mt, list] of Object.entries(by)) {
          const who = list.map(c => `${c.name} on ${c.node}`).join(', ');
          to.appendChild(h(`<option value="${esc(mt)}">${list.length > 1 ? `mtype ${esc(mt)}: all ${list.length} (${esc(who)})` : `${esc(who)} (mtype ${esc(mt)})`}</option>`));
        }
        if (!to.children.length) to.appendChild(h('<option value="17">mtype 17 (no umm_cmd has answered yet)</option>'));
        if ([...to.options].some(o => o.value === was)) to.value = was;
        drawAllowed();
      }
      function drawAllowed() {
        const list = groups()[to.value] || [];
        const pats = [...new Set(list.flatMap(c => c.patterns || []))].map(p => p.replace(/ \*$/, ''));
        const dl = run.querySelector('#cc_pats'); dl.innerHTML = '';
        for (const p of pats) dl.appendChild(h(`<option value="${esc(p)}"></option>`));
        const any = list.filter(c => c.any).map(c => c.from), some = list.filter(c => !c.any);
        run.querySelector('.allowed').innerHTML = !list.length ? 'No umm_cmd has answered on this mtype: start one (<code>runumm start umm-cmd</code> on that machine), then Look again.'
          : (some.length ? `Allowed by ${esc(some.map(c => c.from).join(', '))}: the commands offered in the list (a <code>*</code> stands for words of your own).` : '')
          + (any.length ? ` ${esc(any.join(', '))} ${any.length > 1 ? 'run' : 'runs'} any command.` : '')
          + ' <code>| umm_ms</code> is added, so the output comes back.' + (list.length > 1 ? ' Every machine listed runs it.' : '');
      }
      to.onchange = drawAllowed;

      // A Char value may not start or end with a quote, and may not hold both kinds
      function quoted(text) {
        const t = ' ' + text + ' ';            // the console trims the spaces
        if (!t.includes('"')) return `"${t}"`;
        if (!t.includes("'")) return `'${t}'`;
        return null;
      }
      async function go() {
        const c = cmd.value.trim();
        if (!c) return;
        const q = quoted(c);
        if (!q) { ctx.result(runRes, {ok: false, msg: 'Use one kind of quote in the command (" or \'), not both'}); return; }
        const t = run.querySelector('#cc_t').value.trim();
        if (t && !/^\d+$/.test(t)) { ctx.result(runRes, {ok: false, msg: 'The time limit is a number of seconds'}); return; }
        const sent = await ctx.send(`${M},101 Int[mtype] ${to.value} Char[command] ${q}` + (t ? ` Int ${t}` : ''));
        if (!sent.ok) ctx.result(runRes, sent); else { runRes.className = 'res'; runRes.textContent = 'sending…'; }
      }
      run.querySelector('.go').onclick = go;
      cmd.addEventListener('keydown', e => { if (e.key === 'Enter') go(); });
      run.querySelector('.look').onclick = async () => {
        runRes.className = 'res'; runRes.textContent = 'looking…';
        const s = await ctx.send(`${M},107`); if (!s.ok) ctx.result(runRes, s);
      };
      ctx.subscribe(M, 102, [], msg => {
        const n = Number(msg.get('Int'));
        ctx.result(runRes, {ok: n > 0, msg: msg.get('Char') || ''});
      });

      // ── requests ───────────────────────────────────────────────────────────
      const reqs = h(`<div class="card wide"><h3>Requests</h3>
        <div class="br" style="margin:0 0 8px"><button class="btn sm forgetall">Forget the finished ones</button><span class="res"></span></div>
        <div class="list"><p class="hint">None yet.</p></div></div>`);
      cards.appendChild(reqs);
      const list = reqs.querySelector('.list'), reqRes = reqs.querySelector('.res');
      reqs.querySelector('.forgetall').onclick = async () => { lastRes = reqRes; ctx.result(reqRes, await ctx.send(`${M},111 Int[index] 0`)); };

      const when = t => new Date(t * 1000).toLocaleTimeString();
      function srcState(s) {
        if (s.state === 'running') return `<span class="hint">running${s.pid ? ' · pid ' + esc(s.pid) : ''}</span>`;
        if (s.state === 'error') return `<span style="color:var(--danger)">${esc(s.error)}</span>`;
        const bad = s.exit !== 0;
        return `<span style="color:${bad ? 'var(--danger)' : 'var(--accent, green)'}">exit ${esc(s.exit)}</span>` + (s.error ? ` <span class="hint">(${esc(s.error)})</span>` : '');
      }
      function drawRequest(r) {
        const box = h(`<div class="req" data-n="${r.id}" style="border-top:1px solid var(--border, #ddd);padding:8px 0">
          <div class="br" style="margin:0;align-items:baseline;gap:8px;flex-wrap:wrap">
            <b class="mono">${esc(r.command)}</b>
            <span class="hint">#${r.id} · mtype ${esc(r.mtype)} · ${when(r.time)}${r.running ? ' · running' : ''}</span>
            <span style="flex:1"></span>
            ${r.running ? '<button class="btn sm d kill">Kill</button>' : ''}
            ${r.sources.length ? `<button class="btn sm save">Save</button>${r.sources.length > 1 ? '<button class="btn sm savet">Save as one file</button>' : ''}` : ''}
            ${r.running ? '' : '<button class="btn sm forget">Forget</button>'}
            <span class="res"></span></div>
          ${r.note ? `<p class="hint" style="color:var(--danger)">${esc(r.note)}</p>` : ''}
          ${!r.sources.length && !r.note ? '<p class="hint">Waiting for an answer…</p>' : ''}
        </div>`);
        for (const s of r.sources) {
          const isOpen = (open[r.id] || {})[s.from] !== false;
          const d = h(`<details ${isOpen ? 'open' : ''} style="margin:6px 0 0 4px"><summary><span class="mono">${esc(s.from)}</span> · ${srcState(s)}
            <span class="hint">· ${s.count} line${s.count === 1 ? '' : 's'}${s.dropped ? `, the first ${s.dropped} not kept` : ''}</span></summary>
            <pre class="mono" style="max-height:320px;overflow:auto;margin:4px 0;white-space:pre-wrap"></pre></details>`);
          const pre = d.querySelector('pre');
          if (s.lines.length) pre.textContent = s.lines.join('\n');
          else if (s.state === 'done' && !(s.stderr || '').trim()) pre.textContent = '(no output)';
          else pre.remove();                   // refused, running with nothing yet, or only errors
          if (s.stderr && s.stderr.trim()) {
            const e = h('<pre class="mono" style="color:var(--danger);white-space:pre-wrap;margin:2px 0"></pre>');
            e.textContent = s.stderr.trimEnd(); d.appendChild(e);
          }
          d.addEventListener('toggle', () => { (open[r.id] = open[r.id] || {})[s.from] = d.open; });
          box.appendChild(d);
        }
        const res = box.querySelector('.res');
        const b = (sel, line) => { const x = box.querySelector(sel); if (x) x.onclick = async () => { lastRes = res; const s = await ctx.send(line); if (!s.ok) ctx.result(res, s); }; };
        b('.kill', `${M},103 Int[index] ${r.id}`);
        b('.save', `${M},110 Int[index] ${r.id}`);
        b('.savet', `${M},110 Int[index] ${r.id} Bool true`);
        b('.forget', `${M},111 Int[index] ${r.id}`);
        return box;
      }
      function placeRequest(r) {
        const old = list.querySelector(`.req[data-n="${r.id}"]`);
        const keep = old ? [...old.querySelectorAll('pre')].map(p => ({atEnd: p.scrollTop + p.clientHeight >= p.scrollHeight - 8, top: p.scrollTop})) : [];
        const box = drawRequest(r);
        if (old) old.replaceWith(box);
        else {
          const none = list.querySelector('p.hint'); if (none && !list.querySelector('.req')) none.remove();
          list.prepend(box);
        }
        box.querySelectorAll('pre').forEach((p, i) => { const k = keep[i]; p.scrollTop = !k || k.atEnd ? p.scrollHeight : k.top; });
      }
      function drawRequests() {
        list.innerHTML = '';
        if (!doc.requests.length) { list.appendChild(h('<p class="hint">None yet.</p>')); return; }
        for (const r of doc.requests) placeRequest(r);
      }

      // ── saving ─────────────────────────────────────────────────────────────
      const save = h(`<div class="card"><h3>Saving</h3>
        <p class="d">Save puts a request's output in this folder, a file for each machine (or one file); <code>~</code> is the home folder.
          It must be inside <code class="within"></code>, the limit set when the console started.</p>
        <div class="fr"><div class="field" style="flex:3"><label for="cc_f">Folder</label><input id="cc_f" class="mono"></div></div>
        <div class="br"><button class="btn p">Set</button><span class="res"></span></div>
        <p class="hint">Until the console restarts. To keep it, in umm.local.conf:</p><pre class="mono keepline" style="white-space:pre-wrap"></pre></div>`);
      cards.appendChild(save);
      const saveRes = save.querySelector('.res');
      save.querySelector('button').onclick = async () => {
        const f = save.querySelector('#cc_f').value.trim(), q = quoted(f);
        if (!f || !q) { ctx.result(saveRes, {ok: false, msg: 'Give a folder'}); return; }
        lastRes = saveRes;
        const s = await ctx.send(`${M},108 Char[filename] ${q}`); if (!s.ok) ctx.result(saveRes, s);
      };
      function drawSaving() {
        save.querySelector('.within').textContent = doc.within || '';
        if (!save.contains(document.activeElement)) save.querySelector('#cc_f').value = doc.folder || '';
        save.querySelector('.keepline').textContent = `[startup.cmd-console]\nCmdConsole,Settings Char[filename] "${doc.folder || ''}"`;
      }

      ctx.subscribe(M, 109, [], msg => {
        if (lastRes) ctx.result(lastRes, {ok: String(msg.get('Bool')) === 'true', msg: msg.get('Char') || ''});
      });
      ctx.subscribe(M, 106, [], msg => {
        let r; try { r = JSON.parse(msg.get('JSON') || 'null'); } catch { return; }
        if (!r) return;
        const i = doc.requests.findIndex(x => x.id === r.id);
        if (i >= 0) doc.requests[i] = r; else doc.requests.push(r);
        placeRequest(r);
      });
      ctx.subscribe(M, 105, [], msg => {
        try { doc = JSON.parse(msg.get('JSON') || '{}'); } catch { return; }
        doc.commanders = doc.commanders || []; doc.requests = doc.requests || [];
        drawTargets(); drawRequests(); drawSaving();
        if (runRes.textContent === 'looking…') runRes.textContent = '';
      }).then(() => ctx.send(`${M},104`));

      const more = h('<details class="raw"><summary>Its other messages, and its log</summary></details>');
      el.appendChild(more); ctx.generic(more);
    },
  });
})();
