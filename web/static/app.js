// Browser client for the TCP chat.
// It speaks the same JSON messages as client.py; the gateway turns each
// WebSocket message into one newline-terminated line on a TCP connection.
"use strict";

(() => {
  const USERNAME_RE = /^[A-Za-z0-9_]{2,20}$/;
  const MAX_TEXT = 2000;
  const PING_EVERY_MS = 15000;
  const GROUP_WINDOW_MS = 5 * 60 * 1000;

  const $ = (id) => document.getElementById(id);
  const joinView = $("join-view"), chatView = $("chat-view");
  const joinForm = $("join-form"), usernameInput = $("username"), joinBtn = $("join-btn"), joinError = $("join-error");
  const messages = $("messages"), empty = $("empty"), jump = $("jump");
  const input = $("input"), sendForm = $("send-form"), sendBtn = $("send-btn"), counter = $("counter");
  const peopleList = $("people-list"), conn = $("conn"), connText = $("conn-text");
  const dmChip = $("dm-chip"), dmTargetEl = $("dm-target");
  const toastEl = $("toast");

  const state = {
    ws: null,
    me: null,
    joined: false,          // got join_ok on the current socket
    everJoined: false,      // got join_ok at least once this session
    leaving: false,
    retries: 0,
    retryTimer: null,
    pingTimer: null,
    pings: [],              // send times of outstanding pings (pongs come back in order)
    users: new Set(),
    dmTarget: null,
    last: null,             // {from, kind, time, el} of last rendered chat message
    lastDay: null,
    seen: new Set(),        // de-duplicates history after a reconnect
    unread: 0,
  };

  // ------------------------------------------------------------ storage --
  const store = {
    get(k) { try { return localStorage.getItem(k); } catch { return null; } },
    set(k, v) { try { localStorage.setItem(k, v); } catch { /* private mode */ } },
  };

  // -------------------------------------------------------------- setup --
  const host = location.hostname || "localhost";
  $("terminal-cmd").textContent = `python client.py --host ${host} --username you`;
  usernameInput.value = store.get("tcpchat.username") || "";
  checkServer();

  async function checkServer() {
    const strip = $("server-status"), text = strip.querySelector(".status-text");
    try {
      const res = await fetch("/healthz", { cache: "no-store" });
      strip.className = "status-strip " + (res.ok ? "ok" : "bad");
      text.textContent = res.ok ? `Server online · ${host}` : "Chat server is offline right now";
    } catch {
      strip.className = "status-strip bad";
      text.textContent = "Can't reach the server";
    }
  }

  // --------------------------------------------------------------- join --
  joinForm.addEventListener("submit", (e) => {
    e.preventDefault();
    const name = usernameInput.value.trim();
    if (!USERNAME_RE.test(name)) {
      return showJoinError("Use 2–20 letters, numbers or underscores (no spaces).");
    }
    state.me = name;
    state.everJoined = false;
    state.leaving = false;
    state.retries = 0;
    joinBtn.disabled = true;
    joinBtn.textContent = "Joining…";
    showJoinError("");
    connect();
  });

  function showJoinError(msg) {
    joinError.textContent = msg;
    joinError.hidden = !msg;
  }

  function resetJoinButton() {
    joinBtn.disabled = false;
    joinBtn.textContent = "Join room";
  }

  // ---------------------------------------------------------- websocket --
  function connect() {
    clearTimeout(state.retryTimer);
    const scheme = location.protocol === "https:" ? "wss" : "ws";
    const ws = new WebSocket(`${scheme}://${location.host}/ws`);
    state.ws = ws;
    state.joined = false;
    setConn("wait", state.everJoined ? "reconnecting" : "connecting");

    ws.onopen = () => send({ type: "join", username: state.me });
    ws.onmessage = (ev) => {
      let msg;
      try { msg = JSON.parse(ev.data); } catch { return; }
      if (msg && typeof msg.type === "string") handle(msg);
    };
    ws.onclose = () => {
      if (state.ws !== ws) return;
      stopPings();
      state.joined = false;
      setComposerEnabled(false);
      if (state.leaving) return;
      if (!state.everJoined) {
        resetJoinButton();
        if (joinError.hidden) showJoinError("Couldn't connect to the chat server. Try again in a moment.");
        return;
      }
      scheduleReconnect();
    };
  }

  function scheduleReconnect(extraNote) {
    const delay = Math.min(15000, 1000 * 2 ** state.retries);
    state.retries += 1;
    if (state.retries > 12) {
      backToJoin("Lost connection to the server. Join again when it's back.");
      return;
    }
    setConn("bad", `retry in ${Math.round(delay / 1000)}s`);
    if (state.retries === 1) sysLine(extraNote || "Connection lost. Reconnecting…", "err");
    state.retryTimer = setTimeout(connect, delay);
  }

  function send(obj) {
    if (state.ws && state.ws.readyState === WebSocket.OPEN) {
      state.ws.send(JSON.stringify(obj));
      return true;
    }
    return false;
  }

  function startPings() {
    stopPings();
    const ping = () => { if (send({ type: "ping" })) state.pings.push(performance.now()); };
    ping();
    state.pingTimer = setInterval(ping, PING_EVERY_MS);
  }
  function stopPings() { clearInterval(state.pingTimer); state.pings = []; }

  function setConn(kind, text) {
    conn.className = "conn " + kind;
    connText.textContent = text;
  }

  // ----------------------------------------------------------- messages --
  function handle(msg) {
    switch (msg.type) {
      case "join_ok": return onJoined(msg);
      case "message":
      case "private": return addChat(msg, false);
      case "system": return onSystem(msg);
      case "user_list":
        state.users = new Set(msg.users || []);
        renderPeople();
        return sysLine(`Online (${state.users.size}): ${[...state.users].join(", ")}`);
      case "pong": {
        const sent = state.pings.shift();
        if (sent !== undefined) setConn("ok", `${Math.round(performance.now() - sent)} ms`);
        return;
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
    renderPeople();
    $("me-label").textContent = `you are ${msg.username}`;
    setConn("ok", "online");
    setComposerEnabled(true);
    startPings();

    if (first) {
      joinView.hidden = true;
      chatView.hidden = false;
      resetJoinButton();
    } else {
      sysLine("Reconnected.");
    }
    const history = (msg.history || []).filter((m) => !state.seen.has(key(m)));
    if (history.length) {
      if (first) rule(`last ${history.length} message${history.length > 1 ? "s" : ""}`);
      history.forEach((m) => addChat(m, true));
      if (first) rule("you joined");
    }
    if (first) input.focus();
    scrollToBottom();
  }

  function onSystem(msg) {
    if (msg.event === "join" && msg.username) state.users.add(msg.username);
    if (msg.event === "leave" && msg.username) state.users.delete(msg.username);
    if (msg.event === "join" || msg.event === "leave") renderPeople();
    if (msg.event === "leave" && msg.username === state.dmTarget) setDm(null);
    if (msg.event === "shutdown") {
      sysLine("The server is restarting. You'll be reconnected automatically.", "err");
      return;
    }
    sysLine(msg.text || "");
  }

  function onError(msg) {
    if (!state.joined) {
      // Rejected during join.
      if (state.everJoined && msg.code === "username_taken") {
        // Our old connection hasn't been cleaned up yet; try again shortly.
        state.ws.onclose = null;
        state.ws.close();
        scheduleReconnect("Reconnecting…");
        return;
      }
      if (state.everJoined && (msg.code === "server_unreachable" || msg.code === "shutting_down")) {
        return;   // the socket closes next and onclose schedules another try
      }
      if (state.everJoined) {
        backToJoin(msg.text || "Couldn't rejoin.");
        return;
      }
      showJoinError(msg.text || "Couldn't join.");
      return;
    }
    if (msg.code === "rate_limited") return toast("Slow down a little — max 20 messages per 10 seconds.");
    sysLine(msg.text || "Something went wrong", "err");
  }

  function key(m) { return `${m.ts}|${m.from}|${m.type}|${m.text}`; }

  // ---------------------------------------------------------- rendering --
  function nearBottom() {
    return messages.scrollHeight - messages.scrollTop - messages.clientHeight < 90;
  }
  function scrollToBottom() {
    messages.scrollTop = messages.scrollHeight;
    jump.hidden = true;
  }
  function append(el, mine) {
    const stick = mine || nearBottom();
    empty.hidden = true;
    messages.appendChild(el);
    if (stick) scrollToBottom(); else jump.hidden = false;
  }
  jump.addEventListener("click", scrollToBottom);
  messages.addEventListener("scroll", () => { if (nearBottom()) jump.hidden = true; });

  function sysLine(text, cls) {
    const el = document.createElement("div");
    el.className = "sys" + (cls ? " " + cls : "");
    el.textContent = text;
    state.last = null;
    append(el, false);
  }
  function rule(text) {
    const el = document.createElement("div");
    el.className = "history-rule";
    el.textContent = text;
    state.last = null;
    append(el, false);
  }

  function parseTime(ts) {
    const d = ts ? new Date(ts) : new Date();
    return isNaN(d) ? new Date() : d;
  }

  function addChat(msg, fromHistory) {
    state.seen.add(key(msg));
    const when = parseTime(msg.ts);
    const day = when.toDateString();
    if (day !== state.lastDay) {
      state.lastDay = day;
      const today = new Date().toDateString();
      const d = document.createElement("div");
      d.className = "day";
      d.textContent = day === today ? "Today" : when.toLocaleDateString(undefined, { weekday: "long", day: "numeric", month: "short" });
      state.last = null;
      append(d, false);
    }

    const mine = msg.from === state.me;
    const isPrivate = msg.type === "private";
    const prev = state.last;
    const cont = prev && prev.from === msg.from && prev.kind === msg.type &&
      prev.to === msg.to && when - prev.time < GROUP_WINDOW_MS;

    const el = document.createElement("div");
    el.className = "msg" + (mine ? " mine" : "") + (isPrivate ? " private" : "") +
      (cont ? " cont" : "") + (fromHistory ? " history" : "");
    if (!mine && state.me && new RegExp(`@${state.me}\\b`, "i").test(msg.text)) el.classList.add("mention");

    el.appendChild(avatar(msg.from));
    const body = document.createElement("div");
    body.className = "body";
    const head = document.createElement("div");
    head.className = "head";
    const who = document.createElement("span");
    who.className = "who";
    who.textContent = mine ? "you" : msg.from;
    if (!mine) who.style.color = colorFor(msg.from);
    head.appendChild(who);
    if (isPrivate) {
      const dm = document.createElement("span");
      dm.className = "dm-label";
      dm.textContent = mine ? `→ ${msg.to}` : "→ you";
      head.appendChild(dm);
    }
    const time = document.createElement("time");
    time.className = "time";
    time.dateTime = when.toISOString();
    time.textContent = when.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
    head.appendChild(time);
    const text = document.createElement("div");
    text.className = "text";
    text.textContent = msg.text;             // never innerHTML: messages are untrusted
    text.title = when.toLocaleString();
    body.append(head, text);
    el.appendChild(body);

    state.last = { from: msg.from, kind: msg.type, to: msg.to, time: when };
    append(el, mine && !fromHistory);

    if (!fromHistory && !mine && document.hidden) {
      state.unread += 1;
      document.title = `(${state.unread}) TCP Chat`;
    }
  }

  function colorFor(name) {
    let h = 0;
    for (const ch of String(name).toLowerCase()) h = (h * 31 + ch.charCodeAt(0)) % 360;
    return `hsl(${h} 70% 68%)`;
  }
  function avatar(name) {
    const a = document.createElement("span");
    a.className = "avatar";
    a.style.background = colorFor(name);
    a.textContent = String(name || "?").slice(0, 2).toUpperCase();
    a.setAttribute("aria-hidden", "true");
    return a;
  }

  function renderPeople() {
    const names = [...state.users].sort((a, b) => a.localeCompare(b, undefined, { sensitivity: "base" }));
    peopleList.replaceChildren(...names.map((name) => {
      const li = document.createElement("li");
      const b = document.createElement("button");
      b.type = "button";
      const label = document.createElement("span");
      label.className = "name";
      label.textContent = name;
      b.append(avatar(name), label);
      if (name === state.me) {
        b.disabled = true;
        const you = document.createElement("span");
        you.className = "you";
        you.textContent = "you";
        b.appendChild(you);
      } else {
        b.title = `Send ${name} a private message`;
        b.addEventListener("click", () => { setDm(name); togglePeople(false); input.focus(); });
      }
      li.appendChild(b);
      return li;
    }));
    const n = names.length;
    $("online-count").textContent = `${n} online`;
    $("people-count").textContent = n;
    $("people-count-badge").textContent = n;
  }

  // ----------------------------------------------------------- composer --
  function setDm(name) {
    state.dmTarget = name;
    dmChip.hidden = !name;
    dmTargetEl.textContent = name || "";
    input.placeholder = name ? `Private message to ${name}` : "Message #general";
  }
  $("dm-cancel").addEventListener("click", () => { setDm(null); input.focus(); });

  function setComposerEnabled(on) {
    input.disabled = !on;
    sendBtn.disabled = !on;
    if (!on) input.placeholder = "Waiting for connection…";
    else setDm(state.dmTarget);
  }

  function autosize() {
    input.style.height = "auto";
    input.style.height = Math.min(input.scrollHeight, 160) + "px";
    const left = MAX_TEXT - input.value.length;
    counter.textContent = left < 300 ? `${left}` : "";
    counter.classList.toggle("near", left < 100);
  }
  input.addEventListener("input", autosize);
  input.addEventListener("keydown", (e) => {
    if (e.key === "Enter" && !e.shiftKey && !e.isComposing) {
      e.preventDefault();
      sendForm.requestSubmit();
    } else if (e.key === "Escape" && state.dmTarget) {
      setDm(null);
    }
  });

  sendForm.addEventListener("submit", (e) => {
    e.preventDefault();
    const raw = input.value;
    const text = raw.trim();
    if (!text || !state.joined) return;
    if (text.startsWith("/") && runCommand(text)) {
      input.value = "";
      autosize();
      return;
    }
    const ok = state.dmTarget
      ? send({ type: "private", to: state.dmTarget, text: raw.trimEnd() })
      : send({ type: "message", text: raw.trimEnd() });
    if (ok) { input.value = ""; autosize(); }
  });

  function runCommand(line) {
    const [cmd, ...rest] = line.split(" ");
    switch (cmd.toLowerCase()) {
      case "/msg": {
        const to = rest.shift();
        const text = rest.join(" ").trim();
        if (!to || !text) { sysLine("Usage: /msg <user> <text>", "err"); return true; }
        send({ type: "private", to, text });
        return true;
      }
      case "/users": send({ type: "users" }); return true;
      case "/clear":
        messages.replaceChildren(empty);
        empty.hidden = false;
        state.last = null; state.lastDay = null;
        return true;
      case "/quit": case "/leave": leave(); return true;
      case "/help": {
        const el = document.createElement("div");
        el.className = "sys help";
        el.textContent =
          "/msg <user> <text>   private message\n" +
          "/users               who is online\n" +
          "/clear               clear your screen (only for you)\n" +
          "/quit                leave the room\n" +
          "Tip: tap a name in the people list to message them privately.";
        state.last = null;
        append(el, true);
        return true;
      }
      default:
        return false;   // not a command: send it as a normal message
    }
  }

  // -------------------------------------------------------------- leave --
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
    if (state.ws && state.ws.readyState <= WebSocket.OPEN) state.ws.close();
    chatView.hidden = true;
    joinView.hidden = false;
    resetJoinButton();
    showJoinError(errorText);
    messages.replaceChildren(empty);
    empty.hidden = false;
    state.last = null; state.lastDay = null; state.seen.clear();
    state.users.clear();
    setDm(null);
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

  // ---------------------------------------------------------------- misc --
  let toastTimer;
  function toast(text) {
    toastEl.textContent = text;
    toastEl.hidden = false;
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => { toastEl.hidden = true; }, 3500);
  }

  document.addEventListener("visibilitychange", () => {
    if (!document.hidden) { state.unread = 0; document.title = "TCP Chat"; }
  });
  window.addEventListener("online", () => {
    if (state.everJoined && !state.joined && !state.leaving) { state.retries = 0; connect(); }
  });
})();
