/* The switch agent's panel (a Pi's or an ESP32's relays, the home example's
   lights, the railway's signals): a button per switch that shows its state
   and turns it on or off, and flashing. */
UMM.panel({
  name: 'switch',
  what: ['Switch', 'EspSwitch'],
  handles: [101, 103, 104],
  render(ctx) {
    const {el, agent, h, esc} = ctx;
    const M = agent.mtype;
    el.appendChild(h(`<div><h1>${esc(agent.name)}</h1>
      <p class="sub">${esc(ctx.cap ? ctx.cap.description : 'Switches')}<br><code>mtype ${M}</code></p></div>`));
    const cards = h('<div class="cards"></div>'); el.appendChild(cards);

    const sw = h(`<div class="card wide"><h3>Switches</h3>
      <p class="d">Each button shows what the agent last said about that switch. Press one to turn it the other way.</p>
      <div class="br grid"><span class="hint">Asking the agent…</span></div>
      <div class="br"><button class="btn sm ask">Ask again</button><button class="btn sm alloff">All off</button>
      <span class="res"></span></div></div>`);
    cards.appendChild(sw);
    const grid = sw.querySelector('.grid'), res = sw.querySelector('.res');
    const state = new Map();
    function draw() {
      grid.innerHTML = '';
      if (!state.size) { grid.appendChild(h('<span class="hint">No answer yet.</span>')); return; }
      for (const [i, on] of [...state.entries()].sort((a, b) => a[0] - b[0])) {
        const b = h(`<button class="btn" aria-pressed="${on}" style="min-width:92px">
          <span class="pill${on ? ' on' : ''}">${on ? 'on' : 'off'}</span>&nbsp; switch ${i}</button>`);
        b.onclick = async () => ctx.result(res, await ctx.send(`${M},101 Int[index] ${i} Bool ${!on}`));
        grid.appendChild(b);
      }
    }
    ctx.subscribe(M, 102, [], msg => {
      const i = Number(msg.get('Int', 4) == null ? msg.get('Int') : msg.get('Int', 4));
      const on = String(msg.get('Bool')) === 'true';
      if (!Number.isNaN(i)) { state.set(i, on); draw(); }
    }).then(() => ctx.send(`${M},103`));
    sw.querySelector('.ask').onclick = async () => ctx.result(res, await ctx.send(`${M},103`));
    sw.querySelector('.alloff').onclick = async () => {
      for (const i of state.keys()) await ctx.send(`${M},101 Int[index] ${i} Bool false`);
      ctx.result(res, {ok: true, msg: 'all off'});
    };

    const fl = h(`<div class="card"><h3>Flash</h3>
      <p class="d">The agent times the flash on its own clock. Turning the switch on or off stops it.</p>
      <div class="fr">
        <div class="field"><label for="fs">Switch</label><input id="fs" class="mono" value="0"></div>
        <div class="field"><label for="fon">On (ms)</label><input id="fon" class="mono" value="500"></div>
        <div class="field"><label for="foff">Off (ms)</label><input id="foff" class="mono" value="500"></div>
        <div class="field"><label for="fc">Times (0 = until stopped)</label><input id="fc" class="mono" value="0"></div>
      </div>
      <div class="br"><button class="btn p">Flash</button><span class="res"></span></div></div>`);
    cards.appendChild(fl);
    fl.querySelector('button').onclick = async () => {
      const v = id => fl.querySelector(id).value.trim();
      const count = v('#fc');
      ctx.result(fl.querySelector('.res'), await ctx.send(
        `${M},104 Int[index] ${v('#fs')} Int ${v('#fon')} Int ${v('#foff')}` + (count && count !== '0' ? ` Int ${count}` : '')));
    };

    const more = h('<details class="raw"><summary>Its other messages, and its log</summary></details>');
    el.appendChild(more); ctx.generic(more);
  },
});
