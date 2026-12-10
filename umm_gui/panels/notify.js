/* umm_notify's panel: who can be notified and how, a test notification,
   and every delivery as it happens.  Recipients and their addresses are in
   the agent's settings file, not set from here: the page shows names and
   ways, never addresses. */
UMM.panel({
  name: 'notify',
  what: ['Notify'],
  handles: [101, 103],
  render(ctx) {
    const {el, agent, h, esc} = ctx;
    const N = agent.mtype;
    el.appendChild(h(`<div><h1>${esc(agent.name)}</h1>
      <p class="sub">Sends messages on to people: email, phone notifications (ntfy), texts and calls (Twilio).
      Who can be notified, and how, is in its settings file (notify.local.conf) on its own machine: a message
      can reach only the names there, each at most a set number of times an hour.<br><code>mtype ${N}</code></p></div>`));
    const cards = h('<div class="cards"></div>'); el.appendChild(cards);

    const who = h(`<div class="card wide"><h3>Who can be notified</h3>
      <table class="tbl"><thead><tr><th>Name</th><th>Usually by</th><th>Can also be</th><th>This hour</th></tr></thead>
      <tbody><tr><td colspan="4" class="hint">Asking…</td></tr></tbody></table>
      <p class="hint services"></p><p class="hint problems" style="color:var(--warn)"></p>
      <div class="br"><button class="btn sm">Ask again</button></div></div>`);
    cards.appendChild(who);

    const test = h(`<div class="card wide"><h3>Send a notification</h3>
      <div class="fr">
        <div class="field"><label for="nt">To</label><select id="nt"></select></div>
        <div class="field"><label for="nv">By</label><select id="nv"><option value="">their usual way</option>
          <option>email</option><option>ntfy</option><option>sms</option><option>call</option></select></div>
      </div>
      <div class="field"><label for="ns">Subject</label><input id="ns" value="Test from UMM"></div>
      <div class="field"><label for="nx">Text</label><textarea id="nx" rows="2">This is a test notification from UMM.</textarea></div>
      <div class="br"><button class="btn p">Send</button><span class="res"></span></div>
      <p class="hint" style="margin-top:8px">To have something send one by itself, add a relay rule, such as
      <code>Relay,RelayRequest Msg{Clip,ClipMatch} Msg{Notify,Notify Char[to] "me"}</code>: the message's own fields become the text.</p></div>`);
    cards.appendChild(test);
    const q = v => '"' + String(v).replace(/"/g, "'") + '"';
    test.querySelector('button').onclick = async () => {
      const v = id => test.querySelector(id).value.trim();
      const res = test.querySelector('.res');
      if (!v('#nt')) return ctx.result(res, {ok: false, msg: 'Nobody can be notified yet: add a recipient to the settings file'});
      let line = `${N},101 Char[to] ${q(v('#nt'))} Char[subject] ${q(v('#ns') || 'UMM')}`;
      if (v('#nx')) line += ` Char[text] ${q(v('#nx'))}`;
      if (v('#nv')) line += ` Char[via] ${q(v('#nv'))}`;
      ctx.result(res, await ctx.send(line));
    };

    const log = h(`<div class="card wide"><h3>Deliveries</h3>
      <table class="tbl"><thead><tr><th>Time</th><th>To</th><th>By</th><th></th><th>What happened</th></tr></thead>
      <tbody><tr class="none"><td colspan="5" class="hint">Each delivery appears here as it happens.</td></tr></tbody></table></div>`);
    cards.appendChild(log);
    const logBody = log.querySelector('tbody');
    const row = (time, to, via, sent, what) => {
      const none = logBody.querySelector('.none'); if (none) none.remove();
      logBody.insertBefore(h(`<tr><td class="mono">${esc(time)}</td><td>${esc(to)}</td><td>${esc(via)}</td>
        <td><span class="pill${sent ? ' on' : ' warn'}">${sent ? 'sent' : 'not sent'}</span></td><td>${esc(what)}</td></tr>`), logBody.firstChild);
    };

    const ask = () => ctx.send(`${N},103`);
    who.querySelector('button').onclick = ask;
    let first = true;
    ctx.subscribe(N, 104, [], msg => {
      let st = {}; try { st = JSON.parse(msg.get('JSON') || '{}'); } catch { return; }
      const rs = Object.entries(st.recipients || {});
      const body = who.querySelector('tbody');
      body.innerHTML = rs.length ? '' : `<tr><td colspan="4" class="hint">Nobody yet. Add a section like this for each person to
        ${esc(st.settings || 'the settings file')} (Notify's own file, not umm.local.conf: on the UMM Manager's
        Files page choose notify.local.conf), then restart Notify:
        <pre class="mono" style="margin:6px 0">[recipient.me]
email    = you@example.com
ntfy     = umm-me-a-long-hard-to-guess-topic
# phone  = +447700900123
via      = email, ntfy
per_hour = 10</pre>
        The name after "recipient." is who a Notify message is sent to (here, "me"). Give an email address, an
        <a href="https://ntfy.sh" target="_blank" rel="noopener">ntfy</a> topic (the one the phone app subscribes to),
        a phone number for texts and calls, or any of these. "via" says which are used unless a message asks for
        another; per_hour is the most that person gets in an hour.
        Each way needs its service set up too, in the same file: an [email], [ntfy] or [twilio] section.
        notify.conf.example in the UMM folder has them all, with notes, and the UMM Manager Guide, section 4.4,
        explains each step by step (for email, use an app password, not your normal one).</td></tr>`;
      for (const [name, r] of rs) {
        body.appendChild(h(`<tr><td><b>${esc(name)}</b></td><td>${esc((r.via || []).join(', ') || '-')}</td>
          <td>${esc((r.can || []).filter(c => !(r.via || []).includes(c)).join(', ') || '-')}</td>
          <td class="mono">${esc(r.this_hour)} of ${esc(r.per_hour)}</td></tr>`));
      }
      const sv = st.services || {};
      who.querySelector('.services').textContent = 'Services set up: ' +
        (['email', 'ntfy', 'sms', 'call'].filter(c => sv[c]).join(', ') || 'none') + '. Settings: ' + (st.settings || '');
      who.querySelector('.problems').textContent = (st.problems || []).join(' ');
      const sel = test.querySelector('#nt'), keep = sel.value;
      sel.innerHTML = rs.map(([n]) => `<option>${esc(n)}</option>`).join('');
      if (keep) sel.value = keep;
      if (first) { (st.recent || []).forEach(x => row(x.time, x.to, x.via, x.sent, x.what)); first = false; }
    }).then(ask);
    ctx.subscribe(N, 102, [], msg => {
      row(msg.ts, msg.get('Char', 9) || '', msg.get('Char', 12) || '', String(msg.get('Bool')) === 'true', msg.get('Char', 11) || '');
      setTimeout(ask, 300);
    });

    const more = h('<details class="raw"><summary>Its other messages, and its log</summary></details>');
    el.appendChild(more); ctx.generic(more);
  },
});
