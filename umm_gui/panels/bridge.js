/* The bridge's panel: its two sides, the forwards between them, the routers
   whose messages cross it, and adding or cancelling a forward.  The bridge
   attaches to both routers, as NAME-A and NAME-B: the tab is for the side
   attached to this console's router, so "here" is that side.

   SurveillanceBridge joins two surveillance computers.  Each computer's own
   bridge fetches the other's recordings, so one bridge's forwards are only
   half of it: its tab asks both bridges (both are attached here, 5522 this
   computer's and 5523 the other's) and says what goes each way. */
{
// A side of a bridge, for a reader: its address, or its router's number when
// the address is only what the bridge's own computer calls itself.
const placeOf = (side, otherwise) => {
  if (!side) return otherwise;
  const host = String(side.address || '').replace(/:\d+$/, '');
  if (host && !/^(localhost|127\.|::1|\[::1\])/.test(host)) return side.address.replace(/:5300$/, '');
  return side.router_id ? `the far router (${side.router_id})` : otherwise;
};
const ago = s => s < 90 ? `${Math.round(s)} s ago` : s < 5400 ? `${Math.round(s / 60)} min ago` : `${Math.round(s / 3600)} h ago`;

// SurveillanceBridge's card: which way the recordings go.  Returns what asks again.
const recordingsCard = ctx => {
  const {el, h, esc} = ctx;
  const OURS = 5522, THEIRS = 5523, RECORDER = 5514;
  const card = h(`<div class="cards"><div class="card wide"><h3>Where the recordings go</h3>
    <table class="tbl"><thead><tr><th>Recorded on</th><th>Also kept on</th><th>Copying</th><th>Last sent</th></tr></thead>
    <tbody><tr><td colspan="4" class="hint">Asking both computers…</td></tr></tbody></table>
    <p class="hint" style="margin-top:8px">Each computer fetches the other's recordings as they are made, so each
    row is the work of the bridge on the computer in the second column. Recordings made while the two are not
    connected are not copied afterwards.</p></div></div>`);
  el.appendChild(card);
  const body = card.querySelector('tbody');
  let ours = null, theirs = null, oursAt = 0, theirsAt = 0, since = Date.now();
  const read = msg => { try { return JSON.parse(msg.get('Char') || '{}'); } catch { return null; } };
  const row = (from, to, state, good, last) => h(`<tr><td style="white-space:nowrap">${esc(from)}</td><td style="white-space:nowrap">→ ${esc(to)}</td>
    <td><span class="pill${good ? ' on' : ' warn'}">${esc(good ? 'on' : 'off')}</span>${state ? ` <span class="hint">${esc(state)}</span>` : ''}</td>
    <td>${esc(good ? last : '')}</td></tr>`);
  // what one bridge fetches to its own side A from the other computer, side B
  const fetching = st => {
    const b = (st.sides || {}).B || {};
    const all = (st.forwards || []).filter(f => f.mtype === RECORDER && f.to === 'A');
    const good = !!b.connected && [106, 107, 108].every(n => all.some(f => f.active && (f.subtype === n || f.subtype === 0)));
    const seen = (st.seen_routers || {})[b.router_id];
    return {good, last: seen ? ago(seen.age) : 'nothing in the last minute',
            why: good ? '' : !b.connected ? `not connected${b.error ? `: ${b.error}` : ''}` : 'its forwards were cancelled: restart SurveillanceBridge'};
  };
  const draw = () => {
    const now = Date.now(), a = ours && now - oursAt < 25000, b = theirs && now - theirsAt < 25000;
    if (!a && !b && now - since < 4000) return;
    const far = (ours && placeOf((ours.sides || {}).B, '')) || 'the other computer';
    body.innerHTML = '';
    if (b) { const f = fetching(theirs); body.appendChild(row('This computer', far, f.why, f.good, f.last)); }
    else if (now - since < 4000) body.appendChild(h('<tr><td colspan="4" class="hint">Asking the other computer…</td></tr>'));
    else body.appendChild(row('This computer', far, a && !((ours.sides || {}).B || {}).connected ? 'the other computer is not connected'
      : 'the other computer\'s bridge is not connected here. There, open UMM Surveillance, A second computer, and give this computer\'s address', false, ''));
    if (a) { const f = fetching(ours); body.appendChild(row(far, 'this computer', f.why, f.good, f.last)); }
    else body.appendChild(row(far, 'this computer', 'this computer\'s bridge does not answer', false, ''));
  };
  ctx.subscribe(OURS, 104, [], m => { const s = read(m); if (s) { ours = s; oursAt = Date.now(); draw(); } });
  ctx.subscribe(THEIRS, 104, [], m => { const s = read(m); if (s) { theirs = s; theirsAt = Date.now(); draw(); } });
  const askBoth = () => {
    // the panel asks its own bridge itself; here, the other of the two
    ctx.send(`${ctx.agent.mtype === OURS ? THEIRS : OURS},103`);
    setTimeout(draw, 1500);
  };
  setTimeout(draw, 4200);
  return askBoth;
};

UMM.panel({
  name: 'bridge',
  what: ['Bridge'],
  handles: [101, 103, 108],
  render(ctx) {
    const {el, agent, h, esc} = ctx;
    const M = agent.mtype;
    const here = (agent.name.match(/-([AB])$/) || [])[1] || null;
    const far = here === 'A' ? 'B' : here === 'B' ? 'A' : null;
    const pair = /^SurveillanceBridge/.test(agent.name);
    el.appendChild(h(pair ? `<div><h1>${esc(agent.name)}</h1>
      <p class="sub">Keeps the recordings of two surveillance computers on both of them.</p></div>`
      : `<div><h1>${esc(agent.name)}</h1>
      <p class="sub">Joins this router to another. It forwards only what it is asked to: a forward
      fetches the far router's messages of one mtype (and subtype) to this router, or sends this
      router's to the far one. Copies arrive on channel 7, with the router they came from added last.
      <br><code>mtype ${M}</code>${here ? ` · this router is side ${here}` : ''}</p></div>`));
    const askPair = pair ? recordingsCard(ctx) : () => {};
    const cards = h('<div class="cards"></div>');
    if (pair) {
      const inner = h('<details class="raw"><summary>The bridge itself: its connections, and forwarding other messages</summary></details>');
      inner.appendChild(cards); el.appendChild(inner);
    } else el.appendChild(cards);

    const sides = h(`<div class="card wide"><h3>The two routers</h3>
      <table class="tbl"><thead><tr><th>Side</th><th>Address</th><th>Connected</th><th>Router</th><th>Identity</th></tr></thead>
      <tbody><tr><td colspan="5" class="hint">Asking the bridge…</td></tr></tbody></table>
      <p class="hint keep"></p></div>`);
    cards.appendChild(sides);

    const add = h(`<div class="card"><h3>Forward messages</h3>
      <div class="fr">
        <div class="field"><label for="bm">mtype (number or name)</label><input id="bm" class="mono" placeholder="9300 or Radio"></div>
        <div class="field"><label for="bs">subtype (0 = any)</label><input id="bs" class="mono" value="0" placeholder="0 or AudioChunk"></div>
      </div>
      <div class="fr">
        <div class="field" style="flex:2"><label for="bd">Direction</label>
          <select id="bd"><option value="in">From the far router to this one</option>
          <option value="out">From this router to the far one</option></select></div>
        <div class="field"><label for="bt">For (seconds, empty = until cancelled)</label><input id="bt" class="mono"></div>
      </div>
      <div class="fr">
        <div class="field" style="flex:2"><label for="bc">Arrive on</label>
          <select id="bc"><option value="1">Channel 1: agents there receive them as if sent there</option>
          <option value="7">Channel 7: kept apart, for a relay rule or a watcher on channel 7</option></select></div>
      </div>
      <div class="line"></div>
      <div class="br"><button class="btn p">Forward</button><span class="res"></span></div>
      <p class="hint" style="margin-top:8px">A forward lasts until the bridge stops. To have it every time the
      bridge starts, add the line above to the bridge's <code>[startup.NAME]</code> section in umm.local.conf,
      one message per line, NAME being its <code>[agent.NAME]</code> (as <code>[startup.bridge-pi]</code>).</p></div>`);
    cards.appendChild(add);
    const fwd = (mtype, subtype, out, secs, ch) =>
      `${M},101 Int ${mtype} Int ${subtype}` + (secs ? ` Int ${secs}` : '') + (out ? ' Bool[outgoing] true' : '')
      + (ch && ch !== '7' ? ` Int[channel] ${ch}` : '');
    const v = id => add.querySelector(id).value.trim();
    // names are turned into numbers here: a ForwardRequest carries plain Ints
    const nums = () => {
      const mt = ctx.mtypeNumber(v('#bm'));
      if (mt === null) return {err: `No mtype called "${v('#bm')}"`};
      const st = ctx.subtypeNumber(mt, v('#bs') || '0');
      if (st === null) return {err: `No subtype "${v('#bs')}" of ${v('#bm')}`};
      return {mt, st};
    };
    const line = () => {
      if (!v('#bm')) return '';
      const n = nums();
      return n.err ? '' : fwd(n.mt, n.st, v('#bd') === 'out', v('#bt'), v('#bc'));
    };
    const showLine = () => {
      const n = v('#bm') ? nums() : null;
      add.querySelector('.line').textContent = !v('#bm') ? 'Give the mtype.' : n.err ? n.err
        : `${line()}   (${ctx.typeText(n.mt, n.st)})`;
    };
    add.addEventListener('input', showLine); add.addEventListener('change', showLine); showLine();
    add.querySelector('button').onclick = async () => {
      const res = add.querySelector('.res');
      if (!line()) return ctx.result(res, {ok: false, msg: v('#bm') ? nums().err : 'Give the mtype to forward'});
      ctx.result(res, await ctx.send(line()));
      setTimeout(ask, 400);
    };

    const list = h(`<div class="card wide"><h3>What this bridge forwards</h3>
      <table class="tbl"><thead><tr><th>Messages</th><th>From</th><th>To</th><th>Arrive on</th><th>For</th><th></th></tr></thead>
      <tbody><tr><td colspan="6" class="hint">Asking…</td></tr></tbody></table></div>`);
    cards.insertBefore(list, add);

    const seen = h(`<div class="card wide"><h3>Routers whose messages cross the bridge</h3>
      <table class="tbl"><thead><tr><th>Router</th><th>Through side</th><th>Last message</th></tr></thead>
      <tbody><tr><td colspan="3" class="hint">None yet.</td></tr></tbody></table>
      <div class="br"><button class="btn sm">Ask again</button></div></div>`);
    cards.appendChild(seen);

    const ask = () => { ctx.send(`${M},103`); askPair(); };
    seen.querySelector('button').onclick = ask;
    const pill = (ok, yes, no) => `<span class="pill${ok ? ' on' : ' warn'}">${ok ? yes : no}</span>`;
    ctx.subscribe(M, 104, [], msg => {
      let st = {}; try { st = JSON.parse(msg.get('Char') || '{}'); } catch { return; }
      const sb = sides.querySelector('tbody'); sb.innerHTML = '';
      for (const [label, s] of Object.entries(st.sides || {})) {
        sb.appendChild(h(`<tr><td>${esc(label)}${label === here ? ' (this router)' : ''}</td>
          <td class="mono">${esc(s.address)}</td><td>${pill(s.connected, 'connected', 'not connected')}</td>
          <td class="mono">${esc(s.router_id || '')}</td><td>${esc(s.identity || 'open')}</td></tr>`));
        if (!s.connected && s.error) sb.appendChild(h(`<tr><td></td><td colspan="4" class="hint">Cannot reach it: ${esc(s.error)}</td></tr>`));
      }
      sides.querySelector('.keep').textContent = st.keepalive ? `TCP keepalive: ${st.keepalive} s.` : '';
      const fb = list.querySelector('tbody'); fb.innerHTML = '';
      const fws = st.forwards || [];
      if (!fws.length) fb.innerHTML = '<tr><td colspan="6" class="hint">None: nothing crosses the bridge.</td></tr>';
      for (const f of fws) {
        const out = here ? f.to !== here : false;
        // a side by what a reader knows it as: "this router", or the far one's address
        const where = label => label === here ? 'this router' : placeOf((st.sides || {})[label], `side ${label}`);
        const tr = h(`<tr><td class="mono" title="${esc(f.mtype)},${esc(f.subtype)}">${esc(ctx.typeText(f.mtype, f.subtype))}${f.index == null ? '' : ` <span class="hint">only Int[index] ${esc(f.index)}</span>`}</td>
          <td>${esc(where(f.to === 'A' ? 'B' : 'A'))}</td><td>→ ${esc(where(f.to))}${f.active ? '' : ' <span class="pill warn">waiting</span>'}</td>
          <td>channel ${esc(f.channel == null ? 7 : f.channel)}</td><td>${f.seconds_left == null ? 'until cancelled' : esc(f.seconds_left + ' s more')}</td>
          <td>${f.from === 'request' ? '<button class="btn sm d">Cancel</button>' : '<span class="hint">set in its options</span>'}</td></tr>`);
        const b = tr.querySelector('button');
        if (b) b.onclick = async () => {
          const r = await ctx.send(`${M},108 Int ${f.mtype} Int ${f.subtype}` + (out ? ' Bool[outgoing] true' : '') + (f.index == null ? '' : ` Int[index] ${f.index}`));
          if (!r.ok) ctx.toast(r.msg, true);
          setTimeout(ask, 400);
        };
        fb.appendChild(tr);
      }
      const rb = seen.querySelector('tbody'); rb.innerHTML = '';
      const rs = Object.entries(st.seen_routers || {});
      if (!rs.length) rb.innerHTML = '<tr><td colspan="3" class="hint">None yet: a router appears once its messages cross.</td></tr>';
      for (const [rid, r] of rs) rb.appendChild(h(`<tr><td class="mono">${esc(rid)}</td><td>${esc(r.via || '')}</td><td>${esc(r.age)} s ago</td></tr>`));
    }).then(ask);
    for (const sub of [102, 106, 107]) ctx.subscribe(M, sub, [], () => setTimeout(ask, 300));
    const timer = setInterval(() => { if (document.body.contains(el) && el.querySelector('.cards') === cards) ask(); else clearInterval(timer); }, 10000);

    const more = h('<details class="raw"><summary>Its other messages, and its log</summary></details>');
    el.appendChild(more); ctx.generic(more);
  },
});
}
