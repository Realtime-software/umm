/* counter.js - the Counter agent's panel (Worked Examples, section 6.2).
   Copy it into umm_gui/panels/ : the agents page finds panels there. */
UMM.panel({
  name: 'counter',
  what: ['Counter'],
  handles: [101, 102],              // its buttons send Add and Reset: no forms for those
  render(ctx) {
    const {el, agent, h, esc} = ctx;
    el.appendChild(h(`<div><h1>${esc(agent.name)}</h1></div>`));
    const card = h(`<div class="cards"><div class="card"><h3>Total</h3>
      <p class="total" style="font-size:40px;margin:8px 0">?</p>
      <div class="br"><button class="btn p add">Add 1</button><button class="btn sm reset">Reset</button></div></div></div>`);
    el.appendChild(card);
    const M = agent.mtype;
    card.querySelector('.add').onclick = async () => ctx.send(`${M},101 Int 1`);
    card.querySelector('.reset').onclick = async () => ctx.send(`${M},102`);
    ctx.subscribe(M, 103, [], msg => { card.querySelector('.total').textContent = msg.get('Int'); });
    ctx.generic(el);                  // and the log of its messages, below
  },
});
