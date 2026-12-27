/* The recording viewer (media/camera/recording_viewer.py): its page, in a tab. */
(() => {
  // its page is on the computer it runs on: a browser on another reaches it by
  // the console's own host name
  const reach = url => (url && /^http:\/\/localhost[:/]/.test(url) &&
    !['localhost', '127.0.0.1', '::1', '[::1]'].includes(location.hostname))
    ? url.replace('localhost', location.hostname) : url;

  UMM.panel({
    name: 'recordingviewer', what: ['RecordingViewer'],
    render(ctx) {
      const {el, h, esc} = ctx;
      const url = reach(ctx.cap && ctx.cap.instance);
      el.appendChild(h(`<div><h1>${esc(ctx.agent.name)}</h1>
        <p class="sub">${esc(ctx.cap ? ctx.cap.description : '')}<br><code>mtype ${ctx.agent.mtype}</code></p></div>`));
      el.appendChild(h(`<div class="cards"><div class="card wide">
        ${url ? `<iframe title="Recordings" allow="autoplay; fullscreen" src="${esc(url)}?embed"
            style="display:block;width:100%;height:720px;border:0;border-radius:6px"></iframe>
          <p class="hint" style="margin-top:6px"><a href="${esc(url)}" target="_blank" rel="noopener">Open it in a browser</a>
            for a larger picture.</p>` : '<p class="hint">It has no web page.</p>'}</div></div>`));
      const more = h('<details class="raw"><summary>Its other messages, and its log</summary></details>');
      el.appendChild(more); ctx.generic(more);
    },
  });
})();
