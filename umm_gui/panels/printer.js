/* The printer agent (umm/modules/printer.py): the printers of every machine
   that answers, a form to print a file or some words on one, and the jobs.
   A file goes from the browser as Printer,Piece messages, as the printer
   asks for them (Need). */
(() => {
  const META = {hostname: 4, subject: 10, text: 11, printer: 23, sides: 24, pages: 25, paper: 26, status: 27,
                count: 3, index: 4, copies: 25, size: 26};
  const T = {raw: 1, int: 2, char: 8};
  const PIECE = 24000;
  const OVER = ['done', 'failed', 'cancelled'];
  const newId = () => 1 + Math.floor(Math.random() * 2147483646);
  const hex = bytes => Array.from(bytes, b => b.toString(16).padStart(2, '0')).join('');

  UMM.panel({
    name: 'printer', what: ['Printer'], handles: [101, 103, 105, 107],
    render(ctx) {
      const {el, h, esc, agent} = ctx;
      const M = agent.mtype;
      el.appendChild(h(`<div><h1>${esc(agent.name)}</h1>
        <p class="sub">${esc(ctx.cap ? ctx.cap.description : 'Printer')}<br><code>mtype ${M}</code></p></div>`));
      const cards = h('<div class="cards"></div>'); el.appendChild(cards);
      const machines = {};              // machine -> {printers, note}
      const jobs = new Map();           // machine/job -> what is known of it
      const sending = {};               // job -> {bytes, host}, a file going from here
      let asked = 0;

      const list = h(`<div class="card wide"><h3>Printers</h3>
        <p class="d">Every machine whose printer agent answers. <b>PDF</b> prints on no paper: it saves the document
        as a PDF file on that machine.</p>
        <table class="tbl"><thead><tr><th>Machine</th><th>Printer</th><th>State</th><th></th></tr></thead><tbody></tbody></table>
        <p class="hint note"></p><div class="br"><button class="btn again">Look again</button></div></div>`);
      cards.appendChild(list);

      const form = h(`<div class="card wide"><h3>Print</h3>
        <div class="fr">
          <div class="field" style="flex:2"><label for="pp">Printer</label><select id="pp"></select></div>
          <div class="field" style="flex:2"><label for="pf">File: PDF, JPEG, PNG or text</label>
            <input id="pf" type="file"></div></div>
        <div class="fr"><div class="field"><label for="pt">or some words</label><textarea id="pt" rows="3" style="width:100%"></textarea></div></div>
        <div class="fr">
          <div class="field" style="flex:2"><label for="pn">Title</label><input id="pn" placeholder="the file's name"></div>
          <div class="field paper"><label for="pc">Copies</label><input id="pc" type="number" min="1" max="99" value="1"></div>
          <div class="field paper"><label for="ps">Sides</label><select id="ps"><option value="">as the printer is set</option>
            <option value="one">one side</option><option value="long">both, long edge</option><option value="short">both, short edge</option></select></div>
          <div class="field paper"><label for="pg">Pages</label><input id="pg" placeholder="all, or 1-3,5"></div>
          <div class="field"><label for="pz">Paper</label><input id="pz" placeholder="A4"></div></div>
        <div class="br"><button class="btn p go">Print</button><span class="res"></span></div></div>`);
      cards.appendChild(form);
      // no accept= on the file box: the Manager's window on a Mac goes by its MIME
      // types alone, and the agent looks inside the file anyway
      const f = id => form.querySelector(id), res = form.querySelector('.res');

      const done = h(`<div class="card wide"><h3>Jobs</h3>
        <table class="tbl"><thead><tr><th>Title</th><th>Printer</th><th>State</th><th></th></tr></thead><tbody></tbody></table>
        <p class="hint">The latest jobs on each machine, until its printer agent restarts.</p></div>`);
      cards.appendChild(done);

      function draw() {
        const rows = [], options = [], picked = f('#pp').value;
        for (const host of Object.keys(machines).sort()) for (const p of machines[host].printers || []) {
          const v = JSON.stringify([host, p.name]);
          options.push(`<option value="${esc(v)}">${esc(p.name)} on ${esc(host)}</option>`);
          rows.push(`<tr><td>${esc(host)}</td><td>${esc(p.name)}${p.default ? ' <span class="hint">default</span>' : ''}</td>
            <td>${esc(p.state)}${p.why ? `<br><span class="hint">${esc(p.why)}</span>` : ''}</td>
            <td style="white-space:nowrap;overflow-wrap:normal;text-align:right"><button class="btn" data-v="${esc(v)}">Use</button></td></tr>`);
        }
        list.querySelector('tbody').innerHTML = rows.join('') || '<tr><td colspan="4" class="hint">None has answered yet.</td></tr>';
        list.querySelector('.note').textContent = Object.entries(machines).filter(([, d]) => d.note)
          .map(([host, d]) => `${host}: ${d.note}.`).join(' ');
        f('#pp').innerHTML = options.join('');
        if (options.length && picked && [...f('#pp').options].some(o => o.value === picked)) f('#pp').value = picked;
        list.querySelectorAll('[data-v]').forEach(b => b.onclick = () => { f('#pp').value = b.dataset.v; forPdf(); });
        forPdf();
      }
      function forPdf() {               // copies, sides and pages are for paper
        const pdf = f('#pp').value && JSON.parse(f('#pp').value)[1] === 'PDF';
        form.querySelectorAll('.paper').forEach(x => x.style.display = pdf ? 'none' : '');
        f('.go').textContent = pdf ? 'Save as PDF' : 'Print';
      }
      f('#pp').onchange = forPdf;
      function drawJobs() {
        const all = [...jobs.values()].sort((a, b) => b.at - a.at).slice(0, 20);
        done.querySelector('tbody').innerHTML = all.map(j => `<tr><td>${esc(j.title || 'job ' + j.job)}</td>
          <td>${esc(j.printer)} on ${esc(j.host)}</td>
          <td>${esc(j.state)}${j.sent ? ` <span class="hint">${esc(j.sent)}</span>` : ''}${j.why ? `<br><span class="hint">${esc(j.why)}</span>` : ''}</td>
          <td style="white-space:nowrap;overflow-wrap:normal;text-align:right">${OVER.includes(j.state) ? '' : `<button class="btn d" data-j="${j.job}" data-h="${esc(j.host)}">Cancel</button>`}</td></tr>`).join('')
          || '<tr><td colspan="4" class="hint">None yet.</td></tr>';
        done.querySelectorAll('[data-j]').forEach(b => b.onclick = () =>
          ctx.sendFields(M, 107, [int(b.dataset.j), text(b.dataset.h, META.hostname)]));
      }
      const int = (v, meta = 0) => ({type_id: T.int, meta, value: String(v)});
      const text = (v, meta) => ({type_id: T.char, meta, value: String(v)});
      const ask = () => { asked = newId(); ctx.sendFields(M, 101, [int(asked)]); };
      list.querySelector('.again').onclick = () => { Object.keys(machines).forEach(k => delete machines[k]); draw(); ask(); };

      f('.go').onclick = async () => {
        const say = (ok, msg) => { res.className = 'res ' + (ok ? 'ok' : 'err'); res.textContent = msg; };
        if (!f('#pp').value) return say(false, 'No printer has answered yet');
        const [host, printer] = JSON.parse(f('#pp').value);
        const file = f('#pf').files[0], words = f('#pt').value;
        if (!file && !words.trim()) return say(false, 'Choose a file, or type some words');
        if (file && words.trim()) return say(false, 'A file or some words, not both');
        const job = newId(), title = f('#pn').value.trim() || (file ? file.name : 'Words');
        const fields = [int(job), text(host, META.hostname), text(printer, META.printer), text(title, META.subject)];
        if (printer !== 'PDF') {
          fields.push(int(f('#pc').value || 1, META.copies));
          if (f('#ps').value) fields.push(text(f('#ps').value, META.sides));
          if (f('#pg').value.trim()) fields.push(text(f('#pg').value.trim(), META.pages));
        }
        if (f('#pz').value.trim()) fields.push(text(f('#pz').value.trim(), META.paper));
        let bytes = file ? new Uint8Array(await file.arrayBuffer()) : new TextEncoder().encode(words);
        if (!bytes.length) return say(false, 'The file is empty');
        if (file || bytes.length > PIECE) {
          sending[job] = {bytes, host};
          fields.push(int(bytes.length, META.size), int(Math.ceil(bytes.length / PIECE), META.count));
        } else fields.push(text(words, META.text));
        jobs.set(`${host}/${job}`, {job, host, printer, title, state: 'asking', why: '', at: Date.now() / 1000});
        drawJobs();
        say(ctx.sendFields(M, 103, fields), 'Sent: see Jobs below');
        setTimeout(() => {              // nobody took it
          const j = jobs.get(`${host}/${job}`);
          if (j && j.state === 'asking') { j.state = 'failed'; j.why = `the printer agent on ${host} did not answer`; delete sending[job]; drawJobs(); }
        }, 15000);
      };

      const plainInt = msg => { const x = (msg.fields || []).find(t => t.type === 'Int' && !t.meta); return x ? Number(x.value) : 0; };
      ctx.subscribe(M, 104, [], msg => {               // Need: the next pieces
        const job = plainInt(msg), s = sending[job];
        if (!s) return;
        const first = Number(msg.get('Int', META.index)) || 0, n = Number(msg.get('Int', META.count)) || 0;
        const all = Math.ceil(s.bytes.length / PIECE);
        for (let i = first; i < Math.min(all, first + n); i++)
          ctx.sendFields(M, 105, [text(s.host, META.hostname), int(job), int(i, META.index),
            {type_id: T.raw, meta: 0, value: hex(s.bytes.subarray(i * PIECE, (i + 1) * PIECE))}]);
        const j = jobs.get(`${s.host}/${job}`);
        if (j) { j.sent = `${Math.min(all, first + n)} of ${all} pieces`; drawJobs(); }
      });
      ctx.subscribe(M, 106, [], msg => {               // JobState
        const job = plainInt(msg), host = msg.get('Char', META.hostname), key = `${host}/${job}`;
        const j = jobs.get(key) || {job, host, title: '', at: Date.now() / 1000};
        const known = jobs.has(key);
        Object.assign(j, {printer: msg.get('Char', META.printer) || j.printer || '', state: msg.get('Char', META.status) || '', why: msg.get('Char', META.text) || ''});
        if (j.state !== 'receiving') { j.sent = ''; delete sending[job]; }
        jobs.set(key, j); drawJobs();
        if (!known) ask();                             // someone else's: its title
      });
      ctx.subscribe(M, 102, [], msg => {               // PrinterList
        const host = msg.get('Char', META.hostname);
        let doc; try { doc = JSON.parse(msg.get('JSON')); } catch { return; }
        machines[host] = doc;
        for (const j of doc.jobs || []) {
          const old = jobs.get(`${host}/${j.job}`) || {};
          jobs.set(`${host}/${j.job}`, Object.assign(old, j, {host}));
        }
        draw(); drawJobs();
      }).then(ask);
      draw(); drawJobs();
      ctx.generic(el);
    },
  });
})();
