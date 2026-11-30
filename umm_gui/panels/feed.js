/* The feed agent's panel: a way to its own page (RSS and Atom feeds), then
   the forms for its messages. */
UMM.panel({
  name: 'feed',
  what: ['Feed'],
  render(ctx) {
    const {el, agent, h, esc} = ctx;
    el.appendChild(h(`<div><h1>${esc(agent.name)}</h1>
      <p class="sub">${esc(ctx.cap ? ctx.cap.description : '')}<br><code>mtype ${agent.mtype}</code></p></div>`));
    el.appendChild(h(`<div class="cards"><div class="card wide"><h3>Feeds</h3>
      <p class="d">The feed browser lists the feeds, their latest items, and lets you add and remove feeds.</p>
      <div class="br"><a class="btn p" href="/feed" target="_blank" rel="noopener">Open the feed browser</a></div></div></div>`));
    ctx.generic(el);
  },
});
