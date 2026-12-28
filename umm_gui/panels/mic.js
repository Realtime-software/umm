/* The microphone agent (media/radio/mic.py): its level against the trigger,
   Wait / Record / Finish / Stop, its settings, a schedule (two timer messages),
   and the recordings it makes while the tab is open.  Fields are named by the
   meta words in media/radio/radio.conf. */
(() => {
  const num = (value, otherwise) => value == null ? otherwise : value;
  const META = {index: 4, state: 1112, trigger: 1115, mode: 1116, length: 1117, threshold: 1118,
                countdown: 1119, pre: 1120, trim: 1121, retrigger: 1122, every: 1123,
                device: 1124, level: 1125, run: 1126, number: 1127, cause: 1128, why: 1129,
                duration: 1101};
  const LENGTHS = [[10, '10 s'], [30, '30 s'], [60, '1 min'], [300, '5 min'], [900, '15 min'],
                   [1800, '30 min'], [3600, '1 hour'], [0, '∞ until stopped']];

  UMM.panel({
    name: 'mic', what: ['Mic'], handles: [101, 102, 103, 104, 105, 106, 108],
    render(ctx) {
      const {el, h, esc, agent} = ctx;
      const M = agent.mtype;
      el.appendChild(h(`<div><h1>${esc(agent.name)}</h1>
        <p class="sub">${esc(ctx.cap ? ctx.cap.description : 'Microphone')}<br><code>mtype ${M}</code></p></div>`));
      const cards = h('<div class="cards"></div>'); el.appendChild(cards);
      let settings = {}, state = 'off';

      // ── level and controls ────────────────────────────────────────────────
      const run = h(`<div class="card wide"><h3>Listening <span class="pill st">asking…</span></h3>
        <p class="d">The level of what the microphone hears, 0 for silence to 100 for the loudest it takes. The bar
        is red below the trigger level and green at or above it; the line marks the trigger, the dashed one the threshold.
        The microphone is open only while it waits, records or shows its level.</p>
        <div class="meter" style="position:relative;height:20px;border-radius:6px;background:var(--surface2);overflow:hidden;margin:4px 0 2px">
          <div class="fill" style="position:absolute;left:0;top:0;bottom:0;width:0;background:var(--danger);transition:width .25s"></div>
          <div class="trig" style="position:absolute;top:0;bottom:0;width:2px;background:var(--text)"></div>
          <div class="thr" style="position:absolute;top:0;bottom:0;width:0;border-left:2px dashed var(--text2)"></div>
        </div>
        <div style="display:flex;justify-content:space-between;font:11px var(--mono);color:var(--text3)"><span>0</span>
          <span class="lv">level –</span><span>100</span></div>
        <div class="br" style="margin-top:8px">
          <button class="btn p wait">Wait for trigger</button><button class="btn rec">Record now</button>
          <button class="btn fin">Finish</button><button class="btn d stop">Stop</button>
          <button class="btn sm mon">Show the level for a minute</button><span class="res"></span></div>
        <p class="hint note"></p></div>`);
      cards.appendChild(run);
      const res = run.querySelector('.res'), pill = run.querySelector('.st');
      const pct = v => Math.max(0, Math.min(100, Number(v) || 0)) + '%';
      function marks() {
        run.querySelector('.trig').style.left = pct(settings.trigger);
        const thr = run.querySelector('.thr');
        thr.style.display = settings.mode === 'threshold' ? '' : 'none';
        thr.style.left = pct(num(settings.threshold, settings.trigger));
      }
      function level(v) {
        run.querySelector('.fill').style.width = pct(v);
        run.querySelector('.fill').style.background = Number(v) >= Number(settings.trigger) ? 'var(--accent)' : 'var(--danger)';
        run.querySelector('.lv').textContent = `level ${v}`;
      }
      const go = async line => ctx.result(res, await ctx.send(line));
      run.querySelector('.wait').onclick = () => go(`${M},101`);
      run.querySelector('.rec').onclick = () => go(`${M},102`);
      run.querySelector('.fin').onclick = () => go(`${M},104`);
      run.querySelector('.stop').onclick = () => go(`${M},103`);
      run.querySelector('.mon').onclick = () => go(`${M},108 Int[${1130}] 60`);

      // ── settings ──────────────────────────────────────────────────────────
      const set = h(`<div class="card wide"><h3>Settings</h3>
        <p class="d">Set the trigger a little above the level of the background noise, where and when it will listen.
        Timer records a fixed length each time; Threshold keeps recording while the sound stays above the threshold level,
        and stops after the countdown of quiet.</p>
        <div class="fr">
          <div class="field"><label for="mt">Trigger level</label><input id="mt" class="mono" type="number" min="0" max="100"></div>
          <div class="field"><label for="mm">Mode</label><select id="mm"><option value="timer">Timer</option><option value="threshold">Threshold</option></select></div>
          <div class="field tm"><label for="ml">Recording length</label><select id="ml">${LENGTHS.map(([v, t]) => `<option value="${v}">${t}</option>`).join('')}</select></div>
          <div class="field th"><label for="mh">Threshold level</label><input id="mh" class="mono" type="number" min="0" max="100"></div>
          <div class="field th"><label for="mc">Countdown (s)</label><input id="mc" class="mono" type="number" min="1" max="60"></div>
        </div>
        <div class="fr">
          <div class="field"><label for="mp">Pre-record</label><select id="mp">${[0, 1, 2, 5, 10].map(v => `<option value="${v}">${v ? v + ' s' : 'Off'}</option>`).join('')}</select></div>
          <div class="field"><label for="mr">Trim after last sound (s, 0 off)</label><input id="mr" class="mono" type="number" min="0"></div>
          <div class="field"><label for="mg">Re-trigger after recording</label><select id="mg"><option value="false">Off</option><option value="true">On</option></select></div>
          <div class="field"><label for="md">Microphone</label><input id="md" class="mono" placeholder="default"></div>
          <div class="field"><label for="ms">Station</label><input id="ms" class="mono" type="number"></div>
        </div>
        <div class="br"><button class="btn p save">Change the settings</button><span class="res"></span></div>
        <div class="line keep" style="white-space:pre-wrap"></div>
        <p class="hint">The settings last until the agent restarts. To keep them, put the lines above in umm.local.conf:
        they replace the ones in umm.conf.</p></div>`);
      cards.appendChild(set);
      const f = id => set.querySelector(id);
      const q = v => '"' + String(v).replace(/"/g, '%22') + '"';
      function fill() {
        f('#mt').value = num(settings.trigger, ''); f('#mm').value = settings.mode || 'timer';
        f('#ml').value = String(num(settings.length, 30)); f('#mh').value = num(settings.threshold, num(settings.trigger, ''));
        f('#mc').value = num(settings.countdown, 5); f('#mp').value = String(num(settings.pre, 2));
        f('#mr').value = num(settings.trim, 0); f('#mg').value = String(!!settings.retrigger);
        f('#md').value = settings.device || 'default'; f('#ms').value = num(settings.station, 100);
        modeShow(); keepLine();
      }
      function modeShow() {
        const thr = f('#mm').value === 'threshold';
        set.querySelectorAll('.th').forEach(x => x.style.display = thr ? '' : 'none');
        set.querySelector('.tm').style.display = thr ? 'none' : '';
      }
      function line() {
        const v = id => f(id).value.trim();
        const thr = v('#mm') === 'threshold';
        let s = `Mic,Settings Int[trigger] ${v('#mt')} Char[mode] "${v('#mm')}"`;
        s += thr ? ` Int[threshold] ${v('#mh')} Int[countdown] ${v('#mc')}` : ` Int[length] ${v('#ml')}`;
        s += ` Int[pre] ${v('#mp')} Int[trim] ${v('#mr') || 0} Bool[retrigger] ${v('#mg')}`;
        if (v('#md') && v('#md') !== 'default') s += ` Char[device] ${q(v('#md'))}`;
        if (v('#ms') && v('#ms') !== '100') s += ` Int[station] ${v('#ms')}`;
        return s;
      }
      function keepLine() { set.querySelector('.keep').textContent = `[startup.radio-mic]\n${line()}`; }
      set.addEventListener('input', () => { modeShow(); keepLine(); });
      set.addEventListener('change', () => { modeShow(); keepLine(); });
      f('.save').onclick = async () => ctx.result(set.querySelector('.res'), await ctx.send(line()));

      // ── schedule ──────────────────────────────────────────────────────────
      const sch = h(`<div class="card"><h3>Schedule</h3>
        <p class="d">Two messages to the timer: a Wait at the start time, and a Finish at the stop time, which lets a recording
        that is going end as usual first. The Wait's own Re-trigger switch applies only to the scheduled session.</p>
        <div class="fr">
          <div class="field"><label for="ss">Start listening</label><input id="ss" class="mono" value="22:00"></div>
          <div class="field"><label for="se">Stop at</label><input id="se" class="mono" value="06:00"></div></div>
        <div class="fr">
          <div class="field"><label for="sd">Repeat</label><select id="sd"><option value="1">Every day</option><option value="0">Just once</option></select></div>
          <div class="field"><label for="sr">Re-trigger</label><select id="sr"><option value="true">On</option><option value="false">Off</option></select></div></div>
        <div class="line"></div>
        <div class="br"><button class="btn p go">Send to the timer</button><span class="res"></span></div>
        <p class="hint">The timer forgets them when it restarts: to keep them, put the two lines in init.conf.</p></div>`);
      cards.appendChild(sch);
      function schLines() {
        const g = id => sch.querySelector(id).value.trim();
        const rep = g('#sd') === '1' ? 'Int[days] 1' : 'Int 1';
        return [`Timer,Request UTime[start] ${g('#ss')} ${rep} Msg{Mic,Wait Bool[retrigger] ${g('#sr')}}`,
                `Timer,Request UTime[start] ${g('#se')} ${rep} Msg{Mic,Finish}`];
      }
      const schShow = () => sch.querySelector('.line').textContent = schLines().join('\n');
      sch.addEventListener('input', schShow); sch.addEventListener('change', schShow); schShow();
      sch.querySelector('.go').onclick = async () => {
        const r = sch.querySelector('.res');
        for (const l of schLines()) { const x = await ctx.send(l); if (!x.ok) return ctx.result(r, x); }
        ctx.result(r, {ok: true, msg: 'both sent: the timer answers each with a reference (its tab cancels them)'});
      };

      // ── recordings ────────────────────────────────────────────────────────
      const recs = h(`<div class="card"><h3>Recordings</h3>
        <p class="d">Made while this tab is open. The recorder agent saves them, with their transcripts, when it keeps this station.</p>
        <table class="tbl"><thead><tr><th>Recording</th><th>Started</th><th>How</th><th>Length</th></tr></thead><tbody>
        <tr class="none"><td colspan="4" class="hint">None yet.</td></tr></tbody></table></div>`);
      cards.appendChild(recs);
      const body = recs.querySelector('tbody'), rows = new Map();
      ctx.subscribe(M, 113, [], msg => {
        const key = `R${msg.get('Int', META.run)}-${msg.get('Int', META.number)}`;
        const none = body.querySelector('.none'); if (none) none.remove();
        const cause = msg.get('Char', META.cause), pre = Number(msg.get('Int', META.pre) || 0);
        const tr = h(`<tr><td class="mono">${esc(key)}</td><td class="mono">${esc(msg.ts || '')}</td>
          <td>${cause === 'hand' ? 'by hand' : `level ${esc(msg.get('Int', META.level))}`}${pre ? `, ${pre} s before` : ''}</td>
          <td class="mono len"><span class="pill on">recording</span></td></tr>`);
        body.prepend(tr); rows.set(key, tr);
      });
      ctx.subscribe(M, 114, [], msg => {
        const tr = rows.get(`R${msg.get('Int', META.run)}-${msg.get('Int', META.number)}`);
        if (tr) tr.querySelector('.len').textContent =
          `${(Number(msg.get('Int', META.duration)) / 1000).toFixed(1)} s, ${msg.get('Char', META.why)}`;
      });

      // ── what it says ──────────────────────────────────────────────────────
      ctx.subscribe(M, 110, [], msg => level(msg.get('Int', META.level)));
      ctx.subscribe(M, 107, [], msg => {
        state = msg.get('Char', META.state) || 'off';
        let doc = {}; try { doc = JSON.parse(msg.get('JSON') || '{}'); } catch {}
        const first = !Object.keys(settings).length;
        settings = doc.settings || settings;
        pill.textContent = state + (doc.title ? ' ' + doc.title : '') + (state !== 'off' ? ` · run ${msg.get('Int', META.run)}` : '');
        pill.className = 'pill st' + (state === 'recording' || state === 'finishing' ? ' on' : state === 'off' ? '' : ' warn');
        run.querySelector('.note').textContent = doc.note || '';
        level(msg.get('Int', META.level) || 0);
        marks();
        if (first || !set.contains(document.activeElement)) fill();
      }).then(() => ctx.send(`${M},106`));

      const more = h('<details class="raw"><summary>Its other messages, and its log</summary></details>');
      el.appendChild(more); ctx.generic(more);
    },
  });
})();
