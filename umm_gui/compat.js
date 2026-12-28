/* What the pages use that an older browser lacks: Safari 11 to 15, which is
   also the app's own window on macOS 10.13 to 12.  Each part does nothing
   where the browser has it.  Written in JavaScript those browsers read. */
(function () {
  'use strict';
  var root = document.documentElement;
  function style(text) {
    var s = document.createElement('style');
    s.setAttribute('data-compat', '');
    s.textContent = text;
    document.head.insertBefore(s, document.head.firstChild);     // the page's own rules win
  }

  if (!Element.prototype.replaceChildren) {
    Element.prototype.replaceChildren = function () {
      while (this.lastChild) this.removeChild(this.lastChild);
      this.append.apply(this, arguments);
    };
  }

  if (!Array.prototype.flatMap) {
    Object.defineProperty(Array.prototype, 'flatMap', {configurable: true, writable: true, value: function (f, me) {
      return [].concat.apply([], this.map(f, me));
    }});
  }
  if (!Object.fromEntries) {
    Object.fromEntries = function (pairs) {
      var o = {};
      Array.from(pairs).forEach(function (p) { o[p[0]] = p[1]; });
      return o;
    };
  }

  // <dialog>, as far as the pages use it: showModal, close, open, onclose, Escape
  if (!('showModal' in document.createElement('dialog'))) {
    style('dialog{display:none;position:fixed;top:50%;left:50%;transform:translate(-50%,-50%);z-index:9001;' +
          'box-sizing:border-box;max-height:94vh;overflow:auto;color:inherit;background:#fff}' +
          'dialog[open]{display:block}' +
          '.compat-backdrop{position:fixed;top:0;right:0;bottom:0;left:0;z-index:9000;background:rgba(0,0,0,.45)}');
    var P = HTMLElement.prototype, shown = [];
    Object.defineProperty(P, 'open', {configurable: true,
      get: function () { return this.hasAttribute('open'); },
      set: function (v) { if (v) this.setAttribute('open', ''); else this.removeAttribute('open'); }});
    P.showModal = function () {
      if (this.open) return;
      this._behind = document.createElement('div');
      this._behind.className = 'compat-backdrop';
      this.parentNode.insertBefore(this._behind, this);
      this._before = document.activeElement;
      this.open = true;
      shown.push(this);
      var first = this.querySelector('[autofocus]') ||
                  this.querySelector('input:not([type=hidden]):not([disabled]),select,textarea,button:not([disabled])');
      if (first) first.focus();
    };
    P.close = function () {
      if (!this.open) return;
      this.open = false;
      var me = this, at = shown.indexOf(this);
      if (at >= 0) shown.splice(at, 1);
      if (this._behind) { this._behind.remove(); this._behind = null; }
      if (this._before && this._before.focus) this._before.focus();
      setTimeout(function () { tell(me, 'close', false); }, 0);
    };
    var tell = function (d, name, can) {
      var e = new Event(name, {cancelable: can}), on = d['on' + name];
      if (typeof on === 'function' && !(('on' + name) in P) && on.call(d, e) === false) e.preventDefault();
      return d.dispatchEvent(e);
    };
    document.addEventListener('keydown', function (e) {
      var d = shown[shown.length - 1];
      if (!d) return;
      if (e.key === 'Escape') { e.preventDefault(); if (tell(d, 'cancel', true)) d.close(); }
      else if (e.key === 'Tab') {                                 // stays inside it
        var all = [].filter.call(d.querySelectorAll('a[href],button,input,select,textarea'),
                                 function (x) { return !x.disabled && x.offsetParent; });
        var last = all.length - 1, i = all.indexOf(document.activeElement);
        if (last < 0) return;
        if (i < 0 || i === (e.shiftKey ? 0 : last)) { e.preventDefault(); all[e.shiftKey ? last : 0].focus(); }
      }
    });
  }

  // the mouse as a pointer (Safari 13)
  if (!window.PointerEvent) {
    [['mousedown', 'pointerdown'], ['mousemove', 'pointermove'], ['mouseup', 'pointerup']].forEach(function (m) {
      document.addEventListener(m[0], function (e) {
        var to = new MouseEvent(m[1], e);
        to.pointerId = 1;
        if (!e.target.dispatchEvent(to)) e.preventDefault();
      }, true);
    });
    Element.prototype.setPointerCapture = Element.prototype.releasePointerCapture = function () {};
  }

  // gap between things in a row (Safari 14.1): margins instead; and gap in a
  // grid under its first name (Safari 12).  Read from the page's own text, as
  // a browser that does not know gap leaves it out of the rules it lists.
  function flexGap() {
    var box = document.createElement('div');
    box.style.cssText = 'display:flex;flex-direction:column;row-gap:1px;position:absolute';
    box.appendChild(document.createElement('div'));
    box.appendChild(document.createElement('div'));
    root.appendChild(box);
    var has = box.scrollHeight === 1;
    box.remove();
    return has;
  }
  function get(body, name) {
    var m = new RegExp('(?:^|;)\\s*' + name + '\\s*:\\s*([^;]+)').exec(body);
    return m ? m[1].trim() : '';
  }
  function rules(css, out, wrap) {                 // [selector, body, @media around it]
    var at = 0, m, open = /([^{}]+)\{/g;
    while ((open.lastIndex = at, m = open.exec(css))) {
      var end = open.lastIndex, deep = 1;
      while (deep && end < css.length) { var c = css[end++]; if (c === '{') deep++; else if (c === '}') deep--; }
      var name = m[1].trim(), body = css.slice(open.lastIndex, end - 1);
      if (/^@media/.test(name)) rules(body, out, name);
      else if (name[0] !== '@') out.push([name, body, wrap]);
      at = end;
    }
    return out;
  }
  function gaps() {
    var text = '', flexes = {}, bodies = {}, put = [];
    [].forEach.call(document.querySelectorAll('style:not([data-compat])'), function (s) { text += s.textContent + '\n'; });
    rules(text.replace(/\/\*[\s\S]*?\*\//g, ''), [], '').forEach(function (r) {
      r[0].split(/\s*,\s*/).forEach(function (sel) {
        var body = (bodies[sel] || '') + ';' + r[1], gap = get(r[1], 'gap'), shows = get(r[1], 'display'), more = '';
        bodies[sel] = body;
        if (/flex/.test(shows)) flexes[sel] = 1; else if (shows) flexes[sel] = 0;
        if (!gap) return;
        var row = gap.split(/\s+/)[0], col = gap.split(/\s+/)[1] || row;
        if (!flexes[sel]) more = sel + '{grid-gap:' + gap + '}';
        else if (/^column/.test(get(body, 'flex-direction') || get(body, 'flex-flow'))) more = sel + '>*+*{margin-top:' + row + '}';
        else if (/wrap/.test(get(body, 'flex-wrap') + get(body, 'flex-flow')))
          more = sel + '>*{margin:calc(' + row + '/2) ' + col + ' calc(' + row + '/2) 0}';
        else more = sel + '>*+*{margin-left:' + col + '}';
        put.push(r[2] ? r[2] + '{' + more + '}' : more);
      });
    });
    for (var n = 1; n <= 24; n++) {                // and those written on an element
      ['display:flex', 'display: flex'].forEach(function (d) {
        [';gap:' + n + 'px', '; gap: ' + n + 'px', ';gap: ' + n + 'px'].forEach(function (g) {
          put.push('[style*="' + d + '"][style*="' + g + '"]>*+*{margin-left:' + n + 'px}');
        });
      });
    }
    style(put.join('\n'));
  }
  if (!flexGap()) {
    if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', gaps);
    else gaps();
  }
})();
