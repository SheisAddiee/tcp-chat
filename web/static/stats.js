// Live stats dashboard: polls /stats.json every 3 seconds.
"use strict";

(() => {
  const $ = (id) => document.getElementById(id);
  const el = (tag, cls, text) => {
    const e = document.createElement(tag);
    if (cls) e.className = cls;
    if (text !== undefined) e.textContent = text;
    return e;
  };
  const fmtBytes = (n) => n < 1024 ? `${n} B` : n < 1048576 ? `${(n / 1024).toFixed(1)} KB`
    : n < 1073741824 ? `${(n / 1048576).toFixed(1)} MB` : `${(n / 1073741824).toFixed(2)} GB`;
  const fmtNum = (n) => Number(n).toLocaleString();
  const fmtUp = (s) => {
    const d = Math.floor(s / 86400), h = Math.floor((s % 86400) / 3600), m = Math.floor((s % 3600) / 60);
    return d ? `${d}d ${h}h` : h ? `${h}h ${m}m` : `${m}m ${s % 60}s`;
  };
  const ago = (iso) => {
    const s = Math.max(0, Math.round((Date.now() - new Date(iso)) / 1000));
    return s < 60 ? `${s}s ago` : s < 3600 ? `${Math.floor(s / 60)}m ago` : `${Math.floor(s / 3600)}h ago`;
  };

  let last = null, lastOk = 0, seenEvents = new Set();

  function setTile(id, value, sub) {
    const node = $(id);
    if (node.textContent !== String(value)) {
      node.textContent = value;
      node.classList.remove("bump");
      void node.offsetWidth;
      node.classList.add("bump");
    }
    if (sub !== undefined) $(id + "-sub").textContent = sub;
  }

  async function poll() {
    if (document.hidden) return;
    const t0 = performance.now();
    try {
      const res = await fetch("/stats.json", { cache: "no-store" });
      const text = await res.text();
      if (!res.ok) throw new Error();
      const s = JSON.parse(text);
      $("p-ms").textContent = `${Math.round(performance.now() - t0)} ms`;
      $("p-size").textContent = fmtBytes(new TextEncoder().encode(text).length);
      render(s);
      last = s;
      lastOk = Date.now();
      $("live").className = "s-live ok";
    } catch {
      $("live").className = "s-live bad";
      $("live-text").textContent = "chat server unreachable";
    }
  }

  function render(s) {
    const c = s.clients || {};
    setTile("k-online", s.online, `${c.web || 0} browser · ${c.terminal || 0} terminal · peak ${s.peak_online}`);
    setTile("k-msgs", fmtNum(s.messages_public + s.messages_private),
      `${fmtNum(s.messages_public)} public · ${fmtNum(s.messages_private)} private · ${fmtNum(s.reactions)} reactions · ${fmtNum(s.calls || 0)} calls`);
    const a = s.attachments || {};
    setTile("k-media", fmtNum((a.voice || 0) + (a.image || 0) + (a.gif || 0)),
      `${a.voice || 0} voice notes · ${a.image || 0} images · ${a.gif || 0} GIFs`);
    setTile("k-bytes", fmtBytes(s.bytes_in + s.bytes_out), `${fmtBytes(s.bytes_in)} in · ${fmtBytes(s.bytes_out)} out`);
    setTile("k-up", fmtUp(s.uptime_seconds), `since ${new Date(s.started).toLocaleString([], { dateStyle: "medium", timeStyle: "short" })}`);
    setTile("k-joins", fmtNum(s.connections_total), `max ${s.max_clients} at once · ${s.history_kept} messages in memory`);

    const g = s.gateway || {};
    $("p-ws").textContent = g.websockets_open ?? "–";
    $("p-media").textContent = g.media_files !== undefined ? `${g.media_files} · ${fmtBytes(g.media_bytes)}` : "–";

    drawChart(s.messages_per_minute || []);
    drawSplit(c);
    drawEvents(s.events || []);
  }

  // ---- messages per minute: one series, bars from the baseline ----
  function drawChart(data) {
    const svg = $("mpm");
    const ns = "http://www.w3.org/2000/svg";
    const W = 600, H = 180, pad = 18;
    const top = Math.max(4, ...data);
    const nice = top <= 5 ? 5 : top <= 10 ? 10 : Math.ceil(top / 10) * 10;
    const slot = W / data.length, bw = Math.max(2, slot - 2);
    svg.replaceChildren();
    [0, 0.5, 1].forEach((f) => {
      const y = H - pad - f * (H - pad * 2);
      const line = document.createElementNS(ns, "line");
      line.setAttribute("class", "grid");
      line.setAttribute("x1", "0"); line.setAttribute("x2", String(W));
      line.setAttribute("y1", String(y)); line.setAttribute("y2", String(y));
      svg.appendChild(line);
      if (f) {
        const t = document.createElementNS(ns, "text");
        t.setAttribute("class", "ylab");
        t.setAttribute("x", "2");
        t.setAttribute("y", String(y - 3));
        t.textContent = String(Math.round(nice * f));
        svg.appendChild(t);
      }
    });
    data.forEach((v, i) => {
      const h = v ? Math.max(3, (v / nice) * (H - pad * 2)) : 2;
      const x = i * slot + (slot - bw) / 2;
      const hit = document.createElementNS(ns, "rect");
      hit.setAttribute("class", "hit");
      hit.setAttribute("x", String(i * slot)); hit.setAttribute("width", String(slot));
      hit.setAttribute("y", "0"); hit.setAttribute("height", String(H));
      const bar = document.createElementNS(ns, "rect");
      bar.setAttribute("class", v ? "bar" : "bar zero");
      bar.setAttribute("x", String(x)); bar.setAttribute("width", String(bw));
      bar.setAttribute("y", String(H - pad - h)); bar.setAttribute("height", String(h));
      bar.setAttribute("rx", "2");
      const minsAgo = data.length - 1 - i;
      const label = `${minsAgo === 0 ? "this minute" : `${minsAgo} min ago`}: ${v} message${v === 1 ? "" : "s"}`;
      hit.addEventListener("mouseenter", () => showTip(i, data.length, label, bar));
      hit.addEventListener("mouseleave", hideTip);
      svg.append(hit, bar);
    });
    const rows = data.map((v, i) => [data.length - 1 - i, v]).filter(([, v]) => v).reverse();
    const table = el("table");
    const head = el("tr");
    head.append(el("th", "", "Minutes ago"), el("th", "", "Messages"));
    table.appendChild(head);
    rows.forEach(([m, v]) => { const tr = el("tr"); tr.append(el("td", "", String(m)), el("td", "", String(v))); table.appendChild(tr); });
    $("mpm-table").replaceChildren(rows.length ? table : el("p", "", "No messages in the last hour."));
  }
  function showTip(i, n, text, bar) {
    const tip = $("tip");
    const wrap = $("chart-wrap").getBoundingClientRect();
    const r = bar.getBoundingClientRect();
    tip.textContent = text;
    tip.hidden = false;
    tip.style.left = `${Math.min(Math.max(r.left - wrap.left + r.width / 2, 70), wrap.width - 70)}px`;
    tip.style.top = `${Math.max(r.top - wrap.top - 6, 24)}px`;
    bar.classList.add("hover");
    showTip.bar = bar;
  }
  function hideTip() {
    $("tip").hidden = true;
    if (showTip.bar) showTip.bar.classList.remove("hover");
  }

  // ---- client split: one stacked bar with direct labels + legend ----
  function drawSplit(c) {
    const parts = [["web", "Browser", c.web || 0], ["terminal", "Terminal", c.terminal || 0], ["other", "Other", c.other || 0]];
    const total = parts.reduce((a, p) => a + p[2], 0);
    const box = $("split");
    if (!total) {
      box.replaceChildren(el("span", "none", "Nobody online right now"));
    } else {
      box.replaceChildren(...parts.filter((p) => p[2]).map(([k, name, n]) => {
        const seg = el("div", `seg ${k}`, String(n));
        seg.style.flexGrow = String(n);
        seg.title = `${name}: ${n}`;
        return seg;
      }));
    }
    $("split-legend").replaceChildren(...parts.filter((p) => p[0] !== "other" || p[2]).map(([k, name, n]) => {
      const li = el("li");
      const sw = el("span", "swatch");
      sw.style.background = `var(--series-${k})`;
      li.append(sw, `${name} ${n}${total ? ` (${Math.round((n / total) * 100)}%)` : ""}`);
      return li;
    }));
  }

  function drawEvents(events) {
    const list = $("events");
    if (!events.length) return;
    const items = [...events].reverse().map((e) => {
      const id = `${e.ts}|${e.event}|${e.username}`;
      const li = el("li", seenEvents.size && !seenEvents.has(id) ? "new" : "");
      seenEvents.add(id);
      const what = el("span", "what");
      what.append(el("b", "", e.username), " ",
        el("span", e.event === "join" ? "ev-join" : "ev-leave",
          e.event === "join" ? "joined" : e.reason && e.reason !== "left" ? `disconnected (${e.reason})` : "left"));
      li.append(el("span", "when", ago(e.ts)), what,
        el("span", "client", e.client === "web" ? "browser" : e.client));
      return li;
    });
    list.replaceChildren(...items);
  }

  setInterval(() => {
    if (lastOk) $("live-text").textContent = `live · updated ${Math.round((Date.now() - lastOk) / 1000)}s ago`;
  }, 1000);
  document.addEventListener("visibilitychange", poll);
  poll();
  setInterval(poll, 3000);
})();
