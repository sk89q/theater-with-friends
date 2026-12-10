(() => {
  const video = document.getElementById("video");
  const waiting = document.getElementById("waiting");
  const unmute = document.getElementById("unmute");
  const nowEl = document.getElementById("now");
  const nextEl = document.getElementById("next");
  const SOURCE = "/hls/live.m3u8";

  let hls = null;
  let playing = false; // the server says something is playing
  let stuckSince = null;

  function show(text) {
    waiting.textContent = text;
    waiting.hidden = false;
  }

  function startHls() {
    if (hls) {
      hls.destroy();
      hls = null;
    }
    if (window.Hls && Hls.isSupported()) {
      hls = new Hls({
        // Stay a few segments behind the live edge, speed up gently to catch
        // up, and jump forward if we fall too far behind: everyone converges.
        liveSyncDurationCount: 3,
        liveMaxLatencyDurationCount: 7,
        maxLiveSyncPlaybackRate: 1.1,
        manifestLoadingMaxRetry: 1000,
        manifestLoadingRetryDelay: 2000,
        manifestLoadingMaxRetryTimeout: 5000,
      });
      hls.on(Hls.Events.ERROR, (_event, data) => {
        if (!data.fatal) return;
        if (data.type === Hls.ErrorTypes.MEDIA_ERROR) {
          hls.recoverMediaError();
        } else {
          // Network trouble or the stream has not started: try again soon.
          setTimeout(startHls, 3000);
        }
      });
      hls.loadSource(SOURCE);
      hls.attachMedia(video);
    } else if (video.canPlayType("application/vnd.apple.mpegurl")) {
      video.src = SOURCE; // Safari/iOS: native HLS (sync is looser)
    } else {
      show("This browser cannot play the stream.");
    }
  }

  async function poll() {
    try {
      const response = await fetch("/api/status", { cache: "no-store" });
      const status = await response.json();
      playing = Boolean(status.now);
      nowEl.textContent = status.now ? "Now Playing: " + status.now : "Nothing is playing";
      document.getElementById("caption").textContent = nowEl.textContent;
      const upcoming = status.upcoming || (status.next ? [status.next] : []);
      nextEl.replaceChildren(
        ...upcoming.map((title) => Object.assign(document.createElement("li"), { textContent: title })),
      );
      nextEl.hidden = upcoming.length === 0;
    } catch (_error) {
      playing = false;
    }
    waiting.hidden = playing && video.readyState >= 2;
    if (!playing) show("Waiting for the next video…");

    // Recover without a reload if the player got stuck while video is playing.
    const stuck = playing && video.readyState < 3;
    if (stuck) {
      stuckSince = stuckSince || Date.now();
      if (Date.now() - stuckSince > 20000) {
        stuckSince = null;
        startHls();
      }
    } else {
      stuckSince = null;
    }
  }

  video.addEventListener("playing", () => {
    waiting.hidden = true;
    unmute.hidden = !video.muted;
  });
  video.addEventListener("volumechange", () => {
    unmute.hidden = !video.muted;
  });
  unmute.addEventListener("click", () => {
    video.muted = false;
    video.play();
  });

  // Live viewing: no pause or seeking. Anything that pauses it (a media key, a tap) resumes.
  video.addEventListener("pause", () => {
    if (!video.ended) video.play().catch(() => {});
  });
  const muteButton = document.getElementById("mute");
  const volume = document.getElementById("volume");
  const stage = document.querySelector(".stage");
  muteButton.addEventListener("click", () => {
    video.muted = !video.muted;
  });
  volume.addEventListener("input", () => {
    video.volume = Number(volume.value);
    video.muted = video.volume === 0;
  });
  video.addEventListener("volumechange", () => {
    muteButton.textContent = video.muted ? "Unmute" : "Mute";
  });
  // Fullscreen, feature-detected: the standard API on the stage (keeps the bubbles), the prefixed
  // one, and on iPhone (no element fullscreen) the video's own native player. Never verified on a
  // real iPhone; every call is guarded so a missing or refusing API does nothing instead of throwing.
  document.getElementById("fullscreen").addEventListener("click", () => {
    const attempt = (fn) => {
      try {
        const result = fn();
        if (result && result.catch) result.catch(() => {});
        return true;
      } catch (error) {
        return false;
      }
    };
    if (document.fullscreenElement || document.webkitFullscreenElement) {
      if (document.exitFullscreen) attempt(() => document.exitFullscreen());
      else if (document.webkitExitFullscreen) attempt(() => document.webkitExitFullscreen());
    } else if (stage.requestFullscreen) attempt(() => stage.requestFullscreen());
    else if (stage.webkitRequestFullscreen) attempt(() => stage.webkitRequestFullscreen());
    else if (video.webkitEnterFullscreen) attempt(() => video.webkitEnterFullscreen()); // iPhone
  });
  stage.addEventListener("touchstart", () => {
    stage.classList.add("touched");
    clearTimeout(stage.hideTimer);
    stage.hideTimer = setTimeout(() => stage.classList.remove("touched"), 3000);
  }, { passive: true });

  // The side panel: Hide/collapse is remembered; on phones the tabs pick the pane.
  const layout = document.querySelector("main");
  const panelOpen = document.getElementById("panel-open");
  const PANEL_KEY = "theater.panel";
  function setCollapsed(collapsed) {
    layout.classList.toggle("collapsed", collapsed);
    const hide = document.getElementById("panel-hide");
    hide.textContent = collapsed ? "‹" : "×";
    hide.setAttribute("aria-label", collapsed ? "Show Panel" : "Hide Panel");
    hide.title = collapsed ? "Show Panel" : "Hide Panel";
    window.dispatchEvent(new Event("panelchange"));
    try {
      localStorage.setItem(PANEL_KEY, collapsed ? "closed" : "open");
    } catch (_error) { /* private mode: not remembered */ }
  }
  let wasClosed = false;
  try {
    wasClosed = localStorage.getItem(PANEL_KEY) === "closed";
  } catch (_error) { /* ignore */ }
  setCollapsed(wasClosed);
  document.getElementById("panel-hide").addEventListener("click", () => {
    setCollapsed(!layout.classList.contains("collapsed"));
  });
  panelOpen.addEventListener("click", () => setCollapsed(false));
  const panes = document.getElementById("panes");
  for (const tab of document.querySelectorAll("#tabs .tab")) {
    tab.addEventListener("click", () => {
      for (const other of document.querySelectorAll("#tabs .tab")) {
        other.setAttribute("aria-selected", String(other === tab));
      }
      panes.dataset.tab = tab.dataset.pane;
      setCollapsed(false);
      window.dispatchEvent(new Event("panelchange"));
    });
  }

  startHls();
  poll();
  setInterval(poll, 3000);
})();
