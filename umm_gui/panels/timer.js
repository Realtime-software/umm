/* The timer's panel: send messages later, repeat them, run a sequence, and
   switch a rule or a forward on from one time until another. */
UMM.panel({
  name: 'timer',
  what: ['Timer'],
  handles: [101, 102],
  render(ctx) {
    const {el, agent, h, esc} = ctx;
    const T = agent.mtype, NAME = 28;        // Char[name]
    el.appendChild(h(`<div><h1>${esc(agent.name)}</h1>
      <p class="sub">Sends messages later: once, again and again, as a sequence, or every day at the same
      time. Times are seconds from now, or a time on this computer's clock such as <code>21:00</code>,
      <code>tomorrow 21:00</code> or <code>2026-12-01 21:00</code>.</p></div>`));
    const cards = h('<div class="cards"></div>'); el.appendChild(cards);

    // ── send later ──────────────────────────────────────────────────────────
    const later = h(`<div class="card wide"><h3>Send later</h3>
      <p class="d">One message, or several in turn (a sequence), each followed by the wait before the next.</p>
      <div class="msgs"></div>
      <div class="br"><button class="btn sm add">Add another message</button></div>
      <div class="fr" style="margin-top:8px">
        <div class="field"><label for="tw">When</label>
          <select id="tw"><option value="in">In some seconds</option><option value="at">At a time</option></select></div>
        <div class="field"><label for="twv">Seconds, or time</label><input id="twv" class="mono" value="5"></div>
        <div class="field"><label for="tr">Repeat</label>
          <select id="tr"><option value="once">Once</option><option value="secs">Every so many seconds</option>
          <option value="days">Every day, or every few days</option></select></div>
        <div class="field rv" hidden><label for="trv">Every</label><input id="trv" class="mono" value="1"></div>
        <div class="field rc" hidden><label for="trc">Times (0 = until cancelled)</label><input id="trc" class="mono" value="0"></div>
        <div class="field"><label for="tn">Name (optional)</label><input id="tn" placeholder="home/lights-off"
          title="One timer to a name: a new request with the same name replaces the one running, and any agent can cancel it by name"></div>
      </div>
      <div class="line"></div>
      <div class="br"><button class="btn p go">Send to the timer</button><span class="res"></span></div></div>`);
    cards.appendChild(later);
    const msgs = later.querySelector('.msgs');
    const addRow = (text = '') => {
      const n = msgs.children.length + 1;
      const row = h(`<div class="fr"><div class="field" style="flex:4"><label>Message ${n}</label>
        <input class="mono m" placeholder="mtype,subtype fields - such as Switch,101 Int[index] 0 Bool true" value="${esc(text)}"></div>
        <div class="field gap"><label>Then wait (seconds)</label><input class="mono g" value="1"></div></div>`);
      msgs.appendChild(row); update();
    };
    const when = later.querySelector('#tw'), whenV = later.querySelector('#twv');
    const rep = later.querySelector('#tr'), repV = later.querySelector('#trv'), repC = later.querySelector('#trc');
    when.onchange = () => { whenV.value = when.value === 'at' ? '21:00' : '5'; update(); };
    rep.onchange = () => {
      later.querySelector('.rv').hidden = rep.value === 'once';
      later.querySelector('.rc').hidden = rep.value === 'once';
      later.querySelector('.rv label').textContent = rep.value === 'days' ? 'Every … days' : 'Every … seconds';
      repV.value = rep.value === 'days' ? '1' : '60';
      if (rep.value === 'days' && when.value === 'in') { when.value = 'at'; whenV.value = '21:00'; }
      update();
    };
    const quoted = v => '"' + v.replace(/"/g, '') + '"';
    const q = v => /\s/.test(v.trim()) ? `"${v.trim()}"` : v.trim();
    function build() {
      const rows = [...msgs.children].map(r => ({m: r.querySelector('.m').value.trim(), g: r.querySelector('.g').value.trim()}));
      if (rows.some(r => !r.m)) return {err: 'Write each message, or remove the empty one'};
      const seq = rows.length > 1;
      if (seq && rep.value === 'days') return {err: 'Every day repeats one message: remove the others, or repeat every so many seconds'};
      const parts = [`${T},101`], name = later.querySelector('#tn').value.trim();
      if (name) parts.push(`Char[name] ${quoted(name)}`);
      parts.push(`UTime[start] ${q(whenV.value)}`);
      if (rep.value === 'once') parts.push('Int 1');
      else if (rep.value === 'secs') { if (!seq) parts.push(`UTime ${repV.value.trim()}`); parts.push(`Int ${repC.value.trim() || 0}`); }
      else parts.push(`Int[days] ${repV.value.trim() || 1}`, `Int ${repC.value.trim() || 0}`);
      rows.forEach((r, i) => {
        parts.push(`Msg{${r.m}}`);
        if (seq && (i < rows.length - 1 || rep.value !== 'once')) parts.push(`UTime ${r.g || 1}`);
      });
      return {line: parts.join(' ')};
    }
    function update() {
      const seq = msgs.children.length > 1;
      [...msgs.children].forEach((r, i) => {
        r.querySelector('.gap').hidden = !seq || (i === msgs.children.length - 1 && rep.value === 'once');
      });
      const b = build();
      later.querySelector('.line').textContent = b.err || b.line;
    }
    later.addEventListener('input', update);
    later.querySelector('.add').onclick = () => addRow();
    addRow('');
    const sentLines = [];
    later.querySelector('.go').onclick = async () => {
      const b = build(), res = later.querySelector('.res');
      if (b.err) return ctx.result(res, {ok: false, msg: b.err});
      sentLines.push(b.line);
      ctx.result(res, await ctx.send(b.line));
    };

    // ── from ... until ... ──────────────────────────────────────────────────
    const span = h(`<div class="card wide"><h3>From … until …</h3>
      <p class="d">Sends one message at the start time and another at the end: a relay rule or a bridge forward
      switched on from 21:00 until 23:00, say. For a rule, the end message is filled in for you.</p>
      <div class="field"><label for="ss">At the start, send</label>
        <input id="ss" class="mono" placeholder="Relay,RelayRequest Msg{5001,101} Msg{5100,101}"></div>
      <div class="field"><label for="se">At the end, send</label>
        <input id="se" class="mono" placeholder="Relay,RelayCancel Msg{5001,101} Msg{5100,101}"></div>
      <div class="fr">
        <div class="field"><label for="sf">From</label><input id="sf" class="mono" value="21:00"></div>
        <div class="field"><label for="su">Until</label><input id="su" class="mono" value="23:00"></div>
        <div class="field"><label for="sd">Repeat</label>
          <select id="sd"><option value="0">Just once</option><option value="1">Every day</option></select></div>
      </div>
      <div class="line"></div>
      <div class="br"><button class="btn p go">Send to the timer</button><span class="res"></span></div></div>`);
    cards.appendChild(span);
    const ss = span.querySelector('#ss'), se = span.querySelector('#se');
    let endTouched = false;
    se.oninput = () => { endTouched = !!se.value; };
    const pair = s => s.replace(/\bRelayRequest\b/, 'RelayCancel').replace(/^\s*21\s*,\s*101\b/, '21,103')
                      .replace(/\bForwardRequest\b/, 'ForwardCancel');
    function spanLines() {
      const start = ss.value.trim(), end = se.value.trim();
      if (!start || !end) return {err: 'Write the message for the start and the one for the end'};
      const days = span.querySelector('#sd').value === '1';
      const one = (at, m) => `${T},101 UTime[start] ${q(at)} ` + (days ? 'Int[days] 1 Int 0' : 'Int 1') + ` Msg{${m}}`;
      return {lines: [one(span.querySelector('#sf').value, start), one(span.querySelector('#su').value, end)]};
    }
    function spanUpdate() {
      if (!endTouched) se.value = ss.value.trim() ? pair(ss.value) : '';
      const b = spanLines();
      span.querySelector('.line').textContent = b.err || b.lines.join('\n');
    }
    span.addEventListener('input', spanUpdate);
    span.querySelector('#sd').onchange = spanUpdate;
    spanUpdate();
    span.querySelector('.go').onclick = async () => {
      const b = spanLines(), res = span.querySelector('.res');
      if (b.err) return ctx.result(res, {ok: false, msg: b.err});
      for (const line of b.lines) {
        sentLines.push(line);
        const r = await ctx.send(line);
        if (!r.ok) return ctx.result(res, r);
      }
      ctx.result(res, {ok: true, msg: 'both sent'});
    };

    // ── the timers set from this page ───────────────────────────────────────
    const mine = h(`<div class="card wide"><h3>Timers set from this page</h3>
      <table class="tbl"><thead><tr><th>Ref</th><th>Name</th><th>Request</th><th></th></tr></thead><tbody>
      <tr class="none"><td colspan="4" class="hint">None yet. The timer answers each request with a reference, which cancels it.</td></tr>
      </tbody></table></div>`);
    cards.appendChild(mine);
    const body = mine.querySelector('tbody');
    ctx.subscribe(T, 103, [], msg => {
      const ref = msg.get('Int');
      if (ref === undefined) return;          // a cancel's confirmation: text, no reference
      const line = sentLines.shift() || '(set elsewhere)';
      const name = msg.get('Char', NAME) || '';
      if (name) [...body.rows].filter(r => r.dataset.name === name).forEach(r => r.remove());   // replaced
      const none = body.querySelector('.none'); if (none) none.remove();
      const tr = h(`<tr><td class="mono">${esc(ref)}</td><td>${esc(name)}</td><td class="mono">${esc(line)}</td>
        <td><button class="btn sm d">Cancel</button></td></tr>`);
      tr.dataset.name = name;
      tr.querySelector('button').onclick = async () => {
        const r = await ctx.send(`${T},102 Int ${ref}`);
        if (r.ok) tr.remove(); else ctx.toast(r.msg, true);
      };
      body.appendChild(tr);
    });
    ctx.subscribe(T, 104, [], msg => { sentLines.shift(); ctx.toast('Timer: ' + (msg.get('Char') || 'refused'), true); });

    const more = h('<details class="raw"><summary>Its other messages, and its log</summary></details>');
    el.appendChild(more); ctx.generic(more);
  },
});
