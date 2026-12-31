/* Hermes Voice Bridge — Protected Local Room Console Client (Channel Rack × Split Workbench) */

(() => {
  "use strict";

  const THEME_STORAGE_KEY = "hvb_admin_theme";
  const DEFAULT_STALE_AFTER_S = 15;
  const BASE_PATH = (
    document.querySelector('meta[name="hvb-base-path"]')?.getAttribute("content") || ""
  ).replace(/\/+$/, "");

  // Exact static state icons matching DESIGN.md + docs/ui/identity.svg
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

  // Exact static cloud transmission icons matching DESIGN.md + docs/ui/identity.svg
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

  function formatDurationCompact(seconds) {
    const num = Number(seconds);
    if (!Number.isFinite(num) || num <= 0) return "—";
    if (num >= 3600 && num % 3600 === 0) return `${num / 3600} hr`;
    if (num >= 60) {
      const mins = num / 60;
      return Number.isInteger(mins) ? `${mins} min` : `${mins.toFixed(1)} min`;
    }
    return `${num} s`;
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
    wakeWords: [],
    gptLiveVoices: [],
    activeGptLiveVoice: null,
    gptLiveVoiceDirty: false,
    voicePreviewBusy: false,
    voicePreviewPlaying: false,
    voicePreviewBlobUrl: null,
    speakerRecognition: {
      settings: { enabled: false, threshold: 0.6, min_speech_s: 0.8, guest_isolation: false },
      model_name: "",
      model_ready: false,
      members: [],
    },
    speakerCaptureBusy: false,
    wizardDeviceId: null,
    wizardVerified: false,
    activeScreen: "rooms", // "rooms" | "options"
    activeOptionsTab: "voice", // "voice" | "speakers" | "wake-words" | "household" | "connection"
    userPickedOptionsTab: false,
    lastDiagnostics: null,
    selectedDeviceId: null,
    lastTriggerEl: null,
    drawerDirty: { room: false, volume: false, sensitivity: false, wakeWord: false },
    discoveredDrafts: new Map(),
    timeoutsDirty: { silence: false, inactivity: false },
    personaDirty: false,
    defaultDeveloperPersona: "",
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
    authLoading: document.getElementById("auth-loading"),
    loginView: document.getElementById("login-view"),
    loginForm: document.getElementById("login-form"),
    tokenInput: document.getElementById("admin-token-input"),
    toggleTokenVis: document.getElementById("toggle-token-vis"),
    loginSubmit: document.getElementById("login-submit"),
    loginError: document.getElementById("login-error"),
    authThemeToggle: document.getElementById("auth-theme-toggle"),

    consoleShell: document.getElementById("console-shell"),
    consoleChassis: document.querySelector(".console-chassis"),
    brandHomeBtn: document.getElementById("brand-home-btn"),
    optionsBtn: document.getElementById("options-btn"),
    optionsBadge: document.getElementById("options-badge"),
    backToRoomsBtn: document.getElementById("back-to-rooms-btn"),
    signoutBtn: document.getElementById("signout-btn"),
    liveStatus: document.getElementById("live-status"),
    liveStatusText: document.getElementById("live-status-text"),

    roomsScreen: document.getElementById("rooms-screen"),
    optionsScreen: document.getElementById("options-screen"),
    optionsHeading: document.getElementById("options-heading"),
    optionsSectionCrumb: document.getElementById("options-section-crumb"),
    optionsTablist: document.getElementById("options-tablist"),
    optionsTabs: Array.from(document.querySelectorAll("[data-options-tab]")),
    optionsPanels: Array.from(document.querySelectorAll("[data-options-panel]")),
    optNavVoiceMeta: document.getElementById("opt-nav-voice-meta"),
    optNavSpeakersBadge: document.getElementById("opt-nav-speakers-badge"),
    optNavSpeakersMeta: document.getElementById("opt-nav-speakers-meta"),
    optNavWwMeta: document.getElementById("opt-nav-ww-meta"),
    optNavHouseholdMeta: document.getElementById("opt-nav-household-meta"),
    optNavConnDot: document.getElementById("opt-nav-conn-dot"),
    optNavConnMeta: document.getElementById("opt-nav-conn-meta"),
    discoveredCountPill: document.getElementById("discovered-count-pill"),
    wakeWordsCountPill: document.getElementById("wake-words-count-pill"),

    stripCloudSummary: document.getElementById("strip-cloud-summary"),
    checkConnectionsBtn: document.getElementById("check-connections-btn"),
    panelCheckConnectionsBtn: document.getElementById("panel-check-connections-btn"),
    refreshAllBtn: document.getElementById("refresh-all-btn"),
    globalFeedback: document.getElementById("global-feedback"),

    workbenchMain: document.getElementById("main-content"),
    roomsHeading: document.getElementById("rooms-heading"),
    roomsCount: document.getElementById("rooms-count"),
    rackColHead: document.getElementById("rack-col-head"),
    roomsGrid: document.getElementById("rooms-grid"),
    roomsEmpty: document.getElementById("rooms-empty"),
    emptySimTrigger: document.getElementById("empty-sim-trigger"),

    inspector: document.getElementById("workbench-inspector"),
    inspectorEyebrow: document.getElementById("inspector-eyebrow"),
    inspectorHeading: document.getElementById("inspector-heading"),
    inspectorSubtitle: document.getElementById("inspector-subtitle"),
    closeInspectorBtn: document.getElementById("close-inspector-btn"),

    themeLightBtn: document.getElementById("theme-light-btn"),
    themeDarkBtn: document.getElementById("theme-dark-btn"),

    hermesSettingsForm: document.getElementById("hermes-settings-form"),
    hermesUrlInput: document.getElementById("hermes-url-input"),
    hermesProfileInput: document.getElementById("hermes-profile-input"),
    hermesTokenInput: document.getElementById("hermes-token-input"),
    toggleHermesTokenVis: document.getElementById("toggle-hermes-token-vis"),
    hermesTokenStatus: document.getElementById("hermes-token-status"),
    hermesPersonaCheckbox: document.getElementById("hermes-persona-checkbox"),
    hermesSettingsFeedback: document.getElementById("hermes-settings-feedback"),
    hermesSettingsSaveBtn: document.getElementById("hermes-settings-save-btn"),
    hermesVoiceForm: document.getElementById("hermes-voice-form"),
    hermesVoiceSelect: document.getElementById("hermes-voice-select"),
    hermesVoiceActive: document.getElementById("hermes-voice-active"),
    hermesVoiceFeedback: document.getElementById("hermes-voice-feedback"),
    hermesVoiceSaveBtn: document.getElementById("hermes-voice-save-btn"),
    hermesVoicePreviewBtn: document.getElementById("hermes-voice-preview-btn"),
    hermesVoicePreviewAudio: document.getElementById("hermes-voice-preview-audio"),

    voicePersonaForm: document.getElementById("voice-persona-form"),
    voicePersonaInput: document.getElementById("voice-persona-input"),
    voicePersonaStatus: document.getElementById("voice-persona-status"),
    voicePersonaChars: document.getElementById("voice-persona-chars"),
    voicePersonaFeedback: document.getElementById("voice-persona-feedback"),
    voicePersonaSaveBtn: document.getElementById("voice-persona-save-btn"),
    voicePersonaResetBtn: document.getElementById("voice-persona-reset-btn"),

    drawerCloudAperture: document.getElementById("drawer-cloud-aperture"),
    drawerCloudVal: document.getElementById("drawer-cloud-val"),
    drawerCloudSub: document.getElementById("drawer-cloud-sub"),
    drawerActivityVal: document.getElementById("drawer-activity-val"),
    drawerHangupRow: document.getElementById("drawer-hangup-row"),
    hangupDeviceBtn: document.getElementById("hangup-device-btn"),
    drawerOfflineNote: document.getElementById("drawer-offline-note"),
    drawerFeedback: document.getElementById("drawer-feedback"),
    assignRoomForm: document.getElementById("assign-room-form"),
    drawerRoomInput: document.getElementById("drawer-room-input"),
    volumeForm: document.getElementById("volume-form"),
    drawerVolumeInput: document.getElementById("drawer-volume-input"),
    drawerVolumeValue: document.getElementById("drawer-volume-value"),
    playTestAudioBtn: document.getElementById("play-test-audio-btn"),
    wakeWordForm: document.getElementById("wake-word-form"),
    drawerWakeWordSelect: document.getElementById("drawer-wake-word-select"),
    runWakeWizardBtn: document.getElementById("run-wake-wizard-btn"),
    sensitivityForm: document.getElementById("sensitivity-form"),
    drawerSensitivityInput: document.getElementById("drawer-sensitivity-input"),

    wakeWordsList: document.getElementById("wake-words-list"),
    wakeWordsFeedback: document.getElementById("wake-words-feedback"),
    uploadWakeWordForm: document.getElementById("upload-wake-word-form"),
    wwManifestFile: document.getElementById("ww-manifest-file"),
    wwTfliteFile: document.getElementById("ww-tflite-file"),
    uploadWakeWordBtn: document.getElementById("upload-wake-word-btn"),

    speakerModelStatus: document.getElementById("speaker-model-status"),
    speakerSettingsForm: document.getElementById("speaker-settings-form"),
    speakerEnabledCheckbox: document.getElementById("speaker-enabled-checkbox"),
    speakerGuestCheckbox: document.getElementById("speaker-guest-checkbox"),
    speakerThresholdInput: document.getElementById("speaker-threshold-input"),
    speakerThresholdValue: document.getElementById("speaker-threshold-value"),
    speakerSettingsSaveBtn: document.getElementById("speaker-settings-save-btn"),
    speakerCaptureSource: document.getElementById("speaker-capture-source"),
    testSpeakerBtn: document.getElementById("test-speaker-btn"),
    speakerTestResult: document.getElementById("speaker-test-result"),
    speakersFeedback: document.getElementById("speakers-feedback"),
    speakerMembersList: document.getElementById("speaker-members-list"),
    speakerMembersEmpty: document.getElementById("speaker-members-empty"),
    addMemberForm: document.getElementById("add-member-form"),
    memberNameInput: document.getElementById("member-name-input"),
    memberProfileInput: document.getElementById("member-profile-input"),
    addMemberBtn: document.getElementById("add-member-btn"),

    wizardModal: document.getElementById("setup-wizard-modal"),
    wizardDeviceSubtitle: document.getElementById("wizard-device-subtitle"),
    wizardSkipBtn: document.getElementById("wizard-skip-btn"),
    wizardEmblem: document.getElementById("wizard-emblem"),
    wizardPrompt: document.getElementById("wizard-prompt"),
    wizardSubtext: document.getElementById("wizard-subtext"),
    wizardFeedback: document.getElementById("wizard-feedback"),
    wizardWwPicker: document.getElementById("wizard-ww-picker"),
    wizardWwSelect: document.getElementById("wizard-ww-select"),
    wizardWwApplyBtn: document.getElementById("wizard-ww-apply-btn"),
    wizardChangeWwBtn: document.getElementById("wizard-change-ww-btn"),
    wizardIdentifyBtn: document.getElementById("wizard-identify-btn"),
    wizardDoneBtn: document.getElementById("wizard-done-btn"),
    drawerSensitivityValue: document.getElementById("drawer-sensitivity-value"),

    discoveredFeedback: document.getElementById("discovered-feedback"),
    discoveredList: document.getElementById("discovered-list"),
    discoveredEmpty: document.getElementById("discovered-empty"),
    simDetails: document.getElementById("sim-details"),
    discoverSimForm: document.getElementById("discover-sim-form"),
    simDeviceId: document.getElementById("sim-device-id"),
    simDeviceName: document.getElementById("sim-device-name"),

    timeoutsForm: document.getElementById("timeouts-form"),
    silenceTimeoutInput: document.getElementById("silence-timeout-input"),
    silenceSecondsReadout: document.getElementById("silence-seconds-readout"),
    inactivityTimeoutInput: document.getElementById("inactivity-timeout-input"),
    inactivityMinutesReadout: document.getElementById("inactivity-minutes-readout"),
    timeoutsFeedback: document.getElementById("timeouts-feedback"),

    diagnosticsFeedback: document.getElementById("diagnostics-feedback"),
  };

  function getPreferredTheme() {
    try {
      const saved = localStorage.getItem(THEME_STORAGE_KEY);
      if (saved === "light" || saved === "dark") return saved;
    } catch {
      /* ignore storage errors */
    }
    return window.matchMedia && window.matchMedia("(prefers-color-scheme: light)").matches
      ? "light"
      : "dark";
  }

  function applyTheme(theme) {
    document.documentElement.dataset.theme = theme;
    els.authThemeToggle.textContent = theme === "dark" ? "Light theme" : "Dark theme";
    els.themeLightBtn.setAttribute("aria-pressed", theme === "light" ? "true" : "false");
    els.themeDarkBtn.setAttribute("aria-pressed", theme === "dark" ? "true" : "false");
    try {
      localStorage.setItem(THEME_STORAGE_KEY, theme);
    } catch {
      /* ignore */
    }
  }

  function toggleTheme() {
    const next = document.documentElement.dataset.theme === "dark" ? "light" : "dark";
    applyTheme(next);
  }

  function showAlert(el, message, tone = "ok") {
    el.textContent = message;
    el.classList.remove("hidden", "alert-ok", "alert-fault");
    el.classList.add(tone === "fault" ? "alert-fault" : "alert-ok");
  }

  function hideAlert(el) {
    el.textContent = "";
    el.classList.add("hidden");
    el.classList.remove("alert-ok", "alert-fault");
  }

  function setRangeFill(input) {
    const min = Number(input.min || 0);
    const max = Number(input.max || 100);
    const val = Number(input.value || 0);
    const pct = max > min ? ((val - min) / (max - min)) * 100 : 0;
    input.style.setProperty("--range-pct", `${Math.max(0, Math.min(100, pct))}%`);
  }

  function setFeedState(mode) {
    state.feedState = mode;
    els.liveStatus.classList.remove("live-connected", "live-connecting", "live-reconnecting");
    if (mode === "connected") {
      els.liveStatus.classList.add("live-connected");
      els.liveStatusText.textContent = "Live";
    } else if (mode === "reconnecting") {
      els.liveStatus.classList.add("live-reconnecting");
      els.liveStatusText.textContent = "Reconnecting";
    } else {
      els.liveStatus.classList.add("live-connecting");
      els.liveStatusText.textContent = "Connecting";
    }
    if (state.authenticated) renderRooms();
  }

  function clearPrivateDom() {
    els.roomsGrid.replaceChildren();
    els.discoveredList.replaceChildren();
    els.roomsCount.textContent = "0 PAIRED";
    els.roomsEmpty.classList.add("hidden");
    els.consoleChassis.classList.remove("is-empty");
    els.discoveredEmpty.classList.remove("hidden");
    els.stripCloudSummary.textContent = "NONE CONNECTED";
    els.stripCloudSummary.className = "legend house-cloud-val";
    els.optionsBadge.textContent = "";
    els.optionsBadge.classList.add("hidden");
    state.lastDiagnostics = null;
    state.userPickedOptionsTab = false;
    updateOptionsNavMeta();
    hideAlert(els.globalFeedback);
    hideAlert(els.diagnosticsFeedback);
    hideAlert(els.discoveredFeedback);
    hideAlert(els.timeoutsFeedback);
    hideAlert(els.drawerFeedback);
    for (const key of ["hermes", "gpt_live"]) {
      const badge = document.querySelector(`[data-diag-badge="${key}"]`);
      const strip = document.querySelector(`[data-strip-status="${key}"]`);
      const summary = document.querySelector(`[data-diag-summary="${key}"]`);
      if (badge) {
        badge.textContent = "Not checked";
        badge.classList.remove("badge-ok", "badge-fault");
      }
      if (strip) {
        strip.textContent = "Not checked";
        strip.className = "eq-metric-val mono";
      }
      if (summary) summary.textContent = "Run a connection check to verify service status.";
    }
  }

  async function apiFetch(path, options = {}) {
    try {
      const resp = await fetch(`${BASE_PATH}${path}`, {
        credentials: "same-origin",
        headers: {
          "Content-Type": "application/json",
          ...(options.headers || {}),
        },
        ...options,
      });
      const contentType = resp.headers.get("content-type") || "";
      const body = contentType.includes("application/json") ? await resp.json() : null;
      if (resp.status === 401 && path !== "/api/admin/auth/login") {
        setAuthenticated(false, true);
      }
      return { ok: resp.ok, status: resp.status, body, networkError: false };
    } catch {
      return {
        ok: false,
        status: 0,
        body: { message: "Could not reach the local bridge. Check the network and retry." },
        networkError: true,
      };
    }
  }

  function setAuthenticated(isAuth, moveFocus = false) {
    state.authenticated = isAuth;
    els.authLoading.classList.add("hidden");
    els.authShell.classList.toggle("hidden", isAuth);
    els.loginView.classList.toggle("hidden", isAuth);
    els.consoleShell.classList.toggle("hidden", !isAuth);
    els.loginSubmit.disabled = false;

    if (!isAuth) {
      closeAdminSocket();
      stopFreshnessTimer();
      closeInspector(false);
      setActiveScreen("rooms", false);
      state.devices = [];
      state.discoveredDevices = [];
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

  function createChannelRow(dev) {
    const row = document.createElement("div");
    row.className = "channel-row";
    row.dataset.deviceId = dev.device_id;

    row.innerHTML =
      `<div class="channel-id">` +
      `<span class="channel-num mono" data-slot="ch-num">01</span>` +
      `<div class="channel-names">` +
      `<h2 class="room-heading" data-slot="room"></h2>` +
      `<p class="room-device-name" data-slot="device"></p>` +
      `</div>` +
      `</div>` +
      `<div class="activity-badge" data-slot="activity">` +
      `<span data-slot="activity-icon"></span>` +
      `<span data-slot="activity-label"></span>` +
      `</div>` +
      `<div class="aperture" data-slot="cloud-zone">` +
      `<span data-slot="cloud-icon"></span>` +
      `<div class="aperture-copy">` +
      `<p class="aperture-title" data-slot="cloud-title"></p>` +
      `<p class="aperture-sub" data-slot="cloud-sub"></p>` +
      `</div>` +
      `</div>` +
      `<div class="channel-action-col">` +
      `<button type="button" class="btn btn-secondary" data-action="view-device" aria-controls="workbench-inspector">View device</button>` +
      `</div>`;

    return row;
  }

  function patchChannelRow(row, dev, index, nowMs) {
    const meta = STATE_META[dev.state] || STATE_META.idle;
    const cloud = effectiveCloudStatus(dev, nowMs);
    const roomHeading = dev.room_id || "Unassigned room";
    const deviceLabel = friendlyDeviceLabel(dev);
    const isSelected = state.selectedDeviceId === dev.device_id;

    row.classList.toggle("channel-selected", isSelected);

    const numStr = String(index + 1).padStart(2, "0");
    const numEl = row.querySelector('[data-slot="ch-num"]');
    if (numEl.textContent !== numStr) numEl.textContent = numStr;

    const roomEl = row.querySelector('[data-slot="room"]');
    if (roomEl.textContent !== roomHeading) roomEl.textContent = roomHeading;

    const devEl = row.querySelector('[data-slot="device"]');
    if (devEl.textContent !== deviceLabel) devEl.textContent = deviceLabel;

    const activityEl = row.querySelector('[data-slot="activity"]');
    const activityClass = `activity-badge activity-${meta.tone}`;
    if (activityEl.className !== activityClass) activityEl.className = activityClass;

    const actIconEl = row.querySelector('[data-slot="activity-icon"]');
    if (actIconEl.dataset.stateKey !== dev.state) {
      actIconEl.dataset.stateKey = dev.state;
      actIconEl.innerHTML = meta.icon;
    }

    const actLabelEl = row.querySelector('[data-slot="activity-label"]');
    if (actLabelEl.textContent !== meta.label) actLabelEl.textContent = meta.label;

    const cloudZoneEl = row.querySelector('[data-slot="cloud-zone"]');
    cloudZoneEl.classList.toggle("aperture-sending", cloud.key === "sending");
    cloudZoneEl.dataset.cloudMicState = cloud.key;

    const cloudIconEl = row.querySelector('[data-slot="cloud-icon"]');
    if (cloudIconEl.dataset.cloudKey !== cloud.key) {
      cloudIconEl.dataset.cloudKey = cloud.key;
      cloudIconEl.innerHTML = CLOUD_MIC_ICONS[cloud.key] || CLOUD_MIC_ICONS.unknown;
    }

    const cloudTitleEl = row.querySelector('[data-slot="cloud-title"]');
    if (cloudTitleEl.textContent !== cloud.label) cloudTitleEl.textContent = cloud.label;

    const cloudSubEl = row.querySelector('[data-slot="cloud-sub"]');
    if (cloud.subtext) {
      cloudSubEl.classList.remove("hidden");
      if (cloudSubEl.textContent !== cloud.subtext) cloudSubEl.textContent = cloud.subtext;
    } else {
      cloudSubEl.classList.add("hidden");
      cloudSubEl.textContent = "";
    }

    const btn = row.querySelector('[data-action="view-device"]');
    btn.dataset.deviceId = dev.device_id;
    btn.setAttribute("aria-expanded", isSelected ? "true" : "false");
    btn.setAttribute("aria-label", `View device: ${roomHeading} (${deviceLabel})`);

    return cloud;
  }

  function updateCloudStripSummary(sendingCount, unknownCount, total) {
    els.stripCloudSummary.className = "legend house-cloud-val";
    if (sendingCount > 0) {
      els.stripCloudSummary.textContent =
        sendingCount === 1 ? "1 SENDING TO CLOUD" : `${sendingCount} SENDING TO CLOUD`;
      els.stripCloudSummary.classList.add("tone-sending");
    } else if (unknownCount > 0) {
      els.stripCloudSummary.textContent = `${unknownCount} CLOUD MIC UNKNOWN`;
    } else if (total === 0) {
      els.stripCloudSummary.textContent = "STANDBY";
    } else {
      els.stripCloudSummary.textContent = "NONE SENDING TO CLOUD";
    }
  }

  function renderRooms() {
    const devices = state.devices;
    const nowMs = Date.now();
    const isEmpty = devices.length === 0;
    els.roomsEmpty.classList.toggle("hidden", !isEmpty);
    els.rackColHead.classList.toggle("hidden", isEmpty);
    els.consoleChassis.classList.toggle("is-empty", isEmpty && state.activeScreen === "rooms");
    els.roomsCount.textContent =
      devices.length === 1 ? "1 PAIRED" : `${devices.length} PAIRED`;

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
      let row = existingMap.get(dev.device_id);
      if (!row) {
        row = createChannelRow(dev);
        existingMap.set(dev.device_id, row);
      }
      const cloud = patchChannelRow(row, dev, index, nowMs);
      if (cloud.key === "sending") sendingCount += 1;
      else if (cloud.key === "unknown") unknownCount += 1;

      const currentAtIndex = els.roomsGrid.children[index];
      if (currentAtIndex !== row) {
        els.roomsGrid.insertBefore(row, currentAtIndex || null);
      }
    });

    updateCloudStripSummary(sendingCount, unknownCount, devices.length);

    if (state.selectedDeviceId) {
      const idx = devices.findIndex((d) => d.device_id === state.selectedDeviceId);
      if (idx >= 0) {
        syncDeviceInspector(devices[idx], idx, false, nowMs);
      } else {
        closeInspector(false);
      }
    }
  }

  const OPTIONS_TAB_LABELS = {
    voice: "VOICE & TIMING",
    speakers: "SPEAKERS",
    "wake-words": "WAKE WORDS",
    household: "HOUSEHOLD VOICES",
    connection: "CONNECTION",
  };

  function setActiveOptionsTab(tabId, moveFocus = false, markUserPicked = false) {
    const valid = Object.prototype.hasOwnProperty.call(OPTIONS_TAB_LABELS, tabId)
      ? tabId
      : "voice";
    const previous = state.activeOptionsTab;
    state.activeOptionsTab = valid;
    if (markUserPicked) state.userPickedOptionsTab = true;
    if (previous === "voice" && valid !== "voice") {
      stopVoicePreview();
    }

    for (const tab of els.optionsTabs) {
      const isSelected = tab.dataset.optionsTab === valid;
      tab.setAttribute("aria-selected", isSelected ? "true" : "false");
      tab.tabIndex = isSelected ? 0 : -1;
      if (isSelected) {
        if (typeof tab.scrollIntoView === "function") {
          tab.scrollIntoView({ block: "nearest", inline: "nearest" });
        }
        if (moveFocus) tab.focus();
      }
    }
    for (const panel of els.optionsPanels) {
      const isActive = panel.dataset.optionsPanel === valid;
      panel.classList.toggle("hidden", !isActive);
    }
    if (els.optionsSectionCrumb) {
      els.optionsSectionCrumb.textContent = OPTIONS_TAB_LABELS[valid];
    }
  }

  function updateOptionsNavMeta() {
    if (els.optNavVoiceMeta) {
      const voiceLabel =
        typeof state.activeGptLiveVoice === "string"
          ? state.activeGptLiveVoice
            ? gptLiveVoiceLabelFor(state.activeGptLiveVoice)
            : "Default"
          : "Voice";
      const sil = formatDurationCompact(state.timeouts.silence_timeout_s);
      const inact = formatDurationCompact(state.timeouts.room_inactivity_timeout_s);
      els.optNavVoiceMeta.textContent = `${voiceLabel} · ${sil} / ${inact}`;
    }

    const unpairedCount = state.discoveredDevices.length;
    if (els.optNavSpeakersBadge) {
      if (unpairedCount > 0) {
        els.optNavSpeakersBadge.textContent = String(unpairedCount);
        els.optNavSpeakersBadge.classList.remove("hidden");
      } else {
        els.optNavSpeakersBadge.textContent = "";
        els.optNavSpeakersBadge.classList.add("hidden");
      }
    }
    if (els.optNavSpeakersMeta) {
      els.optNavSpeakersMeta.textContent =
        unpairedCount === 0
          ? "All paired"
          : unpairedCount === 1
          ? "1 waiting to pair"
          : `${unpairedCount} waiting to pair`;
    }
    if (els.discoveredCountPill) {
      els.discoveredCountPill.textContent =
        unpairedCount === 1 ? "1 waiting" : `${unpairedCount} waiting`;
    }

    const totalWw = state.wakeWords.length;
    const customWw = state.wakeWords.filter((m) => !m.builtin).length;
    const builtinWw = totalWw - customWw;
    if (els.optNavWwMeta) {
      if (totalWw === 0) {
        els.optNavWwMeta.textContent = "Built-in models";
      } else if (customWw > 0) {
        els.optNavWwMeta.textContent = `${builtinWw} built-in · ${customWw} custom`;
      } else {
        els.optNavWwMeta.textContent = `${builtinWw} built-in`;
      }
    }
    if (els.wakeWordsCountPill) {
      els.wakeWordsCountPill.textContent =
        totalWw === 0
          ? "Built-in"
          : customWw > 0
          ? `${totalWw} models (${customWw} custom)`
          : `${totalWw} built-in`;
    }

    if (els.optNavHouseholdMeta) {
      const sr = state.speakerRecognition || {};
      const enabled = Boolean(sr.settings && sr.settings.enabled);
      const enrolledCount = Array.isArray(sr.members)
        ? sr.members.filter((m) => m.enrolled).length
        : 0;
      els.optNavHouseholdMeta.textContent = `${enabled ? "On" : "Off"} · ${enrolledCount} enrolled`;
    }

    if (els.optNavConnDot && els.optNavConnMeta) {
      els.optNavConnDot.classList.remove("dot-ok", "dot-fault");
      const services = state.lastDiagnostics && state.lastDiagnostics.services;
      if (!services) {
        els.optNavConnMeta.textContent = "Not checked";
      } else {
        const keys = ["hermes", "gpt_live"].filter((k) => services[k]);
        const faults = keys.filter((k) => !services[k].ok).length;
        if (faults === 0 && keys.length > 0) {
          els.optNavConnDot.classList.add("dot-ok");
          els.optNavConnMeta.textContent = "Healthy";
        } else if (faults > 0) {
          els.optNavConnDot.classList.add("dot-fault");
          els.optNavConnMeta.textContent = faults === 1 ? "1 fault" : `${faults} faults`;
        } else {
          els.optNavConnMeta.textContent = "Not checked";
        }
      }
    }
  }

  function setActiveScreen(screen, moveFocus = true) {
    state.activeScreen = screen === "options" ? "options" : "rooms";
    const isOptions = state.activeScreen === "options";

    els.roomsScreen.classList.toggle("hidden", isOptions);
    els.optionsScreen.classList.toggle("hidden", !isOptions);

    els.optionsBtn.classList.toggle("btn-rail-active", isOptions);
    if (isOptions) {
      els.optionsBtn.setAttribute("aria-current", "page");
      if (!state.userPickedOptionsTab && state.discoveredDevices.length > 0) {
        setActiveOptionsTab("speakers", false, false);
      } else {
        setActiveOptionsTab(state.activeOptionsTab, false, false);
      }
    } else {
      els.optionsBtn.removeAttribute("aria-current");
      stopVoicePreview();
    }

    els.consoleChassis.classList.toggle("is-empty", !isOptions && state.devices.length === 0);

    if (moveFocus) {
      (isOptions ? els.optionsHeading : els.roomsHeading).focus();
    }
  }

  function openDeviceInspector(deviceId, triggerEl = null) {
    const idx = state.devices.findIndex((d) => d.device_id === deviceId);
    if (idx < 0) return;
    if (state.selectedDeviceId === deviceId) {
      closeInspector(true);
      return;
    }
    setActiveScreen("rooms", false);
    state.selectedDeviceId = deviceId;
    state.lastTriggerEl = triggerEl;
    state.drawerDirty = { room: false, volume: false, sensitivity: false, wakeWord: false };
    hideAlert(els.drawerFeedback);
    els.workbenchMain.classList.add("split-open");
    els.inspector.classList.remove("hidden");
    syncDeviceInspector(state.devices[idx], idx, true, Date.now());
    renderRooms();
    els.inspectorHeading.focus();
  }

  function syncDeviceInspector(dev, index, force, nowMs) {
    const roomLabel = dev.room_id || "Unassigned room";
    const deviceLabel = friendlyDeviceLabel(dev);
    const meta = STATE_META[dev.state] || STATE_META.idle;
    const cloud = effectiveCloudStatus(dev, nowMs);
    const chNum = String(index + 1).padStart(2, "0");

    els.inspectorEyebrow.textContent = `CHANNEL ${chNum} · DEVICE INSPECTOR`;
    els.inspectorHeading.textContent = `${roomLabel} — ${deviceLabel}`;
    els.inspectorSubtitle.textContent = `Device ID: ${dev.device_id}`;
    els.inspectorSubtitle.classList.remove("hidden");

    els.drawerActivityVal.textContent = meta.label;
    els.drawerActivityVal.className = "kv-val";
    if (meta.tone === "voice") els.drawerActivityVal.classList.add("tone-voice");
    if (meta.tone === "fault") els.drawerActivityVal.classList.add("tone-fault");

    els.drawerCloudAperture.classList.toggle("aperture-sending", cloud.key === "sending");
    els.drawerCloudVal.textContent = cloud.label;
    els.drawerCloudSub.textContent = cloud.subtext || "";
    els.drawerCloudSub.classList.toggle("hidden", !cloud.subtext);

    const isOffline = dev.connected === false || dev.state === "offline";
    const isActiveCall = ["listening", "thinking", "speaking"].includes(dev.state);
    if (els.drawerHangupRow) els.drawerHangupRow.classList.toggle("hidden", !isActiveCall);
    if (els.hangupDeviceBtn) els.hangupDeviceBtn.disabled = !isActiveCall;
    els.drawerOfflineNote.classList.toggle("hidden", !isOffline);
    els.playTestAudioBtn.disabled = isOffline;
    if (els.runWakeWizardBtn) els.runWakeWizardBtn.disabled = isOffline;

    if (force || !state.drawerDirty.room) {
      els.drawerRoomInput.value = dev.room_id || "";
    }
    if (force || !state.drawerDirty.volume) {
      els.drawerVolumeInput.value = String(dev.volume ?? 70);
      els.drawerVolumeValue.textContent = `${els.drawerVolumeInput.value}%`;
      setRangeFill(els.drawerVolumeInput);
    }
    if (force || !state.drawerDirty.wakeWord) {
      populateWakeWordSelect(els.drawerWakeWordSelect, dev.wake_word_id || "hey_hermes");
    }
    if (force || !state.drawerDirty.sensitivity) {
      const sVal = typeof dev.wake_sensitivity === "number" ? dev.wake_sensitivity : 0.5;
      els.drawerSensitivityInput.value = String(sVal);
      els.drawerSensitivityValue.textContent = Number(sVal).toFixed(2);
      setRangeFill(els.drawerSensitivityInput);
    }
  }

  function closeInspector(restoreFocus = true) {
    const returnEl = state.lastTriggerEl;
    const returnDeviceId = state.selectedDeviceId;
    state.selectedDeviceId = null;
    state.lastTriggerEl = null;
    state.drawerDirty = { room: false, volume: false, sensitivity: false, wakeWord: false };
    els.workbenchMain.classList.remove("split-open");
    els.inspector.classList.add("hidden");
    renderRooms();

    if (restoreFocus) {
      if (returnDeviceId) {
        const trigger = els.roomsGrid.querySelector(
          `[data-action="view-device"][data-device-id="${CSS.escape(returnDeviceId)}"]`
        );
        if (trigger) {
          trigger.focus();
          return;
        }
      }
      if (returnEl && typeof returnEl.focus === "function") {
        returnEl.focus();
      }
    }
  }

  function createDiscoveredCard(dev) {
    const form = document.createElement("form");
    form.className = "discovered-row";
    form.dataset.pairDeviceId = dev.device_id;

    const safeInputId = `pair-room-${dev.device_id.replace(/[^a-zA-Z0-9_-]/g, "_")}`;
    form.innerHTML =
      `<div class="discovered-row-info">` +
      `<strong class="ww-name" data-slot="name"></strong>` +
      `<span class="ww-id mono" data-slot="meta"></span>` +
      `</div>` +
      `<div class="discovered-row-form">` +
      `<label class="sr-only" for="${safeInputId}">Assign room</label>` +
      `<input id="${safeInputId}" name="room_id" type="text" class="text-input" placeholder="Room name, e.g. Study" />` +
      `<button type="submit" class="btn btn-primary">Pair device</button>` +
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

    if (items.length > 0) {
      els.optionsBadge.textContent = String(items.length);
      els.optionsBadge.classList.remove("hidden");
    } else {
      els.optionsBadge.textContent = "";
      els.optionsBadge.classList.add("hidden");
    }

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
    updateOptionsNavMeta();
  }

  function renderDiagnostics(report) {
    if (!report || !report.services) return;
    state.lastDiagnostics = report;
    hideAlert(els.diagnosticsFeedback);
    let allOk = true;
    const latParts = [];

    for (const key of ["hermes", "gpt_live"]) {
      const svc = report.services[key];
      if (!svc) continue;
      if (!svc.ok) allOk = false;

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
        strip.textContent = svc.ok ? (latencyText || "Connected") : "Fault";
        strip.className = `eq-metric-val mono ${svc.ok ? "tone-voice" : "tone-fault"}`;
      }
      if (summary) summary.textContent = svc.summary || (svc.ok ? "Healthy" : "Unavailable");
    }

    const gptSvc = report.services.gpt_live;
    if (gptSvc) {
      if (gptSvc.ok) {
        renderGptLiveVoices(
          Array.isArray(gptSvc.voices) ? gptSvc.voices : null,
          typeof gptSvc.voice === "string" ? gptSvc.voice : ""
        );
      } else if (els.hermesVoiceActive) {
        els.hermesVoiceActive.textContent = "Unavailable";
      }
    }
    updateOptionsNavMeta();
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
      if (els.silenceSecondsReadout) {
        els.silenceSecondsReadout.textContent = formatDurationCompact(timeouts.silence_timeout_s);
      }
    }
    if (force || !state.timeoutsDirty.inactivity) {
      els.inactivityTimeoutInput.value = String(timeouts.room_inactivity_timeout_s);
      els.inactivityMinutesReadout.textContent = formatDurationCompact(timeouts.room_inactivity_timeout_s);
    }
    syncPresetHighlights();
    updateOptionsNavMeta();
  }

  function applyDevicesPayload(devicesList, discoveredList) {
    if (Array.isArray(devicesList)) state.devices = stampDevices(devicesList);
    if (Array.isArray(discoveredList)) state.discoveredDevices = stampDevices(discoveredList);
    renderRooms();
    renderDiscovered();
    syncSpeakerCaptureSources();
  }

  function wakeWordLabelFor(wakeWordId) {
    const found = state.wakeWords.find((w) => w.id === wakeWordId);
    if (found && found.wake_word) return found.wake_word;
    const fallbacks = {
      hey_alfred: "Hey Alfred",
      hey_hermes: "Hey Hermes",
      okay_nabu: "Okay Nabu",
      hey_jarvis: "Hey Jarvis",
      hey_mycroft: "Hey Mycroft",
    };
    return fallbacks[wakeWordId] || wakeWordId || "Hey Alfred";
  }

  function populateWakeWordSelect(selectEl, selectedId) {
    if (!selectEl) return;
    const models = state.wakeWords.length
      ? state.wakeWords
      : [
          { id: "hey_alfred", wake_word: "Hey Alfred", builtin: true },
          { id: "hey_hermes", wake_word: "Hey Hermes", builtin: true },
          { id: "okay_nabu", wake_word: "Okay Nabu", builtin: true },
          { id: "hey_jarvis", wake_word: "Hey Jarvis", builtin: true },
          { id: "hey_mycroft", wake_word: "Hey Mycroft", builtin: true },
        ];
    selectEl.innerHTML = "";
    for (const m of models) {
      const opt = document.createElement("option");
      opt.value = m.id;
      opt.textContent = m.builtin ? m.wake_word : `${m.wake_word} (custom)`;
      selectEl.appendChild(opt);
    }
    if (selectedId && models.some((m) => m.id === selectedId)) {
      selectEl.value = selectedId;
    }
  }

  function renderWakeWords(models) {
    if (Array.isArray(models)) {
      state.wakeWords = models;
    }
    if (els.wakeWordsList) {
      els.wakeWordsList.innerHTML = "";
      for (const m of state.wakeWords) {
        const row = document.createElement("div");
        row.className = "ww-row";
        const info = document.createElement("div");
        info.className = "ww-row-info";
        const title = document.createElement("span");
        title.className = "ww-name";
        title.textContent = m.wake_word;
        const idEl = document.createElement("span");
        idEl.className = "ww-id mono";
        idEl.textContent = m.id;
        info.appendChild(title);
        info.appendChild(idEl);
        row.appendChild(info);

        const metaWrap = document.createElement("div");
        metaWrap.className = "ww-row-meta";
        const badge = document.createElement("span");
        badge.className = "status-pill mono";
        badge.textContent = m.builtin
          ? "Built-in"
          : `Custom · ${Math.round((m.size_bytes || 0) / 1024)} KB`;
        metaWrap.appendChild(badge);

        if (!m.builtin) {
          const delBtn = document.createElement("button");
          delBtn.type = "button";
          delBtn.className = "btn btn-quiet";
          delBtn.textContent = "Remove";
          delBtn.dataset.deleteWakeWordId = m.id;
          metaWrap.appendChild(delBtn);
        }
        row.appendChild(metaWrap);
        els.wakeWordsList.appendChild(row);
      }
    }
    updateOptionsNavMeta();
    if (state.selectedDeviceId && !state.drawerDirty.wakeWord) {
      const dev = state.devices.find((d) => d.device_id === state.selectedDeviceId);
      if (dev) populateWakeWordSelect(els.drawerWakeWordSelect, dev.wake_word_id || "hey_hermes");
    }
    if (state.wizardDeviceId) {
      const dev =
        state.devices.find((d) => d.device_id === state.wizardDeviceId) ||
        state.discoveredDevices.find((d) => d.device_id === state.wizardDeviceId);
      populateWakeWordSelect(els.wizardWwSelect, (dev && dev.wake_word_id) || "hey_hermes");
    }
  }

  async function openSetupWizard(deviceId) {
    const dev =
      state.devices.find((d) => d.device_id === deviceId) ||
      state.discoveredDevices.find((d) => d.device_id === deviceId);
    if (!dev || !els.wizardModal) return;

    state.wizardDeviceId = deviceId;
    state.wizardVerified = false;
    const roomLabel = dev.room_id || "Unassigned";
    const wwId = dev.wake_word_id || "hey_hermes";
    const wwLabel = wakeWordLabelFor(wwId);

    els.wizardDeviceSubtitle.textContent = `${roomLabel} · ${friendlyDeviceLabel(dev)} (${deviceId})`;
    els.wizardPrompt.textContent = `Say '${wwLabel}' to wake the device up`;
    els.wizardSubtext.textContent = "Setup will continue once the device hears you.";
    els.wizardEmblem.classList.remove("wizard-verified");
    els.wizardEmblem.classList.add("wizard-listening");
    els.wizardWwPicker.classList.add("hidden");
    hideAlert(els.wizardFeedback);
    populateWakeWordSelect(els.wizardWwSelect, wwId);
    els.wizardModal.classList.remove("hidden");

    // Chime + flash the physical unit and enter local wake-word test mode (no cloud call).
    await apiFetch(`/api/admin/devices/${encodeURIComponent(deviceId)}/identify`, {
      method: "POST",
      body: JSON.stringify({}),
    });
    await apiFetch(`/api/admin/devices/${encodeURIComponent(deviceId)}/wake-test/start`, {
      method: "POST",
      body: JSON.stringify({}),
    });
  }

  async function closeSetupWizard() {
    const devId = state.wizardDeviceId;
    state.wizardDeviceId = null;
    state.wizardVerified = false;
    if (els.wizardModal) els.wizardModal.classList.add("hidden");
    if (devId) {
      await apiFetch(`/api/admin/devices/${encodeURIComponent(devId)}/wake-test/stop`, {
        method: "POST",
        body: JSON.stringify({}),
      });
    }
  }

  function updatePersonaCharCount() {
    if (!els.voicePersonaInput || !els.voicePersonaChars) return;
    els.voicePersonaChars.textContent = `${els.voicePersonaInput.value.length} / 4000`;
  }

  function renderHermesSettings(hermes) {
    if (!hermes || !els.hermesUrlInput) return;
    if (typeof hermes.hermes_base_url === "string") {
      els.hermesUrlInput.value = hermes.hermes_base_url;
    }
    if (typeof hermes.hermes_profile === "string") {
      els.hermesProfileInput.value = hermes.hermes_profile;
    }
    if (typeof hermes.inject_developer_persona === "boolean") {
      els.hermesPersonaCheckbox.checked = hermes.inject_developer_persona;
    }
    if (typeof hermes.default_developer_persona === "string") {
      state.defaultDeveloperPersona = hermes.default_developer_persona;
    }
    if (els.voicePersonaInput && typeof hermes.developer_persona === "string" && !state.personaDirty) {
      els.voicePersonaInput.value = hermes.developer_persona;
      updatePersonaCharCount();
    }
    if (els.voicePersonaStatus) {
      const isCustom = Boolean(hermes.developer_persona_is_custom);
      els.voicePersonaStatus.textContent = isCustom ? "Custom" : "Default (Alfred)";
    }
    if (els.hermesTokenStatus) {
      els.hermesTokenStatus.textContent = hermes.hermes_session_token_configured
        ? "Token saved"
        : "Not set";
    }
  }

  const FALLBACK_GPT_LIVE_VOICES = [
    { id: "", label: "Default (ChatGPT automatic)", description: "Use ChatGPT's default voice" },
    { id: "arbor", label: "Arbor", description: "Easygoing, versatile · British-leaning male" },
    { id: "vale", label: "Vale", description: "Bright, inquisitive · British-leaning female" },
    { id: "cove", label: "Cove", description: "Composed, direct · male" },
    { id: "spruce", label: "Spruce", description: "Calm, affirming · male" },
    { id: "ember", label: "Ember", description: "Confident, optimistic · male" },
    { id: "breeze", label: "Breeze", description: "Animated, earnest · female" },
    { id: "juniper", label: "Juniper", description: "Open, upbeat · female" },
    { id: "maple", label: "Maple", description: "Cheerful, candid · female" },
    { id: "sol", label: "Sol", description: "Savvy, relaxed · female" },
  ];

  function gptLiveVoiceLabelFor(voiceId) {
    let catalog = state.gptLiveVoices.length ? state.gptLiveVoices : FALLBACK_GPT_LIVE_VOICES;
    if (
      typeof state.activeGptLiveVoice === "string" &&
      state.activeGptLiveVoice &&
      !catalog.some((v) => v.id === state.activeGptLiveVoice)
    ) {
      catalog = [
        ...catalog,
        { id: state.activeGptLiveVoice, label: state.activeGptLiveVoice, description: "Configured in Hermes" },
      ];
    }
    const found = catalog.find((v) => v.id === voiceId);
    return found ? found.label : voiceId || "Default";
  }

  function renderGptLiveVoices(voices, activeVoice = undefined, force = false) {
    if (Array.isArray(voices) && voices.length) {
      state.gptLiveVoices = voices;
    }
    if (activeVoice !== undefined) {
      state.activeGptLiveVoice = activeVoice;
    }
    let catalog = state.gptLiveVoices.length ? state.gptLiveVoices : FALLBACK_GPT_LIVE_VOICES;
    if (
      typeof state.activeGptLiveVoice === "string" &&
      state.activeGptLiveVoice &&
      !catalog.some((v) => v.id === state.activeGptLiveVoice)
    ) {
      catalog = [
        ...catalog,
        { id: state.activeGptLiveVoice, label: state.activeGptLiveVoice, description: "Configured in Hermes" },
      ];
    }

    if (els.hermesVoiceSelect) {
      const previousVal = els.hermesVoiceSelect.value;
      const needsRebuild =
        els.hermesVoiceSelect.options.length !== catalog.length ||
        catalog.some((v, idx) => els.hermesVoiceSelect.options[idx]?.value !== v.id);
      if (needsRebuild) {
        els.hermesVoiceSelect.innerHTML = "";
        for (const v of catalog) {
          const opt = document.createElement("option");
          opt.value = v.id;
          opt.textContent = v.description ? `${v.label} — ${v.description}` : v.label;
          els.hermesVoiceSelect.appendChild(opt);
        }
      }

      if ((force || !state.gptLiveVoiceDirty) && typeof state.activeGptLiveVoice === "string") {
        const target = catalog.some((v) => v.id === state.activeGptLiveVoice)
          ? state.activeGptLiveVoice
          : "";
        els.hermesVoiceSelect.value = target;
      } else if (needsRebuild && catalog.some((v) => v.id === previousVal)) {
        els.hermesVoiceSelect.value = previousVal;
      }
    }

    if (els.hermesVoiceActive && typeof state.activeGptLiveVoice === "string") {
      els.hermesVoiceActive.textContent = state.activeGptLiveVoice
        ? `Active: ${state.activeGptLiveVoice}`
        : "Active: default";
    }
    updateOptionsNavMeta();
  }

  function syncSpeakerCaptureSources() {
    if (!els.speakerCaptureSource) return;
    const prev = els.speakerCaptureSource.value || "browser";
    const connected = state.devices.filter((d) => d.connected !== false && d.state !== "offline");
    els.speakerCaptureSource.innerHTML = "";

    const browserOpt = document.createElement("option");
    browserOpt.value = "browser";
    browserOpt.textContent = "Browser microphone (3.5s)";
    els.speakerCaptureSource.appendChild(browserOpt);

    for (const dev of connected) {
      const opt = document.createElement("option");
      opt.value = `device:${dev.device_id}`;
      const room = dev.room_id || "Unassigned";
      opt.textContent = `${room} — ${friendlyDeviceLabel(dev)} (local speaker mic)`;
      els.speakerCaptureSource.appendChild(opt);
    }

    if ([...els.speakerCaptureSource.options].some((o) => o.value === prev)) {
      els.speakerCaptureSource.value = prev;
    } else if (connected.length > 0 && prev === "browser") {
      // Default to first connected Voice PE when available so room acoustics match.
      els.speakerCaptureSource.value = `device:${connected[0].device_id}`;
    }
  }

  function renderSpeakerRecognition(snap) {
    if (!snap) return;
    state.speakerRecognition = snap;
    const settings = snap.settings || {};
    if (els.speakerEnabledCheckbox) {
      els.speakerEnabledCheckbox.checked = Boolean(settings.enabled);
    }
    if (els.speakerGuestCheckbox) {
      els.speakerGuestCheckbox.checked = Boolean(settings.guest_isolation);
    }
    if (els.speakerThresholdInput) {
      const thr = typeof settings.threshold === "number" ? settings.threshold : 0.6;
      els.speakerThresholdInput.value = thr.toFixed(2);
      if (els.speakerThresholdValue) els.speakerThresholdValue.textContent = thr.toFixed(2);
      setRangeFill(els.speakerThresholdInput);
    }
    if (els.speakerModelStatus) {
      els.speakerModelStatus.textContent = snap.model_ready
        ? "Model ready"
        : "Loads ~22 MB on first sample";
      els.speakerModelStatus.classList.toggle("badge-ok", Boolean(snap.model_ready));
    }

    const members = Array.isArray(snap.members) ? snap.members : [];
    if (els.speakerMembersEmpty) {
      els.speakerMembersEmpty.classList.toggle("hidden", members.length > 0);
    }
    if (els.speakerMembersList) {
      els.speakerMembersList.innerHTML = "";
      for (const m of members) {
        const row = document.createElement("div");
        row.className = "member-row speaker-member-card";
        row.dataset.memberId = m.member_id;

        const info = document.createElement("div");
        info.className = "member-row-info";

        const head = document.createElement("div");
        head.className = "member-row-head";
        const title = document.createElement("strong");
        title.className = "ww-name";
        title.textContent = m.display_name;
        const badge = document.createElement("span");
        badge.className = `status-pill mono ${m.enrolled ? "badge-ok" : ""}`;
        badge.textContent =
          m.sample_count === 1
            ? "1 sample"
            : m.sample_count > 1
            ? `${m.sample_count} samples`
            : "Not enrolled";
        head.appendChild(title);
        head.appendChild(badge);
        info.appendChild(head);

        const meta = document.createElement("span");
        meta.className = "ww-id mono";
        meta.textContent = m.hermes_profile
          ? `${m.member_id} · profile: ${m.hermes_profile}`
          : `${m.member_id} · default profile`;
        info.appendChild(meta);
        row.appendChild(info);

        const actions = document.createElement("div");
        actions.className = "member-row-actions";

        const recBtn = document.createElement("button");
        recBtn.type = "button";
        recBtn.className = m.sample_count > 0 ? "btn btn-secondary" : "btn btn-primary";
        recBtn.dataset.enrollMemberId = m.member_id;
        recBtn.disabled = state.speakerCaptureBusy;
        recBtn.textContent = m.sample_count > 0 ? "Add sample (3.5s)" : "Record sample (3.5s)";
        actions.appendChild(recBtn);

        if (m.sample_count > 0) {
          const clrBtn = document.createElement("button");
          clrBtn.type = "button";
          clrBtn.className = "btn btn-quiet";
          clrBtn.dataset.clearMemberId = m.member_id;
          clrBtn.disabled = state.speakerCaptureBusy;
          clrBtn.textContent = "Clear";
          actions.appendChild(clrBtn);
        }

        const delBtn = document.createElement("button");
        delBtn.type = "button";
        delBtn.className = "btn btn-quiet";
        delBtn.dataset.deleteMemberId = m.member_id;
        delBtn.disabled = state.speakerCaptureBusy;
        delBtn.textContent = "Remove";
        actions.appendChild(delBtn);

        row.appendChild(actions);
        els.speakerMembersList.appendChild(row);
      }
    }
    if (els.testSpeakerBtn) {
      els.testSpeakerBtn.disabled = state.speakerCaptureBusy || !members.some((m) => m.enrolled);
    }
    syncSpeakerCaptureSources();
    updateOptionsNavMeta();
  }

  function bytesToBase64(uint8) {
    let binary = "";
    for (let i = 0; i < uint8.length; i += 0x8000) {
      binary += String.fromCharCode(...uint8.subarray(i, i + 0x8000));
    }
    return btoa(binary);
  }

  async function recordBrowserPcm16(durationMs = 3500) {
    if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) {
      throw new Error("Browser microphone API is unavailable (requires HTTPS or localhost). Select a connected Voice PE speaker instead.");
    }
    const stream = await navigator.mediaDevices.getUserMedia({
      audio: { channelCount: 1, echoCancellation: true, noiseSuppression: true },
    });
    const AudioCtx = window.AudioContext || window.webkitAudioContext;
    const ctx = new AudioCtx();
    const targetRate = 16000;
    const chunks = [];
    let totalSamples = 0;

    try {
      const source = ctx.createMediaStreamSource(stream);
      const processor = ctx.createScriptProcessor(4096, 1, 1);
      const muteGain = ctx.createGain();
      muteGain.gain.value = 0;

      processor.onaudioprocess = (ev) => {
        const input = ev.inputBuffer.getChannelData(0);
        chunks.push(new Float32Array(input));
        totalSamples += input.length;
      };

      source.connect(processor);
      processor.connect(muteGain);
      muteGain.connect(ctx.destination);

      await new Promise((resolve) => setTimeout(resolve, durationMs));

      processor.disconnect();
      source.disconnect();
      muteGain.disconnect();

      const merged = new Float32Array(totalSamples);
      let offset = 0;
      for (const c of chunks) {
        merged.set(c, offset);
        offset += c.length;
      }

      const srcRate = ctx.sampleRate || 48000;
      const outLen = Math.max(1, Math.round((merged.length * targetRate) / srcRate));
      const pcm = new Int16Array(outLen);
      const ratio = merged.length / outLen;
      for (let i = 0; i < outLen; i++) {
        const idx = i * ratio;
        const i0 = Math.floor(idx);
        const i1 = Math.min(merged.length - 1, i0 + 1);
        const frac = idx - i0;
        const sample = merged[i0] * (1 - frac) + merged[i1] * frac;
        const clamped = Math.max(-1, Math.min(1, sample));
        pcm[i] = clamped < 0 ? Math.round(clamped * 32768) : Math.round(clamped * 32767);
      }
      return {
        pcm16_b64: bytesToBase64(new Uint8Array(pcm.buffer)),
        sample_rate: targetRate,
      };
    } finally {
      for (const track of stream.getTracks()) track.stop();
      try {
        await ctx.close();
      } catch {
        /* ignore */
      }
    }
  }

  async function buildVoiceCapturePayload(durationMs = 3500) {
    const src = (els.speakerCaptureSource && els.speakerCaptureSource.value) || "browser";
    if (src.startsWith("device:")) {
      return {
        device_id: src.slice("device:".length),
        duration_ms: durationMs,
        sourceLabel: "physical Voice PE speaker",
      };
    }
    const recorded = await recordBrowserPcm16(durationMs);
    return {
      ...recorded,
      sourceLabel: "browser microphone",
    };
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
      if (res.body.hermes) renderHermesSettings(res.body.hermes);
      renderGptLiveVoices(res.body.gpt_live_voices || null);
      if (res.body.wake_words) renderWakeWords(res.body.wake_words);
      if (res.body.speaker_recognition) renderSpeakerRecognition(res.body.speaker_recognition);
      if (res.body.diagnostics) renderDiagnostics(res.body.diagnostics);
    } finally {
      els.refreshAllBtn.disabled = false;
    }
  }

  async function runDiagnostics() {
    els.checkConnectionsBtn.disabled = true;
    els.panelCheckConnectionsBtn.disabled = true;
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
        strip.className = "eq-metric-val mono";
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
            strip.textContent = "Fault";
            strip.className = "eq-metric-val mono tone-fault";
          }
        }
        if (els.optNavConnDot && els.optNavConnMeta) {
          els.optNavConnDot.classList.remove("dot-ok");
          els.optNavConnDot.classList.add("dot-fault");
          els.optNavConnMeta.textContent = "Check failed";
        }
      }
    } finally {
      els.checkConnectionsBtn.disabled = false;
      els.panelCheckConnectionsBtn.disabled = false;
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
    const proto = location.protocol === "https:" ? "wss:" : "ws:";
    const ws = new WebSocket(`${proto}//${location.host}${BASE_PATH}/ws/admin`);
    state.ws = ws;

    ws.addEventListener("open", () => {
      if (state.ws !== ws) return;
      setFeedState("connected");
    });

    ws.addEventListener("message", (event) => {
      if (state.ws !== ws) return;
      try {
        const msg = JSON.parse(event.data);
        if (msg.type === "snapshot") {
          applyDevicesPayload(msg.devices, msg.discovered_devices);
          if (msg.timeouts) renderTimeouts(msg.timeouts);
          if (msg.hermes) renderHermesSettings(msg.hermes);
        } else if ((msg.type === "device_updated" || msg.type === "device_update") && msg.device) {
          const stamped = { ...msg.device, _receivedAtMs: Date.now() };
          if (stamped.paired) {
            state.discoveredDevices = state.discoveredDevices.filter(
              (d) => d.device_id !== stamped.device_id
            );
            const idx = state.devices.findIndex((d) => d.device_id === stamped.device_id);
            if (idx >= 0) state.devices[idx] = stamped;
            else state.devices.push(stamped);
          } else {
            state.devices = state.devices.filter((d) => d.device_id !== stamped.device_id);
            const idx = state.discoveredDevices.findIndex(
              (d) => d.device_id === stamped.device_id
            );
            if (idx >= 0) state.discoveredDevices[idx] = stamped;
            else state.discoveredDevices.push(stamped);
          }
          renderRooms();
          renderDiscovered();
        } else if (
          (msg.type === "settings_updated" || msg.type === "timeouts_updated") &&
          msg.timeouts
        ) {
          renderTimeouts(msg.timeouts);
        } else if (msg.type === "hermes_settings_updated" && msg.hermes) {
          renderHermesSettings(msg.hermes);
        } else if (msg.type === "gpt_live_voice_updated" && typeof msg.voice === "string") {
          renderGptLiveVoices(null, msg.voice, false);
        } else if (msg.type === "wake_words_updated" && msg.wake_words) {
          renderWakeWords(msg.wake_words);
        } else if (msg.type === "speakers_updated" && msg.speaker_recognition) {
          renderSpeakerRecognition(msg.speaker_recognition);
        } else if (msg.type === "wake_test_detected" && msg.device_id) {
          if (state.wizardDeviceId === msg.device_id) {
            state.wizardVerified = true;
            const heard = msg.wake_word || wakeWordLabelFor(msg.wake_word_id);
            els.wizardEmblem.classList.remove("wizard-listening");
            els.wizardEmblem.classList.add("wizard-verified");
            els.wizardPrompt.textContent = `Heard '${heard}'!`;
            els.wizardSubtext.textContent = "Your speaker is awake, verified, and ready to talk to Hermes.";
            showAlert(els.wizardFeedback, `Wake word '${heard}' verified on this speaker.`, "ok");
          }
        }
      } catch {
        /* ignore malformed ws frame */
      }
    });

    ws.addEventListener("close", (ev) => {
      if (state.ws !== ws) return;
      state.ws = null;
      if (ev.code === 4401) {
        setAuthenticated(false, true);
        return;
      }
      if (state.authenticated) {
        setFeedState("reconnecting");
        state.reconnectTimer = setTimeout(connectAdminSocket, 2500);
      }
    });
  }

  // Event Listeners
  els.authThemeToggle.addEventListener("click", toggleTheme);
  els.themeLightBtn.addEventListener("click", () => applyTheme("light"));
  els.themeDarkBtn.addEventListener("click", () => applyTheme("dark"));

  els.brandHomeBtn.addEventListener("click", () => {
    if (state.selectedDeviceId) closeInspector(false);
    setActiveScreen("rooms", true);
  });
  els.backToRoomsBtn.addEventListener("click", () => setActiveScreen("rooms", true));
  els.optionsBtn.addEventListener("click", () => {
    setActiveScreen(state.activeScreen === "options" ? "rooms" : "options", true);
  });

  if (els.optionsTablist) {
    els.optionsTablist.addEventListener("click", (e) => {
      const tab = e.target.closest("[data-options-tab]");
      if (!tab) return;
      setActiveOptionsTab(tab.dataset.optionsTab, false, true);
    });

    els.optionsTablist.addEventListener("keydown", (e) => {
      const tabs = els.optionsTabs;
      if (!tabs.length) return;
      const currentIdx = tabs.findIndex((t) => t === document.activeElement);
      if (currentIdx < 0) return;

      let nextIdx = -1;
      if (e.key === "ArrowDown" || e.key === "ArrowRight") {
        nextIdx = (currentIdx + 1) % tabs.length;
      } else if (e.key === "ArrowUp" || e.key === "ArrowLeft") {
        nextIdx = (currentIdx - 1 + tabs.length) % tabs.length;
      } else if (e.key === "Home") {
        nextIdx = 0;
      } else if (e.key === "End") {
        nextIdx = tabs.length - 1;
      }
      if (nextIdx >= 0) {
        e.preventDefault();
        setActiveOptionsTab(tabs[nextIdx].dataset.optionsTab, true, true);
      }
    });
  }

  els.toggleTokenVis.addEventListener("click", () => {
    const showing = els.tokenInput.type === "text";
    els.tokenInput.type = showing ? "password" : "text";
    els.toggleTokenVis.textContent = showing ? "Show" : "Hide";
    els.toggleTokenVis.setAttribute("aria-pressed", showing ? "false" : "true");
    els.tokenInput.focus();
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
    const res = await apiFetch("/api/admin/auth/login", {
      method: "POST",
      body: JSON.stringify({ token }),
    });
    els.loginSubmit.disabled = false;
    if (res.ok) {
      els.tokenInput.value = "";
      els.tokenInput.type = "password";
      els.toggleTokenVis.textContent = "Show";
      els.toggleTokenVis.setAttribute("aria-pressed", "false");
      setAuthenticated(true, true);
      await loadOverview();
      connectAdminSocket();
    } else {
      showAlert(
        els.loginError,
        (res.body && res.body.message) || "Invalid admin token.",
        "fault"
      );
      els.tokenInput.focus();
    }
  });

  els.signoutBtn.addEventListener("click", async () => {
    await apiFetch("/api/admin/auth/logout", { method: "POST" });
    setAuthenticated(false, true);
  });

  els.checkConnectionsBtn.addEventListener("click", runDiagnostics);
  els.panelCheckConnectionsBtn.addEventListener("click", runDiagnostics);
  els.refreshAllBtn.addEventListener("click", loadOverview);

  els.emptySimTrigger.addEventListener("click", () => {
    setActiveScreen("options", false);
    setActiveOptionsTab("speakers", false, true);
    els.simDetails.open = true;
    els.simDeviceId.focus();
  });

  // Channel row click / View device button
  els.roomsGrid.addEventListener("click", (e) => {
    const btn = e.target.closest('[data-action="view-device"]');
    if (btn && btn.dataset.deviceId) {
      openDeviceInspector(btn.dataset.deviceId, btn);
      return;
    }
    const row = e.target.closest(".channel-row");
    if (row && row.dataset.deviceId) {
      const rowBtn = row.querySelector('[data-action="view-device"]');
      openDeviceInspector(row.dataset.deviceId, rowBtn || row);
    }
  });

  els.closeInspectorBtn.addEventListener("click", () => closeInspector(true));

  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape" && state.selectedDeviceId) {
      closeInspector(true);
    }
  });

  els.drawerRoomInput.addEventListener("input", () => {
    state.drawerDirty.room = true;
  });

  els.drawerVolumeInput.addEventListener("input", () => {
    state.drawerDirty.volume = true;
    els.drawerVolumeValue.textContent = `${els.drawerVolumeInput.value}%`;
    setRangeFill(els.drawerVolumeInput);
  });

  els.drawerSensitivityInput.addEventListener("input", () => {
    state.drawerDirty.sensitivity = true;
    els.drawerSensitivityValue.textContent = Number(els.drawerSensitivityInput.value).toFixed(2);
    setRangeFill(els.drawerSensitivityInput);
  });

  els.assignRoomForm.addEventListener("submit", async (e) => {
    e.preventDefault();
    if (!state.selectedDeviceId) return;
    hideAlert(els.drawerFeedback);
    const roomId = els.drawerRoomInput.value.trim();
    if (!roomId) {
      showAlert(els.drawerFeedback, "Room name cannot be empty.", "fault");
      return;
    }
    const res = await apiFetch(
      `/api/admin/devices/${encodeURIComponent(state.selectedDeviceId)}/room`,
      { method: "POST", body: JSON.stringify({ room_id: roomId }) }
    );
    if (res.ok && res.body) {
      state.drawerDirty.room = false;
      const msg =
        res.body.delivered === false
          ? `Saved room assignment (${roomId}). Speaker is offline and will update when it reconnects.`
          : `Assigned speaker to ${roomId}.`;
      showAlert(els.drawerFeedback, msg, "ok");
      await loadOverview();
    } else if (res.status !== 401) {
      showAlert(
        els.drawerFeedback,
        (res.body && res.body.message) || "Failed to assign room.",
        "fault"
      );
    }
  });

  els.volumeForm.addEventListener("submit", async (e) => {
    e.preventDefault();
    if (!state.selectedDeviceId) return;
    hideAlert(els.drawerFeedback);
    const volume = Number.parseInt(els.drawerVolumeInput.value, 10);
    const res = await apiFetch(
      `/api/admin/devices/${encodeURIComponent(state.selectedDeviceId)}/volume`,
      { method: "POST", body: JSON.stringify({ volume }) }
    );
    if (res.ok && res.body) {
      state.drawerDirty.volume = false;
      const msg =
        res.body.delivered === false
          ? `Saved volume ${volume}%. Speaker is offline and will apply it when reconnected.`
          : `Updated speaker volume to ${volume}%.`;
      showAlert(els.drawerFeedback, msg, "ok");
      await loadOverview();
    } else if (res.status !== 401) {
      showAlert(
        els.drawerFeedback,
        (res.body && res.body.message) || "Failed to update volume.",
        "fault"
      );
    }
  });

  if (els.hangupDeviceBtn) {
    els.hangupDeviceBtn.addEventListener("click", async () => {
      if (!state.selectedDeviceId || els.hangupDeviceBtn.disabled) return;
      hideAlert(els.drawerFeedback);
      els.hangupDeviceBtn.disabled = true;
      try {
        const res = await apiFetch(
          `/api/admin/devices/${encodeURIComponent(state.selectedDeviceId)}/hangup`,
          { method: "POST", body: JSON.stringify({}) }
        );
        if (res.ok) {
          showAlert(els.drawerFeedback, "Ended active voice call on this speaker.", "ok");
          await loadOverview();
        } else if (res.status !== 401) {
          showAlert(
            els.drawerFeedback,
            (res.body && res.body.message) || "Failed to hang up call.",
            "fault"
          );
        }
      } finally {
        const dev = state.devices.find((d) => d.device_id === state.selectedDeviceId);
        const active = dev && ["listening", "thinking", "speaking"].includes(dev.state);
        els.hangupDeviceBtn.disabled = !active;
      }
    });
  }

  els.playTestAudioBtn.addEventListener("click", async () => {
    if (!state.selectedDeviceId || els.playTestAudioBtn.disabled) return;
    hideAlert(els.drawerFeedback);
    els.playTestAudioBtn.disabled = true;
    try {
      const res = await apiFetch(
        `/api/admin/devices/${encodeURIComponent(state.selectedDeviceId)}/test-audio`,
        { method: "POST", body: JSON.stringify({}) }
      );
      if (res.ok) {
        showAlert(els.drawerFeedback, "Sent test chime to this speaker.", "ok");
      } else if (res.status !== 401) {
        showAlert(
          els.drawerFeedback,
          (res.body && res.body.message) || "Failed to play test audio.",
          "fault"
        );
      }
    } finally {
      const dev = state.devices.find((d) => d.device_id === state.selectedDeviceId);
      const isOffline = !dev || dev.connected === false || dev.state === "offline";
      els.playTestAudioBtn.disabled = isOffline;
    }
  });

  if (els.drawerWakeWordSelect) {
    els.drawerWakeWordSelect.addEventListener("change", () => {
      state.drawerDirty.wakeWord = true;
    });
  }

  if (els.wakeWordForm) {
    els.wakeWordForm.addEventListener("submit", async (e) => {
      e.preventDefault();
      if (!state.selectedDeviceId) return;
      hideAlert(els.drawerFeedback);
      const wakeWordId = els.drawerWakeWordSelect.value;
      const res = await apiFetch(
        `/api/admin/devices/${encodeURIComponent(state.selectedDeviceId)}/wake-word`,
        { method: "POST", body: JSON.stringify({ wake_word_id: wakeWordId }) }
      );
      if (res.ok && res.body) {
        state.drawerDirty.wakeWord = false;
        const label = wakeWordLabelFor(wakeWordId);
        const msg =
          res.body.delivered === false
            ? `Saved wake word '${label}'. Speaker will apply it when reconnected.`
            : `Switched speaker wake word to '${label}'.`;
        showAlert(els.drawerFeedback, msg, "ok");
        await loadOverview();
      } else if (res.status !== 401) {
        showAlert(
          els.drawerFeedback,
          (res.body && res.body.message) || "Failed to switch wake word.",
          "fault"
        );
      }
    });
  }

  if (els.runWakeWizardBtn) {
    els.runWakeWizardBtn.addEventListener("click", () => {
      if (state.selectedDeviceId) openSetupWizard(state.selectedDeviceId);
    });
  }

  if (els.wizardSkipBtn) {
    els.wizardSkipBtn.addEventListener("click", () => closeSetupWizard());
  }
  if (els.wizardDoneBtn) {
    els.wizardDoneBtn.addEventListener("click", () => closeSetupWizard());
  }
  if (els.wizardChangeWwBtn) {
    els.wizardChangeWwBtn.addEventListener("click", () => {
      els.wizardWwPicker.classList.toggle("hidden");
    });
  }
  if (els.wizardIdentifyBtn) {
    els.wizardIdentifyBtn.addEventListener("click", async () => {
      if (!state.wizardDeviceId) return;
      await apiFetch(`/api/admin/devices/${encodeURIComponent(state.wizardDeviceId)}/identify`, {
        method: "POST",
        body: JSON.stringify({}),
      });
    });
  }
  if (els.wizardWwApplyBtn) {
    els.wizardWwApplyBtn.addEventListener("click", async () => {
      if (!state.wizardDeviceId) return;
      hideAlert(els.wizardFeedback);
      const wakeWordId = els.wizardWwSelect.value;
      const res = await apiFetch(
        `/api/admin/devices/${encodeURIComponent(state.wizardDeviceId)}/wake-word`,
        { method: "POST", body: JSON.stringify({ wake_word_id: wakeWordId }) }
      );
      if (res.ok) {
        const label = wakeWordLabelFor(wakeWordId);
        state.wizardVerified = false;
        els.wizardEmblem.classList.remove("wizard-verified");
        els.wizardEmblem.classList.add("wizard-listening");
        els.wizardPrompt.textContent = `Say '${label}' to wake the device up`;
        els.wizardSubtext.textContent = "Setup will continue once the device hears you.";
        els.wizardWwPicker.classList.add("hidden");
        await apiFetch(
          `/api/admin/devices/${encodeURIComponent(state.wizardDeviceId)}/wake-test/start`,
          { method: "POST", body: JSON.stringify({}) }
        );
        showAlert(els.wizardFeedback, `Switched wake word to '${label}'.`, "ok");
        await loadOverview();
      } else if (res.status !== 401) {
        showAlert(
          els.wizardFeedback,
          (res.body && res.body.message) || "Failed to update wake word.",
          "fault"
        );
      }
    });
  }

  if (els.wakeWordsList) {
    els.wakeWordsList.addEventListener("click", async (e) => {
      const btn = e.target.closest("[data-delete-wake-word-id]");
      if (!btn) return;
      hideAlert(els.wakeWordsFeedback);
      const modelId = btn.dataset.deleteWakeWordId;
      const res = await apiFetch(`/api/admin/wake-words/${encodeURIComponent(modelId)}`, {
        method: "DELETE",
      });
      if (res.ok && res.body) {
        renderWakeWords(res.body.wake_words);
        showAlert(els.wakeWordsFeedback, `Removed custom wake word '${modelId}'.`, "ok");
      } else if (res.status !== 401) {
        showAlert(
          els.wakeWordsFeedback,
          (res.body && res.body.message) || "Failed to remove wake word.",
          "fault"
        );
      }
    });
  }

  if (els.uploadWakeWordForm) {
    els.uploadWakeWordForm.addEventListener("submit", async (e) => {
      e.preventDefault();
      hideAlert(els.wakeWordsFeedback);
      const manifestFile = els.wwManifestFile.files && els.wwManifestFile.files[0];
      const tfliteFile = els.wwTfliteFile.files && els.wwTfliteFile.files[0];
      if (!manifestFile || !tfliteFile) {
        showAlert(els.wakeWordsFeedback, "Select both a .json manifest and .tflite weights file.", "fault");
        return;
      }
      els.uploadWakeWordBtn.disabled = true;
      try {
        const manifestText = await manifestFile.text();
        let manifest;
        try {
          manifest = JSON.parse(manifestText);
        } catch {
          showAlert(els.wakeWordsFeedback, "Manifest file is not valid JSON.", "fault");
          return;
        }
        const buf = await tfliteFile.arrayBuffer();
        const bytes = new Uint8Array(buf);
        let binary = "";
        for (let i = 0; i < bytes.length; i += 0x8000) {
          binary += String.fromCharCode(...bytes.subarray(i, i + 0x8000));
        }
        const tflite_b64 = btoa(binary);
        const res = await apiFetch("/api/admin/wake-words", {
          method: "POST",
          body: JSON.stringify({ manifest, tflite_b64 }),
        });
        if (res.ok && res.body) {
          els.uploadWakeWordForm.reset();
          renderWakeWords(res.body.wake_words);
          showAlert(
            els.wakeWordsFeedback,
            `Uploaded wake word '${res.body.model.wake_word}'. You can now select it on any speaker.`,
            "ok"
          );
        } else if (res.status !== 401) {
          showAlert(
            els.wakeWordsFeedback,
            (res.body && res.body.message) || "Failed to upload wake word model.",
            "fault"
          );
        }
      } finally {
        els.uploadWakeWordBtn.disabled = false;
      }
    });
  }

  if (els.speakerThresholdInput) {
    els.speakerThresholdInput.addEventListener("input", () => {
      if (els.speakerThresholdValue) {
        els.speakerThresholdValue.textContent = Number(els.speakerThresholdInput.value).toFixed(2);
      }
      setRangeFill(els.speakerThresholdInput);
    });
  }

  if (els.speakerSettingsForm) {
    els.speakerSettingsForm.addEventListener("submit", async (e) => {
      e.preventDefault();
      hideAlert(els.speakersFeedback);
      els.speakerSettingsSaveBtn.disabled = true;
      try {
        const res = await apiFetch("/api/admin/speakers/settings", {
          method: "POST",
          body: JSON.stringify({
            enabled: Boolean(els.speakerEnabledCheckbox.checked),
            guest_isolation: Boolean(els.speakerGuestCheckbox.checked),
            threshold: Number.parseFloat(els.speakerThresholdInput.value),
          }),
        });
        if (res.ok && res.body) {
          renderSpeakerRecognition(res.body.speaker_recognition);
          showAlert(els.speakersFeedback, "Saved household speaker recognition settings.", "ok");
        } else if (res.status !== 401) {
          showAlert(
            els.speakersFeedback,
            (res.body && res.body.message) || "Failed to save speaker settings.",
            "fault"
          );
        }
      } finally {
        els.speakerSettingsSaveBtn.disabled = false;
      }
    });
  }

  if (els.addMemberForm) {
    els.addMemberForm.addEventListener("submit", async (e) => {
      e.preventDefault();
      hideAlert(els.speakersFeedback);
      const displayName = els.memberNameInput.value.trim();
      const profile = els.memberProfileInput.value.trim();
      if (!displayName) {
        showAlert(els.speakersFeedback, "Enter a name for the household member.", "fault");
        return;
      }
      els.addMemberBtn.disabled = true;
      try {
        const res = await apiFetch("/api/admin/speakers/members", {
          method: "POST",
          body: JSON.stringify({
            display_name: displayName,
            hermes_profile: profile,
          }),
        });
        if (res.ok && res.body) {
          els.addMemberForm.reset();
          renderSpeakerRecognition(res.body.speaker_recognition);
          showAlert(
            els.speakersFeedback,
            `Added '${res.body.member.display_name}'. Record 2–3 natural sentences to enroll their voice.`,
            "ok"
          );
        } else if (res.status !== 401) {
          showAlert(
            els.speakersFeedback,
            (res.body && res.body.message) || "Failed to add household member.",
            "fault"
          );
        }
      } finally {
        els.addMemberBtn.disabled = false;
      }
    });
  }

  if (els.speakerMembersList) {
    els.speakerMembersList.addEventListener("click", async (e) => {
      const enrollBtn = e.target.closest("[data-enroll-member-id]");
      if (enrollBtn) {
        const memberId = enrollBtn.dataset.enrollMemberId;
        hideAlert(els.speakersFeedback);
        state.speakerCaptureBusy = true;
        renderSpeakerRecognition(state.speakerRecognition);
        const src = (els.speakerCaptureSource && els.speakerCaptureSource.value) || "browser";
        showAlert(
          els.speakersFeedback,
          src.startsWith("device:")
            ? "Listening on your Voice PE speaker for 3.5 seconds — speak naturally after the beep…"
            : "Recording from your browser microphone for 3.5 seconds — speak a natural sentence now…",
          "ok"
        );
        try {
          const capture = await buildVoiceCapturePayload(3500);
          const { sourceLabel, ...bodyPayload } = capture;
          const res = await apiFetch(
            `/api/admin/speakers/members/${encodeURIComponent(memberId)}/enroll`,
            { method: "POST", body: JSON.stringify(bodyPayload) }
          );
          if (res.ok && res.body) {
            renderSpeakerRecognition(res.body.speaker_recognition);
            showAlert(
              els.speakersFeedback,
              `Enrolled voice sample for '${res.body.member.display_name}' via ${sourceLabel} (${res.body.member.sample_count} total · ${res.body.latency_ms} ms). Audio discarded.`,
              "ok"
            );
          } else if (res.status !== 401) {
            showAlert(
              els.speakersFeedback,
              (res.body && res.body.message) || "Enrollment failed.",
              "fault"
            );
          }
        } catch (err) {
          showAlert(els.speakersFeedback, err.message || "Voice capture failed.", "fault");
        } finally {
          state.speakerCaptureBusy = false;
          renderSpeakerRecognition(state.speakerRecognition);
        }
        return;
      }

      const clearBtn = e.target.closest("[data-clear-member-id]");
      if (clearBtn) {
        const memberId = clearBtn.dataset.clearMemberId;
        hideAlert(els.speakersFeedback);
        const res = await apiFetch(
          `/api/admin/speakers/members/${encodeURIComponent(memberId)}/clear`,
          { method: "POST", body: JSON.stringify({}) }
        );
        if (res.ok && res.body) {
          renderSpeakerRecognition(res.body.speaker_recognition);
          showAlert(els.speakersFeedback, `Cleared voice samples for '${res.body.member.display_name}'.`, "ok");
        } else if (res.status !== 401) {
          showAlert(
            els.speakersFeedback,
            (res.body && res.body.message) || "Failed to clear samples.",
            "fault"
          );
        }
        return;
      }

      const delBtn = e.target.closest("[data-delete-member-id]");
      if (delBtn) {
        const memberId = delBtn.dataset.deleteMemberId;
        hideAlert(els.speakersFeedback);
        const res = await apiFetch(
          `/api/admin/speakers/members/${encodeURIComponent(memberId)}`,
          { method: "DELETE" }
        );
        if (res.ok && res.body) {
          renderSpeakerRecognition(res.body.speaker_recognition);
          showAlert(els.speakersFeedback, `Removed household member '${memberId}'.`, "ok");
        } else if (res.status !== 401) {
          showAlert(
            els.speakersFeedback,
            (res.body && res.body.message) || "Failed to remove member.",
            "fault"
          );
        }
      }
    });
  }

  if (els.testSpeakerBtn) {
    els.testSpeakerBtn.addEventListener("click", async () => {
      hideAlert(els.speakersFeedback);
      state.speakerCaptureBusy = true;
      renderSpeakerRecognition(state.speakerRecognition);
      const src = (els.speakerCaptureSource && els.speakerCaptureSource.value) || "browser";
      showAlert(
        els.speakersFeedback,
        src.startsWith("device:")
          ? "Testing voice match on your Voice PE speaker for 3.5 seconds — speak after the beep…"
          : "Testing voice match from your browser microphone for 3.5 seconds — speak now…",
        "ok"
      );
      try {
        const capture = await buildVoiceCapturePayload(3500);
        const { sourceLabel, ...bodyPayload } = capture;
        const res = await apiFetch("/api/admin/speakers/test", {
          method: "POST",
          body: JSON.stringify(bodyPayload),
        });
        if (res.ok && res.body && res.body.match) {
          const m = res.body.match;
          const scoreParts = Object.entries(m.scores || {})
            .map(([k, v]) => `${k}: ${Number(v).toFixed(2)}`)
            .join(" · ");
          const summary = m.matched
            ? `Matched ${m.display_name} (${Number(m.confidence).toFixed(2)}) in ${m.latency_ms} ms`
            : `No match (${m.reason}, best ${Number(m.confidence).toFixed(2)}) in ${m.latency_ms} ms`;
          if (els.speakerTestResult) {
            els.speakerTestResult.textContent = scoreParts ? `${summary} — ${scoreParts}` : summary;
          }
          showAlert(
            els.speakersFeedback,
            `${summary} via ${sourceLabel}.${m.guest_access ? " Guest access would activate." : ""}`,
            m.matched ? "ok" : "fault"
          );
        } else if (res.status !== 401) {
          showAlert(
            els.speakersFeedback,
            (res.body && res.body.message) || "Voice test failed.",
            "fault"
          );
        }
      } catch (err) {
        showAlert(els.speakersFeedback, err.message || "Voice test failed.", "fault");
      } finally {
        state.speakerCaptureBusy = false;
        renderSpeakerRecognition(state.speakerRecognition);
      }
    });
  }

  els.sensitivityForm.addEventListener("submit", async (e) => {
    e.preventDefault();
    if (!state.selectedDeviceId) return;
    hideAlert(els.drawerFeedback);
    const wakeSensitivity = Number.parseFloat(els.drawerSensitivityInput.value);
    const res = await apiFetch(
      `/api/admin/devices/${encodeURIComponent(state.selectedDeviceId)}/wake-sensitivity`,
      { method: "POST", body: JSON.stringify({ wake_sensitivity: wakeSensitivity }) }
    );
    if (res.ok && res.body) {
      state.drawerDirty.sensitivity = false;
      const msg =
        res.body.delivered === false
          ? `Saved wake-word sensitivity ${wakeSensitivity.toFixed(2)}. Speaker is offline and will apply it when reconnected.`
          : `Updated wake-word sensitivity to ${wakeSensitivity.toFixed(2)}.`;
      showAlert(els.drawerFeedback, msg, "ok");
      await loadOverview();
    } else if (res.status !== 401) {
      showAlert(
        els.drawerFeedback,
        (res.body && res.body.message) || "Failed to update sensitivity.",
        "fault"
      );
    }
  });

  els.discoveredList.addEventListener("submit", async (e) => {
    const form = e.target.closest("form[data-pair-device-id]");
    if (!form) return;
    e.preventDefault();
    hideAlert(els.discoveredFeedback);
    const deviceId = form.dataset.pairDeviceId;
    const roomInput = form.querySelector('input[name="room_id"]');
    const roomId = roomInput.value.trim();
    if (!roomId) {
      showAlert(els.discoveredFeedback, "Enter a room name before pairing.", "fault");
      roomInput.focus();
      return;
    }
    const res = await apiFetch(
      `/api/admin/devices/${encodeURIComponent(deviceId)}/pair`,
      { method: "POST", body: JSON.stringify({ room_id: roomId }) }
    );
    if (res.ok) {
      state.discoveredDrafts.delete(deviceId);
      showAlert(els.discoveredFeedback, `Paired speaker into ${roomId}.`, "ok");
      await loadOverview();
      // Launch guided Speaker Setup wizard (beep + LED flash + live wake-word check)
      // when pairing a connected speaker.
      const pairedDev = state.devices.find((d) => d.device_id === deviceId);
      if (pairedDev && pairedDev.connected) {
        await openSetupWizard(deviceId);
      }
    } else if (res.status !== 401) {
      showAlert(
        els.discoveredFeedback,
        (res.body && res.body.message) || "Failed to pair speaker.",
        "fault"
      );
    }
  });

  els.discoverSimForm.addEventListener("submit", async (e) => {
    e.preventDefault();
    hideAlert(els.discoveredFeedback);
    const deviceId = els.simDeviceId.value.trim();
    const displayName = els.simDeviceName.value.trim();
    if (!deviceId) {
      showAlert(els.discoveredFeedback, "Enter a device ID to register.", "fault");
      els.simDeviceId.focus();
      return;
    }
    const payload = { device_id: deviceId };
    if (displayName) payload.display_name = displayName;
    const res = await apiFetch("/api/admin/devices/discover", {
      method: "POST",
      body: JSON.stringify(payload),
    });
    if (res.ok) {
      els.simDeviceId.value = "";
      els.simDeviceName.value = "";
      els.simDetails.open = false;
      showAlert(els.discoveredFeedback, `Registered discovered speaker ${deviceId}.`, "ok");
      await loadOverview();
    } else if (res.status !== 401) {
      showAlert(
        els.discoveredFeedback,
        (res.body && res.body.message) || "Failed to register discovered speaker.",
        "fault"
      );
    }
  });

  if (els.toggleHermesTokenVis && els.hermesTokenInput) {
    els.toggleHermesTokenVis.addEventListener("click", () => {
      const showing = els.hermesTokenInput.type === "text";
      els.hermesTokenInput.type = showing ? "password" : "text";
      els.toggleHermesTokenVis.textContent = showing ? "Show" : "Hide";
      els.toggleHermesTokenVis.setAttribute("aria-pressed", showing ? "false" : "true");
      els.hermesTokenInput.focus();
    });
  }

  if (els.voicePersonaInput) {
    els.voicePersonaInput.addEventListener("input", () => {
      state.personaDirty = true;
      updatePersonaCharCount();
    });
  }

  if (els.voicePersonaForm) {
    els.voicePersonaForm.addEventListener("submit", async (e) => {
      e.preventDefault();
      hideAlert(els.voicePersonaFeedback);
      const text = els.voicePersonaInput ? els.voicePersonaInput.value.trim() : "";
      els.voicePersonaSaveBtn.disabled = true;
      try {
        const res = await apiFetch("/api/admin/settings/hermes?diagnostics=0", {
          method: "POST",
          body: JSON.stringify({ developer_persona: text }),
        });
        if (res.ok && res.body && res.body.hermes) {
          state.personaDirty = false;
          renderHermesSettings(res.body.hermes);
          showAlert(
            els.voicePersonaFeedback,
            res.body.hermes.developer_persona_is_custom
              ? "Saved custom voice instructions. They will apply on the next voice call."
              : "Saved default Alfred voice instructions.",
            "ok"
          );
        } else if (res.status !== 401) {
          showAlert(
            els.voicePersonaFeedback,
            (res.body && res.body.message) || "Failed to save voice instructions.",
            "fault"
          );
        }
      } finally {
        els.voicePersonaSaveBtn.disabled = false;
      }
    });
  }

  if (els.voicePersonaResetBtn) {
    els.voicePersonaResetBtn.addEventListener("click", async () => {
      hideAlert(els.voicePersonaFeedback);
      els.voicePersonaResetBtn.disabled = true;
      try {
        const res = await apiFetch("/api/admin/settings/hermes?diagnostics=0", {
          method: "POST",
          body: JSON.stringify({ developer_persona: "" }),
        });
        if (res.ok && res.body && res.body.hermes) {
          state.personaDirty = false;
          renderHermesSettings(res.body.hermes);
          showAlert(els.voicePersonaFeedback, "Restored default Alfred voice instructions.", "ok");
        } else if (res.status !== 401) {
          showAlert(
            els.voicePersonaFeedback,
            (res.body && res.body.message) || "Failed to reset voice instructions.",
            "fault"
          );
        }
      } finally {
        els.voicePersonaResetBtn.disabled = false;
      }
    });
  }

  if (els.hermesSettingsForm) {
    els.hermesSettingsForm.addEventListener("submit", async (e) => {
      e.preventDefault();
      hideAlert(els.hermesSettingsFeedback);
      const urlVal = els.hermesUrlInput.value.trim();
      const profileVal = els.hermesProfileInput.value.trim();
      const tokenVal = els.hermesTokenInput.value.trim();
      const personaVal = Boolean(els.hermesPersonaCheckbox.checked);

      const payload = {
        hermes_base_url: urlVal,
        hermes_profile: profileVal,
        inject_developer_persona: personaVal,
      };
      if (tokenVal) {
        payload.hermes_session_token = tokenVal;
      }

      els.hermesSettingsSaveBtn.disabled = true;
      try {
        const res = await apiFetch("/api/admin/settings/hermes", {
          method: "POST",
          body: JSON.stringify(payload),
        });
        if (res.ok && res.body) {
          els.hermesTokenInput.value = "";
          els.hermesTokenInput.type = "password";
          if (els.toggleHermesTokenVis) {
            els.toggleHermesTokenVis.textContent = "Show";
            els.toggleHermesTokenVis.setAttribute("aria-pressed", "false");
          }
          renderHermesSettings(res.body.hermes);
          state.gptLiveVoiceDirty = false;
          if (res.body.diagnostics) renderDiagnostics(res.body.diagnostics);
          showAlert(els.hermesSettingsFeedback, "Saved Hermes connection settings and tested connectivity.", "ok");
        } else if (res.status !== 401) {
          showAlert(
            els.hermesSettingsFeedback,
            (res.body && res.body.message) || "Failed to save Hermes settings.",
            "fault"
          );
        }
      } finally {
        els.hermesSettingsSaveBtn.disabled = false;
      }
    });
  }

  function stopVoicePreview() {
    if (els.hermesVoicePreviewAudio) {
      try {
        els.hermesVoicePreviewAudio.pause();
        els.hermesVoicePreviewAudio.currentTime = 0;
      } catch {
        /* ignore */
      }
      els.hermesVoicePreviewAudio.classList.add("hidden");
    }
    state.voicePreviewPlaying = false;
    if (els.hermesVoicePreviewBtn && !state.voicePreviewBusy) {
      els.hermesVoicePreviewBtn.textContent = "Preview voice";
    }
  }

  if (els.hermesVoicePreviewAudio) {
    els.hermesVoicePreviewAudio.addEventListener("ended", () => {
      state.voicePreviewPlaying = false;
      if (els.hermesVoicePreviewBtn && !state.voicePreviewBusy) {
        els.hermesVoicePreviewBtn.textContent = "Preview voice";
      }
    });
    els.hermesVoicePreviewAudio.addEventListener("error", () => {
      state.voicePreviewPlaying = false;
      if (els.hermesVoicePreviewBtn && !state.voicePreviewBusy) {
        els.hermesVoicePreviewBtn.textContent = "Preview voice";
      }
    });
  }

  if (els.hermesVoiceSelect) {
    els.hermesVoiceSelect.addEventListener("change", () => {
      state.gptLiveVoiceDirty = true;
      stopVoicePreview();
    });
  }

  if (els.hermesVoicePreviewBtn) {
    els.hermesVoicePreviewBtn.addEventListener("click", async () => {
      if (state.voicePreviewBusy) return;
      if (state.voicePreviewPlaying) {
        stopVoicePreview();
        hideAlert(els.hermesVoiceFeedback);
        return;
      }

      stopVoicePreview();
      const voiceVal = els.hermesVoiceSelect ? els.hermesVoiceSelect.value : "";
      const label = gptLiveVoiceLabelFor(voiceVal);

      state.voicePreviewBusy = true;
      els.hermesVoicePreviewBtn.disabled = true;
      els.hermesVoicePreviewBtn.textContent = "Generating preview…";
      if (els.hermesVoiceSelect) els.hermesVoiceSelect.disabled = true;
      showAlert(
        els.hermesVoiceFeedback,
        `Generating live voice preview for "${label}"…`,
        "ok"
      );

      try {
        const resp = await fetch(`${BASE_PATH}/api/admin/settings/voice/preview`, {
          method: "POST",
          credentials: "same-origin",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ voice: voiceVal }),
        });

        if (resp.status === 401) {
          setAuthenticated(false, true);
          return;
        }

        if (!resp.ok) {
          let errMsg = "Failed to generate voice preview.";
          try {
            const errBody = await resp.json();
            if (errBody && errBody.message) errMsg = errBody.message;
          } catch {
            /* ignore non-JSON error */
          }
          showAlert(els.hermesVoiceFeedback, errMsg, "fault");
          return;
        }

        const blob = await resp.blob();
        if (state.voicePreviewBlobUrl) {
          URL.revokeObjectURL(state.voicePreviewBlobUrl);
        }
        state.voicePreviewBlobUrl = URL.createObjectURL(blob);

        if (els.hermesVoicePreviewAudio) {
          els.hermesVoicePreviewAudio.src = state.voicePreviewBlobUrl;
          els.hermesVoicePreviewAudio.classList.add("hidden");
          state.voicePreviewBusy = false;
          els.hermesVoicePreviewBtn.disabled = false;
          if (els.hermesVoiceSelect) els.hermesVoiceSelect.disabled = false;

          try {
            state.voicePreviewPlaying = true;
            els.hermesVoicePreviewBtn.textContent = "Stop preview";
            await els.hermesVoicePreviewAudio.play();
            showAlert(
              els.hermesVoiceFeedback,
              `Playing "${label}": "Hello, nice to meet you. I'm your home voice assistant."`,
              "ok"
            );
          } catch {
            state.voicePreviewPlaying = false;
            els.hermesVoicePreviewBtn.textContent = "Preview voice";
            els.hermesVoicePreviewAudio.classList.remove("hidden");
            showAlert(
              els.hermesVoiceFeedback,
              `Preview ready for "${label}" — press Play above to listen.`,
              "ok"
            );
          }
        }
      } catch {
        showAlert(
          els.hermesVoiceFeedback,
          "Could not reach the bridge to generate voice preview.",
          "fault"
        );
      } finally {
        state.voicePreviewBusy = false;
        els.hermesVoicePreviewBtn.disabled = false;
        if (els.hermesVoiceSelect) els.hermesVoiceSelect.disabled = false;
        if (!state.voicePreviewPlaying) {
          els.hermesVoicePreviewBtn.textContent = "Preview voice";
        }
      }
    });
  }

  if (els.hermesVoiceForm) {
    els.hermesVoiceForm.addEventListener("submit", async (e) => {
      e.preventDefault();
      hideAlert(els.hermesVoiceFeedback);
      const voiceVal = els.hermesVoiceSelect ? els.hermesVoiceSelect.value : "";

      els.hermesVoiceSaveBtn.disabled = true;
      els.hermesVoiceSaveBtn.textContent = "Saving voice…";
      if (els.hermesVoiceSelect) els.hermesVoiceSelect.disabled = true;
      try {
        const res = await apiFetch("/api/admin/settings/voice", {
          method: "POST",
          body: JSON.stringify({ voice: voiceVal }),
        });
        if (res.ok && res.body) {
          state.gptLiveVoiceDirty = false;
          renderGptLiveVoices(res.body.voices || null, res.body.voice, true);
          if (res.body.diagnostics) renderDiagnostics(res.body.diagnostics);
          const msg = res.body.voice
            ? `Saved voice "${gptLiveVoiceLabelFor(res.body.voice)}" on Hermes profile. Applies to the next voice call.`
            : "Reset to ChatGPT default voice on Hermes profile. Applies to the next voice call.";
          showAlert(els.hermesVoiceFeedback, msg, "ok");
        } else if (res.status !== 401) {
          showAlert(
            els.hermesVoiceFeedback,
            (res.body && res.body.message) || "Failed to save voice on Hermes.",
            "fault"
          );
        }
      } finally {
        els.hermesVoiceSaveBtn.disabled = false;
        els.hermesVoiceSaveBtn.textContent = "Save voice";
        if (els.hermesVoiceSelect) els.hermesVoiceSelect.disabled = false;
      }
    });
  }

  els.timeoutsForm.addEventListener("click", (e) => {
    const silBtn = e.target.closest("[data-silence-preset]");
    if (silBtn) {
      els.silenceTimeoutInput.value = silBtn.dataset.silencePreset;
      state.timeoutsDirty.silence = true;
      if (els.silenceSecondsReadout) {
        els.silenceSecondsReadout.textContent = formatDurationCompact(els.silenceTimeoutInput.value);
      }
      syncPresetHighlights();
      return;
    }
    const inactBtn = e.target.closest("[data-inactivity-preset]");
    if (inactBtn) {
      els.inactivityTimeoutInput.value = inactBtn.dataset.inactivityPreset;
      state.timeoutsDirty.inactivity = true;
      els.inactivityMinutesReadout.textContent = formatDurationCompact(els.inactivityTimeoutInput.value);
      syncPresetHighlights();
    }
  });

  els.silenceTimeoutInput.addEventListener("input", () => {
    state.timeoutsDirty.silence = true;
    if (els.silenceSecondsReadout) {
      els.silenceSecondsReadout.textContent = formatDurationCompact(els.silenceTimeoutInput.value);
    }
    syncPresetHighlights();
  });

  els.inactivityTimeoutInput.addEventListener("input", () => {
    state.timeoutsDirty.inactivity = true;
    els.inactivityMinutesReadout.textContent = formatDurationCompact(els.inactivityTimeoutInput.value);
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
