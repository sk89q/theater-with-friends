(() => {
  const $ = (id) => document.getElementById(id);
  const layout = document.querySelector("main");
  const panes = $("panes");
  const log = $("log");
  const bubbles = $("bubbles");
  const errorEl = $("chat-error");
  const nameForm = $("name-form");
  const chatForm = $("chat-form");
  const textInput = $("chat-text");
  const sendButton = $("chat-send");
  const badges = document.querySelectorAll(".badge");
  const SIDE = matchMedia(
    "(min-width: 900px) and (height > 500px), (orientation: landscape) and (height <= 500px)",
  );
  const HIDE_MS = typeof window.CHAT_HIDE_MS === "number" ? window.CHAT_HIDE_MS : 30000;
  const MAX_LINES = 100;
  const MAX_BUBBLES = 3;
  const BUBBLE_MS = 6000;

  // ---- storage that survives private mode
  const memory = {};
  function load(key) {
    try {
      return localStorage.getItem(key);
    } catch (_error) {
      return memory[key] || null;
    }
  }
  function save(key, value) {
    memory[key] = value;
    try {
      localStorage.setItem(key, value);
    } catch (_error) { /* not remembered */ }
  }

  // The client id: random, kept in localStorage. Hex from getRandomValues, because
  // crypto.randomUUID needs a secure context and many installs are plain HTTP.
  let cid = load("theater.cid");
  if (!cid || !/^[A-Za-z0-9_-]{8,40}$/.test(cid)) {
    const bytes = new Uint8Array(12);
    crypto.getRandomValues(bytes);
    cid = Array.from(bytes, (b) => b.toString(16).padStart(2, "0")).join("");
    save("theater.cid", cid);
  }

  // ---- name
  let name = load("theater.name");
  function showForms(editing) {
    const has = Boolean(name) && !editing;
    nameForm.hidden = has;
    chatForm.hidden = !has;
    $("change-name").hidden = !name;
    $("change-name").title = name ? "Change Name (now " + name + ")" : "Change Name";
    if (!has) {
      $("name-input").value = name || "Guest " + String(1000 + Math.floor(Math.random() * 9000));
    }
  }
  nameForm.addEventListener("submit", (event) => {
    event.preventDefault();
    const value = $("name-input").value.replace(/\s+/g, " ").trim();
    if (!value) return;
    name = value.slice(0, 20);
    save("theater.name", name);
    showForms(false);
    showError("");
    textInput.focus();
  });
  $("change-name").addEventListener("click", () => {
    showForms(true);
    $("name-input").focus();
  });
  showForms(false);

  // ---- visibility of the chat, bubbles and unread
  let unread = 0;
  function chatVisible() {
    return !layout.classList.contains("collapsed") && panes.dataset.tab === "chat";
  }
  function renderUnread() {
    for (const badge of badges) {
      // the Chat tab and the open button (visible only while the panel is collapsed) share it
      badge.textContent = unread > 99 ? "99+" : String(unread || "");
      badge.hidden = !unread;
    }
  }
  function refreshVisibility() {
    if (chatVisible()) {
      unread = 0;
      scrollDown(true);
    }
    renderUnread();
  }
  window.addEventListener("panelchange", refreshVisibility);
  SIDE.addEventListener("change", refreshVisibility);

  // ---- the log
  function nearBottom() {
    return log.scrollHeight - log.scrollTop - log.clientHeight < 12;
  }
  function scrollDown(force) {
    if (force || nearBottom()) log.scrollTop = log.scrollHeight;
  }
  // The same name always gets the same one of 8 colours (classes n0..n7 in theme.css).
  function hueOf(name) {
    let h = 5381;
    for (const ch of String(name).toLowerCase()) h = (Math.imul(h, 33) + ch.codePointAt(0)) >>> 0;
    return "n" + (h % 8);
  }
  function addLine(event) {
    const stick = nearBottom();
    const line = document.createElement("div");
    line.className = "line" + (event.who && event.who === myWho ? " mine" : "");
    const who = document.createElement("span");
    who.className = "name " + hueOf(event.name);
    who.textContent = event.name;
    const text = document.createElement("span");
    text.className = "text";
    text.textContent = " " + event.text;
    line.append(who, text);
    log.append(line);
    while (log.children.length > MAX_LINES) log.firstChild.remove();
    if (stick) log.scrollTop = log.scrollHeight;
  }
  function addBubble(event) {
    const bubble = document.createElement("div");
    bubble.className = "bubble";
    const who = document.createElement("b");
    who.className = "name " + hueOf(event.name) + (event.who && event.who === myWho ? " mine" : "");
    who.textContent = event.name;
    bubble.append(who, document.createTextNode(event.text));
    bubbles.append(bubble);
    while (bubbles.children.length > MAX_BUBBLES) bubbles.firstChild.remove();
    setTimeout(() => bubble.remove(), BUBBLE_MS);
  }
  function showError(text) {
    errorEl.textContent = text;
    errorEl.hidden = !text;
  }

  // ---- the stream
  let myWho = null;
  let lastId = null;
  let live = false;
  let source = null;
  let retryTimer = null;
  let failures = 0;
  let suspended = false;
  let hideTimer = null;

  function open() {
    clearTimeout(retryTimer);
    if (source) source.close();
    live = false;
    let url = "/api/chat/stream?cid=" + encodeURIComponent(cid);
    if (lastId) url += "&last=" + encodeURIComponent(lastId);
    const es = new EventSource(url);
    source = es;
    es.addEventListener("open", () => { failures = 0; });
    es.addEventListener("hello", (e) => {
      myWho = JSON.parse(e.data).who;
      live = false;
    });
    es.addEventListener("reset", () => {
      log.replaceChildren();
      lastId = null;
    });
    es.addEventListener("clear", (e) => {
      log.replaceChildren();
      if (e.lastEventId) lastId = e.lastEventId;
    });
    es.addEventListener("live", () => { live = true; });
    es.addEventListener("message", (e) => {
      const event = JSON.parse(e.data);
      if (e.lastEventId) lastId = e.lastEventId;
      addLine(event);
      const mine = Boolean(event.who) && event.who === myWho;
      if (!live || mine) return;
      if (!chatVisible() || document.fullscreenElement) addBubble(event);
      if (!chatVisible()) {
        unread += 1;
        renderUnread();
      }
    });
    es.addEventListener("error", () => {
      // After a normal end or a network error EventSource reconnects by itself; after a
      // non-200 answer (proxy 503, deploy 404) it is CLOSED for good: reopen with backoff.
      if (es !== source || es.readyState !== EventSource.CLOSED || suspended) return;
      const base = Math.min(30000, 2000 * 2 ** failures);
      failures += 1;
      retryTimer = setTimeout(open, base * (0.5 + Math.random() / 2));
    });
  }

  function suspend() {
    suspended = true;
    clearTimeout(retryTimer);
    if (source) source.close();
    source = null;
  }
  document.addEventListener("visibilitychange", () => {
    clearTimeout(hideTimer);
    if (document.hidden || document.visibilityState === "hidden") {
      // Browsers allow about six connections per origin, shared by all tabs.
      hideTimer = setTimeout(suspend, HIDE_MS);
    } else if (suspended || !source) {
      suspended = false;
      open();
    }
  });

  // ---- sending
  function syncSend() {
    sendButton.disabled = textInput.value.trim() === "";
  }
  textInput.addEventListener("input", syncSend);
  chatForm.addEventListener("submit", async (event) => {
    event.preventDefault();
    const text = textInput.value.trim();
    if (!text) return;
    sendButton.disabled = true;
    try {
      const response = await fetch("/api/chat", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ name, text, cid }),
      });
      if (response.ok) {
        textInput.value = "";
        showError("");
      } else {
        const data = await response.json().catch(() => ({}));
        showError(data.error || "Could not send");
      }
    } catch (_error) {
      showError("Could not send: no connection");
    }
    syncSend();
  });

  open();
})();
