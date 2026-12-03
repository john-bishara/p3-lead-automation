// Demo-only overlay for scripts/record_demo.py: a visible mouse cursor, click ripples, element highlights with a
// label, a step caption bar and full-screen title cards. Injected by Playwright into the page; it is never part of
// the app (the UI does not load this file).
(() => {
  if (window.__demo) return;
  const css = `
    #demo-cursor { position: fixed; left: -40px; top: -40px; width: 26px; height: 26px; z-index: 2147483647;
      pointer-events: none; filter: drop-shadow(0 1px 2px rgba(0,0,0,.45)); }
    .demo-ripple { position: fixed; width: 14px; height: 14px; margin: -7px 0 0 -7px; border-radius: 50%;
      border: 3px solid #f97316; z-index: 2147483646; pointer-events: none; animation: demo-ripple .6s ease-out forwards; }
    @keyframes demo-ripple { to { transform: scale(4.2); opacity: 0; } }
    #demo-spot { position: fixed; z-index: 2147483640; pointer-events: none; border-radius: 10px;
      border: 3px solid #f97316; box-shadow: 0 0 0 9999px rgba(15,23,42,.38), 0 0 18px 4px rgba(249,115,22,.55);
      transition: opacity .25s ease; opacity: 0; }
    #demo-spot-label { position: fixed; z-index: 2147483641; pointer-events: none; background: #f97316; color: #fff;
      font: 700 17px/1.2 system-ui, "Segoe UI", sans-serif; padding: 6px 11px; border-radius: 7px; opacity: 0;
      transition: opacity .3s ease; white-space: nowrap; box-shadow: 0 2px 8px rgba(0,0,0,.3); }
    #demo-caption { position: fixed; left: 50%; bottom: 18px; transform: translateX(-50%); z-index: 2147483645;
      pointer-events: none; display: none; align-items: center; gap: 12px; max-width: 1180px; white-space: nowrap;
      background: rgba(15,23,42,.92); color: #fff; font: 600 21px/1.25 system-ui, "Segoe UI", sans-serif;
      padding: 11px 20px; border-radius: 12px; box-shadow: 0 4px 18px rgba(0,0,0,.35); }
    #demo-caption b { background: #f97316; color: #fff; border-radius: 7px; padding: 3px 10px; font-size: 17px; }
    #demo-card { position: fixed; inset: 0; z-index: 2147483647; display: none; flex-direction: column;
      align-items: center; justify-content: center; gap: 18px; background: linear-gradient(135deg, #0f172a, #1e293b);
      color: #fff; font-family: system-ui, "Segoe UI", sans-serif; text-align: center; padding: 40px; }
    #demo-card h1 { font-size: 46px; margin: 0; font-weight: 800; }
    #demo-card p { font-size: 24px; margin: 0; color: #cbd5e1; max-width: 1000px; }
    #demo-card ul { list-style: none; padding: 0; margin: 6px 0 0; display: grid; gap: 12px; }
    #demo-card li { font-size: 26px; } #demo-card li strong { color: #fdba74; }
    #demo-card .url { font-size: 22px; color: #93c5fd; margin-top: 8px; }
    nextjs-portal { display: none !important; }
    /* Keeps the page repainting, so the recorder writes frames in real time even while nothing else moves. */
    #demo-tick { position: fixed; right: 0; bottom: 0; width: 2px; height: 2px; z-index: 2147483647;
      pointer-events: none; animation: demo-tick 0.5s steps(2) infinite; }
    @keyframes demo-tick { from { background: rgba(0,0,0,0.02); } to { background: rgba(255,255,255,0.02); } }`;
  const arrow = `<svg viewBox="0 0 24 24" width="26" height="26"><path d="M3 2 L3 19 L7.5 14.8 L10.6 21.6 L13.6 20.3
    L10.6 13.6 L16.8 13.6 Z" fill="#111" stroke="#fff" stroke-width="1.6" stroke-linejoin="round"/></svg>`;

  function setup() {
    if (document.getElementById("demo-cursor")) return;
    const style = document.createElement("style");
    style.textContent = css;
    document.head.appendChild(style);
    const add = (id, html) => {
      const el = document.createElement("div");
      el.id = id;
      el.innerHTML = html || "";
      document.body.appendChild(el);
      return el;
    };
    const cursor = add("demo-cursor", arrow);
    add("demo-spot");
    add("demo-spot-label");
    add("demo-caption");
    add("demo-card");
    add("demo-tick");
    document.addEventListener("mousemove", (e) => {
      cursor.style.left = e.clientX - 3 + "px";
      cursor.style.top = e.clientY - 2 + "px";
    }, true);
  }

  window.__demo = {
    setup,
    ripple(x, y) {
      const r = document.createElement("div");
      r.className = "demo-ripple";
      r.style.left = x + "px";
      r.style.top = y + "px";
      document.body.appendChild(r);
      setTimeout(() => r.remove(), 700);
    },
    // box = {x, y, width, height} in viewport pixels (from Playwright's boundingBox)
    highlight(box, label) {
      const pad = 6;
      const spot = document.getElementById("demo-spot");
      Object.assign(spot.style, { left: box.x - pad + "px", top: box.y - pad + "px",
        width: box.width + 2 * pad + "px", height: box.height + 2 * pad + "px", opacity: "1" });
      const tag = document.getElementById("demo-spot-label");
      if (label) {
        tag.textContent = label;
        const above = box.y - pad - 40 > 8;
        tag.style.left = Math.max(8, Math.min(box.x - pad, window.innerWidth - 20 - label.length * 10)) + "px";
        tag.style.top = (above ? box.y - pad - 40 : box.y + box.height + pad + 8) + "px";
        tag.style.opacity = "1";
      } else {
        tag.style.opacity = "0";
      }
    },
    clearHighlight() {
      document.getElementById("demo-spot").style.opacity = "0";
      document.getElementById("demo-spot-label").style.opacity = "0";
    },
    caption(step, text) {
      const c = document.getElementById("demo-caption");
      if (!text) { c.style.display = "none"; return; }
      c.innerHTML = (step ? `<b>Step ${step}</b>` : "") + `<span></span>`;
      c.querySelector("span").textContent = text;
      c.style.display = "flex";
    },
    card(title, subtitle, items, url) {
      const c = document.getElementById("demo-card");
      if (!title) { c.style.display = "none"; return; }
      c.innerHTML = "";
      const h = document.createElement("h1"); h.textContent = title; c.appendChild(h);
      if (subtitle) { const p = document.createElement("p"); p.textContent = subtitle; c.appendChild(p); }
      if (items && items.length) {
        const ul = document.createElement("ul");
        for (const [strong, rest] of items) {
          const li = document.createElement("li");
          const s = document.createElement("strong"); s.textContent = strong;
          li.appendChild(s); li.appendChild(document.createTextNode(" " + rest));
          ul.appendChild(li);
        }
        c.appendChild(ul);
      }
      if (url) { const u = document.createElement("div"); u.className = "url"; u.textContent = url; c.appendChild(u); }
      c.style.display = "flex";
    },
  };
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", setup);
  else setup();
})();
