/* The relay's panel: the rules in place, adding one as a pattern and a
   template (passed on, or a replacement), and taking one away. */
UMM.panel({
  name: 'relay',
  what: ['Relay'],
  handles: [101, 103, 104, 107],
  render(ctx) {
    const {el, agent, h, esc} = ctx;
    const R = agent.mtype;
    el.appendChild(h(`<div><h1>${esc(agent.name)}</h1>
      <p class="sub">Catches messages and sends them on as other messages. A rule is two messages: what to
      catch (with any tests on its fields), and what to send instead. A rule that <b>passes it on</b> carries the
      caught message's fields over, the second message's fields replacing or adding to them; a rule that
      <b>replaces it</b> sends the second message as written, with only the fields it copies.</p></div>`));
    const cards = h('<div class="cards"></div>'); el.appendChild(cards);

    const add = h(`<div class="card wide"><h3>Add a rule</h3>
      <div class="field"><label for="rp">Catch</label>
        <input id="rp" class="mono" placeholder="5001,101   or with tests: 5400,101 Int[index] 1"></div>
      <div class="field"><label for="rt">Send instead</label>
        <input id="rt" class="mono" placeholder="5100,101   or with values: 5100,101 Int[index] 2"></div>
      <p class="hint" style="margin:-4px 0 8px">Each is <code>mtype,subtype</code>, as numbers or names (<code>Pump,PumpCommand</code>), with the channel as a third number if it
      is not 1: <code>5001,102,7</code> catches 5001,102 on channel 7 (where a bridge puts what it brings in). In Catch,
      subtype 0 is any subtype and channel 0 any channel; in Send instead, subtype 0 keeps the one that arrived.</p>
      <div class="field"><label for="rk">Kind</label>
        <select id="rk"><option value="101">Pass it on: its fields, with these values set (RelayRequest)</option>
        <option value="107">Replace it: send only this message (RelayReplace)</option></select></div>
      <p class="hint kindhint" style="margin:-4px 0 8px;display:none">In a replacement, <code>Char[1002] copy</code> copies the caught
      message's field, <code>Char[text] &lt;- Char[1002]</code> copies one field into another, and <code>{Char[1002]}</code> in a text
      puts that field's value in it: <code>24,101 Char[text] "White played {Char[1002]}"</code>.</p>
      <div class="field"><label for="rs">For how long (seconds, empty = until cancelled)</label>
        <input id="rs" class="mono" style="max-width:12em"></div>
      <div class="line"></div>
      <div class="br"><button class="btn p">Add</button><span class="res"></span>
      <span class="hint">To add a rule from 21:00 until 23:00, use the timer's From … until ….</span></div></div>`);
    cards.appendChild(add);
    const line = () => {
      const p = add.querySelector('#rp').value.trim(), t = add.querySelector('#rt').value.trim();
      const secs = add.querySelector('#rs').value.trim();
      const kind = add.querySelector('#rk').value;
      return p && t ? `${R},${kind} Msg{${p}} Msg{${t}}` + (secs ? ` Int ${secs}` : '') : '';
    };
    const shown = () => {
      add.querySelector('.line').textContent = line() || 'Write both messages.';
      add.querySelector('.kindhint').style.display = add.querySelector('#rk').value === '107' ? '' : 'none';
    };
    add.addEventListener('input', shown);
    add.addEventListener('change', shown);
    add.querySelector('.line').textContent = 'Write both messages.';
    add.querySelector('button').onclick = async () => {
      const l = line(), res = add.querySelector('.res');
      if (!l) return ctx.result(res, {ok: false, msg: 'Write both messages'});
      ctx.result(res, await ctx.send(l));
      setTimeout(ask, 400);
    };

    const list = h(`<div class="card wide"><h3>Rules in place</h3>
      <table class="tbl"><thead><tr><th>Ref</th><th>Catch</th><th></th><th>Send as</th><th>Left</th><th></th></tr></thead>
      <tbody><tr><td colspan="6" class="hint">Asking the relay…</td></tr></tbody></table>
      <div class="br"><button class="btn sm">Ask again</button></div></div>`);
    cards.appendChild(list);
    const body = list.querySelector('tbody');
    const ask = () => ctx.send(`${R},104`);
    list.querySelector('.br button').onclick = ask;
    const head = (ch, mt, st) => ctx.typeText(mt, st, ch);
    ctx.subscribe(R, 105, [], msg => {
      let doc = {}; try { doc = JSON.parse(msg.get('Char') || '{}'); } catch {}
      const relays = doc.relays || [];
      body.innerHTML = relays.length ? '' : '<tr><td colspan="6" class="hint">No rules.</td></tr>';
      for (const r of relays) {
        const tr = h(`<tr><td class="mono">${esc(r.ref)}</td>
          <td class="mono">${esc(head(r.channel, r.mtype, r.subtype))} ${esc(r.tests || '')}</td>
          <td><span class="pill${r.replace ? ' on' : ''}" title="${r.replace ? 'sends only the message written, with the fields it copies' : 'passes the caught fields on'}">${r.replace ? 'replace' : 'pass on'}</span></td>
          <td class="mono">${esc(head(r.to_channel, r.to_mtype, r.to_subtype))} ${esc(r.values || '')}</td>
          <td>${r.seconds_left == null ? '' : esc(r.seconds_left + ' s')}</td>
          <td><button class="btn sm d">Cancel</button></td></tr>`);
        tr.querySelector('button').onclick = async () => {
          const res = await ctx.send(`${R},103 Int ${r.ref}`);
          if (!res.ok) ctx.toast(res.msg, true);
          setTimeout(ask, 300);
        };
        body.appendChild(tr);
      }
    }).then(ask);
    // a refusal stays beside Add, where the rule was sent from, as well as a toast
    ctx.subscribe(R, 106, [], msg => {
      const why = 'Refused: ' + (msg.get('Char') || '');
      ctx.result(add.querySelector('.res'), {ok: false, msg: why});
      ctx.toast(why, true);
    });
    ctx.subscribe(R, 102, [], () => setTimeout(ask, 200));

    const more = h('<details class="raw"><summary>Its other messages, and its log</summary></details>');
    el.appendChild(more); ctx.generic(more);
  },
});
