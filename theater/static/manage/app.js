(() => {
  const $ = (id) => document.getElementById(id);
  const API = "/manage/api/";
  let path = ".";

  function el(tag, props = {}, ...children) {
    const node = document.createElement(tag);
    Object.assign(node, props);
    node.append(...children);
    return node;
  }

  async function api(name, { method = "GET", body } = {}) {
    const response = await fetch(API + name, {
      method,
      headers: body ? { "Content-Type": "application/json" } : {},
      body: body ? JSON.stringify(body) : undefined,
      cache: "no-store",
    });
    if (response.status === 401) {
      if (!settingsPending()) {
        location.reload();
      } else {
        // Keep the page and the unsaved edits; stop polling so the dead cookie is not
        // sent again and counted as wrong passwords.
        clearInterval(poll);
        poll = null;
        showNote("Signed out: sign in again in another tab, your edits are kept", "signed-out");
      }
      throw new Error("Signed out");
    }
    const data = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(data.error || "Request failed");
    return data;
  }

  let timer = null;
  let poll = null;
  function say(text, bad = false) {
    const box = $("message");
    box.textContent = text;
    box.className = bad ? "bad" : "";
    box.hidden = !text;
    clearTimeout(timer);
    if (text) timer = setTimeout(() => say(""), 6000);
  }

  async function run(action) {
    try {
      await action();
    } catch (error) {
      say(error.message, true);
    }
  }

  // Every button or form that sends a request goes through withBusy. `key` names the action
  // (not the button: lists are redrawn while a request runs), and the in-flight set is checked
  // synchronously, so a fast triple click, repeated Enter or a form re-submit is one request.
  const inflight = new Set();
  async function withBusy(button, label, action, key, after) {
    key = key || button.id || label;
    if (inflight.has(key)) return;
    inflight.add(key);
    const was = { disabled: button.disabled, text: button.textContent };
    if (label) button.style.minWidth = button.offsetWidth + "px";
    button.disabled = true;
    button.setAttribute("aria-busy", "true");
    if (label) button.textContent = label;
    try {
      await run(action);
    } finally {
      inflight.delete(key);
      if (button.isConnected) {
        button.removeAttribute("aria-busy");
        button.disabled = was.disabled;
        if (label) { button.textContent = was.text; button.style.minWidth = ""; }
        if (after) after(); // buttons whose enabled state is computed
      }
    }
  }
  // `carry`: a button redrawn by polling while its request runs starts out busy too.
  const busyButton = (props, label, action, key, carry = false) => {
    const button = el("button", { type: "button", ...props });
    button.addEventListener("click", () => withBusy(button, label, action, key));
    if (carry && inflight.has(key)) {
      button.disabled = true;
      button.setAttribute("aria-busy", "true");
    }
    return button;
  };

  // The same name always gets the same one of 8 colours (classes n0..n7 in theme.css).
  function hueOf(name) {
    let h = 5381;
    for (const ch of String(name).toLowerCase()) h = (Math.imul(h, 33) + ch.codePointAt(0)) >>> 0;
    return "n" + (h % 8);
  }

  function describe(item) {
    return [item.type, ...item.filters].join(" · ");
  }

  function row(item, withSkip) {
    const title = el("div", { className: "title" }, item.name);
    title.append(el("div", { className: "meta" }, describe(item)));
    if (item.encoded_with) {
      const e = item.encoded_with;
      title.append(el("div", { className: "meta" },
        ["fits " + e.box, e.preset, "crf " + e.crf, e.maxrate + " / " + e.bufsize].join(" · ")));
    }
    if (item.download_height) {
      title.append(el("div", { className: "meta" }, "download up to " + item.download_height + "p"));
    }
    if (item.error) title.append(el("div", { className: "error" }, item.error));
    const li = el("li", {}, title);
    if (item.state !== "queued" && item.state !== "playing") {
      li.append(el("span", { className: "meta" }, item.state));
    } else if (item.state === "queued" && item.type === "web") {
      li.append(el("span", { className: "meta" }, "waiting"));
    }
    if (withSkip) {
      li.append(busyButton({ textContent: "Skip", className: "danger" }, "", async () => {
        await api("skip", { method: "POST", body: { qid: item.qid } });
        refresh();
      }, "skip:" + item.qid, true));
    }
    return li;
  }

  function fill(list, items, empty, withSkip) {
    list.replaceChildren(...(items.length ? items.map((i) => row(i, withSkip)) : [el("li", { className: "empty" }, empty)]));
  }

  async function refresh() {
    try {
      const data = await api("queue");
      const current = $("current");
      current.replaceChildren(...(data.current ? [row(data.current, true)] : [el("div", { className: "empty" }, "Nothing is playing")]));
      fill($("queue"), data.queue, "The queue is empty", true);
      fill($("history"), data.history, "Nothing played yet", false);
    } catch (error) {
      if (error.message !== "Signed out") say(error.message, true);
    }
  }

  // Every way to add opens the dialog first; `send(options)` runs when the host presses Add.
  const LAST = "theater.addOptions";
  const FIELDS = ["start", "text1", "text2", "gain", "volume"];
  let pending = null;

  function lastOptions() {
    try {
      const saved = JSON.parse(localStorage.getItem(LAST));
      return saved && typeof saved === "object" ? saved : null;
    } catch (error) {
      return null; // private mode or damaged value
    }
  }

  function resetFields() {
    for (const id of ["start", "text1", "text2", "gain"]) $(id).value = "";
    $("volume").value = "-10";
  }

  function askOptions(what, send) {
    pending = send;
    $("add-what").textContent = what;
    $("add-what").title = what;
    $("add-error").hidden = true;
    $("add-error").textContent = "";
    const saved = lastOptions();
    resetFields();
    if (saved) for (const id of FIELDS) if (typeof saved[id] === "string") $(id).value = saved[id];
    $("add-used").hidden = !saved;
    if (!$("add-dialog").open) $("add-dialog").showModal();
  }

  // The request options exactly as the API takes them; the only place they are built.
  function options() {
    const out = {};
    if ($("start").value.trim()) out.start = $("start").value.trim();
    if ($("text1").value || $("text2").value) {
      out.overlay = { text1: $("text1").value, text2: $("text2").value };
    }
    if ($("gain").value !== "") {
      out.boost = { gain: Number($("gain").value), volume: Number($("volume").value) };
    }
    return out;
  }

  $("add-cancel").addEventListener("click", () => $("add-dialog").close());
  $("add-dialog").addEventListener("close", () => { pending = null; });
  $("add-reset").addEventListener("click", () => {
    resetFields();
    $("add-used").hidden = true;
    try { localStorage.removeItem(LAST); } catch (error) { /* private mode */ }
  });
  $("add-form").addEventListener("submit", (event) => {
    event.preventDefault();
    const send = pending;
    if (!send) return;
    withBusy($("add-go"), "Adding...", async () => {
      $("add-error").hidden = true;
      try {
        localStorage.setItem(LAST, JSON.stringify(Object.fromEntries(FIELDS.map((id) => [id, $(id).value]))));
      } catch (error) { /* private mode: not remembered */ }
      try {
        const result = await send(options());
        $("add-dialog").close();
        say("Added: " + result.name);
        refresh();
      } catch (error) {
        $("add-error").textContent = error.message;
        $("add-error").hidden = false;
        throw error;
      }
    }, "dialog-add");
  });

  const enqueue = (body) => (opts) => api("enqueue", { method: "POST", body: { ...body, options: opts } });
  const add = (what, body) => askOptions(what, enqueue(body));

  async function browse(next) {
    const data = await api("files?path=" + encodeURIComponent(next));
    path = next;
    $("path").textContent = "/" + (next === "." ? "" : next);
    const rows = [];
    if (data.parent !== null) {
      rows.push(el("li", {}, busyButton({ textContent: "↑ Up" }, "", () => browse(data.parent), "browse")));
    }
    for (const entry of data.entries) {
      const label = entry.path.split("/").pop();
      rows.push(el("li", {},
        el("span", { className: "title" }, (entry.dir ? "📁 " : "") + label),
        entry.dir
          ? busyButton({ textContent: "Open" }, "", () => browse(entry.path), "browse")
          : busyButton({ textContent: "Add" }, "", () => add(entry.path, { type: "file", path: entry.path }), "add:file:" + entry.path)));
    }
    if (!data.entries.length) rows.push(el("li", { className: "empty" }, "No video files here"));
    $("files").replaceChildren(...rows);
  }

  document.querySelectorAll("#tabs button").forEach((button) => {
    button.addEventListener("click", () => {
      document.querySelectorAll("#tabs button").forEach((b) => b.classList.toggle("active", b === button));
      document.querySelectorAll(".tab").forEach((t) => { t.hidden = t.id !== "tab-" + button.dataset.tab; });
      if (button.dataset.tab === "files") run(() => browse(path));
    });
  });

  $("url-form").addEventListener("submit", (event) => {
    event.preventDefault();
    const url = $("url").value;
    askOptions(url, async (opts) => {
      const result = await enqueue({ type: "web", url })(opts);
      if ($("url").value === url) $("url").value = "";
      return result;
    });
  });

  function showResults(...rows) {
    $("results").replaceChildren(...rows);
  }

  $("search-form").addEventListener("submit", (event) => {
    event.preventDefault();
    withBusy($("search-form").querySelector("button"), "Searching...", async () => {
      showResults(el("li", { className: "empty", role: "status" }, "Searching..."));
      try {
        const data = await api("search?q=" + encodeURIComponent($("query").value));
        showResults(...(data.results.length ? data.results.map((r) => {
          const title = el("div", { className: "title" }, r.title);
          title.append(el("div", { className: "meta" }, [r.channel, r.duration].filter(Boolean).join(" · ")));
          return el("li", {}, title,
            busyButton({ textContent: "Add", disabled: r.live }, "",
              () => add(r.title, { type: "web", url: r.url }), "add:web:" + r.url));
        }) : [el("li", { className: "empty" }, "No results")]));
      } catch (error) {
        showResults(el("li", { className: "error" }, error.message));
        throw error;
      }
    }, "search");
  });

  $("logout").addEventListener("click", () => withBusy($("logout"), "", async () => {
    await api("logout", { method: "POST", body: {} });
    location.reload();
  }, "logout"));


  // ------------------------------------------------------------ video settings
  const KEYS = ["width", "height", "preset", "crf", "maxrate", "bufsize", "max_download_height"];
  const PAIR = ["maxrate", "bufsize"];
  const QUICK = {
    low: { width: 854, height: 480, preset: "ultrafast", crf: 26, maxrate: "1500k", bufsize: "3000k", max_download_height: 480 },
    standard: { width: 1280, height: 720, preset: "veryfast", crf: 21, maxrate: "3500k", bufsize: "7000k", max_download_height: 720 },
    high: { width: 1920, height: 1080, preset: "veryfast", crf: 21, maxrate: "6000k", bufsize: "12000k", max_download_height: 1080 },
  };
  let loaded = null; // the last GET body
  const touched = new Set(); // fields the admin typed in, picked or filled by a quick setup
  const staged = new Set(); // keys whose override is to be removed on Save
  const input = (key) => $("s-" + key);

  function kbit(text) {
    const match = /^([0-9]+)([km])$/.exec(String(text).trim().toLowerCase());
    return match ? Number(match[1]) * (match[2] === "m" ? 1000 : 1) : null;
  }

  function sameValue(key, text) {
    if (PAIR.includes(key)) {
      const a = kbit(text), b = kbit(loaded.values[key]);
      return a !== null && a === b;
    }
    return String(text).trim().toLowerCase() === String(loaded.values[key]).toLowerCase();
  }

  function isDirty(key) {
    if (!loaded || !touched.has(key) || staged.has(key)) return false;
    return !loaded.overridden.includes(key) || !sameValue(key, input(key).value);
  }

  function stageable(key) {
    return staged.has(key) && (loaded.overridden.includes(key) || key in loaded.inactive);
  }

  function problem(key) {
    if (!isDirty(key)) return null;
    const kind = loaded.fields[key].type;
    const text = input(key).value.trim();
    if (kind === "int" && (text === "" || !Number.isInteger(Number(text)))) {
      return loaded.fields[key].label + " must be a whole number";
    }
    return null;
  }

  function collect() {
    const changes = {};
    for (const key of KEYS) {
      if (isDirty(key)) {
        const kind = loaded.fields[key].type;
        const text = input(key).value.trim();
        changes[key] = kind === "int" ? Number(text)
          : key === "max_download_height" ? Number(text) : text;
      }
    }
    for (const key of [...staged]) if (stageable(key)) changes[key] = null;
    return changes;
  }

  function settingsPending() {
    return touched.size > 0 || staged.size > 0;
  }

  function showNote(text, kind = "") {
    const note = $("settings-note");
    note.textContent = text;
    note.dataset.kind = kind;
    note.hidden = !text;
  }

  function refreshSettingsUi() {
    if (!loaded) return;
    let blocked = null;
    for (const key of KEYS) {
      blocked = blocked || problem(key);
      const mark = $("m-" + key);
      const parts = [];
      if (staged.has(key)) parts.push("will use default");
      else if (loaded.overridden.includes(key)) parts.push("overridden (default " + loaded.defaults[key] + ")");
      if (!loaded.fields[key].default_in_range) parts.push("default is outside the allowed range");
      mark.textContent = parts.join(" · ");
      mark.classList.toggle("warn", !loaded.fields[key].default_in_range);
    }
    const changes = collect();
    if (blocked) showNote(blocked, "problem");
    else if ($("settings-note").dataset.kind === "problem") showNote("");
    $("settings-save").disabled = !loaded.writable || Boolean(blocked) || Object.keys(changes).length === 0;
    $("settings-reset").disabled = !loaded.writable;
  }

  function setField(key, value) {
    const node = input(key);
    if (node.tagName === "SELECT") {
      if (![...node.options].some((o) => o.value === String(value))) {
        node.append(el("option", { value: String(value), textContent: String(value), disabled: true }));
      }
    }
    node.value = String(value);
  }

  function renderSettings(data) {
    loaded = data;
    touched.clear();
    staged.clear();
    for (const key of KEYS) {
      const field = data.fields[key];
      const node = input(key);
      if (node.tagName === "SELECT") {
        node.replaceChildren(...field.choices.map((c) => el("option", { value: String(c), textContent: String(c) })));
      }
      node.placeholder = node.tagName === "SELECT" ? "" : node.placeholder;
      setField(key, data.values[key]);
    }
    const list = $("inactive");
    list.replaceChildren(...Object.entries(data.inactive).map(([key, entry]) => {
      const title = el("div", { className: "title" }, key + " = " + JSON.stringify(entry.value));
      title.append(el("div", { className: "meta" }, "Ignored: " + entry.reason));
      return el("li", {}, title, el("button", { type: "button", textContent: "Remove",
        onclick: () => { staged.add(key); refreshSettingsUi(); } }));
    }));
    showNote(data.writable ? "" : data.unwritable_reason || "Settings cannot be saved", "writable");
    refreshSettingsUi();
  }

  function touch(key) {
    touched.add(key);
    staged.delete(key);
    if (PAIR.includes(key)) for (const other of PAIR) staged.delete(other);
    refreshSettingsUi();
  }

  function useDefault(key) {
    const keys = PAIR.includes(key) ? PAIR : [key];
    for (const k of keys) {
      touched.delete(k);
      staged.add(k);
      if (input(k).tagName === "SELECT") setField(k, loaded.defaults[k]);
      else { input(k).value = ""; input(k).placeholder = loaded.defaults[k] + " (default)"; }
    }
    refreshSettingsUi();
  }

  async function saveSettings() {
    const changes = collect();
    if (Object.keys(changes).length === 0) return;
    try {
      const data = await api("settings", { method: "POST", body: { changes } });
      renderSettings(data);
      resumePolling();
      say("Settings saved");
    } catch (error) {
      if (error.message !== "Signed out") showNote(error.message, "error");
    }
  }

  for (const key of KEYS) {
    input(key).addEventListener("input", () => touch(key));
    input(key).addEventListener("change", () => touch(key));
  }
  document.querySelectorAll("[data-default]").forEach((b) =>
    b.addEventListener("click", () => useDefault(b.dataset.default)));
  document.querySelectorAll("[data-quick]").forEach((b) =>
    b.addEventListener("click", () => {
      const preset = QUICK[b.dataset.quick];
      for (const key of KEYS) { setField(key, preset[key]); input(key).placeholder = ""; touch(key); }
    }));
  $("settings-save").addEventListener("click", () =>
    withBusy($("settings-save"), "", saveSettings, "settings-save", refreshSettingsUi));
  $("settings-reset").addEventListener("click", () => withBusy($("settings-reset"), "", async () => {
    renderSettings(await api("settings/reset", { method: "POST", body: {} }));
    resumePolling();
    say("Settings reset to defaults");
  }, "settings-save", refreshSettingsUi));
  run(async () => renderSettings(await api("settings")));

  function resumePolling() {
    if (poll === null) poll = setInterval(refresh, 3000);
  }

  // ------------------------------------------------------------ chat moderation
  async function refreshChat() {
    if ($("page-chat").hidden) return;
    try {
      const data = await api("chat");
      const rows = data.messages.slice().reverse().map((m) => {
        const body = el("div", { className: "title" },
          el("span", { className: "who " + hueOf(m.name) }, m.name), " ", el("span", { className: "text" }, m.text));
        const meta = [new Date(m.time * 1000).toLocaleTimeString(), m.addr];
        if (m.muted_minutes) meta.push("muted for " + m.muted_minutes + " more min");
        body.append(el("div", { className: "meta" }, meta.join(" · ")));
        const label = m.people > 1 ? "Mute (" + m.people + " people share this address)" : "Mute";
        return el("li", {}, body, busyButton({ textContent: label }, "", async () => {
          await api("chat/mute", { method: "POST", body: { id: m.id } });
          say("Muted " + m.addr + " for 10 minutes");
          refreshChat();
        }, "mute:" + m.id, true));
      });
      $("chat-log").replaceChildren(...(rows.length ? rows : [el("li", { className: "empty" }, "No messages")]));
    } catch (error) {
      if (error.message !== "Signed out") say(error.message, true);
    }
  }
  $("chat-clear").addEventListener("click", () => withBusy($("chat-clear"), "", async () => {
    await api("chat/clear", { method: "POST", body: {} });
    say("Chat cleared");
    refreshChat();
  }, "chat-clear"));
  setInterval(refreshChat, 3000);

  function showPage(name) {
    document.querySelectorAll("#pages button").forEach((b) => b.classList.toggle("active", b.dataset.page === name));
    $("page-queue").hidden = name !== "queue";
    $("page-settings").hidden = name !== "settings";
    $("page-chat").hidden = name !== "chat";
    history.replaceState(null, "", name === "queue" ? location.pathname : "#" + name);
    refreshChat();
  }
  document.querySelectorAll("#pages button").forEach((b) =>
    b.addEventListener("click", () => showPage(b.dataset.page)));
  if (location.hash === "#settings") showPage("settings");
  if (location.hash === "#chat") showPage("chat");

  refresh();
  resumePolling();
})();
