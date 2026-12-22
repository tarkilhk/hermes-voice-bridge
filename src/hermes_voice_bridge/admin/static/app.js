/* Hermes Voice Bridge — Protected Local Admin UI Client */

(() => {
  "use strict";

  const THEME_STORAGE_KEY = "hvb_admin_theme";

  const STATE_META = {
    idle: {
      label: "Idle",
      description: "Waiting for local wake word",
      tone: "idle",
      icon:
        '<svg class="state-icon" viewBox="0 0 48 48" aria-hidden="true">' +
        '<circle cx="24" cy="24" r="14" fill="none" stroke="currentColor" stroke-width="3.2"/>' +
        '<path d="M17 24H31" stroke="currentColor" stroke-width="3.2" stroke-linecap="round"/>' +
        "</svg>",
    },
    listening: {
      label: "Listening",
      description: "Hearing a request",
      tone: "voice",
      icon:
        '<svg class="state-icon" viewBox="0 0 48 48" aria-hidden="true">' +
        '<path d="M8 20V28 M16 13V35 M24 6V42 M32 16V32 M40 21V27" fill="none" stroke="currentColor" stroke-width="3.2" stroke-linecap="round"/>' +
        "</svg>",
    },
    thinking: {
      label: "Thinking",
      description: "Hermes is working",
      tone: "voice",
      icon:
        '<svg class="state-icon" viewBox="0 0 48 48" aria-hidden="true">' +
        '<circle cx="12" cy="24" r="3.5" fill="currentColor"/>' +
        '<circle cx="24" cy="24" r="3.5" fill="currentColor"/>' +
        '<circle cx="36" cy="24" r="3.5" fill="currentColor"/>' +
        "</svg>",
    },
    speaking: {
      label: "Speaking",
      description: "Playing a reply",
      tone: "voice",
      icon:
        '<svg class="state-icon" viewBox="0 0 48 48" aria-hidden="true">' +
        '<path d="M10 19H17L26 11V37L17 29H10Z" fill="currentColor"/>' +
        '<path d="M31 18C34 21 34 27 31 30 M36 13C41 19 41 29 36 35" fill="none" stroke="currentColor" stroke-width="3" stroke-linecap="round"/>' +
        "</svg>",
    },
    offline: {
      label: "Offline",
      description: "Device unreachable",
      tone: "fault",
      icon:
        '<svg class="state-icon" viewBox="0 0 48 48" aria-hidden="true">' +
        '<path d="M10 18C18 11 30 11 38 18 M15 24C20 20 28 20 33 24 M21 30C23 28.5 25 28.5 27 30" fill="none" stroke="currentColor" stroke-width="3" stroke-linecap="round"/>' +
        '<path d="M10 38L38 10" stroke="currentColor" stroke-width="3.2" stroke-linecap="round"/>' +
        "</svg>",
    },
  };

  const CLOUD_MIC_ICONS = {
    not_sending:
      '<svg class="state-icon" viewBox="0 0 48 48" aria-hidden="true">' +
      '<path d="M14 34H35A8 8 0 0 0 36 18A11 11 0 0 0 15 16A8 8 0 0 0 14 34Z" fill="none" stroke="currentColor" stroke-width="3" stroke-linejoin="round"/>' +
      '<path d="M10 38L38 10" stroke="currentColor" stroke-width="3.2" stroke-linecap="round"/>' +
      "</svg>",
    sending:
      '<svg class="state-icon" viewBox="0 0 48 48" aria-hidden="true">' +
      '<path d="M14 34H35A8 8 0 0 0 36 18A11 11 0 0 0 15 16A8 8 0 0 0 14 34Z" fill="none" stroke="currentColor" stroke-width="3" stroke-linejoin="round"/>' +
      '<path d="M24 31V20 M19 24L24 19L29 24" fill="none" stroke="currentColor" stroke-width="3" stroke-linecap="round" stroke-linejoin="round"/>' +
      "</svg>",
    unknown:
      '<svg class="state-icon" viewBox="0 0 48 48" aria-hidden="true">' +
      '<path d="M14 34H35A8 8 0 0 0 36 18A11 11 0 0 0 15 16A8 8 0 0 0 14 34Z" fill="none" stroke="currentColor" stroke-width="3" stroke-linejoin="round"/>' +
      '<path d="M21 21C21 19 22.5 18 24.5 18C26.5 18 28 19.2 28 21C28 22.6 26.8 23.4 25.4 24.2C24.5 24.7 24 25.3 24 26.5" fill="none" stroke="currentColor" stroke-width="2.8" stroke-linecap="round"/>' +
      '<circle cx="24" cy="30.5" r="1.8" fill="currentColor"/>' +
      "</svg>",
  };

  const state = {
    authenticated: false,
    devices: [],
    discoveredDevices: [],
    selectedDeviceId: null,
    timeouts: {
      silence_timeout_s: 15,
      room_inactivity_timeout_s: 1800,
    },
    ws: null,
    reconnectTimer: null,
  };

  const els = {
    loginView: document.getElementById("login-view"),
    loginForm: document.getElementById("login-form"),
    tokenInput: document.getElementById("admin-token-input"),
    loginError: document.getElementById("login-error"),
    adminConsole: document.getElementById("admin-console"),
    signoutBtn: document.getElementById("signout-btn"),
    liveStatus: document.getElementById("live-status"),
    themeToggle: document.getElementById("theme-toggle"),
    globalFeedback: document.getElementById("global-feedback"),
    refreshAllBtn: document.getElementById("refresh-all-btn"),
    roomsGrid: document.getElementById("rooms-grid"),
    roomsEmpty: document.getElementById("rooms-empty"),
    drawer: document.getElementById("device-drawer"),
    drawerHeading: document.getElementById("drawer-heading"),
    drawerSubtitle: document.getElementById("drawer-subtitle"),
    closeDrawerBtn: document.getElementById("close-drawer-btn"),
    assignRoomForm: document.getElementById("assign-room-form"),
    drawerRoomInput: document.getElementById("drawer-room-input"),
    volumeForm: document.getElementById("volume-form"),
    drawerVolumeInput: document.getElementById("drawer-volume-input"),
    drawerVolumeValue: document.getElementById("drawer-volume-value"),
    playTestAudioBtn: document.getElementById("play-test-audio-btn"),
    sensitivityForm: document.getElementById("sensitivity-form"),
    drawerSensitivityInput: document.getElementById("drawer-sensitivity-input"),
    drawerSensitivityValue: document.getElementById("drawer-sensitivity-value"),
    drawerFeedback: document.getElementById("drawer-feedback"),
    discoveredList: document.getElementById("discovered-list"),
    discoveredEmpty: document.getElementById("discovered-empty"),
    discoverSimForm: document.getElementById("discover-sim-form"),
    simDeviceId: document.getElementById("sim-device-id"),
    simDeviceName: document.getElementById("sim-device-name"),
    checkConnectionsBtn: document.getElementById("check-connections-btn"),
    timeoutsForm: document.getElementById("timeouts-form"),
    silenceTimeoutInput: document.getElementById("silence-timeout-input"),
    inactivityTimeoutInput: document.getElementById("inactivity-timeout-input"),
    inactivityMinutesReadout: document.getElementById("inactivity-minutes-readout"),
    timeoutsFeedback: document.getElementById("timeouts-feedback"),
  };

  function getPreferredTheme() {
    const saved = window.localStorage.getItem(THEME_STORAGE_KEY);
    if (saved === "light" || saved === "dark") {
      return saved;
    }
    return window.matchMedia && window.matchMedia("(prefers-color-scheme: dark)").matches
      ? "dark"
      : "light";
  }

  function applyTheme(theme) {
    document.documentElement.setAttribute("data-theme", theme);
    els.themeToggle.textContent =
      theme === "dark" ? "Switch to light theme" : "Switch to dark theme";
  }

  function escapeHtml(value) {
    return String(value ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function showAlert(el, message, tone) {
    el.textContent = message;
    el.classList.remove("hidden", "alert-ok", "alert-fault");
    if (tone === "ok") {
      el.classList.add("alert-ok");
    } else if (tone === "fault") {
      el.classList.add("alert-fault");
    }
  }

  function hideAlert(el) {
    el.classList.add("hidden");
    el.textContent = "";
  }

  async function apiFetch(path, options = {}) {
    const resp = await fetch(path, {
      credentials: "same-origin",
      headers: {
        "Content-Type": "application/json",
        ...(options.headers || {}),
      },
      ...options,
    });
    let body = null;
    try {
      body = await resp.json();
    } catch {
      body = null;
    }
    if (resp.status === 401) {
      setAuthenticated(false);
    }
    return { ok: resp.ok, status: resp.status, body };
  }

  function setAuthenticated(isAuthed) {
    state.authenticated = isAuthed;
    els.loginView.classList.toggle("hidden", isAuthed);
    els.adminConsole.classList.toggle("hidden", !isAuthed);
    els.signoutBtn.classList.toggle("hidden", !isAuthed);
    els.liveStatus.classList.toggle("hidden", !isAuthed);
    if (!isAuthed) {
      closeAdminSocket();
      state.devices = [];
      state.discoveredDevices = [];
      state.selectedDeviceId = null;
      els.drawer.classList.add("hidden");
    }
  }

  function renderRooms() {
    const devices = state.devices;
    els.roomsEmpty.classList.toggle("hidden", devices.length > 0);
    els.roomsGrid.innerHTML = devices
      .map((dev) => {
        const meta = STATE_META[dev.state] || STATE_META.idle;
        const cloudKey = dev.cloud_mic_state || "unknown";
        const cloudIcon = CLOUD_MIC_ICONS[cloudKey] || CLOUD_MIC_ICONS.unknown;
        const cloudClass =
          cloudKey === "sending"
            ? "cloud-mic-row cloud-mic-sending"
            : cloudKey === "unknown"
            ? "cloud-mic-row cloud-mic-unknown"
            : "cloud-mic-row";
        const roomHeading = dev.room_id ? dev.room_id : "Unassigned room";
        const selectedClass =
          state.selectedDeviceId === dev.device_id ? "room-card room-card-selected" : "room-card";

        return (
          `<article class="${selectedClass}" data-device-id="${escapeHtml(dev.device_id)}">` +
          `<div class="room-card-top">` +
          `<div class="room-identity">` +
          `<h2 class="room-heading">${escapeHtml(roomHeading)}</h2>` +
          `<p class="detail-text">${escapeHtml(dev.display_name)}</p>` +
          `</div>` +
          `</div>` +
          `<div class="state-row state-row-${meta.tone}">` +
          meta.icon +
          `<div>` +
          `<span class="state-label">${escapeHtml(meta.label)}</span>` +
          ` — <span>${escapeHtml(dev.state_description || meta.description)}</span>` +
          `</div>` +
          `</div>` +
          `<div class="${cloudClass}" data-cloud-mic-state="${escapeHtml(cloudKey)}">` +
          cloudIcon +
          `<span>${escapeHtml(dev.cloud_mic_label || "Cloud mic status unknown")}</span>` +
          `</div>` +
          `<div class="room-card-meta">` +
          `<span>Volume <span class="mono">${escapeHtml(dev.volume)}%</span></span>` +
          `<span>Wake <span class="mono">${escapeHtml(Number(dev.wake_sensitivity).toFixed(2))}</span></span>` +
          `</div>` +
          `<div class="room-card-footer">` +
          `<button type="button" class="btn btn-secondary" data-action="view-device" data-device-id="${escapeHtml(dev.device_id)}">View device</button>` +
          `</div>` +
          `</article>`
        );
      })
      .join("");

    if (state.selectedDeviceId) {
      const selected = state.devices.find((d) => d.device_id === state.selectedDeviceId);
      if (selected) {
        populateDrawer(selected, false);
      } else {
        els.drawer.classList.add("hidden");
        state.selectedDeviceId = null;
      }
    }
  }

  function populateDrawer(device, resetFeedback) {
    state.selectedDeviceId = device.device_id;
    els.drawerHeading.textContent = device.display_name;
    els.drawerSubtitle.textContent = `Device ID: ${device.device_id}`;
    if (document.activeElement !== els.drawerRoomInput) {
      els.drawerRoomInput.value = device.room_id || "";
    }
    if (document.activeElement !== els.drawerVolumeInput) {
      els.drawerVolumeInput.value = String(device.volume);
      els.drawerVolumeValue.textContent = `${device.volume}%`;
    }
    if (document.activeElement !== els.drawerSensitivityInput) {
      els.drawerSensitivityInput.value = String(device.wake_sensitivity);
      els.drawerSensitivityValue.textContent = Number(device.wake_sensitivity).toFixed(2);
    }
    if (resetFeedback) {
      hideAlert(els.drawerFeedback);
    }
    els.drawer.classList.remove("hidden");
  }

  function renderDiscovered() {
    const items = state.discoveredDevices;
    els.discoveredEmpty.classList.toggle("hidden", items.length > 0);
    els.discoveredList.innerHTML = items
      .map(
        (dev) =>
          `<form class="panel discovered-card" data-pair-device-id="${escapeHtml(dev.device_id)}">` +
          `<div class="room-identity">` +
          `<h3 class="control-title">${escapeHtml(dev.display_name)}</h3>` +
          `<p class="detail-text mono">${escapeHtml(dev.device_id)} · ${dev.connected ? "Connected" : "Discovered"}</p>` +
          `</div>` +
          `<div class="inline-form-row">` +
          `<div class="field-group">` +
          `<label class="field-label" for="pair-room-${escapeHtml(dev.device_id)}">Assign room</label>` +
          `<input id="pair-room-${escapeHtml(dev.device_id)}" name="room_id" type="text" class="text-input" value="${escapeHtml(dev.room_id || "")}" placeholder="e.g. study" />` +
          `</div>` +
          `<button type="submit" class="btn btn-primary">Pair device</button>` +
          `</div>` +
          `</form>`
      )
      .join("");
  }

  function renderDiagnostics(report) {
    if (!report || !report.services) {
      return;
    }
    for (const key of ["hermes", "gpt_live"]) {
      const svc = report.services[key];
      if (!svc) continue;
      const badge = document.querySelector(`[data-diag-badge="${key}"]`);
      const summary = document.querySelector(`[data-diag-summary="${key}"]`);
      const latency = document.querySelector(`[data-diag-latency="${key}"]`);
      if (badge) {
        badge.textContent = svc.ok ? "Connected" : "Fault";
        badge.classList.remove("badge-ok", "badge-fault");
        badge.classList.add(svc.ok ? "badge-ok" : "badge-fault");
      }
      if (summary) {
        summary.textContent = svc.summary || (svc.ok ? "Healthy" : "Unavailable");
      }
      if (latency) {
        latency.textContent =
          typeof svc.latency_ms === "number" ? `Checked in ${svc.latency_ms.toFixed(1)} ms` : "";
      }
    }
  }

  function updateInactivityReadout(seconds) {
    const num = Number(seconds);
    if (!Number.isFinite(num) || num <= 0) {
      els.inactivityMinutesReadout.textContent = "—";
      return;
    }
    if (num >= 60) {
      const mins = num / 60;
      els.inactivityMinutesReadout.textContent =
        Number.isInteger(mins) ? `${mins} min` : `${mins.toFixed(1)} min`;
    } else {
      els.inactivityMinutesReadout.textContent = `${num} s`;
    }
  }

  function renderTimeouts(timeouts) {
    if (!timeouts) return;
    state.timeouts = timeouts;
    if (document.activeElement !== els.silenceTimeoutInput) {
      els.silenceTimeoutInput.value = String(timeouts.silence_timeout_s);
    }
    if (document.activeElement !== els.inactivityTimeoutInput) {
      els.inactivityTimeoutInput.value = String(timeouts.room_inactivity_timeout_s);
    }
    updateInactivityReadout(timeouts.room_inactivity_timeout_s);
  }

  function applyDevicesPayload(devicesList, discoveredList) {
    if (Array.isArray(devicesList)) {
      state.devices = devicesList;
    }
    if (Array.isArray(discoveredList)) {
      state.discoveredDevices = discoveredList;
    }
    renderRooms();
    renderDiscovered();
  }

  async function loadOverview() {
    const res = await apiFetch("/api/admin/overview");
    if (!res.ok || !res.body) {
      return;
    }
    applyDevicesPayload(res.body.devices, res.body.discovered_devices);
    renderTimeouts(res.body.timeouts);
    if (res.body.diagnostics) {
      renderDiagnostics(res.body.diagnostics);
    }
  }

  async function runDiagnostics() {
    els.checkConnectionsBtn.disabled = true;
    try {
      const res = await apiFetch("/api/admin/diagnostics");
      if (res.ok && res.body) {
        renderDiagnostics(res.body);
      }
    } finally {
      els.checkConnectionsBtn.disabled = false;
    }
  }

  function closeAdminSocket() {
    if (state.reconnectTimer) {
      clearTimeout(state.reconnectTimer);
      state.reconnectTimer = null;
    }
    if (state.ws) {
      try {
        state.ws.close();
      } catch {
        // ignore
      }
      state.ws = null;
    }
  }

  function connectAdminSocket() {
    closeAdminSocket();
    if (!state.authenticated) return;
    const proto = window.location.protocol === "https:" ? "wss:" : "ws:";
    const ws = new WebSocket(`${proto}//${window.location.host}/ws/admin`);
    state.ws = ws;

    ws.addEventListener("open", () => {
      els.liveStatus.textContent = "Live updates connected";
    });

    ws.addEventListener("message", (event) => {
      let msg = null;
      try {
        msg = JSON.parse(event.data);
      } catch {
        return;
      }
      if (!msg || typeof msg !== "object") return;
      if (msg.type === "snapshot") {
        applyDevicesPayload(msg.devices, msg.discovered_devices);
        renderTimeouts(msg.timeouts);
      } else if (msg.type === "device_updated" && Array.isArray(msg.devices)) {
        const paired = msg.devices.filter((d) => d.paired);
        const discovered = msg.devices.filter((d) => !d.paired);
        applyDevicesPayload(paired, discovered);
      } else if (msg.type === "settings_updated" && msg.timeouts) {
        renderTimeouts(msg.timeouts);
      }
    });

    ws.addEventListener("close", () => {
      if (!state.authenticated) return;
      els.liveStatus.textContent = "Reconnecting live updates";
      state.reconnectTimer = setTimeout(() => {
        if (state.authenticated) {
          connectAdminSocket();
        }
      }, 2500);
    });
  }

  // Event bindings
  els.themeToggle.addEventListener("click", () => {
    const current = document.documentElement.getAttribute("data-theme") || getPreferredTheme();
    const next = current === "dark" ? "light" : "dark";
    window.localStorage.setItem(THEME_STORAGE_KEY, next);
    applyTheme(next);
  });

  els.loginForm.addEventListener("submit", async (e) => {
    e.preventDefault();
    hideAlert(els.loginError);
    const token = els.tokenInput.value.trim();
    if (!token) {
      showAlert(els.loginError, "Enter the configured admin token to sign in.", "fault");
      return;
    }
    const res = await apiFetch("/api/admin/auth/login", {
      method: "POST",
      body: JSON.stringify({ token }),
    });
    if (!res.ok) {
      showAlert(
        els.loginError,
        (res.body && res.body.message) || "Sign in failed. Check the admin token.",
        "fault"
      );
      return;
    }
    els.tokenInput.value = "";
    setAuthenticated(true);
    await loadOverview();
    connectAdminSocket();
  });

  els.signoutBtn.addEventListener("click", async () => {
    await apiFetch("/api/admin/auth/logout", { method: "POST" });
    setAuthenticated(false);
  });

  els.refreshAllBtn.addEventListener("click", () => {
    loadOverview();
  });

  els.checkConnectionsBtn.addEventListener("click", () => {
    runDiagnostics();
  });

  els.roomsGrid.addEventListener("click", (e) => {
    const btn = e.target.closest('[data-action="view-device"]');
    if (!btn) return;
    const deviceId = btn.getAttribute("data-device-id");
    const found = state.devices.find((d) => d.device_id === deviceId);
    if (found) {
      populateDrawer(found, true);
      renderRooms();
      els.drawer.scrollIntoView({ behavior: "auto", block: "nearest" });
    }
  });

  els.closeDrawerBtn.addEventListener("click", () => {
    state.selectedDeviceId = null;
    els.drawer.classList.add("hidden");
    renderRooms();
  });

  els.drawerVolumeInput.addEventListener("input", () => {
    els.drawerVolumeValue.textContent = `${els.drawerVolumeInput.value}%`;
  });

  els.drawerSensitivityInput.addEventListener("input", () => {
    els.drawerSensitivityValue.textContent = Number(els.drawerSensitivityInput.value).toFixed(2);
  });

  els.assignRoomForm.addEventListener("submit", async (e) => {
    e.preventDefault();
    if (!state.selectedDeviceId) return;
    const roomId = els.drawerRoomInput.value.trim();
    if (!roomId) return;
    const res = await apiFetch(
      `/api/admin/devices/${encodeURIComponent(state.selectedDeviceId)}/room`,
      {
        method: "POST",
        body: JSON.stringify({ room_id: roomId }),
      }
    );
    if (res.ok) {
      showAlert(els.drawerFeedback, `Assigned ${state.selectedDeviceId} to ${roomId}.`, "ok");
      await loadOverview();
    } else {
      showAlert(
        els.drawerFeedback,
        (res.body && res.body.message) || "Failed to update room assignment.",
        "fault"
      );
    }
  });

  els.volumeForm.addEventListener("submit", async (e) => {
    e.preventDefault();
    if (!state.selectedDeviceId) return;
    const volume = Number.parseInt(els.drawerVolumeInput.value, 10);
    const res = await apiFetch(
      `/api/admin/devices/${encodeURIComponent(state.selectedDeviceId)}/volume`,
      {
        method: "POST",
        body: JSON.stringify({ volume }),
      }
    );
    if (res.ok) {
      showAlert(els.drawerFeedback, `Set ${state.selectedDeviceId} volume to ${volume}%.`, "ok");
    } else {
      showAlert(
        els.drawerFeedback,
        (res.body && res.body.message) || "Failed to update volume.",
        "fault"
      );
    }
  });

  els.playTestAudioBtn.addEventListener("click", async () => {
    if (!state.selectedDeviceId) return;
    const res = await apiFetch(
      `/api/admin/devices/${encodeURIComponent(state.selectedDeviceId)}/test-audio`,
      {
        method: "POST",
        body: JSON.stringify({}),
      }
    );
    if (res.ok) {
      showAlert(els.drawerFeedback, `Sent test audio to ${state.selectedDeviceId}.`, "ok");
    } else {
      showAlert(
        els.drawerFeedback,
        (res.body && res.body.message) || "Failed to trigger test audio.",
        "fault"
      );
    }
  });

  els.sensitivityForm.addEventListener("submit", async (e) => {
    e.preventDefault();
    if (!state.selectedDeviceId) return;
    const sensitivity = Number.parseFloat(els.drawerSensitivityInput.value);
    const res = await apiFetch(
      `/api/admin/devices/${encodeURIComponent(state.selectedDeviceId)}/wake-sensitivity`,
      {
        method: "POST",
        body: JSON.stringify({ wake_sensitivity: sensitivity }),
      }
    );
    if (res.ok) {
      showAlert(
        els.drawerFeedback,
        `Updated ${state.selectedDeviceId} wake-word sensitivity to ${sensitivity.toFixed(2)}.`,
        "ok"
      );
    } else {
      showAlert(
        els.drawerFeedback,
        (res.body && res.body.message) || "Failed to update wake-word sensitivity.",
        "fault"
      );
    }
  });

  els.discoveredList.addEventListener("submit", async (e) => {
    const form = e.target.closest("[data-pair-device-id]");
    if (!form) return;
    e.preventDefault();
    const deviceId = form.getAttribute("data-pair-device-id");
    const roomInput = form.querySelector('input[name="room_id"]');
    const roomId = roomInput ? roomInput.value.trim() : "";
    const res = await apiFetch(`/api/admin/devices/${encodeURIComponent(deviceId)}/pair`, {
      method: "POST",
      body: JSON.stringify({ room_id: roomId || null }),
    });
    if (res.ok) {
      showAlert(els.globalFeedback, `Paired speaker ${deviceId}.`, "ok");
      await loadOverview();
    } else {
      showAlert(
        els.globalFeedback,
        (res.body && res.body.message) || "Failed to pair device.",
        "fault"
      );
    }
  });

  els.discoverSimForm.addEventListener("submit", async (e) => {
    e.preventDefault();
    const deviceId = els.simDeviceId.value.trim();
    const displayName = els.simDeviceName.value.trim();
    if (!deviceId) return;
    const res = await apiFetch("/api/admin/devices/discover", {
      method: "POST",
      body: JSON.stringify({
        device_id: deviceId,
        display_name: displayName || deviceId,
      }),
    });
    if (res.ok) {
      els.simDeviceId.value = "";
      els.simDeviceName.value = "";
      showAlert(els.globalFeedback, `Discovered speaker ${deviceId}.`, "ok");
      await loadOverview();
    } else {
      showAlert(
        els.globalFeedback,
        (res.body && res.body.message) || "Failed to register discovered speaker.",
        "fault"
      );
    }
  });

  els.inactivityTimeoutInput.addEventListener("input", () => {
    updateInactivityReadout(els.inactivityTimeoutInput.value);
  });

  els.timeoutsForm.addEventListener("submit", async (e) => {
    e.preventDefault();
    hideAlert(els.timeoutsFeedback);
    const silenceVal = Number.parseFloat(els.silenceTimeoutInput.value);
    const inactivityVal = Number.parseFloat(els.inactivityTimeoutInput.value);
    const res = await apiFetch("/api/admin/settings/timeouts", {
      method: "PATCH",
      body: JSON.stringify({
        silence_timeout_s: silenceVal,
        room_inactivity_timeout_s: inactivityVal,
      }),
    });
    if (res.ok && res.body) {
      renderTimeouts(res.body.timeouts);
      showAlert(els.timeoutsFeedback, "Saved voice and conversation timeouts.", "ok");
    } else {
      showAlert(
        els.timeoutsFeedback,
        (res.body && res.body.message) || "Failed to save timeouts.",
        "fault"
      );
    }
  });

  // Boot
  applyTheme(getPreferredTheme());
  (async () => {
    const me = await apiFetch("/api/admin/auth/me");
    if (me.ok) {
      setAuthenticated(true);
      await loadOverview();
      connectAdminSocket();
    } else {
      setAuthenticated(false);
    }
  })();
})();
