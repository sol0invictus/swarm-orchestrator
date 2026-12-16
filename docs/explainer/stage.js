// Shared by the explainer videos. A page loads its timings.js, then this, builds its scenes, and calls start().
// Every motion is an animation cued from the narration's timings, so render.mjs can draw any moment exactly:
// window.seek(seconds). An element's cues are in data-fx: "name@line+seconds/duration".
const $ = (s, r = document) => r.querySelector(s);
const SC = Object.fromEntries(T.scenes.map(s => [s.id, s]));
const at = (id, i, plus = 0) => SC[id].t0 + SC[id].lines[i].t + plus;        // seconds from the start of the video
const NS = 'http://www.w3.org/2000/svg';
const svg = (parent, tag, attrs) => { const e = document.createElementNS(NS, tag); for (const k in attrs) e.setAttribute(k, attrs[k]); parent.appendChild(e); return e; };
const html = (parent, markup) => { parent.insertAdjacentHTML('beforeend', markup); return parent.lastElementChild; };

// A sequence of states at given times: [[seconds, {css}], ...]
function track(el, pts) {
  const a = pts[0][0], b = pts.at(-1)[0];
  el.animate(pts.map(([t, p]) => ({ ...p, offset: (t - a) / (b - a), easing: 'ease-in-out' })), { delay: a * 1000, duration: (b - a) * 1000, fill: 'both' });
}

// Turn every data-fx into animations at absolute times, and add the captions.
function start() {
  const DUR = { rise: .7, pop: .45, fade: .6, out: .5, draw: .9, type: 1.6, growx: .8, glow: 2, mark: 1.2 };
  const EASE = { rise: 'cubic-bezier(.2,.7,.2,1)', pop: 'cubic-bezier(.3,1.4,.5,1)', draw: 'ease-in-out', type: 'steps(34,end)', glow: 'linear', mark: 'linear' };
  const FILL = { out: 'forwards', glow: 'none', mark: 'none' };
  document.querySelectorAll('.scene').forEach(sc => {
    const s = SC[sc.id];
    sc.style.animation = `fade .5s ease ${s.t0}s both, out .5s ease ${s.t0 + s.dur - .5}s forwards`;
    sc.querySelectorAll('[data-fx]').forEach(el => {
      el.style.animation = el.dataset.fx.trim().split(/\s+/).map(tok => {
        const [, name, i, plus, dur] = tok.match(/^(\w+)@(\d+)(?:\+([\d.]+))?(?:\/([\d.]+|~))?$/) || (() => { throw new Error('bad cue ' + tok); })();
        const line = s.lines[+i], d = dur == '~' ? line.d + .3 : +(dur || DUR[name]);
        return `${name} ${d}s ${EASE[name] || 'ease'} ${(s.t0 + line.t + +(plus || 0)).toFixed(3)}s ${FILL[name] || 'both'}`;
      }).join(', ');
    });
    s.lines.forEach((line, i) => {
      const c = html($('#caps'), `<div class="cap"></div>`), last = i == s.lines.length - 1, start = s.t0 + line.t - .15;
      c.textContent = line.show;
      const end = last ? s.t0 + s.dur - .45 : s.t0 + s.lines[i + 1].t - .2;
      c.style.animation = `fade .25s ease ${start}s both, out .2s ease ${end - .2}s forwards`;
    });
  });
  $('#bar').style.animation = `growx ${T.total}s linear 0s both`;

  const ALL = document.getAnimations();
  window.seek = t => { for (const a of ALL) { a.pause(); a.currentTime = t * 1000; } };
  window.seek(+new URLSearchParams(location.search).get('t') || 0);
}
