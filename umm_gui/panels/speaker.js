/* umm_speaker's panel: say something now, at a pace and in a voice; play
   a sound file; the defaults for every Say; what is being said and what was
   said or played. */
UMM.panel({
  name: 'speaker',
  what: ['Speaker'],
  handles: [101, 102, 103, 104, 105, 106, 107, 108],
  render(ctx) {
    const {el, agent, h, esc} = ctx;
    const N = agent.mtype;
    el.appendChild(h(`<div><h1>${esc(agent.name)}</h1>
      <p class="sub">Says text aloud, and plays sound files, on the speaker of the machine it runs on, one at a time.
      Other agents can make it speak too: a timer, a relay rule, the camera alarm or a program in U. This, sent to the timer, speaks every morning:
      <code>Timer,Request UTime[start] 07:00 Int[days] 1 Msg{${N},101 Char[text] "Good morning"}</code><br><code>mtype ${N}</code>
      <span class="hint eng"></span></p></div>`));
    const cards = h('<div class="cards"></div>'); el.appendChild(cards);
    const q = v => '"' + String(v).replace(/"/g, "'") + '"';
    let st = {};

    const voiceSel = (id, first) => `<select id="${id}"><option value="">${first}</option></select>`;
    const say = h(`<div class="card wide"><h3>Say</h3>
      <div class="field"><label for="sx">Text</label><textarea id="sx" rows="2">Hello from UMM</textarea></div>
      <div class="fr">
        <div class="field"><label for="sr">Pace (words a minute)</label><input id="sr" type="number" placeholder="the default" min="80" max="450" step="10"></div>
        <div class="field"><label for="sv">Voice</label>${voiceSel('sv', 'the default')}</div>
      </div>
      <div class="br"><button class="btn p say">Say</button><button class="btn stop">Stop</button><span class="res"></span></div>
      <p class="hint now"></p></div>`);
    cards.appendChild(say);
    const v = (card, id) => card.querySelector(id).value.trim();
    say.querySelector('.say').onclick = async () => {
      const res = say.querySelector('.res');
      if (!v(say, '#sx')) return ctx.result(res, {ok: false, msg: 'Nothing to say'});
      let line = `${N},101 Char[text] ${q(v(say, '#sx'))}`;
      if (v(say, '#sr')) line += ` Int[rate] ${parseInt(v(say, '#sr'), 10)}`;
      if (v(say, '#sv')) line += ` Char[voice] ${q(v(say, '#sv'))}`;
      ctx.result(res, await ctx.send(line));
      setTimeout(ask, 300);
    };
    say.querySelector('.stop').onclick = async () =>
      ctx.result(say.querySelector('.res'), await ctx.send(`${N},103`));

    const play = h(`<div class="card"><h3>Play a sound file</h3>
      <div class="field"><label for="pf">File</label><input id="pf" list="pfl" placeholder="alarm.wav, or a full path">
        <datalist id="pfl"></datalist></div>
      <div class="field"><label for="pc">Times</label><input id="pc" type="number" value="1" min="1" max="20"></div>
      <div class="br"><button class="btn p">Play</button><span class="res"></span></div>
      <p class="hint where"></p></div>`);
    cards.appendChild(play);
    play.querySelector('button').onclick = async () => {
      const res = play.querySelector('.res');
      if (!v(play, '#pf')) return ctx.result(res, {ok: false, msg: 'Choose a file'});
      ctx.result(res, await ctx.send(`${N},108 Char[filename] ${q(v(play, '#pf'))} Int[count] ${parseInt(v(play, '#pc') || '1', 10)}`));
      setTimeout(ask, 300);
    };

    const set = h(`<div class="card"><h3>Defaults</h3>
      <p class="hint">For a Say that gives no pace or voice. They last until the speaker restarts:
      to keep them, put <code>Speaker,Settings Int[rate] 160 Char[voice] "Daniel"</code> in a
      <code>[startup.speaker]</code> of umm.local.conf.</p>
      <div class="field"><label for="dr">Pace (words a minute)</label><input id="dr" type="number" placeholder="the speech program's own" min="80" max="450" step="10"></div>
      <div class="field"><label for="dv">Voice</label>${voiceSel('dv', "the speech program's own")}</div>
      <div class="br"><button class="btn">Set</button><span class="res"></span></div></div>`);
    cards.appendChild(set);
    set.querySelector('button').onclick = async () => {
      const line = `${N},106 Int[rate] ${parseInt(v(set, '#dr') || '0', 10)} Char[voice] ${q(v(set, '#dv'))}`;
      ctx.result(set.querySelector('.res'), await ctx.send(line));
    };

    const log = h(`<div class="card wide"><h3>Said</h3>
      <table class="tbl"><thead><tr><th>Time</th><th></th><th>What</th></tr></thead>
      <tbody><tr class="none"><td colspan="3" class="hint">Each Say appears here once it is said.</td></tr></tbody></table></div>`);
    cards.appendChild(log);
    const logBody = log.querySelector('tbody');
    const row = (time, ok, what) => {
      const none = logBody.querySelector('.none'); if (none) none.remove();
      logBody.insertBefore(h(`<tr><td class="mono">${esc(time)}</td>
        <td><span class="pill${ok ? ' on' : ' warn'}">${ok ? 'said' : 'not said'}</span></td><td>${esc(what)}</td></tr>`), logBody.firstChild);
      while (logBody.children.length > 30) logBody.lastChild.remove();
    };
    const hhmmss = t => new Date(t * 1000).toTimeString().slice(0, 8);

    const fill = (sel, keep) => {
      const opts = (st.voices || []).slice().sort((a, b) => (a.lang || '').localeCompare(b.lang || '') || a.name.localeCompare(b.name));
      sel.length = 1;
      for (const o of opts) sel.add(new Option(`${o.name} (${o.lang})`, o.id));
      sel.value = keep || '';
    };
    const ask = () => ctx.send(`${N},104`);
    let first = true;
    ctx.subscribe(N, 105, [], msg => {
      try { st = JSON.parse(msg.get('JSON') || '{}'); } catch { return; }
      el.querySelector('.eng').textContent = st.engine
        ? ` · speaking with ${st.engine}, ${(st.voices || []).length} voices`
        : ' · no speech program on its machine: install espeak-ng (sudo apt install espeak-ng)';
      play.querySelector('#pfl').innerHTML = (st.files || []).map(f => `<option value="${esc(f)}">`).join('');
      play.querySelector('.where').innerHTML = st.player
        ? `Files in <code>${esc(st.sounds || 'sounds/')}</code> by name (${(st.files || []).length} there), others by their full path. Played with ${esc(st.player)}.`
        : 'No sound player on its machine: install one (sudo apt install alsa-utils ffmpeg).';
      fill(say.querySelector('#sv'), say.querySelector('#sv').value);
      fill(set.querySelector('#dv'), st.voice || '');
      set.querySelector('#dr').value = st.rate || '';
      say.querySelector('.now').textContent = st.speaking
        ? `Saying: ${st.speaking}${st.waiting ? ` (${st.waiting} waiting)` : ''}` : '';
      if (first) {
        (st.recent || []).slice().reverse().forEach(x => row(hhmmss(x.time), x.ok, x.ok ? x.text : `${x.text}: ${x.why}`));
        first = false;
      }
    }).then(ask);
    ctx.subscribe(N, 102, [], msg => {
      row(msg.ts, String(msg.get('Bool')) === 'true', msg.get('Char') || '');
      setTimeout(ask, 200);
    });
    ctx.subscribe(N, 107, [], msg => {
      ctx.result(set.querySelector('.res'), {ok: String(msg.get('Bool')) === 'true', msg: msg.get('Char') || ''});
    });

    const more = h('<details class="raw"><summary>Its other messages, and its log</summary></details>');
    el.appendChild(more); ctx.generic(more);
  },
});
