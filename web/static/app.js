// Browser client for the TCP chat.
//
// It speaks the same JSON messages as client.py. The web gateway turns each
// WebSocket text message into one newline-terminated line on a TCP
// connection to server.py, and each line back into a WebSocket message.
// Voice notes and pictures go to the gateway as binary frames; only the link
// it returns is sent through the chat server.
"use strict";

(() => {
  const USERNAME_RE = /^[A-Za-z0-9_]{2,20}$/;
  const MAX_TEXT = 2000;
  const GROUP_WINDOW_MS = 5 * 60 * 1000;
  const REACTIONS = ["👍", "❤️", "😂", "😮", "🎉", "👀"];
  const EMOJI = ("😀 😁 😂 🤣 😊 😍 🥰 😘 😎 🤩 🤔 🤨 😐 🙄 😏 😴 😮 😢 😭 😤 😡 🤯 🥳 😇 " +
                 "👍 👎 👏 🙌 🙏 💪 👋 🤝 ✌️ 👀 🔥 ✨ 🎉 💯 ❤️ 💔 ✅ ❌ ⚡ 🚀 💡 📌 ☕ 🍕").split(" ");
  const GATEWAY_TYPES = new Set(["gateway_info", "upload_ok", "upload_error"]);
  const NOISE = new Set(["ping", "pong", "typing"]);
  const MAX_VOICE_SECONDS = 120;

  const $ = (id) => document.getElementById(id);
  const el = (tag, cls, text) => {
    const e = document.createElement(tag);
    if (cls) e.className = cls;
    if (text !== undefined) e.textContent = text;
    return e;
  };
  const joinView = $("join-view"), chatView = $("chat-view");
  const joinForm = $("join-form"), usernameInput = $("username"), joinBtn = $("join-btn"), joinError = $("join-error");
  const messages = $("messages"), empty = $("empty"), jump = $("jump");
  const input = $("input"), sendForm = $("send-form"), counter = $("counter");
  const peopleList = $("people-list"), conn = $("conn"), connText = $("conn-text");
  const toastEl = $("toast");
  const utf8 = new TextEncoder();

  const store = {
    get(k) { try { return localStorage.getItem(k); } catch { return null; } },
    set(k, v) { try { localStorage.setItem(k, v); } catch { /* private mode */ } },
  };

  const state = {
    ws: null,
    me: null,
    info: null,              // gateway_info: how this tab is connected
    joined: false,
    everJoined: false,
    leaving: false,
    retries: 0,
    retryTimer: null,
    pingTimer: null,
    pings: [],               // send times of outstanding pings (pongs come back in order)
    users: new Set(),
    kinds: new Map(),        // username -> "web" | "terminal" | "other"
    typers: new Map(),       // username -> {private, timer}
    lastTypingSent: 0,
    dmTarget: null,
    replyTo: null,           // {mid, from, text}
    last: null,
    lastDay: null,
    seen: new Set(),
    pending: new Map(),      // cid -> message element waiting for echo / ack
    uploads: new Map(),      // upload id -> {resolve, reject, timer}
    unread: 0,
    soundOn: store.get("tcpchat.sound") !== "off",
    audioCtx: null,
    playing: null,           // the voice note currently playing
    ins: { open: false, paused: false, frames: [], rtts: [], n: { in: 0, out: 0, bin: 0, bout: 0 } },
  };

  // ------------------------------------------------------------ helpers --
  const host = location.hostname || "localhost";
  const fmtBytes = (n) => n < 1024 ? `${n} B` : n < 1048576 ? `${(n / 1024).toFixed(1)} KB` : `${(n / 1048576).toFixed(2)} MB`;
  const fmtDur = (s) => `${Math.floor(s / 60)}:${String(Math.floor(s % 60)).padStart(2, "0")}`;
  const newId = (p) => p + Date.now().toString(36) + Math.random().toString(36).slice(2, 6);
  const safeUrl = (u) => typeof u === "string" && (u.startsWith("/media/") || u.startsWith("blob:") ||
    /^https:\/\/media[0-9]?\.giphy\.com\//.test(u)) ? u : null;

  function toast(text) {
    toastEl.textContent = text;
    toastEl.hidden = false;
    clearTimeout(toast.t);
    toast.t = setTimeout(() => { toastEl.hidden = true; }, 3500);
  }

  // ------------------------------------------------------------ join page --
  $("terminal-cmd").textContent = `python client.py --host ${host} --username you`;
  usernameInput.value = store.get("tcpchat.username") || "";
  checkServer();
  const teaserTimer = setInterval(() => { if (!joinView.hidden) checkServer(); }, 10000);

  async function checkServer() {
    const strip = $("server-status"), text = strip.querySelector(".status-text");
    try {
      const res = await fetch("/stats.json", { cache: "no-store" });
      if (!res.ok) throw new Error();
      const s = await res.json();
      strip.className = "status-strip ok";
      text.textContent = `Server online · ${host}`;
      $("t-online").textContent = s.online;
      $("t-hour").textContent = s.messages_per_minute.reduce((a, b) => a + b, 0);
      const up = s.uptime_seconds;
      $("t-uptime").textContent = up < 3600 ? `${Math.floor(up / 60)}m` : up < 86400 ? `${Math.floor(up / 3600)}h` : `${Math.floor(up / 86400)}d`;
    } catch {
      strip.className = "status-strip bad";
      text.textContent = "Chat server is offline right now";
    }
  }

  joinForm.addEventListener("submit", (e) => {
    e.preventDefault();
    const name = usernameInput.value.trim();
    if (!USERNAME_RE.test(name)) return showJoinError("Use 2–20 letters, numbers or underscores (no spaces).");
    state.me = name;
    state.everJoined = false;
    state.leaving = false;
    state.retries = 0;
    joinBtn.disabled = true;
    joinBtn.textContent = "Joining…";
    showJoinError("");
    unlockAudio();
    connect();
  });
  function showJoinError(msg) { joinError.textContent = msg; joinError.hidden = !msg; }
  function resetJoinButton() { joinBtn.disabled = false; joinBtn.textContent = "Join room"; }

  // ---------------------------------------------------------- websocket --
  function connect() {
    clearTimeout(state.retryTimer);
    const scheme = location.protocol === "https:" ? "wss" : "ws";
    const ws = new WebSocket(`${scheme}://${location.host}/ws`);
    ws.binaryType = "arraybuffer";
    state.ws = ws;
    state.joined = false;
    setConn("wait", state.everJoined ? "reconnecting" : "connecting");

    ws.onopen = () => send({ type: "join", username: state.me, client: "web" });
    ws.onmessage = (ev) => {
      if (typeof ev.data !== "string") return;
      let msg;
      try { msg = JSON.parse(ev.data); } catch { return; }
      if (!msg || typeof msg.type !== "string") return;
      const via = GATEWAY_TYPES.has(msg.type) ? "gw" : "in";
      logFrame(via, msg, ev.data, utf8.encode(ev.data).length + (via === "in" ? 1 : 0));
      handle(msg);
    };
    ws.onclose = () => {
      if (state.ws !== ws) return;
      if (call.state === "active") setCallStatus("chat server offline · call continues over UDP");
      stopPings();
      state.joined = false;
      setComposerEnabled(false);
      for (const [, u] of state.uploads) u.reject(new Error("Connection lost"));
      if (state.leaving) return;
      if (!state.everJoined) {
        resetJoinButton();
        if (joinError.hidden) showJoinError("Couldn't connect to the chat server. Try again in a moment.");
        return;
      }
      scheduleReconnect();
    };
  }

  function scheduleReconnect(note) {
    const delay = Math.min(15000, 1000 * 2 ** state.retries);
    state.retries += 1;
    if (state.retries > 12) return backToJoin("Lost connection to the server. Join again when it's back.");
    setConn("bad", `retry in ${Math.round(delay / 1000)}s`);
    if (state.retries === 1) sysLine(note || "Connection lost. Reconnecting…", "err");
    state.retryTimer = setTimeout(connect, delay);
  }

  function send(obj) {
    if (!state.ws || state.ws.readyState !== WebSocket.OPEN) return false;
    const raw = JSON.stringify(obj);
    state.ws.send(raw);
    logFrame("out", obj, raw, utf8.encode(raw).length + 1);
    return true;
  }

  function startPings() {
    stopPings();
    const ping = () => { if (send({ type: "ping" })) state.pings.push(performance.now()); };
    ping();
    state.pingTimer = setInterval(ping, state.ins.open ? 3000 : 15000);
  }
  function stopPings() { clearInterval(state.pingTimer); state.pings = []; }
  function setConn(kind, text) { conn.className = "conn " + kind; connText.textContent = text; }

  // ------------------------------------------------------------ incoming --
  function handle(msg) {
    switch (msg.type) {
      case "gateway_info": state.info = msg; applyInfo(); renderHops(); return;
      case "join_ok": return onJoined(msg);
      case "message":
      case "private": return onChat(msg);
      case "ack": return onAck(msg);
      case "reaction": return onReaction(msg);
      case "typing": return onTyping(msg);
      case "call": return onCall(msg);
      case "system": return onSystem(msg);
      case "user_list":
        state.users = new Set(msg.users || []);
        renderPeople();
        return sysLine(`Online (${state.users.size}): ${[...state.users].join(", ")}`);
      case "pong": {
        const sent = state.pings.shift();
        if (sent !== undefined) {
          const ms = performance.now() - sent;
          setConn("ok", `${Math.round(ms)} ms`);
          state.ins.rtts.push(ms);
          if (state.ins.rtts.length > 60) state.ins.rtts.shift();
          renderRtt();
        }
        return;
      }
      case "upload_ok":
      case "upload_error": {
        const u = state.uploads.get(msg.id);
        if (!u) return;
        state.uploads.delete(msg.id);
        clearTimeout(u.timer);
        return msg.type === "upload_ok" ? u.resolve(msg) : u.reject(new Error(msg.text || "Upload failed"));
      }
      case "error": return onError(msg);
    }
  }

  function onJoined(msg) {
    const first = !state.everJoined;
    state.joined = true;
    state.everJoined = true;
    state.retries = 0;
    state.me = msg.username;
    store.set("tcpchat.username", msg.username);
    state.users = new Set(msg.users || []);
    state.kinds = new Map(Object.entries(msg.kinds || {}));
    renderPeople();
    $("me-label").textContent = `you are ${msg.username}`;
    setConn("ok", "online");
    setComposerEnabled(true);
    startPings();

    if (first) {
      joinView.hidden = true;
      chatView.hidden = false;
      resetJoinButton();
      clearInterval(teaserTimer);
    } else {
      sysLine("Reconnected.");
    }
    const history = (msg.history || []).filter((m) => !state.seen.has(key(m)));
    if (history.length) {
      if (first) rule(`last ${history.length} message${history.length > 1 ? "s" : ""}`);
      history.forEach((m) => addChat(m, { history: true }));
      if (first) rule("you joined");
    }
    if (first) input.focus();
    scrollToBottom();
  }

  function onChat(msg) {
    stopTyping(msg.from);
    if (msg.cid && msg.from === state.me && state.pending.has(msg.cid)) {
      confirmSent(state.pending.get(msg.cid), msg);    // our own message came back from the server
      return;
    }
    if (state.seen.has(key(msg))) return;
    addChat(msg, {});
    if (msg.from === state.me) return;
    const mentioned = msg.type === "message" && mentionsMe(msg.text);
    if (msg.type === "private" || mentioned) {
      notify(msg.type === "private" ? `Private message from ${msg.from}` : `${msg.from} mentioned you`,
             msg.text || describe(msg.attachment));
    }
  }

  function onAck(msg) {
    const node = state.pending.get(msg.cid);
    if (!node) return;
    state.pending.delete(msg.cid);
    const n = msg.delivered_to;
    const to = node.dataset.to;
    setTicks(node, "delivered", to ? (n ? `Delivered to ${to}` : `${to} is offline`)
      : n === 0 ? "On the server · nobody else online" : `Delivered to ${n} ${n === 1 ? "person" : "people"}`);
  }

  function onReaction(msg) {
    const node = messages.querySelector(`.msg[data-mid="${Number(msg.mid)}"]`);
    if (!node) return;
    node._reactions = node._reactions || {};
    if (msg.users.length) node._reactions[msg.emoji] = msg.users; else delete node._reactions[msg.emoji];
    renderReactions(node);
    if (msg.by !== state.me && node.classList.contains("mine") && msg.users.includes(msg.by)) {
      notify(`${msg.by} reacted ${msg.emoji}`, "to your message", true);
    }
  }

  function onSystem(msg) {
    if (msg.event === "join" && msg.username) {
      state.users.add(msg.username);
      if (msg.client) state.kinds.set(msg.username, msg.client);
    }
    if (msg.event === "leave" && msg.username) {
      state.users.delete(msg.username);
      stopTyping(msg.username);
      if (call.peer === msg.username && call.state !== "idle" && call.state !== "active") endCall(`${msg.username} left the chat`);
    }
    if (msg.event === "join" || msg.event === "leave") renderPeople();
    if (msg.event === "leave" && msg.username === state.dmTarget) setDm(null);
    if (msg.event === "shutdown") return sysLine("The server is restarting. You'll be reconnected automatically.", "err");
    const how = msg.event === "join" && msg.client === "terminal" ? " (terminal)" : "";
    sysLine((msg.text || "") + how);
  }

  function onError(msg) {
    if (!state.joined) {
      if (state.everJoined && msg.code === "username_taken") {
        state.ws.onclose = null;
        state.ws.close();
        scheduleReconnect("Reconnecting…");
        return;
      }
      if (state.everJoined && (msg.code === "server_unreachable" || msg.code === "shutting_down")) return;
      if (state.everJoined) return backToJoin(msg.text || "Couldn't rejoin.");
      return showJoinError(msg.text || "Couldn't join.");
    }
    if (msg.code === "rate_limited") return toast("Slow down a little: max 20 messages per 10 seconds.");
    sysLine(msg.text || "Something went wrong", "err");
  }

  const key = (m) => `${m.ts}|${m.from}|${m.type}|${m.text}|${m.attachment ? m.attachment.url : ""}`;
  const mentionsMe = (text) => !!state.me && new RegExp(`(^|\\W)@${state.me}\\b`, "i").test(text || "");
  const describe = (att) => att ? ({ voice: "🎤 Voice note", image: "🖼️ Image", gif: "GIF" }[att.kind] || "Attachment") : "";

  // ------------------------------------------------------------ rendering --
  const nearBottom = () => messages.scrollHeight - messages.scrollTop - messages.clientHeight < 120;
  function scrollToBottom() { messages.scrollTop = messages.scrollHeight; jump.hidden = true; }
  function append(node, stick) {
    const atBottom = stick || nearBottom();
    empty.hidden = true;
    messages.appendChild(node);
    if (atBottom) scrollToBottom(); else jump.hidden = false;
  }
  jump.addEventListener("click", scrollToBottom);
  messages.addEventListener("scroll", () => { if (nearBottom()) jump.hidden = true; });

  function sysLine(text, cls) {
    state.last = null;
    append(el("div", "sys" + (cls ? " " + cls : ""), text), false);
  }
  function rule(text) {
    state.last = null;
    append(el("div", "history-rule", text), false);
  }
  const parseTime = (ts) => { const d = ts ? new Date(ts) : new Date(); return isNaN(d) ? new Date() : d; };

  function addChat(msg, { history = false, pending = false } = {}) {
    state.seen.add(key(msg));
    const when = parseTime(msg.ts);
    const day = when.toDateString();
    if (day !== state.lastDay) {
      state.lastDay = day;
      const today = new Date().toDateString();
      state.last = null;
      append(el("div", "day", day === today ? "Today" :
        when.toLocaleDateString(undefined, { weekday: "long", day: "numeric", month: "short" })), false);
    }

    const mine = msg.from === state.me;
    const isPrivate = msg.type === "private";
    const prev = state.last;
    const cont = prev && prev.from === msg.from && prev.kind === msg.type && prev.to === msg.to &&
      when - prev.time < GROUP_WINDOW_MS && !msg.reply_to;

    const node = el("div", "msg" + (mine ? " mine" : "") + (isPrivate ? " private" : "") +
      (cont ? " cont" : "") + (history ? " history" : "") + (pending ? " pending" : ""));
    if (!mine && !isPrivate && mentionsMe(msg.text)) node.classList.add("mention");
    if (msg.mid) node.dataset.mid = msg.mid;
    if (msg.cid) node.dataset.cid = msg.cid;
    if (isPrivate && mine) node.dataset.to = msg.to;

    node.appendChild(avatar(msg.from));
    const body = el("div", "body");
    const head = el("div", "head");
    const who = el("span", "who", mine ? "you" : msg.from);
    if (!mine) who.style.color = colorFor(msg.from);
    head.appendChild(who);
    if (isPrivate) head.appendChild(el("span", "dm-label", mine ? `→ ${msg.to} 🔒` : "→ you 🔒"));
    const time = el("time", "time", when.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" }));
    time.dateTime = when.toISOString();
    time.title = when.toLocaleString();
    head.appendChild(time);

    const bubble = el("div", "bubble");
    if (msg.reply_to) bubble.appendChild(quoteBlock(msg.reply_to));
    if (msg.attachment) {
      const media = attachmentView(msg.attachment);
      if (media) bubble.appendChild(media);
      if (!msg.text && msg.attachment.kind !== "voice") bubble.classList.add("media-only");
    }
    const text = el("div", "text");
    linkify(text, msg.text || "");
    bubble.appendChild(text);

    const meta = el("div", "reactions");
    body.append(head, bubble, meta);
    if (mine) {
      const ticks = el("span", "ticks", pending ? "🕓" : "✓");
      ticks.title = pending ? "Sending…" : "On the server";
      body.appendChild(ticks);
    }
    node.appendChild(body);
    node._reactions = msg.reactions ? { ...msg.reactions } : {};
    renderReactions(node);
    if (msg.mid) addActions(node, msg);

    state.last = { from: msg.from, kind: msg.type, to: msg.to, time: when };
    append(node, mine && !history);

    if (!history && !mine && document.hidden) {
      state.unread += 1;
      document.title = `(${state.unread}) TCP Chat`;
    }
    return node;
  }

  function confirmSent(node, msg) {
    node.classList.remove("pending");
    state.seen.add(key(msg));
    if (msg.mid) {
      node.dataset.mid = msg.mid;
      addActions(node, msg);
    }
    setTicks(node, "sent", "On the server");
  }
  function setTicks(node, status, title) {
    const t = node.querySelector(".ticks");
    if (!t) return;
    t.textContent = status === "delivered" ? "✓✓" : status === "failed" ? "!" : status === "sending" ? "🕓" : "✓";
    t.className = "ticks " + status;
    t.title = title || "";
  }
  function markFailed(node, why) {
    node.classList.remove("pending");
    node.classList.add("failed");
    setTicks(node, "failed", why || "Not sent");
  }

  function quoteBlock(q) {
    const b = el("button", "quote");
    b.type = "button";
    b.appendChild(el("strong", "", q.from === state.me ? "you" : q.from));
    b.appendChild(document.createTextNode(q.text || describe({ kind: q.kind }) || "…"));
    b.addEventListener("click", () => {
      const target = messages.querySelector(`.msg[data-mid="${Number(q.mid)}"]`);
      if (!target) return toast("That message is no longer on screen");
      target.scrollIntoView({ behavior: "smooth", block: "center" });
      target.classList.remove("flash");
      void target.offsetWidth;
      target.classList.add("flash");
    });
    return b;
  }

  function addActions(node, msg) {
    if (node.querySelector(".actions") || node.classList.contains("private")) return;
    const bar = el("div", "actions");
    for (const emo of REACTIONS) {
      const b = el("button", "", emo);
      b.type = "button";
      b.title = `React ${emo}`;
      b.addEventListener("click", () => { send({ type: "react", mid: Number(node.dataset.mid), emoji: emo }); node.classList.remove("show-actions"); });
      bar.appendChild(b);
    }
    const r = el("button", "reply-btn", "Reply");
    r.type = "button";
    r.addEventListener("click", () => {
      node.classList.remove("show-actions");
      setReply({ mid: Number(node.dataset.mid), from: msg.from, text: (msg.text || describe(msg.attachment)).slice(0, 80) });
    });
    bar.appendChild(r);
    node.appendChild(bar);
  }
  // Touch screens have no hover: tap a message to show its action bar.
  messages.addEventListener("click", (e) => {
    if (e.target.closest("a, button, img, .voice")) return;
    const node = e.target.closest(".msg");
    messages.querySelectorAll(".msg.show-actions").forEach((m) => { if (m !== node) m.classList.remove("show-actions"); });
    if (node && node.querySelector(".actions") && matchMedia("(hover: none)").matches) node.classList.toggle("show-actions");
  });

  function renderReactions(node) {
    const box = node.querySelector(".reactions");
    box.replaceChildren();
    for (const emo of REACTIONS) {
      const users = (node._reactions || {})[emo];
      if (!users || !users.length) continue;
      const chip = el("button", "react-chip" + (users.includes(state.me) ? " me" : ""));
      chip.type = "button";
      chip.title = users.join(", ");
      chip.append(emo, el("span", "", String(users.length)));
      chip.addEventListener("click", () => send({ type: "react", mid: Number(node.dataset.mid), emoji: emo }));
      box.appendChild(chip);
    }
  }

  function linkify(container, text) {
    const re = /\bhttps?:\/\/[^\s<>"']+/gi;
    let last = 0, m;
    while ((m = re.exec(text))) {
      let url = m[0];
      const trail = url.match(/[.,!?;:)\]]+$/);
      if (trail) url = url.slice(0, -trail[0].length);
      container.appendChild(document.createTextNode(text.slice(last, m.index)));
      const a = el("a", "", url);
      a.href = url;
      a.target = "_blank";
      a.rel = "noopener noreferrer nofollow";
      container.appendChild(a);
      last = m.index + url.length;
      re.lastIndex = last;
    }
    container.appendChild(document.createTextNode(text.slice(last)));
  }

  function attachmentView(att) {
    const url = safeUrl(att.url);
    if (!url) return null;
    if (att.kind === "voice") return voicePlayer(att, url);
    const img = el("img", "media-img");
    img.src = url;
    img.alt = att.kind === "gif" ? "GIF" : "Image";
    img.loading = "lazy";
    if (att.w && att.h) {
      // Reserve the right space before the image loads, capped at 320 px.
      const scale = Math.min(1, 320 / att.w, 320 / att.h);
      img.style.width = `${Math.round(att.w * scale)}px`;
      img.style.aspectRatio = `${att.w} / ${att.h}`;
    }
    img.addEventListener("click", () => { $("lightbox-img").src = url; $("lightbox").hidden = false; });
    img.addEventListener("error", () => { img.replaceWith(el("span", "muted small", "(file expired)")); }, { once: true });
    return img;
  }
  $("lightbox").addEventListener("click", () => { $("lightbox").hidden = true; });

  const PLAY = '<svg viewBox="0 0 24 24"><path d="M8 5v14l11-7z"/></svg>';
  const PAUSE = '<svg viewBox="0 0 24 24"><path d="M7 5h4v14H7zM13 5h4v14h-4z"/></svg>';
  function voicePlayer(att, url) {
    const wrap = el("div", "voice");
    const btn = el("button", "play");
    btn.type = "button";
    btn.innerHTML = PLAY;                      // fixed markup, no user data
    btn.setAttribute("aria-label", "Play voice note");
    const wave = el("div", "wave");
    const peaks = Array.isArray(att.peaks) && att.peaks.length ? att.peaks : Array(32).fill(30);
    const bars = peaks.map((p) => { const i = el("i"); i.style.height = `${Math.max(8, p)}%`; wave.appendChild(i); return i; });
    const total = att.duration || 0;
    const dur = el("span", "dur", total ? fmtDur(total) : "0:00");
    wrap.append(btn, wave, dur);

    const audio = new Audio();
    audio.preload = "metadata";
    audio.src = url;
    const length = () => (isFinite(audio.duration) && audio.duration > 0 ? audio.duration : total) || 1;
    const paint = () => {
      const frac = audio.currentTime / length();
      const done = Math.round(frac * bars.length);
      bars.forEach((b, i) => b.classList.toggle("done", i < done));
      dur.textContent = fmtDur(audio.paused && audio.currentTime === 0 ? total || length() : audio.currentTime);
    };
    btn.addEventListener("click", () => {
      if (audio.paused) {
        if (state.playing && state.playing !== audio) state.playing.pause();
        state.playing = audio;
        audio.play().catch(() => toast("Couldn't play this voice note on this device"));
      } else audio.pause();
    });
    audio.addEventListener("play", () => { btn.innerHTML = PAUSE; });
    audio.addEventListener("pause", () => { btn.innerHTML = PLAY; });
    audio.addEventListener("timeupdate", paint);
    audio.addEventListener("ended", () => { audio.currentTime = 0; paint(); });
    audio.addEventListener("error", () => { dur.textContent = "expired"; btn.disabled = true; });
    wave.addEventListener("click", (e) => {
      const r = wave.getBoundingClientRect();
      audio.currentTime = ((e.clientX - r.left) / r.width) * length();
      paint();
    });
    return wrap;
  }

  function colorFor(name) {
    let h = 0;
    for (const ch of String(name).toLowerCase()) h = (h * 31 + ch.charCodeAt(0)) % 360;
    return `hsl(${h} 65% 62%)`;
  }
  function avatar(name) {
    const a = el("span", "avatar", String(name || "?").slice(0, 2).toUpperCase());
    a.style.background = colorFor(name);
    a.setAttribute("aria-hidden", "true");
    return a;
  }

  function renderPeople() {
    const names = [...state.users].sort((a, b) => a.localeCompare(b, undefined, { sensitivity: "base" }));
    peopleList.replaceChildren(...names.map((name) => {
      const li = el("li");
      const b = el("button");
      b.type = "button";
      const av = avatar(name);
      const kind = state.kinds.get(name);
      if (kind === "web" || kind === "terminal") {
        const dot = el("span", `kind-dot ${kind}`);
        dot.title = kind === "web" ? "Using the browser" : "Using the terminal client";
        av.appendChild(dot);
      }
      b.append(av, el("span", "name", name));
      if (name === state.me) {
        b.disabled = true;
        b.appendChild(el("span", "you", "you"));
      } else {
        if (state.typers.has(name)) b.appendChild(el("span", "is-typing", "typing…"));
        b.title = `Send ${name} a private message`;
        b.addEventListener("click", () => { setDm(name); togglePeople(false); input.focus(); });
      }
      li.appendChild(b);
      if (name !== state.me && kind === "web" && callsSupported()) {
        const c = el("button", "icon-btn call-btn");
        c.type = "button";
        c.title = `Call ${name}`;
        c.setAttribute("aria-label", `Call ${name}`);
        c.innerHTML = PHONE;                 // fixed markup, no user data
        c.addEventListener("click", () => { togglePeople(false); startCall(name); });
        li.appendChild(c);
      }
      return li;
    }));
    const n = names.length;
    $("online-count").textContent = `${n} online`;
    $("people-count").textContent = n;
    $("people-count-badge").textContent = n;
  }

  // -------------------------------------------------------------- typing --
  function onTyping(msg) {
    if (msg.from === state.me) return;
    const prev = state.typers.get(msg.from);
    if (prev) clearTimeout(prev.timer);
    state.typers.set(msg.from, { private: !!msg.private, timer: setTimeout(() => stopTyping(msg.from), 3500) });
    renderTyping();
    if (!prev) renderPeople();
  }
  function stopTyping(name) {
    const t = state.typers.get(name);
    if (!t) return;
    clearTimeout(t.timer);
    state.typers.delete(name);
    renderTyping();
    renderPeople();
  }
  function renderTyping() {
    const names = [...state.typers.keys()];
    const box = $("typing");
    if (!names.length) { box.textContent = ""; return; }
    const priv = names.length === 1 && state.typers.get(names[0]).private ? " (to you)" : "";
    box.textContent = names.length === 1 ? `${names[0]} is typing${priv}…`
      : names.length === 2 ? `${names[0]} and ${names[1]} are typing…`
      : `${names.length} people are typing…`;
  }
  function sendTyping() {
    const now = Date.now();
    if (now - state.lastTypingSent < 1500 || !state.joined) return;
    state.lastTypingSent = now;
    send(state.dmTarget ? { type: "typing", to: state.dmTarget } : { type: "typing" });
  }

  // ------------------------------------------------------------ composer --
  function setDm(name) {
    state.dmTarget = name;
    $("dm-chip").hidden = !name;
    $("dm-target").textContent = name || "";
    if (name) setReply(null);
    input.placeholder = name ? `Private message to ${name}` : "Message #general";
  }
  $("dm-cancel").addEventListener("click", () => { setDm(null); input.focus(); });

  function setReply(r) {
    if (r && state.dmTarget) setDm(null);
    state.replyTo = r;
    $("reply-chip").hidden = !r;
    if (r) {
      $("reply-who").textContent = r.from === state.me ? "yourself" : r.from;
      $("reply-text").textContent = r.text ? `“${r.text}”` : "";
      input.focus();
    }
  }
  $("reply-cancel").addEventListener("click", () => setReply(null));

  function setComposerEnabled(on) {
    input.disabled = !on;
    sendForm.querySelectorAll("button").forEach((b) => { b.disabled = !on; });
    if (!on) input.placeholder = "Waiting for connection…";
    else setDm(state.dmTarget);
  }

  function autosize() {
    input.style.height = "auto";
    input.style.height = Math.min(input.scrollHeight, 160) + "px";
    const left = MAX_TEXT - input.value.length;
    counter.textContent = left < 300 ? `${left}` : "";
    counter.classList.toggle("near", left < 100);
    sendForm.classList.toggle("has-text", input.value.trim().length > 0 || !canRecord());
  }
  input.addEventListener("input", () => {
    autosize();
    if (input.value.trim() && !input.value.startsWith("/")) sendTyping();
  });
  input.addEventListener("keydown", (e) => {
    if (e.key === "Enter" && !e.shiftKey && !e.isComposing) {
      e.preventDefault();
      sendForm.requestSubmit();
    } else if (e.key === "Escape") {
      if (state.replyTo) setReply(null); else if (state.dmTarget) setDm(null);
    }
  });

  sendForm.addEventListener("submit", (e) => {
    e.preventDefault();
    const raw = input.value;
    const text = raw.trim();
    if (!text || !state.joined) return;
    if (text.startsWith("/") && runCommand(text)) { input.value = ""; autosize(); return; }
    transmit(outgoing({ text: raw.trimEnd() }));
    input.value = "";
    autosize();
  });

  // An outgoing message is drawn at once (pending), then confirmed when the
  // server echoes it back, then marked delivered when the server's ack arrives.
  function outgoing({ text = "", attachment = null }) {
    const ctx = { cid: newId("c"), to: state.dmTarget, reply: state.dmTarget ? null : state.replyTo, text, attachment };
    ctx.node = addChat({
      type: ctx.to ? "private" : "message", from: state.me, to: ctx.to || undefined,
      text, attachment: attachment || undefined, reply_to: ctx.reply || undefined,
      ts: new Date().toISOString(), cid: ctx.cid,
    }, { pending: true });
    state.pending.set(ctx.cid, ctx.node);
    setReply(null);
    return ctx;
  }
  function transmit(ctx, attachment) {
    const payload = ctx.to ? { type: "private", to: ctx.to, text: ctx.text, cid: ctx.cid }
      : { type: "message", text: ctx.text, cid: ctx.cid };
    if (attachment || ctx.attachment) payload.attachment = attachment || ctx.attachment;
    if (ctx.reply) payload.reply_to = ctx.reply.mid;
    if (!send(payload)) return markFailed(ctx.node, "Not connected");
    setTimeout(() => { if (ctx.node.classList.contains("pending")) markFailed(ctx.node, "No reply from the server"); }, 10000);
  }

  function runCommand(line) {
    const [cmd, ...rest] = line.split(" ");
    switch (cmd.toLowerCase()) {
      case "/msg": {
        const to = rest.shift();
        const text = rest.join(" ").trim();
        if (!to || !text) { sysLine("Usage: /msg <user> <text>", "err"); return true; }
        const saved = state.dmTarget;
        state.dmTarget = to;
        transmit(outgoing({ text }));
        state.dmTarget = saved;
        return true;
      }
      case "/users": send({ type: "users" }); return true;
      case "/call": {
        const who = rest[0];
        if (!who) { sysLine("Usage: /call <user>", "err"); return true; }
        startCall([...state.users].find((u) => u.toLowerCase() === who.toLowerCase()) || who);
        return true;
      }
      case "/inspect": toggleInspector(true); return true;
      case "/stats": window.open("/stats", "_blank", "noopener"); return true;
      case "/clear":
        messages.replaceChildren(empty);
        empty.hidden = false;
        state.last = null; state.lastDay = null;
        return true;
      case "/quit": case "/leave": leave(); return true;
      case "/help": {
        state.last = null;
        append(el("div", "sys help",
          "/msg <user> <text>   private message\n" +
          "/users               who is online\n" +
          "/call <user>         voice call (switch the camera on during the call)\n" +
          "/inspect             open the network inspector\n" +
          "/stats               open the live server dashboard\n" +
          "/clear               clear your screen (only for you)\n" +
          "/quit                leave the room\n" +
          "Hover (or tap) a message to react or reply. Tap a name to message them privately.\n" +
          "Click the mic to record a voice note, then the send button when you're done."), true);
        return true;
      }
      default: return false;
    }
  }

  // --------------------------------------------------------------- emoji --
  const emojiPop = $("emoji-pop"), gifPop = $("gif-pop");
  EMOJI.forEach((e) => {
    const b = el("button", "", e);
    b.type = "button";
    b.addEventListener("click", () => {
      const s = input.selectionStart ?? input.value.length, t = input.selectionEnd ?? s;
      input.value = input.value.slice(0, s) + e + input.value.slice(t);
      input.selectionStart = input.selectionEnd = s + e.length;
      input.focus();
      autosize();
    });
    emojiPop.appendChild(b);
  });
  $("emoji-btn").addEventListener("click", (e) => { e.stopPropagation(); gifPop.hidden = true; emojiPop.hidden = !emojiPop.hidden; });
  document.addEventListener("click", (e) => {
    if (!e.target.closest("#emoji-pop, #emoji-btn")) emojiPop.hidden = true;
    if (!e.target.closest("#gif-pop, #gif-btn")) gifPop.hidden = true;
  });

  // ------------------------------------------------------------- uploads --
  function applyInfo() {
    const up = (state.info && state.info.uploads) || [];
    $("attach-btn").hidden = !up.includes("image") && !up.includes("gif");
    $("gif-btn").hidden = !(state.info && state.info.gif_search);
    $("mic-btn").hidden = !canRecord();
    autosize();
  }
  function canRecord() {
    const up = (state.info && state.info.uploads) || [];
    return up.includes("voice") && !!(navigator.mediaDevices && navigator.mediaDevices.getUserMedia && window.MediaRecorder);
  }

  // Binary frame: 4-byte header length, JSON header, then the file bytes.
  async function upload(kind, blob) {
    const max = (state.info && state.info.max_upload) || 3 * 1024 * 1024;
    if (blob.size > max) throw new Error(`Files must be under ${Math.floor(max / 1048576)} MB`);
    const id = newId("u");
    const header = utf8.encode(JSON.stringify({ type: "upload", id, kind }));
    const frame = new Uint8Array(4 + header.length + blob.size);
    new DataView(frame.buffer).setUint32(0, header.length);
    frame.set(header, 4);
    frame.set(new Uint8Array(await blob.arrayBuffer()), 4 + header.length);
    if (!state.ws || state.ws.readyState !== WebSocket.OPEN) throw new Error("Not connected");
    return new Promise((resolve, reject) => {
      const timer = setTimeout(() => { state.uploads.delete(id); reject(new Error("Upload timed out")); }, 60000);
      state.uploads.set(id, { resolve, reject, timer });
      state.ws.send(frame);
      logFrame("gwout", { type: "upload", id, kind, mime: blob.type, size: blob.size, note: "binary frame to the gateway, not sent over TCP" },
               null, frame.length);
    });
  }

  async function sendMedia(kind, blob, extra) {
    const local = URL.createObjectURL(blob);
    const ctx = outgoing({ attachment: { kind, url: local, ...extra } });
    setTicks(ctx.node, "sending", "Uploading…");
    try {
      const res = await upload(kind, blob);
      transmit(ctx, { kind, url: res.url, ...extra });
    } catch (err) {
      markFailed(ctx.node, err.message);
      toast(err.message);
    }
  }

  async function sendImageFile(file) {
    if (!file || !/^image\/(png|jpeg|webp|gif)$/.test(file.type)) return toast("Only PNG, JPEG, WebP and GIF images can be sent");
    const isGif = file.type === "image/gif";
    const up = (state.info && state.info.uploads) || [];
    if (!up.includes(isGif ? "gif" : "image")) return toast("Image sharing is turned off on this server");
    try {
      const { blob, w, h } = isGif ? { blob: file, ...(await dims(file)) } : await shrink(file);
      sendMedia(isGif ? "gif" : "image", blob, { w, h });
    } catch {
      toast("Couldn't read that image");
    }
  }
  function dims(blob) {
    return new Promise((resolve, reject) => {
      const img = new Image();
      const u = URL.createObjectURL(blob);
      img.onload = () => { resolve({ w: img.naturalWidth, h: img.naturalHeight, img }); URL.revokeObjectURL(u); };
      img.onerror = reject;
      img.src = u;
    });
  }
  // Big photos are scaled down in the browser before upload (max 1600 px).
  async function shrink(file) {
    const { w, h, img } = await dims(file);
    const scale = Math.min(1, 1600 / Math.max(w, h));
    if (scale === 1 && file.size < 1.2 * 1048576) return { blob: file, w, h };
    const c = document.createElement("canvas");
    c.width = Math.round(w * scale);
    c.height = Math.round(h * scale);
    c.getContext("2d").drawImage(img, 0, 0, c.width, c.height);
    const blob = await new Promise((r) => c.toBlob(r, "image/webp", 0.85));
    const out = blob && blob.type === "image/webp" ? blob : await new Promise((r) => c.toBlob(r, "image/jpeg", 0.85));
    return { blob: out, w: c.width, h: c.height };
  }

  $("attach-btn").addEventListener("click", () => $("file-input").click());
  $("file-input").addEventListener("change", (e) => { sendImageFile(e.target.files[0]); e.target.value = ""; });
  input.addEventListener("paste", (e) => {
    const file = [...(e.clipboardData?.files || [])].find((f) => f.type.startsWith("image/"));
    if (file) { e.preventDefault(); sendImageFile(file); }
  });
  let dragDepth = 0;
  chatView.addEventListener("dragenter", (e) => {
    if (![...(e.dataTransfer?.types || [])].includes("Files")) return;
    dragDepth += 1;
    $("drop-hint").hidden = false;
    messages.classList.add("dragging");
  });
  chatView.addEventListener("dragleave", () => {
    dragDepth = Math.max(0, dragDepth - 1);
    if (!dragDepth) { $("drop-hint").hidden = true; messages.classList.remove("dragging"); }
  });
  chatView.addEventListener("dragover", (e) => e.preventDefault());
  chatView.addEventListener("drop", (e) => {
    e.preventDefault();
    dragDepth = 0;
    $("drop-hint").hidden = true;
    messages.classList.remove("dragging");
    const file = [...(e.dataTransfer?.files || [])].find((f) => f.type.startsWith("image/"));
    if (file && state.joined) sendImageFile(file);
  });

  // ----------------------------------------------------------- GIF search --
  let gifTimer;
  $("gif-btn").addEventListener("click", (e) => {
    e.stopPropagation();
    emojiPop.hidden = true;
    gifPop.hidden = !gifPop.hidden;
    if (!gifPop.hidden) { $("gif-search").focus(); if (!$("gif-grid").childElementCount) searchGifs(""); }
  });
  $("gif-search").addEventListener("input", (e) => {
    clearTimeout(gifTimer);
    gifTimer = setTimeout(() => searchGifs(e.target.value), 350);
  });
  async function searchGifs(q) {
    const grid = $("gif-grid");
    grid.replaceChildren(el("p", "", "Loading…"));
    try {
      const res = await fetch(`/api/gifs?q=${encodeURIComponent(q)}`);
      const data = await res.json();
      if (!res.ok) throw new Error(data.error);
      grid.replaceChildren(...data.results.map((g) => {
        const b = el("button");
        b.type = "button";
        b.title = g.title || "GIF";
        const img = el("img");
        img.src = g.preview;
        img.alt = g.title || "GIF";
        img.loading = "lazy";
        b.appendChild(img);
        b.addEventListener("click", () => {
          gifPop.hidden = true;
          transmit(outgoing({ attachment: { kind: "gif", url: g.url, w: g.w, h: g.h } }));
        });
        return b;
      }));
      if (!data.results.length) grid.replaceChildren(el("p", "", "No GIFs found"));
    } catch (err) {
      grid.replaceChildren(el("p", "", err.message || "GIF search is unavailable"));
    }
  }

  // --------------------------------------------------------- voice notes --
  const rec = { media: null, stream: null, chunks: [], levels: [], timer: null, started: 0, analyser: null, source: null };
  $("mic-btn").addEventListener("click", startRecording);
  $("rec-cancel").addEventListener("click", () => stopRecording(false));
  $("rec-send").addEventListener("click", () => stopRecording(true));

  function pickMime() {
    for (const m of ["audio/webm;codecs=opus", "audio/ogg;codecs=opus", "audio/mp4", "audio/webm"]) {
      if (MediaRecorder.isTypeSupported && MediaRecorder.isTypeSupported(m)) return m;
    }
    return "";
  }
  async function startRecording() {
    if (!canRecord()) return toast("Voice notes need a newer browser");
    if (!window.isSecureContext) return toast("Voice notes need HTTPS");
    try {
      rec.stream = await navigator.mediaDevices.getUserMedia({ audio: { echoCancellation: true, noiseSuppression: true } });
    } catch {
      return toast("Microphone permission was denied");
    }
    const mime = pickMime();
    rec.media = new MediaRecorder(rec.stream, mime ? { mimeType: mime, audioBitsPerSecond: 32000 } : undefined);
    rec.chunks = [];
    rec.levels = [];
    rec.media.ondataavailable = (e) => { if (e.data.size) rec.chunks.push(e.data); };
    const ctx = unlockAudio();
    if (ctx) {
      rec.source = ctx.createMediaStreamSource(rec.stream);
      rec.analyser = ctx.createAnalyser();
      rec.analyser.fftSize = 512;
      rec.source.connect(rec.analyser);
    }
    const wave = $("rec-wave");
    wave.replaceChildren();
    const buf = new Uint8Array(512);
    rec.started = performance.now();
    rec.timer = setInterval(() => {
      const secs = (performance.now() - rec.started) / 1000;
      $("rec-time").textContent = fmtDur(secs);
      let level = 20;
      if (rec.analyser) {
        rec.analyser.getByteTimeDomainData(buf);
        let sum = 0;
        for (const v of buf) sum += ((v - 128) / 128) ** 2;
        level = Math.min(100, Math.sqrt(sum / buf.length) * 400);
      }
      rec.levels.push(level);
      const bar = el("i");
      bar.style.height = `${Math.max(8, level)}%`;
      wave.appendChild(bar);
      if (wave.childElementCount > 90) wave.firstChild.remove();
      if (secs >= MAX_VOICE_SECONDS) stopRecording(true);
    }, 100);
    rec.media.start(250);
    sendForm.hidden = true;
    $("recorder").hidden = false;
  }
  function stopRecording(keep) {
    if (!rec.media) return;
    clearInterval(rec.timer);
    const media = rec.media, levels = rec.levels;
    const duration = (performance.now() - rec.started) / 1000;
    rec.media = null;
    media.onstop = () => {
      rec.stream.getTracks().forEach((t) => t.stop());
      if (rec.source) rec.source.disconnect();
      rec.source = rec.analyser = null;
      if (!keep) return;
      if (duration < 0.8) return toast("Too short: hold on a bit longer");
      const blob = new Blob(rec.chunks, { type: media.mimeType || "audio/webm" });
      sendMedia("voice", blob, { duration: Math.round(duration * 10) / 10, peaks: shrinkPeaks(levels, 40) });
    };
    media.stop();
    $("recorder").hidden = true;
    sendForm.hidden = false;
    input.focus();
  }
  function shrinkPeaks(levels, n) {
    if (!levels.length) return [];
    const out = [];
    const size = levels.length / n;
    for (let i = 0; i < n; i++) {
      const slice = levels.slice(Math.floor(i * size), Math.max(Math.floor((i + 1) * size), Math.floor(i * size) + 1));
      out.push(slice.length ? Math.max(...slice) : 0);
    }
    const top = Math.max(...out, 1);
    return out.map((v) => Math.max(6, Math.min(100, Math.round((v / top) * 100))));
  }

  // ------------------------------------------------ sound + notifications --
  function unlockAudio() {
    try {
      state.audioCtx = state.audioCtx || new (window.AudioContext || window.webkitAudioContext)();
      if (state.audioCtx.state === "suspended") state.audioCtx.resume();
    } catch { state.audioCtx = null; }
    return state.audioCtx;
  }
  document.addEventListener("pointerdown", unlockAudio, { once: true });
  function beep(soft) {
    const ctx = state.audioCtx;
    if (!ctx || ctx.state !== "running") return;
    const t = ctx.currentTime;
    [[880, 0], [1320, 0.09]].forEach(([f, d]) => {
      const o = ctx.createOscillator(), g = ctx.createGain();
      o.frequency.value = f;
      o.type = "sine";
      g.gain.setValueAtTime(0.0001, t + d);
      g.gain.exponentialRampToValueAtTime(soft ? 0.05 : 0.12, t + d + 0.015);
      g.gain.exponentialRampToValueAtTime(0.0001, t + d + 0.16);
      o.connect(g).connect(ctx.destination);
      o.start(t + d);
      o.stop(t + d + 0.2);
    });
  }
  function notify(title, body, soft) {
    if (!state.soundOn) return;
    beep(soft);
    if (document.hidden && "Notification" in window && Notification.permission === "granted") {
      try { new Notification(title, { body, tag: "tcpchat", icon: "/favicon.svg" }); } catch { /* not allowed here */ }
    }
  }
  const soundBtn = $("sound-btn");
  soundBtn.setAttribute("aria-pressed", String(state.soundOn));
  soundBtn.addEventListener("click", () => {
    state.soundOn = !state.soundOn;
    store.set("tcpchat.sound", state.soundOn ? "on" : "off");
    soundBtn.setAttribute("aria-pressed", String(state.soundOn));
    unlockAudio();
    if (state.soundOn && "Notification" in window && Notification.permission === "default") Notification.requestPermission();
    toast(state.soundOn ? "Sounds on for mentions and private messages" : "Sounds off");
  });

  // ---------------------------------------------------- network inspector --
  const framesEl = $("frames");
  function toggleInspector(open) {
    state.ins.open = open;
    $("inspector").hidden = !open;
    chatView.classList.toggle("inspecting", open);
    document.body.classList.toggle("inspecting-open", open);
    $("inspector-btn").setAttribute("aria-pressed", String(open));
    if (open) { renderHops(); renderRtt(); renderCounters(); redrawFrames(); }
    if (state.joined) startPings();      // ping faster while the inspector is open
  }
  $("inspector-btn").addEventListener("click", () => toggleInspector(!state.ins.open));
  $("inspector-close").addEventListener("click", () => toggleInspector(false));
  $("frames-pause").addEventListener("click", (e) => {
    state.ins.paused = !state.ins.paused;
    e.target.textContent = state.ins.paused ? "Resume" : "Pause";
    if (!state.ins.paused) redrawFrames();
  });
  $("frames-clear").addEventListener("click", () => { state.ins.frames = []; framesEl.replaceChildren(); });
  $("hide-noise").addEventListener("change", redrawFrames);

  function logFrame(dir, obj, raw, bytes) {
    const n = state.ins.n;
    if (dir === "out" || dir === "gwout") { n.out += 1; n.bout += bytes; } else { n.in += 1; n.bin += bytes; }
    const f = { dir, obj, raw, bytes, t: new Date() };
    state.ins.frames.push(f);
    if (state.ins.frames.length > 400) state.ins.frames.shift();
    if (!state.ins.open) return;
    renderCounters();
    if (state.ins.paused || !showFrame(f)) return;
    framesEl.appendChild(frameRow(f, true));
    while (framesEl.childElementCount > 250) framesEl.firstChild.remove();
    if (framesEl.scrollHeight - framesEl.scrollTop - framesEl.clientHeight < 80) framesEl.scrollTop = framesEl.scrollHeight;
  }
  const showFrame = (f) => !($("hide-noise").checked && NOISE.has(f.obj.type));
  function redrawFrames() {
    framesEl.replaceChildren(...state.ins.frames.filter(showFrame).slice(-250).map((f) => frameRow(f, false)));
    framesEl.scrollTop = framesEl.scrollHeight;
  }
  function frameRow(f, fresh) {
    const li = el("li", fresh ? "new" : "");
    const row = el("button", "row");
    row.type = "button";
    const arrow = { out: ["↑", "out", "sent over TCP"], in: ["↓", "in", "received over TCP"],
      gw: ["↓", "gw", "from the gateway (not TCP)"], gwout: ["↑", "gw", "to the gateway (not TCP)"] }[f.dir];
    row.title = arrow[2];
    row.append(
      el("span", "t", f.t.toLocaleTimeString([], { hour12: false })),
      el("span", `dir ${arrow[1]}`, arrow[0]),
      el("span", "ty", f.obj.type + (f.obj.action ? ` · ${f.obj.action}` : "") + (f.dir.startsWith("gw") ? " · gateway" : "")),
      el("span", "b", fmtBytes(f.bytes)));
    row.addEventListener("click", () => {
      const open = li.querySelector(".detail");
      if (open) return open.remove();
      const d = el("div", "detail");
      d.appendChild(el("pre", "", JSON.stringify(f.obj, null, 2)));
      if (f.raw !== null && !f.dir.startsWith("gw")) d.appendChild(hexView(f.raw));
      li.appendChild(d);
    });
    li.appendChild(row);
    return li;
  }
  function hexView(raw) {
    const bytes = utf8.encode(raw + "\n");
    const box = el("div", "hex");
    box.appendChild(el("div", "muted", `On the TCP stream (${bytes.length} bytes${bytes.length > 96 ? ", first 96 shown" : ""}):`));
    const shown = bytes.length > 96 ? [...bytes.slice(0, 95), 0x0a] : [...bytes];
    shown.forEach((b, i) => {
      const isLast = i === shown.length - 1;
      const s = el("span", isLast ? "nl" : "", b.toString(16).padStart(2, "0"));
      if (isLast) s.title = "0x0A newline: end of this message";
      box.append(s, " ");
    });
    return box;
  }
  function renderCounters() {
    const n = state.ins.n;
    $("c-out").textContent = n.out;
    $("c-in").textContent = n.in;
    $("c-bout").textContent = fmtBytes(n.bout);
    $("c-bin").textContent = fmtBytes(n.bin);
  }
  function renderHops() {
    if (!state.ins.open) return;
    const info = state.info || {};
    const secure = location.protocol === "https:";
    const port = location.port || (secure ? "443" : "80");
    const items = [
      ["node", "Your browser", info.client_ip ? `IP ${info.client_ip}` : ""],
      ["link", `${secure ? "wss:// WebSocket inside TLS" : "ws:// WebSocket (not encrypted)"} · port ${port}`],
    ];
    if (info.via_proxy) items.push(["node", "Caddy", "HTTPS reverse proxy (TLS ends here)"], ["link", "plain WebSocket over loopback"]);
    items.push(
      ["node", "Web gateway", "WebSocket ↔ TCP bridge · stores uploads"],
      ["link", info.tcp_local ? `TCP ${info.tcp_local} → ${info.tcp_remote}` : "TCP"],
      ["node", "TCP chat server", `port ${(info.tcp_remote || ":5000").split(":").pop()} · newline-delimited JSON`]);
    $("hops").replaceChildren(...items.map(([kind, name, sub]) => {
      const li = el("li", kind === "link" ? "link" : "");
      const span = el("span");
      if (kind === "link") span.textContent = name;
      else { span.appendChild(el("span", "hop-name", name)); if (sub) span.appendChild(el("span", "hop-sub", sub)); }
      li.appendChild(span);
      return li;
    }));
  }
  function renderRtt() {
    if (!state.ins.open) return;
    const r = state.ins.rtts;
    const svg = $("rtt-chart");
    svg.replaceChildren();
    if (!r.length) { $("rtt-summary").textContent = "waiting…"; return; }
    const avg = r.reduce((a, b) => a + b, 0) / r.length;
    $("rtt-summary").textContent = `now ${Math.round(r[r.length - 1])} ms · avg ${Math.round(avg)} · min ${Math.round(Math.min(...r))} · max ${Math.round(Math.max(...r))}`;
    const top = Math.max(...r) * 1.2 || 1;
    const W = 300, H = 70, step = W / 59;
    const pts = r.map((v, i) => [W - (r.length - 1 - i) * step, H - 4 - (v / top) * (H - 14)]);
    const ns = "http://www.w3.org/2000/svg";
    const area = document.createElementNS(ns, "path");
    area.setAttribute("class", "area");
    area.setAttribute("d", `M${pts[0][0]},${H} ` + pts.map((p) => `L${p[0]},${p[1]}`).join(" ") + ` L${W},${H} Z`);
    const line = document.createElementNS(ns, "path");
    line.setAttribute("class", "line");
    line.setAttribute("d", pts.map((p, i) => `${i ? "L" : "M"}${p[0]},${p[1]}`).join(" "));
    const label = document.createElementNS(ns, "text");
    label.setAttribute("x", "4");
    label.setAttribute("y", "11");
    label.textContent = `${Math.round(top)} ms`;
    svg.append(area, line, label);
  }


  // --------------------------------------------------------------- calls --
  // Signalling (invite, accept, SDP offer/answer, ICE candidates) goes as
  // {"type":"call"} messages through the TCP chat server. The audio and video
  // themselves are WebRTC: RTP over UDP, browser to browser, or via the TURN
  // relay on the VM when no direct UDP path exists.
  const PHONE = '<svg viewBox="0 0 24 24"><path d="M5 4h4l2 5-2.5 1.5a11 11 0 0 0 5 5L15 13l5 2v4a2 2 0 0 1-2 2A16 16 0 0 1 3 6a2 2 0 0 1 2-2"/></svg>';
  const RING_TIMEOUT_MS = 30000;
  const call = {
    state: "idle",       // idle | outgoing | incoming | connecting | active
    id: null, peer: null, role: null, pc: null, local: null, camTrack: null, videoTx: null,
    pendingIce: [], ringTimer: null, ringTone: null, statsTimer: null, clock: null,
    started: 0, muted: false, video: false, remoteVideo: false, prev: null, everConnected: false,
  };
  const callEl = $("call"), remoteVideo = $("remote-video"), localVideo = $("local-video"), remoteAudio = $("remote-audio");

  function callsSupported() {
    return !!(window.RTCPeerConnection && navigator.mediaDevices && navigator.mediaDevices.getUserMedia && window.isSecureContext);
  }
  function sendCall(action, extra = {}) {
    return send({ type: "call", to: call.peer, call_id: call.id, action, ...extra });
  }
  function setCallStatus(text) { $("call-status").textContent = text; }

  function showCallUi() {
    callEl.hidden = false;
    callEl.className = `call-panel ${call.state === "incoming" ? "ringing" : call.state}` +
      (call.remoteVideo || call.video ? " has-video" : "") + (call.remoteVideo ? " remote-video" : "");
    $("call-name").textContent = call.peer;
    const av = $("call-avatar");
    av.textContent = String(call.peer).slice(0, 2).toUpperCase();
    av.style.background = colorFor(call.peer);
    $("call-accept").hidden = call.state !== "incoming";
    $("call-mute").hidden = $("call-cam").hidden = !(call.state === "active" || call.state === "connecting");
    $("call-end").setAttribute("aria-label", call.state === "incoming" ? "Decline call" : "End call");
    remoteVideo.hidden = !call.remoteVideo;
    localVideo.hidden = !call.video;
  }

  async function getMic() {
    return navigator.mediaDevices.getUserMedia({ audio: { echoCancellation: true, noiseSuppression: true, autoGainControl: true } });
  }

  async function startCall(name) {
    if (!callsSupported()) return toast("Calls need a modern browser on HTTPS");
    if (call.state !== "idle") return toast("You're already in a call");
    if (state.kinds.get(name) !== "web") return toast("Only people using the browser can take calls");
    unlockAudio();
    try { call.local = await getMic(); } catch { return toast("Allow the microphone to make calls"); }
    Object.assign(call, { id: newId("k"), peer: name, role: "caller", state: "outgoing", everConnected: false });
    setCallStatus("Calling…");
    showCallUi();
    startTone("ringback");
    if (!sendCall("invite", { video: false })) return endCall("Not connected to the chat");
    call.ringTimer = setTimeout(() => {
      if (call.state === "outgoing") { sendCall("cancel", { reason: "no_answer" }); endCall(`${name} didn't answer`); }
    }, RING_TIMEOUT_MS);
  }

  async function acceptCall() {
    if (call.state !== "incoming") return;
    stopTone();
    clearTimeout(call.ringTimer);
    unlockAudio();
    try { call.local = await getMic(); } catch {
      sendCall("decline", { reason: "no_mic" });
      return endCall("Allow the microphone to take calls");
    }
    call.state = "connecting";
    setCallStatus("Connecting…");
    showCallUi();
    sendCall("accept");
  }

  function hangUp() {
    if (call.state === "idle") return;
    const action = call.state === "incoming" ? "decline" : call.state === "outgoing" ? "cancel" : "end";
    sendCall(action);
    endCall(action === "decline" ? `You declined ${call.peer}'s call` : null);
  }

  async function onCall(msg) {
    const action = msg.action;
    if (action === "invite") {
      if (call.state !== "idle") {
        send({ type: "call", to: msg.from, call_id: msg.call_id, action: "busy" });
        sysLine(`Missed call from ${msg.from} (you were on another call)`, "call-note");
        return;
      }
      Object.assign(call, { id: msg.call_id, peer: msg.from, role: "callee", state: "incoming", everConnected: false });
      setCallStatus("is calling you…");
      showCallUi();
      startTone("ring");
      notify(`${msg.from} is calling`, "Voice call · TCP Chat");
      call.ringTimer = setTimeout(() => {
        if (call.state === "incoming") { sendCall("decline", { reason: "no_answer" }); endCall(`Missed call from ${msg.from}`); }
      }, RING_TIMEOUT_MS);
      return;
    }
    if (msg.call_id !== call.id) return;            // left over from an earlier call
    try {
      switch (action) {
        case "accept":
          if (call.role !== "caller" || call.state !== "outgoing") return;
          stopTone();
          clearTimeout(call.ringTimer);
          call.state = "connecting";
          setCallStatus("Connecting…");
          showCallUi();
          createPeer();
          call.local.getAudioTracks().forEach((t) => call.pc.addTrack(t, call.local));
          call.videoTx = call.pc.addTransceiver("video", { direction: "sendrecv" });
          await call.pc.setLocalDescription(await call.pc.createOffer());
          sendCall("offer", { sdp: call.pc.localDescription.toJSON() });
          return;
        case "offer":
          if (call.role !== "callee") return;
          createPeer();
          await call.pc.setRemoteDescription(msg.sdp);
          call.local.getAudioTracks().forEach((t) => call.pc.addTrack(t, call.local));
          call.videoTx = call.pc.getTransceivers().find((t) => t.receiver.track && t.receiver.track.kind === "video");
          if (call.videoTx) call.videoTx.direction = "sendrecv";
          await call.pc.setLocalDescription(await call.pc.createAnswer());
          sendCall("answer", { sdp: call.pc.localDescription.toJSON() });
          await flushIce();
          return;
        case "answer":
          await call.pc.setRemoteDescription(msg.sdp);
          await flushIce();
          return;
        case "ice":
          if (call.pc && call.pc.remoteDescription) await call.pc.addIceCandidate(msg.candidate);
          else call.pendingIce.push(msg.candidate);
          return;
        case "media":
          call.remoteVideo = !!msg.video;
          showCallUi();
          return;
        case "decline": return endCall(msg.reason === "no_answer" ? `${call.peer} didn't answer` : `${call.peer} declined the call`);
        case "busy": return endCall(`${call.peer} is on another call`);
        case "cancel": return endCall(call.state === "incoming" ? `Missed call from ${call.peer}` : null);
        case "end": return endCall(null);
        case "unavailable":
          return endCall(msg.reason === "not_web" ? `${call.peer} is on the terminal client and can't take calls` : `${call.peer} is offline`);
      }
    } catch (err) {
      sendCall("end", { reason: "error" });
      endCall(`Call failed: ${err.message || err}`);
    }
  }

  async function flushIce() {
    const list = call.pendingIce.splice(0);
    for (const c of list) { try { await call.pc.addIceCandidate(c); } catch { /* ignore stale candidates */ } }
  }

  function createPeer() {
    const servers = (state.info && state.info.ice_servers) || [{ urls: ["stun:stun.l.google.com:19302"] }];
    const pc = new RTCPeerConnection({ iceServers: servers });
    call.pc = pc;
    pc.onicecandidate = (e) => { if (e.candidate) sendCall("ice", { candidate: e.candidate.toJSON() }); };
    pc.ontrack = (e) => {
      const stream = e.streams[0] || new MediaStream([e.track]);
      if (e.track.kind === "audio") {
        remoteAudio.srcObject = stream;
        remoteAudio.play().catch(() => toast("Tap anywhere to hear the call"));
      } else {
        remoteVideo.srcObject = new MediaStream([e.track]);
      }
    };
    pc.onconnectionstatechange = () => {
      const st = pc.connectionState;
      if (st === "connected") {
        if (!call.everConnected) {
          call.everConnected = true;
          call.started = Date.now();
          call.clock = setInterval(() => setCallStatus(fmtDur((Date.now() - call.started) / 1000) +
            (state.joined ? "" : " · chat server offline, call still on UDP")), 1000);
          call.statsTimer = setInterval(readCallStats, 1000);
          sysLine(`📞 Call with ${call.peer} connected`, "call-note");
        }
        call.state = "active";
        setCallStatus(fmtDur((Date.now() - call.started) / 1000));
        showCallUi();
      } else if (st === "disconnected") {
        setCallStatus("Reconnecting…");
      } else if (st === "failed") {
        sendCall("end", { reason: "failed" });
        endCall(call.everConnected ? "Call dropped: the connection was lost"
          : "Couldn't connect the call: no UDP path between you (the relay may be blocked)");
      }
    };
  }

  async function toggleCamera() {
    if (!call.pc || !call.videoTx) return;
    const btn = $("call-cam");
    if (!call.video) {
      try {
        const cam = await navigator.mediaDevices.getUserMedia({ video: { width: { ideal: 640 }, height: { ideal: 480 }, facingMode: "user" } });
        call.camTrack = cam.getVideoTracks()[0];
      } catch { return toast("Allow the camera to turn video on"); }
      await call.videoTx.sender.replaceTrack(call.camTrack);   // no renegotiation needed
      localVideo.srcObject = new MediaStream([call.camTrack]);
      call.video = true;
    } else {
      await call.videoTx.sender.replaceTrack(null);
      if (call.camTrack) call.camTrack.stop();
      call.camTrack = null;
      call.video = false;
    }
    btn.setAttribute("aria-pressed", String(call.video));
    btn.setAttribute("aria-label", call.video ? "Turn camera off" : "Turn camera on");
    sendCall("media", { video: call.video });
    showCallUi();
  }

  function toggleMute() {
    if (!call.local) return;
    call.muted = !call.muted;
    call.local.getAudioTracks().forEach((t) => { t.enabled = !call.muted; });
    $("call-mute").setAttribute("aria-pressed", String(call.muted));
    $("call-mute").setAttribute("aria-label", call.muted ? "Unmute microphone" : "Mute microphone");
  }

  function endCall(note) {
    const peer = call.peer, secs = call.everConnected ? (Date.now() - call.started) / 1000 : 0;
    stopTone();
    clearTimeout(call.ringTimer);
    clearInterval(call.statsTimer);
    clearInterval(call.clock);
    if (call.pc) { try { call.pc.close(); } catch { /* already closed */ } }
    [call.local, call.camTrack && new MediaStream([call.camTrack])].forEach((s) => s && s.getTracks().forEach((t) => t.stop()));
    remoteAudio.srcObject = null;
    remoteVideo.srcObject = null;
    localVideo.srcObject = null;
    Object.assign(call, {
      state: "idle", id: null, peer: null, role: null, pc: null, local: null, camTrack: null, videoTx: null,
      pendingIce: [], muted: false, video: false, remoteVideo: false, prev: null, everConnected: false,
    });
    $("call-mute").setAttribute("aria-pressed", "false");
    $("call-cam").setAttribute("aria-pressed", "false");
    $("call-net").replaceChildren();
    callEl.hidden = true;
    $("ins-call").hidden = true;
    if (secs) sysLine(`📞 Call with ${peer} ended · ${fmtDur(secs)}`, "call-note");
    else if (note) sysLine(note, "call-note");
  }

  // Live numbers from the browser's WebRTC engine, once a second.
  async function readCallStats() {
    if (!call.pc) return;
    const report = await call.pc.getStats();
    let pairId = null, pair = null;
    const inbound = {}, outbound = {};
    report.forEach((r) => {
      if (r.type === "transport" && r.selectedCandidatePairId) pairId = r.selectedCandidatePairId;
      if (r.type === "candidate-pair" && (r.selected || (r.nominated && r.state === "succeeded")) && !pair) pair = r;
      if (r.type === "inbound-rtp") inbound[r.kind] = r;
      if (r.type === "outbound-rtp") outbound[r.kind] = r;
    });
    if (pairId) pair = report.get(pairId) || pair;
    if (!pair) return;
    const local = report.get(pair.localCandidateId) || {}, remote = report.get(pair.remoteCandidateId) || {};
    const relayed = local.candidateType === "relay" || remote.candidateType === "relay";
    const a = inbound.audio || {}, v = inbound.video || {}, out = outbound.audio || {};
    const now = performance.now();
    const prev = call.prev || { t: now - 1000, recv: a.packetsReceived || 0, lost: a.packetsLost || 0, bytes: 0, sent: out.packetsSent || 0 };
    const dt = Math.max(0.2, (now - prev.t) / 1000);
    const bytesNow = (a.bytesReceived || 0) + (v.bytesReceived || 0);
    const recvD = (a.packetsReceived || 0) - prev.recv, lostD = Math.max(0, (a.packetsLost || 0) - prev.lost);
    const loss = recvD + lostD > 0 ? (lostD / (recvD + lostD)) * 100 : 0;
    const kbps = Math.max(0, ((bytesNow - prev.bytes) * 8) / 1000 / dt);
    call.prev = { t: now, recv: a.packetsReceived || 0, lost: a.packetsLost || 0, bytes: bytesNow, sent: out.packetsSent || 0 };
    const rtt = pair.currentRoundTripTime !== undefined ? Math.round(pair.currentRoundTripTime * 1000) : null;
    const jitter = a.jitter !== undefined ? Math.round(a.jitter * 1000) : null;
    const transport = (local.protocol || "udp").toUpperCase();
    const path = relayed ? `relay (TURN${local.relayProtocol ? " via " + local.relayProtocol.toUpperCase() : ""})` : "direct, browser to browser";

    const net = $("call-net");
    net.replaceChildren(
      el("span", relayed ? "warn" : "good", `${transport} · ${relayed ? "via relay" : "direct"}`),
      document.createTextNode(` · ${rtt ?? "–"} ms · loss ${loss.toFixed(1)}% · ${Math.round(kbps)} kbps`));

    $("ins-call").hidden = false;
    $("ins-call-peer").textContent = `with ${call.peer}`;
    const cells = [
      ["Transport", `${transport} (RTP)`],
      ["Path", path],
      ["Your side", local.candidateType ? `${local.candidateType} candidate` : "–"],
      ["Their side", remote.candidateType ? `${remote.candidateType} candidate` : "–"],
      ["Round trip", rtt !== null ? `${rtt} ms` : "–"],
      ["Jitter", jitter !== null ? `${jitter} ms` : "–"],
      ["Packet loss", `${loss.toFixed(1)}% (${a.packetsLost || 0} total)`],
      ["Packets/s in · out", `${Math.round(recvD / dt)} · ${Math.round(((out.packetsSent || 0) - prev.sent) / dt)}`],
      ["Bitrate in", `${Math.round(kbps)} kbps`],
      ["Video in", v.frameWidth ? `${v.frameWidth}×${v.frameHeight} @ ${Math.round(v.framesPerSecond || 0)} fps` : "off"],
    ];
    $("ins-call-grid").replaceChildren(...cells.map(([k, val]) => {
      const d = el("div");
      d.append(el("span", "", k), el("strong", "", val));
      return d;
    }));
  }

  // Ring tones made with Web Audio (no sound files).
  function startTone(kind) {
    stopTone();
    const play = () => {
      const ctx = state.audioCtx;
      if (!ctx || ctx.state !== "running") return;
      const t = ctx.currentTime;
      const notes = kind === "ring" ? [[660, 0], [880, 0.18], [660, 0.5], [880, 0.68]] : [[440, 0], [480, 0]];
      notes.forEach(([f, d]) => {
        const o = ctx.createOscillator(), g = ctx.createGain();
        o.frequency.value = f;
        g.gain.setValueAtTime(0.0001, t + d);
        g.gain.exponentialRampToValueAtTime(kind === "ring" ? 0.12 : 0.04, t + d + 0.02);
        g.gain.exponentialRampToValueAtTime(0.0001, t + d + (kind === "ring" ? 0.16 : 1.2));
        o.connect(g).connect(ctx.destination);
        o.start(t + d);
        o.stop(t + d + 1.3);
      });
    };
    play();
    call.ringTone = setInterval(play, kind === "ring" ? 2000 : 3000);
  }
  function stopTone() { clearInterval(call.ringTone); call.ringTone = null; }

  $("call-accept").addEventListener("click", acceptCall);
  $("call-end").addEventListener("click", hangUp);
  $("call-mute").addEventListener("click", toggleMute);
  $("call-cam").addEventListener("click", toggleCamera);
  window.addEventListener("beforeunload", () => { if (call.state !== "idle") sendCall(call.state === "incoming" ? "decline" : "end"); });

  // --------------------------------------------------------------- leave --
  function leave() {
    state.leaving = true;
    send({ type: "leave" });
    if (state.ws) state.ws.close();
    backToJoin("");
  }
  function backToJoin(errorText) {
    state.leaving = true;
    clearTimeout(state.retryTimer);
    stopPings();
    if (rec.media) stopRecording(false);
    if (call.state !== "idle") hangUp();
    if (state.ws && state.ws.readyState <= WebSocket.OPEN) state.ws.close();
    toggleInspector(false);
    chatView.hidden = true;
    joinView.hidden = false;
    resetJoinButton();
    showJoinError(errorText);
    messages.replaceChildren(empty);
    empty.hidden = false;
    state.last = null; state.lastDay = null; state.seen.clear(); state.pending.clear();
    state.users.clear();
    state.typers.forEach((t) => clearTimeout(t.timer));
    state.typers.clear();
    renderTyping();
    setDm(null);
    setReply(null);
    checkServer();
    usernameInput.focus();
  }
  $("leave-btn").addEventListener("click", leave);

  // ------------------------------------------------------- people panel --
  function togglePeople(open) {
    chatView.classList.toggle("people-open", open);
    $("scrim").hidden = !open;
    $("people-toggle").setAttribute("aria-expanded", String(open));
  }
  $("people-toggle").addEventListener("click", () => togglePeople(!chatView.classList.contains("people-open")));
  $("scrim").addEventListener("click", () => togglePeople(false));

  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape") { $("lightbox").hidden = true; emojiPop.hidden = true; gifPop.hidden = true; }
  });
  document.addEventListener("visibilitychange", () => {
    if (!document.hidden) { state.unread = 0; document.title = "TCP Chat"; }
  });
  window.addEventListener("online", () => {
    if (state.everJoined && !state.joined && !state.leaving) { state.retries = 0; connect(); }
  });
  autosize();
})();
