const SETTLE_MS = 240;
const RATE_WINDOW_MS = 5_000;

export function createBrowserViewportPresentation({ screen, send, initialize }) {
  const follow = document.querySelector("#browser-follow-window");
  const quality = document.querySelector("#browser-stream-quality");
  const details = document.querySelector("#browser-view-delivery");
  const note = document.querySelector("#browser-view-control-note");
  const deviceMenu = follow.closest("details");
  const toolsMenu = deviceMenu.parentElement.closest("details");
  let state = null;
  let canControl = false;
  let request;
  let resizeTimer;
  let rateTimer;
  let bitmap;
  let started;
  const traffic = [];

  function measure() {
    const width = Math.min(screen.clientWidth, 4096);
    const height = Math.min(screen.clientHeight, 4096);
    return width && height ? { width, height } : null;
  }

  function refreshControls() {
    follow.checked = state?.follow_window === true;
    quality.value = state?.stream_quality || "balanced";
    follow.disabled = !canControl || Boolean(request) || state?.device_emulation?.profile_id !== "desktop";
    quality.disabled = !canControl || Boolean(request);
    note.hidden = !state || canControl;
  }

  function change(action, fields) {
    if (canControl && !request) request = send({ type: "viewportPresentation", action, ...fields });
    refreshControls();
  }

  function resize() {
    clearTimeout(resizeTimer);
    if (!canControl || request || !state) return;
    const fresh = initialize && state.follow_window === null;
    if (!fresh && !state.follow_window) return;
    resizeTimer = setTimeout(() => {
      const size = measure();
      if (!size) return;
      if (fresh) {
        initialize = false;
        change("initialize", size);
      } else if (size.width !== state.viewport.width || size.height !== state.viewport.height) {
        change("resize", size);
      }
    }, SETTLE_MS);
  }

  function updateMeter(now = performance.now()) {
    while (traffic.length && traffic[0].at < now - RATE_WINDOW_MS) traffic.shift();
    if (!deviceMenu.open || !toolsMenu.open) return;
    const viewport = state?.viewport;
    if (!viewport || !bitmap) {
      details.textContent = viewport ? `视口 ${viewport.width} × ${viewport.height} · 等待画面` : "";
      return;
    }
    const seconds = Math.min(RATE_WINDOW_MS, now - started) / 1000;
    const bytes = traffic.reduce((sum, entry) => sum + entry.bytes, 0);
    const rate = seconds >= 1 ? bytes / seconds : null;
    const downlink = rate === null ? "正在测量下行"
      : `画面下行 ${(rate * 8 / 1e6).toFixed(2)} Mbps · 约 ${(rate * 3_600 / 1e9).toFixed(2)} GB/小时`;
    details.textContent = `视口 ${viewport.width} × ${viewport.height} · 传输 ${bitmap.width} × ${bitmap.height} · ${downlink}`;
  }

  function watchMeter() {
    clearInterval(rateTimer);
    if (!deviceMenu.open || !toolsMenu.open) return;
    updateMeter();
    rateTimer = setInterval(updateMeter, 1000);
  }

  follow.addEventListener("change", () => {
    initialize = false;
    const size = measure();
    if (!follow.checked || size) change(follow.checked ? "follow" : "fixed", size);
  });
  quality.addEventListener("change", () => change("quality", { quality: quality.value }));
  deviceMenu.addEventListener("toggle", watchMeter);
  toolsMenu.addEventListener("toggle", watchMeter);

  return {
    get canControl() { return canControl; },
    sync(snapshot) {
      if (typeof snapshot.controls_viewport !== "boolean") return;
      const changed = canControl !== snapshot.controls_viewport
        || state?.follow_window !== snapshot.follow_window
        || state?.viewport?.width !== snapshot.viewport?.width || state?.viewport?.height !== snapshot.viewport?.height;
      state = snapshot;
      canControl = snapshot.controls_viewport;
      refreshControls();
      if (changed) resize();
    },
    resize,
    disconnect() {
      canControl = false;
      state = bitmap = started = request = null;
      traffic.length = 0;
      clearTimeout(resizeTimer);
      refreshControls();
      updateMeter();
    },
    complete(id, failed = false) {
      if (!request || request !== id) return;
      request = undefined;
      refreshControls();
      if (!failed) resize();
    },
    receiveBytes(bytes) {
      const at = performance.now();
      started ??= at;
      while (traffic.length && traffic[0].at < at - RATE_WINDOW_MS) traffic.shift();
      traffic.push({ at, bytes });
    },
    showFrame(width, height) {
      if (bitmap?.width === width && bitmap.height === height) return;
      bitmap = { width, height };
      updateMeter();
    },
  };
}
