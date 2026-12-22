/* Hermes Voice Bridge — Protected Local Room Console Client */

(() => {
  "use strict";

  const THEME_STORAGE_KEY = "hvb_admin_theme";
  const DEFAULT_STALE_AFTER_S = 15;

  function speakerGlyphSvg(uid) {
    const safeUid = String(uid).replace(/[^a-zA-Z0-9_-]/g, "_");
    const patId = `mesh-${safeUid}`;
    return (
      `<svg class="speaker-glyph" viewBox="0 0 60 74" aria-hidden="true">` +
      `<defs><pattern id="${patId}" width="7" height="7" patternUnits="userSpaceOnUse">` +
      `<circle cx="3.5" cy="3.5" r="1.7" fill="#71879A"/>` +
      `</pattern></defs>` +
      `<g transform="translate(2 2)" stroke="currentColor" stroke-width="3" fill="none">` +
      `<rect x="0" y="0" width="56" height="70" rx="17"/>` +
      `<path d="M20 12H36" stroke-linecap="round"/>` +
      `<rect x="6" y="20" width="44" height="43" rx="10" fill="url(#${patId})" stroke="none"/>` +
      `</g></svg>`
    );
  }

  // Exact static state icons matching docs/ui/identity.svg lines 113-122
  const STATE_META = {
    idle: {
      label: "Idle",
      tone: "idle",
      icon:
        '<svg class="status-icon" viewBox="-24 -24 48 48" aria-hidden="true">' +
        '<g fill="none" stroke="currentColor" stroke-width="3" stroke-linecap="round" stroke-linejoin="round">' +
        '<circle cx="0" cy="0" r="17"/>' +
        '<path d="M-6 0H6"/>' +
        "</g></svg>",
    },
    listening: {
      label: "Listening",
      tone: "voice",
      icon:
        '<svg class="status-icon" viewBox="-24 -24 48 48" aria-hidden="true">' +
        '<path d="M-16 -4V4 M-8 -11V11 M0 -18V18 M8 -8V8 M16 -3V3" fill="none" stroke="currentColor" stroke-width="3" stroke-linecap="round" stroke-linejoin="round"/>' +
        "</svg>",
    },
    thinking: {
      label: "Thinking",
      tone: "voice",
      icon:
        '<svg class="status-icon" viewBox="-24 -24 48 48" aria-hidden="true">' +
        '<g fill="currentColor">' +
        '<circle cx="-15" cy="0" r="4.5"/><circle cx="0" cy="0" r="4.5"/><circle cx="15" cy="0" r="4.5"/>' +
        "</g></svg>",
    },
    speaking: {
      label: "Speaking",
      tone: "voice",
      icon:
        '<svg class="status-icon" viewBox="-24 -24 48 48" aria-hidden="true">' +
        '<path d="M-19 -6H-11L-1 -15V15L-11 6H-19Z M6 -8Q14 0 6 8 M12 -15Q27 0 12 15" fill="none" stroke="currentColor" stroke-width="3" stroke-linecap="round" stroke-linejoin="round"/>' +
        "</svg>",
    },
    offline: {
      label: "Offline",
      tone: "fault",
      icon:
        '<svg class="status-icon" viewBox="-24 -24 48 48" aria-hidden="true">' +
        '<path d="M-17 -17L17 17 M-20 -8Q-17 -11 -14 -12 M-6 -15Q8 -18 20 -8 M-13 0Q-9 -4 -5 -4 M5 -5Q10 -4 13 0 M-6 8Q0 3 6 8 M0 15V16" fill="none" stroke="currentColor" stroke-width="3" stroke-linecap="round" stroke-linejoin="round"/>' +
        "</svg>",
    },
  };

  // Exact cloud transmission icons matching docs/ui/identity.svg lines 35, 89-91, 103-105
  const CLOUD_MIC_ICONS = {
    not_sending:
      '<svg class="cloud-icon" viewBox="-22 -22 44 44" aria-hidden="true">' +
      '<g fill="none" stroke="currentColor" stroke-width="3" stroke-linecap="round" stroke-linejoin="round">' +
      '<path d="M-10 8a7 7 0 0 1 -1 -14a10 10 0 0 1 19 -1a7.5 7.5 0 0 1 1 15"/>' +
      '<path d="M-10 8H9M-15 -16L15 15"/>' +
      "</g></svg>",
    sending:
      '<svg class="cloud-icon" viewBox="-22 -22 44 44" aria-hidden="true">' +
      '<g fill="none" stroke="currentColor" stroke-width="3" stroke-linecap="round" stroke-linejoin="round">' +
      '<path d="M-10 8a7 7 0 0 1 -1 -14a10 10 0 0 1 19 -1a7.5 7.5 0 0 1 1 15"/>' +
      '<path d="M0 16V-3M-6 3L0 -3L6 3"/>' +
      "</g></svg>",
    unknown:
      '<svg class="cloud-icon" viewBox="-22 -22 44 44" aria-hidden="true">' +
      '<g fill="none" stroke="currentColor" stroke-width="3" stroke-linecap="round" stroke-linejoin="round">' +
      '<path d="M-10 8a7 7 0 0 1 -1 -14a10 10 0 0 1 19 -1a7.5 7.5 0 0 1 1 15"/>' +
      '<path d="M-3 -3c0 -2 1.5 -3 3.5 -3s3.5 1.2 3.5 3c0 1.5 -1.1 2.2 -2.4 2.9c-.8 .5 -1.1 1 -1.1 2.1"/>' +
      "</g>" +
      '<circle cx="0.5" cy="11.5" r="1.8" fill="currentColor"/>' +
      "</svg>",
  };

  function friendlyDeviceLabel(dev) {
    const rawName = typeof dev.display_name === "string" ? dev.display_name.trim() : "";
    const rawId = typeof dev.device_id === "string" ? dev.device_id.trim() : "";
    if (!rawName || rawName === rawId) {
      return "Room speaker";
    }
    return rawName;
  }

  function effectiveCloudStatus(dev, nowMs) {
    if (state.feedState === "reconnecting") {
      return {
        key: "unknown",
        label: "Cloud mic status unknown",
        subtext: "Live status feed reconnecting",
      };
    }

    const baseKey = dev.cloud_mic_state || "unknown";
    const staleAfterS =
      typeof dev.stale_after_s === "number" && dev.stale_after_s > 0
        ? dev.stale_after_s
        : DEFAULT_STALE_AFTER_S;

    let expired = baseKey === "unknown";
    if (!expired) {
      if (typeof dev.report_age_s !== "number") {
        expired = true;
      } else {
        const elapsedSinceFetchS = Math.max(0, (nowMs - (dev._receivedAtMs || nowMs)) / 1000);
        if (dev.report_age_s + elapsedSinceFetchS > staleAfterS) {
          expired = true;
        }
      }
    }

    if (expired) {
      return {
        key: "unknown",
        label: "Cloud mic status unknown",
        subtext: "Waiting for a current speaker report",
      };
    }

    if (baseKey === "sending") {
      return {
        key: "sending",
        label: "Sending mic audio to cloud",
        subtext: "Live voice connection",
      };
    }

    let subtext = "";
    if (dev.state === "offline") {
      subtext = "Device unreachable";
    } else if (dev.capture_mode === "local_buffering") {
      subtext = "Buffering locally while connecting";
    } else if (dev.capture_mode === "local_bridge_only") {
      subtext = "Sending audio to local bridge only";
    } else if (dev.state === "idle") {
      subtext = "Local wake word";
    }

    return {
      key: "not_sending",
      label: "Not sending mic audio to cloud",
      subtext,
    };
  }

  const state = {
    authenticated: false,
    feedState: "connecting",
    devices: [],
    discoveredDevices: [],
    selectedDeviceId: null,
    drawerTriggerDeviceId: null,
    drawerDirty: { room: false, volume: false, sensitivity: false },
    discoveredDrafts: new Map(),
    timeoutsDirty: { silence: false, inactivity: false },
    timeouts: {
      silence_timeout_s: 15,
      room_inactivity_timeout_s: 1800,
    },
    ws: null,
    reconnectTimer: null,
    freshnessTimer: null,
  };

  const els = {
    authShell: document.getElementById("auth-shell"),
    consoleShell: document.getElementById("console-shell"),
    authLoading: document.getElementById("auth-loading"),
    loginView: document.getElementById("login-view"),
    loginForm: document.getElementById("login-form"),
    loginSubmit: document.getElementById("login-submit"),
    tokenInput: document.getElementById("admin-token-input"),
    toggleTokenVis: document.getElementById("toggle-token-vis"),
    loginError: document.getElementById("login-error"),
    authThemeToggle: document.getElementById("auth-theme-toggle"),
    signoutBtn: document.getElementById("signout-btn"),
    liveStatus: document.getElementById("live-status"),
    liveStatusText: document.getElementById("live-status-text"),
    themeToggle: document.getElementById("theme-toggle"),
    stripCloudSummary: document.getElementById("strip-cloud-summary"),
    globalFeedback: document.getElementById("global-feedback"),
    roomsHeading: document.getElementById("rooms-heading"),
    roomsCount: document.getElementById("rooms-count"),
    refreshAllBtn: document.getElementById("refresh-all-btn"),
    roomsGrid: document.getElementById("rooms-grid"),
    roomsEmpty: document.getElementById("rooms-empty"),
    emptySimTrigger: document.getElementById("empty-sim-trigger"),
    simDetails: document.getElementById("sim-details"),
    drawerBackdrop: document.getElementById("drawer-backdrop"),
    drawer: document.getElementById("device-drawer"),
    drawerHeading: document.getElementById("drawer-heading"),
    drawerSubtitle: document.getElementById("drawer-subtitle"),
    drawerActivityVal: document.getElementById("drawer-activity-val"),
    drawerCloudVal: document.getElementById("drawer-cloud-val"),
    drawerOfflineNote: document.getElementById("drawer-offline-note"),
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
    discoveredFeedback: document.getElementById("discovered-feedback"),
    discoveredList: document.getElementById("discovered-list"),
    discoveredEmpty: document.getElementById("discovered-empty"),
    discoverSimForm: document.getElementById("discover-sim-form"),
    simDeviceId: document.getElementById("sim-device-id"),
    simDeviceName: document.getElementById("sim-device-name"),
    checkConnectionsBtn: document.getElementById("check-connections-btn"),
    diagnosticsFeedback: document.getElementById("diagnostics-feedback"),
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
    const label = theme === "dark" ? "Light theme" : "Dark theme";
    els.themeToggle.textContent = label;
    els.authThemeToggle.textContent = label;
  }

  function toggleTheme() {
    const current = document.documentElement.getAttribute("data-theme") || getPreferredTheme();
    const next = current === "dark" ? "light" : "dark";
    window.localStorage.setItem(THEME_STORAGE_KEY, next);
    applyTheme(next);
  }

  function updateRangeFill(input) {
    const min = Number(input.min || 0);
    const max = Number(input.max || 100);
    const val = Number(input.value || 0);
    const pct = max > min ? ((val - min) / (max - min)) * 100 : 0;
    input.style.setProperty("--range-pct", `${Math.max(0, Math.min(100, pct))}%`);
  }

  function showAlert(el, message, tone) {
    el.textContent = message;
    el.classList.remove("hidden", "alert-ok", "alert-fault");
    if (tone === "ok") el.classList.add("alert-ok");
    else if (tone === "fault") el.classList.add("alert-fault");
  }

  function hideAlert(el) {
    el.classList.add("hidden");
    el.textContent = "";
  }

  function setFeedState(nextState) {
    state.feedState = nextState;
    els.liveStatus.classList.remove("live-connected", "live-connecting", "live-reconnecting");
    if (nextState === "connected") {
      els.liveStatus.classList.add("live-connected");
      els.liveStatusText.textContent = "Live";
    } else if (nextState === "reconnecting") {
      els.liveStatus.classList.add("live-reconnecting");
      els.liveStatusText.textContent = "Reconnecting";
    } else {
      els.liveStatus.classList.add("live-connecting");
      els.liveStatusText.textContent = "Connecting";
    }
    if (state.authenticated) {
      renderRooms();
    }
  }

  async function apiFetch(path, options = {}) {
    try {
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
      if (resp.status === 401 && path !== "/api/admin/auth/login") {
        setAuthenticated(false, false);
      }
      return { ok: resp.ok, status: resp.status, body, networkError: false };
    } catch {
      return {
        ok: false,
        status: 0,
        body: { message: "Could not reach the local bridge. Check your connection and retry." },
        networkError: true,
      };
    }
  }

  function clearPrivateDom() {
    els.roomsGrid.innerHTML = "";
    els.discoveredList.innerHTML = "";
    els.roomsEmpty.classList.add("hidden");
    els.discoveredEmpty.classList.remove("hidden");
    els.drawer.classList.add("hidden");
    els.drawerBackdrop.classList.add("hidden");
    hideAlert(els.globalFeedback);
    hideAlert(els.drawerFeedback);
    hideAlert(els.discoveredFeedback);
    hideAlert(els.diagnosticsFeedback);
    hideAlert(els.timeoutsFeedback);
    els.stripCloudSummary.textContent = "None sending";
    els.stripCloudSummary.className = "telemetry-val";
    for (const key of ["hermes", "gpt_live"]) {
      const badge = document.querySelector(`[data-diag-badge="${key}"]`);
      const strip = document.querySelector(`[data-strip-status="${key}"]`);
      const summary = document.querySelector(`[data-diag-summary="${key}"]`);
      const latency = document.querySelector(`[data-diag-latency="${key}"]`);
      if (badge) {
        badge.textContent = "Not checked";
        badge.classList.remove("badge-ok", "badge-fault");
      }
      if (strip) {
        strip.textContent = "Not checked";
        strip.className = "telemetry-val";
      }
      if (summary) summary.textContent = "Run a connection check to verify reachability.";
      if (latency) latency.textContent = "";
    }
  }

  function setAuthenticated(isAuthed, moveFocus = false) {
    state.authenticated = isAuthed;
    els.authLoading.classList.add("hidden");
    els.authShell.classList.toggle("hidden", isAuthed);
    els.consoleShell.classList.toggle("hidden", !isAuthed);
    els.loginView.classList.toggle("hidden", isAuthed);
    if (!isAuthed) {
      closeAdminSocket();
      stopFreshnessTimer();
      state.devices = [];
      state.discoveredDevices = [];
      state.selectedDeviceId = null;
      state.drawerTriggerDeviceId = null;
      state.drawerDirty = { room: false, volume: false, sensitivity: false };
      state.discoveredDrafts.clear();
      state.timeoutsDirty = { silence: false, inactivity: false };
      clearPrivateDom();
      if (moveFocus) els.tokenInput.focus();
    } else {
      startFreshnessTimer();
      if (moveFocus) els.roomsHeading.focus();
    }
  }

  function stampDevices(list) {
    const nowMs = Date.now();
    return list.map((d) => ({ ...d, _receivedAtMs: nowMs }));
  }

  function createRoomCard(dev) {
    const article = document.createElement("article");
    article.className = "room-card";
    article.dataset.deviceId = dev.device_id;

    article.innerHTML =
      `<div class="room-card-header">` +
      `<div class="room-card-id">` +
      speakerGlyphSvg(dev.device_id) +
      `<div class="room-names">` +
      `<h2 class="room-heading" data-slot="room"></h2>` +
      `<p class="room-device-name" data-slot="device"></p>` +
      `</div>` +
      `</div>` +
      `<div class="activity-badge" data-slot="activity">` +
      `<span data-slot="activity-icon"></span>` +
      `<span data-slot="activity-label"></span>` +
      `</div>` +
      `</div>` +
      `<hr class="hairline" />` +
      `<div class="cloud-zone" data-slot="cloud-zone">` +
      `<div class="cloud-glyph-wrap" data-slot="cloud-icon"></div>` +
      `<div class="cloud-copy">` +
      `<p class="cloud-title" data-slot="cloud-title"></p>` +
      `<p class="cloud-sub" data-slot="cloud-sub"></p>` +
      `</div>` +
      `</div>` +
      `<div class="room-card-footer">` +
      `<button type="button" class="btn btn-card-action" data-action="view-device" aria-controls="device-drawer">View device</button>` +
      `</div>`;

    return article;
  }

  function patchRoomCard(article, dev, nowMs) {
    const meta = STATE_META[dev.state] || STATE_META.idle;
    const cloud = effectiveCloudStatus(dev, nowMs);
    const roomHeading = dev.room_id || "Unassigned room";
    const deviceLabel = friendlyDeviceLabel(dev);
    const isSelected = state.selectedDeviceId === dev.device_id;

    article.classList.toggle("room-card-selected", isSelected);
    article.classList.toggle("room-card-offline", dev.state === "offline");
    article.classList.toggle("room-card-sending", cloud.key === "sending");

    const roomEl = article.querySelector('[data-slot="room"]');
    if (roomEl.textContent !== roomHeading) roomEl.textContent = roomHeading;

    const devEl = article.querySelector('[data-slot="device"]');
    if (devEl.textContent !== deviceLabel) devEl.textContent = deviceLabel;

    const activityEl = article.querySelector('[data-slot="activity"]');
    const activityClass = `activity-badge activity-${meta.tone}`;
    if (activityEl.className !== activityClass) activityEl.className = activityClass;

    const actIconEl = article.querySelector('[data-slot="activity-icon"]');
    if (actIconEl.dataset.stateKey !== dev.state) {
      actIconEl.dataset.stateKey = dev.state;
      actIconEl.innerHTML = meta.icon;
    }

    const actLabelEl = article.querySelector('[data-slot="activity-label"]');
    if (actLabelEl.textContent !== meta.label) actLabelEl.textContent = meta.label;

    const cloudZoneEl = article.querySelector('[data-slot="cloud-zone"]');
    cloudZoneEl.classList.toggle("cloud-zone-sending", cloud.key === "sending");
    cloudZoneEl.dataset.cloudMicState = cloud.key;

    const cloudIconEl = article.querySelector('[data-slot="cloud-icon"]');
    if (cloudIconEl.dataset.cloudKey !== cloud.key) {
      cloudIconEl.dataset.cloudKey = cloud.key;
      cloudIconEl.innerHTML = CLOUD_MIC_ICONS[cloud.key] || CLOUD_MIC_ICONS.unknown;
    }

    const cloudTitleEl = article.querySelector('[data-slot="cloud-title"]');
    if (cloudTitleEl.textContent !== cloud.label) cloudTitleEl.textContent = cloud.label;

    const cloudSubEl = article.querySelector('[data-slot="cloud-sub"]');
    if (cloud.subtext) {
      cloudSubEl.classList.remove("hidden");
      if (cloudSubEl.textContent !== cloud.subtext) cloudSubEl.textContent = cloud.subtext;
    } else {
      cloudSubEl.classList.add("hidden");
      cloudSubEl.textContent = "";
    }

    const btn = article.querySelector('[data-action="view-device"]');
    btn.dataset.deviceId = dev.device_id;
    btn.setAttribute("aria-expanded", isSelected ? "true" : "false");
    btn.setAttribute("aria-label", `View device: ${roomHeading} (${deviceLabel})`);

    return cloud;
  }

  function updateCloudStripSummary(sendingCount, unknownCount, total) {
    els.stripCloudSummary.className = "telemetry-val";
    if (sendingCount > 0) {
      els.stripCloudSummary.textContent =
        sendingCount === 1 ? "1 speaker sending" : `${sendingCount} speakers sending`;
      els.stripCloudSummary.classList.add("tone-sending");
    } else if (unknownCount > 0) {
      els.stripCloudSummary.textContent = `${unknownCount} unknown`;
    } else if (total === 0) {
      els.stripCloudSummary.textContent = "None connected";
    } else {
      els.stripCloudSummary.textContent = "None sending";
    }
  }

  function renderRooms() {
    const devices = state.devices;
    const nowMs = Date.now();
    els.roomsEmpty.classList.toggle("hidden", devices.length > 0);
    els.roomsCount.textContent =
      devices.length === 1 ? "1 speaker" : `${devices.length} speakers`;

    const existingMap = new Map();
    for (const node of els.roomsGrid.children) {
      if (node.dataset && node.dataset.deviceId) {
        existingMap.set(node.dataset.deviceId, node);
      }
    }

    const keepIds = new Set(devices.map((d) => d.device_id));
    for (const [id, node] of existingMap.entries()) {
      if (!keepIds.has(id)) {
        node.remove();
        existingMap.delete(id);
      }
    }

    let sendingCount = 0;
    let unknownCount = 0;

    devices.forEach((dev, index) => {
      let card = existingMap.get(dev.device_id);
      if (!card) {
        card = createRoomCard(dev);
        existingMap.set(dev.device_id, card);
      }
      const cloud = patchRoomCard(card, dev, nowMs);
      if (cloud.key === "sending") sendingCount += 1;
      else if (cloud.key === "unknown") unknownCount += 1;
      const currentAtIndex = els.roomsGrid.children[index];
      if (currentAtIndex !== card) {
        els.roomsGrid.insertBefore(card, currentAtIndex || null);
      }
    });

    updateCloudStripSummary(sendingCount, unknownCount, devices.length);

    if (state.selectedDeviceId) {
      const selected = state.devices.find((d) => d.device_id === state.selectedDeviceId);
      if (selected) {
        populateDrawer(selected, false);
      } else {
        closeDrawer(false);
      }
    }
  }

  function populateDrawer(device, forceReset) {
    state.selectedDeviceId = device.device_id;
    const roomLabel = device.room_id || "Unassigned room";
    const meta = STATE_META[device.state] || STATE_META.idle;
    const cloud = effectiveCloudStatus(device, Date.now());

    els.drawerHeading.textContent = `${roomLabel} — ${friendlyDeviceLabel(device)}`;
    els.drawerSubtitle.textContent = `Device ID: ${device.device_id}`;

    els.drawerActivityVal.textContent = meta.label;
    els.drawerActivityVal.className = "inspector-strong";
    if (meta.tone === "voice") els.drawerActivityVal.classList.add("tone-voice");
    else if (meta.tone === "fault") els.drawerActivityVal.classList.add("tone-fault");

    els.drawerCloudVal.textContent = cloud.label;
    els.drawerCloudVal.className = "inspector-strong";
    if (cloud.key === "sending") els.drawerCloudVal.classList.add("tone-sending");

    const isOffline = !device.connected;
    els.drawerOfflineNote.classList.toggle("hidden", !isOffline);
    els.playTestAudioBtn.disabled = isOffline;

    if (forceReset) {
      state.drawerDirty = { room: false, volume: false, sensitivity: false };
      hideAlert(els.drawerFeedback);
    }

    if (forceReset || !state.drawerDirty.room) {
      els.drawerRoomInput.value = device.room_id || "";
    }
    if (forceReset || !state.drawerDirty.volume) {
      els.drawerVolumeInput.value = String(device.volume);
      els.drawerVolumeValue.textContent = `${device.volume}%`;
      updateRangeFill(els.drawerVolumeInput);
    }
    if (forceReset || !state.drawerDirty.sensitivity) {
      els.drawerSensitivityInput.value = String(device.wake_sensitivity);
      els.drawerSensitivityValue.textContent = Number(device.wake_sensitivity).toFixed(2);
      updateRangeFill(els.drawerSensitivityInput);
    }

    els.drawerBackdrop.classList.remove("hidden");
    els.drawer.classList.remove("hidden");
  }

  function closeDrawer(restoreFocus) {
    const returnId = state.drawerTriggerDeviceId || state.selectedDeviceId;
    state.selectedDeviceId = null;
    state.drawerDirty = { room: false, volume: false, sensitivity: false };
    els.drawer.classList.add("hidden");
    els.drawerBackdrop.classList.add("hidden");
    renderRooms();
    if (restoreFocus && returnId) {
      const trigger = els.roomsGrid.querySelector(
        `[data-action="view-device"][data-device-id="${CSS.escape(returnId)}"]`
      );
      if (trigger) trigger.focus();
    }
  }

  function createDiscoveredCard(dev) {
    const form = document.createElement("form");
    form.className = "discovered-card";
    form.dataset.pairDeviceId = dev.device_id;

    const safeInputId = `pair-room-${dev.device_id.replace(/[^a-zA-Z0-9_-]/g, "_")}`;
    form.innerHTML =
      `<div class="stack-xs">` +
      `<h3 class="control-title" data-slot="name"></h3>` +
      `<p class="detail-text mono" data-slot="meta"></p>` +
      `</div>` +
      `<div class="field-group">` +
      `<label class="field-label" for="${safeInputId}">Assign room</label>` +
      `<div class="pair-inline-row">` +
      `<input id="${safeInputId}" name="room_id" type="text" class="text-input" placeholder="e.g. Study" />` +
      `<button type="submit" class="btn btn-primary">Pair device</button>` +
      `</div>` +
      `</div>`;

    const input = form.querySelector('input[name="room_id"]');
    input.addEventListener("input", () => {
      state.discoveredDrafts.set(dev.device_id, input.value);
    });
    return form;
  }

  function patchDiscoveredCard(form, dev) {
    const nameEl = form.querySelector('[data-slot="name"]');
    const displayName = dev.display_name || dev.device_id;
    if (nameEl.textContent !== displayName) nameEl.textContent = displayName;

    const metaEl = form.querySelector('[data-slot="meta"]');
    const metaText = `${dev.device_id} · ${dev.connected ? "Connected" : "Discovered"}`;
    if (metaEl.textContent !== metaText) metaEl.textContent = metaText;

    const input = form.querySelector('input[name="room_id"]');
    if (!state.discoveredDrafts.has(dev.device_id)) {
      const serverRoom = dev.room_id || "";
      if (input.value !== serverRoom) input.value = serverRoom;
    }
  }

  function renderDiscovered() {
    const items = state.discoveredDevices;
    els.discoveredEmpty.classList.toggle("hidden", items.length > 0);

    const existingMap = new Map();
    for (const node of els.discoveredList.children) {
      if (node.dataset && node.dataset.pairDeviceId) {
        existingMap.set(node.dataset.pairDeviceId, node);
      }
    }

    const keepIds = new Set(items.map((d) => d.device_id));
    for (const [id, node] of existingMap.entries()) {
      if (!keepIds.has(id)) {
        node.remove();
        existingMap.delete(id);
        state.discoveredDrafts.delete(id);
      }
    }

    items.forEach((dev, index) => {
      let form = existingMap.get(dev.device_id);
      if (!form) {
        form = createDiscoveredCard(dev);
        existingMap.set(dev.device_id, form);
      }
      patchDiscoveredCard(form, dev);
      const currentAtIndex = els.discoveredList.children[index];
      if (currentAtIndex !== form) {
        els.discoveredList.insertBefore(form, currentAtIndex || null);
      }
    });
  }

  function renderDiagnostics(report) {
    if (!report || !report.services) return;
    hideAlert(els.diagnosticsFeedback);
    for (const key of ["hermes", "gpt_live"]) {
      const svc = report.services[key];
      if (!svc) continue;
      const badge = document.querySelector(`[data-diag-badge="${key}"]`);
      const strip = document.querySelector(`[data-strip-status="${key}"]`);
      const summary = document.querySelector(`[data-diag-summary="${key}"]`);
      const latencyText = typeof svc.latency_ms === "number" ? `${svc.latency_ms.toFixed(0)} ms` : "";

      if (badge) {
        badge.textContent = svc.ok
          ? latencyText ? `Connected · ${latencyText}` : "Connected"
          : "Fault";
        badge.classList.remove("badge-ok", "badge-fault");
        badge.classList.add(svc.ok ? "badge-ok" : "badge-fault");
      }
      if (strip) {
        strip.textContent = svc.ok
          ? latencyText ? `Connected · ${latencyText}` : "Connected"
          : "Fault";
        strip.className = `telemetry-val ${svc.ok ? "tone-voice" : "tone-fault"}`;
      }
      if (summary) summary.textContent = svc.summary || (svc.ok ? "Healthy" : "Unavailable");
    }
  }

  function updateInactivityReadout(seconds) {
    const num = Number(seconds);
    if (!Number.isFinite(num) || num <= 0) {
      els.inactivityMinutesReadout.textContent = "—";
      return;
    }
    if (num >= 3600 && num % 3600 === 0) {
      const hrs = num / 3600;
      els.inactivityMinutesReadout.textContent = `${hrs} hr`;
    } else if (num >= 60) {
      const mins = num / 60;
      els.inactivityMinutesReadout.textContent =
        Number.isInteger(mins) ? `${mins} min` : `${mins.toFixed(1)} min`;
    } else {
      els.inactivityMinutesReadout.textContent = `${num} s`;
    }
  }

  function syncPresetHighlights() {
    const curSilence = Number(els.silenceTimeoutInput.value);
    for (const btn of document.querySelectorAll("[data-silence-preset]")) {
      btn.classList.toggle("preset-active", Number(btn.dataset.silencePreset) === curSilence);
    }
    const curInactivity = Number(els.inactivityTimeoutInput.value);
    for (const btn of document.querySelectorAll("[data-inactivity-preset]")) {
      btn.classList.toggle("preset-active", Number(btn.dataset.inactivityPreset) === curInactivity);
    }
  }

  function renderTimeouts(timeouts, force = false) {
    if (!timeouts) return;
    state.timeouts = timeouts;
    if (force || !state.timeoutsDirty.silence) {
      els.silenceTimeoutInput.value = String(timeouts.silence_timeout_s);
    }
    if (force || !state.timeoutsDirty.inactivity) {
      els.inactivityTimeoutInput.value = String(timeouts.room_inactivity_timeout_s);
      updateInactivityReadout(timeouts.room_inactivity_timeout_s);
    }
    syncPresetHighlights();
  }

  function applyDevicesPayload(devicesList, discoveredList) {
    if (Array.isArray(devicesList)) state.devices = stampDevices(devicesList);
    if (Array.isArray(discoveredList)) state.discoveredDevices = stampDevices(discoveredList);
    renderRooms();
    renderDiscovered();
  }

  async function loadOverview() {
    els.refreshAllBtn.disabled = true;
    try {
      const res = await apiFetch("/api/admin/overview");
      if (!res.ok || !res.body) {
        if (res.status !== 401) {
          showAlert(
            els.globalFeedback,
            (res.body && res.body.message) || "Failed to load room status. Retry with Refresh status.",
            "fault"
          );
        }
        return;
      }
      hideAlert(els.globalFeedback);
      applyDevicesPayload(res.body.devices, res.body.discovered_devices);
      renderTimeouts(res.body.timeouts);
      if (res.body.diagnostics) renderDiagnostics(res.body.diagnostics);
    } finally {
      els.refreshAllBtn.disabled = false;
    }
  }

  async function runDiagnostics() {
    els.checkConnectionsBtn.disabled = true;
    hideAlert(els.diagnosticsFeedback);
    for (const key of ["hermes", "gpt_live"]) {
      const badge = document.querySelector(`[data-diag-badge="${key}"]`);
      const strip = document.querySelector(`[data-strip-status="${key}"]`);
      if (badge) {
        badge.textContent = "Checking…";
        badge.classList.remove("badge-ok", "badge-fault");
      }
      if (strip) {
        strip.textContent = "Checking…";
        strip.className = "telemetry-val";
      }
    }
    try {
      const res = await apiFetch("/api/admin/diagnostics");
      if (res.ok && res.body) {
        renderDiagnostics(res.body);
      } else if (res.status !== 401) {
        showAlert(
          els.diagnosticsFeedback,
          (res.body && res.body.message) || "Connection check failed. Please retry.",
          "fault"
        );
        for (const key of ["hermes", "gpt_live"]) {
          const badge = document.querySelector(`[data-diag-badge="${key}"]`);
          const strip = document.querySelector(`[data-strip-status="${key}"]`);
          if (badge) {
            badge.textContent = "Check failed";
            badge.classList.add("badge-fault");
          }
          if (strip) {
            strip.textContent = "Check failed";
            strip.className = "telemetry-val tone-fault";
          }
        }
      }
    } finally {
      els.checkConnectionsBtn.disabled = false;
    }
  }

  function startFreshnessTimer() {
    stopFreshnessTimer();
    state.freshnessTimer = setInterval(() => {
      if (state.authenticated && state.devices.length > 0) renderRooms();
    }, 1000);
  }

  function stopFreshnessTimer() {
    if (state.freshnessTimer) {
      clearInterval(state.freshnessTimer);
      state.freshnessTimer = null;
    }
  }

  function closeAdminSocket() {
    if (state.reconnectTimer) {
      clearTimeout(state.reconnectTimer);
      state.reconnectTimer = null;
    }
    if (state.ws) {
      try { state.ws.close(); } catch { /* ignore */ }
      state.ws = null;
    }
  }

  function connectAdminSocket() {
    closeAdminSocket();
    if (!state.authenticated) return;
    setFeedState("connecting");
    const proto = window.location.protocol === "https:" ? "wss:" : "ws:";
    const ws = new WebSocket(`${proto}//${window.location.host}/ws/admin`);
    state.ws = ws;

    ws.addEventListener("open", () => {
      if (state.ws !== ws) return;
      setFeedState("connected");
    });

    ws.addEventListener("message", (event) => {
      if (state.ws !== ws) return;
      let msg = null;
      try { msg = JSON.parse(event.data); } catch { return; }
      if (!msg || typeof msg !== "object") return;
      if (msg.type === "snapshot") {
        applyDevicesPayload(msg.devices, msg.discovered_devices);
        renderTimeouts(msg.timeouts);
      } else if (msg.type === "device_updated" && Array.isArray(msg.devices)) {
        applyDevicesPayload(
          msg.devices.filter((d) => d.paired),
          msg.devices.filter((d) => !d.paired)
        );
      } else if (msg.type === "settings_updated" && msg.timeouts) {
        renderTimeouts(msg.timeouts);
      }
    });

    ws.addEventListener("close", (event) => {
      if (state.ws !== ws || !state.authenticated) return;
      if (event && event.code === 4401) {
        setAuthenticated(false, true);
        return;
      }
      setFeedState("reconnecting");
      state.reconnectTimer = setTimeout(() => {
        if (state.authenticated) connectAdminSocket();
      }, 2500);
    });
  }

  // Event bindings
  els.themeToggle.addEventListener("click", toggleTheme);
  els.authThemeToggle.addEventListener("click", toggleTheme);

  els.toggleTokenVis.addEventListener("click", () => {
    const showing = els.tokenInput.type === "text";
    els.tokenInput.type = showing ? "password" : "text";
    els.toggleTokenVis.textContent = showing ? "Show" : "Hide";
    els.toggleTokenVis.setAttribute("aria-pressed", showing ? "false" : "true");
  });

  els.loginForm.addEventListener("submit", async (e) => {
    e.preventDefault();
    hideAlert(els.loginError);
    const token = els.tokenInput.value.trim();
    if (!token) {
      showAlert(els.loginError, "Enter your admin token to sign in.", "fault");
      els.tokenInput.focus();
      return;
    }
    els.loginSubmit.disabled = true;
    try {
      const res = await apiFetch("/api/admin/auth/login", {
        method: "POST",
        body: JSON.stringify({ token }),
      });
      if (!res.ok) {
        showAlert(
          els.loginError,
          (res.body && res.body.message) || "Sign in failed. Check your admin token.",
          "fault"
        );
        return;
      }
      els.tokenInput.value = "";
      els.tokenInput.type = "password";
      els.toggleTokenVis.textContent = "Show";
      els.toggleTokenVis.setAttribute("aria-pressed", "false");
      setAuthenticated(true, true);
      await loadOverview();
      connectAdminSocket();
    } finally {
      els.loginSubmit.disabled = false;
    }
  });
  els.loginSubmit.disabled = false;

  els.signoutBtn.addEventListener("click", async () => {
    await apiFetch("/api/admin/auth/logout", { method: "POST" });
    setAuthenticated(false, true);
  });

  els.refreshAllBtn.addEventListener("click", () => { loadOverview(); });
  els.checkConnectionsBtn.addEventListener("click", () => { runDiagnostics(); });

  els.emptySimTrigger.addEventListener("click", () => {
    els.simDetails.open = true;
    els.simDeviceId.scrollIntoView({ behavior: "auto", block: "nearest" });
    els.simDeviceId.focus();
  });

  els.roomsGrid.addEventListener("click", (e) => {
    const btn = e.target.closest('[data-action="view-device"]');
    if (!btn) return;
    const deviceId = btn.dataset.deviceId;
    const found = state.devices.find((d) => d.device_id === deviceId);
    if (found) {
      state.drawerTriggerDeviceId = deviceId;
      populateDrawer(found, true);
      renderRooms();
      els.drawerHeading.focus();
    }
  });

  els.closeDrawerBtn.addEventListener("click", () => { closeDrawer(true); });
  els.drawerBackdrop.addEventListener("click", () => { closeDrawer(true); });
  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape" && state.selectedDeviceId) {
      closeDrawer(true);
    }
  });

  els.drawerRoomInput.addEventListener("input", () => { state.drawerDirty.room = true; });
  els.drawerVolumeInput.addEventListener("input", () => {
    state.drawerDirty.volume = true;
    els.drawerVolumeValue.textContent = `${els.drawerVolumeInput.value}%`;
    updateRangeFill(els.drawerVolumeInput);
  });
  els.drawerSensitivityInput.addEventListener("input", () => {
    state.drawerDirty.sensitivity = true;
    els.drawerSensitivityValue.textContent = Number(els.drawerSensitivityInput.value).toFixed(2);
    updateRangeFill(els.drawerSensitivityInput);
  });

  els.assignRoomForm.addEventListener("submit", async (e) => {
    e.preventDefault();
    if (!state.selectedDeviceId) return;
    const roomId = els.drawerRoomInput.value.trim();
    if (!roomId) return;
    const res = await apiFetch(
      `/api/admin/devices/${encodeURIComponent(state.selectedDeviceId)}/room`,
      { method: "POST", body: JSON.stringify({ room_id: roomId }) }
    );
    if (res.ok && res.body) {
      state.drawerDirty.room = false;
      const msg = res.body.delivered
        ? `Assigned to ${roomId} and sent to speaker.`
        : `Assigned to ${roomId} on the bridge; will apply when speaker reconnects.`;
      showAlert(els.drawerFeedback, msg, "ok");
      await loadOverview();
    } else if (res.status !== 401) {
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
      { method: "POST", body: JSON.stringify({ volume }) }
    );
    if (res.ok && res.body) {
      state.drawerDirty.volume = false;
      const msg = res.body.delivered
        ? `Set speaker volume to ${volume}%.`
        : `Saved ${volume}% volume on the bridge; will apply when speaker reconnects.`;
      showAlert(els.drawerFeedback, msg, "ok");
    } else if (res.status !== 401) {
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
      { method: "POST", body: JSON.stringify({}) }
    );
    if (res.ok) {
      showAlert(els.drawerFeedback, "Test audio sent to speaker.", "ok");
    } else if (res.status !== 401) {
      showAlert(
        els.drawerFeedback,
        (res.body && res.body.message) || "Could not send test audio to speaker.",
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
      { method: "POST", body: JSON.stringify({ wake_sensitivity: sensitivity }) }
    );
    if (res.ok && res.body) {
      state.drawerDirty.sensitivity = false;
      const msg = res.body.delivered
        ? `Updated wake-word sensitivity to ${sensitivity.toFixed(2)}.`
        : `Saved wake-word sensitivity ${sensitivity.toFixed(2)} on the bridge; will apply when speaker reconnects.`;
      showAlert(els.drawerFeedback, msg, "ok");
    } else if (res.status !== 401) {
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
    const deviceId = form.dataset.pairDeviceId;
    const roomInput = form.querySelector('input[name="room_id"]');
    const roomId = roomInput ? roomInput.value.trim() : "";
    const res = await apiFetch(`/api/admin/devices/${encodeURIComponent(deviceId)}/pair`, {
      method: "POST",
      body: JSON.stringify({ room_id: roomId || null }),
    });
    if (res.ok) {
      state.discoveredDrafts.delete(deviceId);
      showAlert(els.discoveredFeedback, `Paired speaker ${deviceId}.`, "ok");
      await loadOverview();
    } else if (res.status !== 401) {
      showAlert(
        els.discoveredFeedback,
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
      showAlert(els.discoveredFeedback, `Discovered speaker ${deviceId}.`, "ok");
      await loadOverview();
    } else if (res.status !== 401) {
      showAlert(
        els.discoveredFeedback,
        (res.body && res.body.message) || "Failed to register discovered speaker.",
        "fault"
      );
    }
  });

  els.timeoutsForm.addEventListener("click", (e) => {
    const silBtn = e.target.closest("[data-silence-preset]");
    if (silBtn) {
      els.silenceTimeoutInput.value = silBtn.dataset.silencePreset;
      state.timeoutsDirty.silence = true;
      syncPresetHighlights();
      return;
    }
    const inactBtn = e.target.closest("[data-inactivity-preset]");
    if (inactBtn) {
      els.inactivityTimeoutInput.value = inactBtn.dataset.inactivityPreset;
      state.timeoutsDirty.inactivity = true;
      updateInactivityReadout(inactBtn.dataset.inactivityPreset);
      syncPresetHighlights();
    }
  });

  els.silenceTimeoutInput.addEventListener("input", () => {
    state.timeoutsDirty.silence = true;
    syncPresetHighlights();
  });

  els.inactivityTimeoutInput.addEventListener("input", () => {
    state.timeoutsDirty.inactivity = true;
    updateInactivityReadout(els.inactivityTimeoutInput.value);
    syncPresetHighlights();
  });

  els.timeoutsForm.addEventListener("submit", async (e) => {
    e.preventDefault();
    hideAlert(els.timeoutsFeedback);
    const payload = {};
    if (state.timeoutsDirty.silence || (!state.timeoutsDirty.silence && !state.timeoutsDirty.inactivity)) {
      payload.silence_timeout_s = Number.parseFloat(els.silenceTimeoutInput.value);
    }
    if (state.timeoutsDirty.inactivity || (!state.timeoutsDirty.silence && !state.timeoutsDirty.inactivity)) {
      payload.room_inactivity_timeout_s = Number.parseFloat(els.inactivityTimeoutInput.value);
    }
    const res = await apiFetch("/api/admin/settings/timeouts", {
      method: "PATCH",
      body: JSON.stringify(payload),
    });
    if (res.ok && res.body) {
      if ("silence_timeout_s" in payload) state.timeoutsDirty.silence = false;
      if ("room_inactivity_timeout_s" in payload) state.timeoutsDirty.inactivity = false;
      renderTimeouts(res.body.timeouts, false);
      showAlert(els.timeoutsFeedback, "Saved voice and conversation timeouts.", "ok");
    } else if (res.status !== 401) {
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
      setAuthenticated(true, false);
      await loadOverview();
      connectAdminSocket();
    } else {
      setAuthenticated(false, false);
      if (me.networkError) {
        showAlert(els.loginError, me.body.message, "fault");
      }
    }
  })();
})();
