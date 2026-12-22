/* Dependency-free two-room browser audio simulator for Hermes Voice Bridge.
 * Connects ONLY to the bridge's /ws/room/{room_id} endpoint; never talks to GPT-Live directly.
 * Zero local audio recordings — all buffers stay bounded in memory and discard immediately.
 */

(() => {
  "use strict";

  const TARGET_SAMPLE_RATE = 24000;
  const PLAYBACK_DONE_DEBOUNCE_MS = 300;
  const DEFAULT_ROOMS = {
    kitchen: "kitchen-sim",
    office: "office-sim",
  };

  const roomSelect = document.getElementById("room-select");
  const customRoomField = document.getElementById("custom-room-field");
  const customRoomInput = document.getElementById("custom-room-input");
  const deviceInput = document.getElementById("device-input");
  const connectBtn = document.getElementById("connect-btn");
  const wakeBtn = document.getElementById("wake-btn");
  const bargeInBtn = document.getElementById("barge-in-btn");
  const hangupBtn = document.getElementById("hangup-btn");
  const clearLogBtn = document.getElementById("clear-log-btn");
  const wsStatusEl = document.getElementById("ws-status");
  const callStateEl = document.getElementById("call-state");
  const listenDotEl = document.getElementById("listen-dot");
  const statusHintEl = document.getElementById("status-hint");
  const transcriptLogEl = document.getElementById("transcript-log");
  const alertBannerEl = document.getElementById("alert-banner");
  const alertCodeEl = document.getElementById("alert-code");
  const alertMessageEl = document.getElementById("alert-message");
  const alertDismissEl = document.getElementById("alert-dismiss");
  const switchBannerEl = document.getElementById("switch-banner");
  const switchMessageEl = document.getElementById("switch-message");

  // Per-room WebSocket & conversation status registry.
  const roomSessions = new Map();
  let selectedRoomId = "kitchen";
  let liveRoomId = null;
  let micActive = false;
  let micRoomId = null;

  // Web Audio capture & playback state (ephemeral in-memory only).
  let audioCtx = null;
  let outputGainNode = null;
  let outputVolume = 0.7;
  let workletLoaded = false;
  let micStream = null;
  let micSourceNode = null;
  let captureNode = null;
  let nextPlayTime = 0;
  let playbackDoneTimer = null;
  const activePlaybackSources = new Set();

  function getOrCreateRoomRecord(roomId, defaultDeviceId) {
    let rec = roomSessions.get(roomId);
    if (!rec) {
      rec = {
        roomId,
        deviceId: defaultDeviceId || DEFAULT_ROOMS[roomId] || `${roomId}-sim`,
        ws: null,
        connected: false,
        state: "idle",
        hasActiveConversation: false,
        hasBackgroundConversation: false,
        backgroundExpired: false,
      };
      roomSessions.set(roomId, rec);
    } else if (defaultDeviceId) {
      rec.deviceId = defaultDeviceId;
    }
    return rec;
  }

  function currentRoomId() {
    if (roomSelect.value === "custom") {
      const custom = (customRoomInput.value || "").trim();
      return custom || "living-room";
    }
    return roomSelect.value.trim() || "kitchen";
  }

  function ensureAudioContext() {
    if (!audioCtx) {
      const AudioCtx = window.AudioContext || window.webkitAudioContext;
      audioCtx = new AudioCtx({ sampleRate: TARGET_SAMPLE_RATE });
      outputGainNode = audioCtx.createGain();
      outputGainNode.gain.value = outputVolume;
      outputGainNode.connect(audioCtx.destination);
    }
    if (audioCtx.state === "suspended") {
      audioCtx.resume();
    }
    return audioCtx;
  }

  function playAdminChime() {
    try {
      const ctx = ensureAudioContext();
      const osc = ctx.createOscillator();
      const env = ctx.createGain();
      osc.type = "sine";
      osc.frequency.setValueAtTime(587.33, ctx.currentTime);
      osc.frequency.setValueAtTime(880.0, ctx.currentTime + 0.12);
      env.gain.setValueAtTime(0.001, ctx.currentTime);
      env.gain.exponentialRampToValueAtTime(0.25, ctx.currentTime + 0.02);
      env.gain.exponentialRampToValueAtTime(0.001, ctx.currentTime + 0.35);
      osc.connect(env);
      env.connect(outputGainNode || ctx.destination);
      osc.start();
      osc.stop(ctx.currentTime + 0.36);
    } catch (_err) {
      // AudioContext may require a prior user gesture.
    }
  }

  function showSwitchNotice(fromRoom, toRoom) {
    if (!switchBannerEl || !switchMessageEl) {
      return;
    }
    switchMessageEl.textContent =
      `Live voice connection moved from "${fromRoom}" to "${toRoom}". ` +
      `"${fromRoom}" stays idle with its own independent Room conversation.`;
    switchBannerEl.classList.remove("hidden");
  }

  function hideSwitchNotice() {
    if (switchBannerEl) {
      switchBannerEl.classList.add("hidden");
    }
  }

  function renderRoomCard(roomId) {
    const rec = getOrCreateRoomRecord(roomId);
    const card = document.querySelector(`[data-room-card="${roomId}"]`);
    if (!card) {
      return;
    }

    card.classList.toggle("selected", selectedRoomId === roomId);
    card.classList.toggle("live-active", rec.state !== "idle");

    const wsBadge = card.querySelector(`[data-ws-badge="${roomId}"]`);
    if (wsBadge) {
      wsBadge.textContent = rec.connected ? "connected" : "disconnected";
      wsBadge.className = rec.connected ? "badge badge-connected" : "badge badge-muted";
    }

    const liveBadge = card.querySelector(`[data-live-badge="${roomId}"]`);
    if (liveBadge) {
      liveBadge.textContent = rec.state;
      liveBadge.dataset.state = rec.state;
      liveBadge.className = "badge badge-idle";
    }

    const activeConvEl = card.querySelector(`[data-active-conv="${roomId}"]`);
    if (activeConvEl) {
      activeConvEl.textContent = rec.hasActiveConversation
        ? "Room conversation: active"
        : "Room conversation: none";
      activeConvEl.classList.toggle("pill-active", rec.hasActiveConversation);
    }

    const bgConvEl = card.querySelector(`[data-bg-conv="${roomId}"]`);
    if (bgConvEl) {
      if (rec.hasBackgroundConversation) {
        bgConvEl.textContent = "Background: available";
        bgConvEl.classList.add("pill-bg");
        bgConvEl.classList.remove("pill-expired");
      } else if (rec.backgroundExpired) {
        bgConvEl.textContent = "Background: expired";
        bgConvEl.classList.remove("pill-bg");
        bgConvEl.classList.add("pill-expired");
      } else {
        bgConvEl.textContent = "Background: none";
        bgConvEl.classList.remove("pill-bg", "pill-expired");
      }
    }

    const wakeRoomBtn = card.querySelector(`[data-wake-room="${roomId}"]`);
    if (wakeRoomBtn) {
      wakeRoomBtn.disabled = !rec.connected || rec.state !== "idle";
    }
  }

  function renderAllUI() {
    renderRoomCard("kitchen");
    renderRoomCard("office");

    const selected = getOrCreateRoomRecord(selectedRoomId);
    const activeRec = liveRoomId ? roomSessions.get(liveRoomId) : null;
    const displayState = activeRec ? activeRec.state : selected.state;

    wsStatusEl.textContent = selected.connected
      ? `WS (${selected.roomId}): connected`
      : `WS (${selected.roomId}): disconnected`;
    wsStatusEl.className = selected.connected ? "badge badge-connected" : "badge badge-muted";
    connectBtn.textContent = selected.connected ? "Disconnect Room" : "Connect Room";

    callStateEl.textContent = liveRoomId ? `${liveRoomId}: ${displayState}` : displayState;
    callStateEl.dataset.state = displayState;

    listenDotEl.className = "listen-dot";
    if (displayState === "connecting") {
      listenDotEl.classList.add("connecting");
      statusHintEl.textContent = `Connecting ${liveRoomId || selected.roomId} — keep speaking, early audio is buffered.`;
    } else if (displayState === "listening") {
      listenDotEl.classList.add("active");
      statusHintEl.textContent = `Listening live in ${liveRoomId || selected.roomId}.`;
    } else if (displayState === "thinking") {
      listenDotEl.classList.add("active");
      statusHintEl.textContent = `Hermes is working in ${liveRoomId || selected.roomId}...`;
    } else if (displayState === "speaking") {
      listenDotEl.classList.add("active");
      statusHintEl.textContent = `Speaking in ${liveRoomId || selected.roomId}. Click Barge In or speak to interrupt.`;
    } else {
      statusHintEl.textContent =
        `Ready in ${selected.roomId}. Press Wake & Speak (or Wake Kitchen / Wake Office) in one breath.`;
    }

    const selectedWsOpen = selected.ws !== null && selected.ws.readyState === WebSocket.OPEN;
    const selectedActive = selected.state !== "idle";
    const anyLive = activeRec !== null && activeRec.state !== "idle";
    wakeBtn.disabled = !selectedWsOpen || selectedActive;
    bargeInBtn.disabled = !anyLive;
    hangupBtn.disabled = !anyLive;
  }

  function appendTranscript(speaker, text, roomId) {
    const roomKey = roomId || "";
    const last = transcriptLogEl.lastElementChild;
    if (
      speaker !== "system" &&
      last &&
      last.dataset.speaker === speaker &&
      last.dataset.roomId === roomKey
    ) {
      const body = last.querySelector(".transcript-body");
      if (body) {
        const piece = String(text || "");
        const needsSpace =
          body.textContent.length > 0 &&
          piece.length > 0 &&
          !/^\s/.test(piece) &&
          !/^[,.\!?;:)\]}'’”]/.test(piece) &&
          !/\s$/.test(body.textContent);
        body.textContent += (needsSpace ? " " : "") + piece;
        transcriptLogEl.scrollTop = transcriptLogEl.scrollHeight;
        return;
      }
    }

    const item = document.createElement("li");
    item.className = `transcript-item ${speaker}`;
    item.dataset.speaker = speaker;
    item.dataset.roomId = roomKey;
    const roomPrefix = roomId ? `[${roomId}] ` : "";
    if (speaker === "system") {
      item.textContent = `${roomPrefix}${text}`;
    } else {
      const label = document.createElement("span");
      label.className = "speaker";
      label.textContent = `${roomPrefix}${speaker === "user" ? "You:" : "Hermes:"}`;
      const body = document.createElement("span");
      body.className = "transcript-body";
      body.textContent = String(text || "").trimStart();
      item.append(label, body);
    }
    transcriptLogEl.appendChild(item);
    transcriptLogEl.scrollTop = transcriptLogEl.scrollHeight;
  }

  function showAlert(code, message) {
    alertCodeEl.textContent = `[${code}]`;
    alertMessageEl.textContent = message;
    alertBannerEl.classList.remove("hidden");
    playLocalAlertTone();
  }

  function hideAlert() {
    alertBannerEl.classList.add("hidden");
  }

  function playLocalAlertTone() {
    try {
      const ctx = ensureAudioContext();
      const now = ctx.currentTime;
      const osc = ctx.createOscillator();
      const gain = ctx.createGain();
      osc.type = "sine";
      osc.frequency.setValueAtTime(660, now);
      osc.frequency.setValueAtTime(440, now + 0.14);
      gain.gain.setValueAtTime(0.0001, now);
      gain.gain.exponentialRampToValueAtTime(0.18, now + 0.02);
      gain.gain.exponentialRampToValueAtTime(0.0001, now + 0.32);
      osc.connect(gain);
      gain.connect(ctx.destination);
      osc.start(now);
      osc.stop(now + 0.34);
    } catch (_err) {
      // Ignore autoplay restriction if user has not interacted yet.
    }
  }

  function cancelPlaybackDoneTimer() {
    if (playbackDoneTimer !== null) {
      clearTimeout(playbackDoneTimer);
      playbackDoneTimer = null;
    }
  }

  function flushPlayback() {
    cancelPlaybackDoneTimer();
    for (const source of activePlaybackSources) {
      try {
        source.onended = null;
        source.stop();
        source.disconnect();
      } catch (_err) {
        // Already stopped.
      }
    }
    activePlaybackSources.clear();
    nextPlayTime = 0;
  }

  function schedulePcm16Playback(roomId, arrayBuffer) {
    if (!arrayBuffer || arrayBuffer.byteLength < 2) {
      return;
    }
    const int16 = new Int16Array(arrayBuffer);
    if (activePlaybackSources.size === 0) {
      let hasSignal = false;
      for (let i = 0; i < int16.length; i++) {
        if (Math.abs(int16[i]) > 32) {
          hasSignal = true;
          break;
        }
      }
      if (!hasSignal) {
        return;
      }
    }
    cancelPlaybackDoneTimer();
    const ctx = ensureAudioContext();
    const audioBuffer = ctx.createBuffer(1, int16.length, TARGET_SAMPLE_RATE);
    const channelData = audioBuffer.getChannelData(0);
    for (let i = 0; i < int16.length; i++) {
      channelData[i] = int16[i] / 32768;
    }

    const source = ctx.createBufferSource();
    source.buffer = audioBuffer;
    source.connect(outputGainNode || ctx.destination);

    const now = ctx.currentTime;
    const startAt = Math.max(now + 0.01, nextPlayTime);
    nextPlayTime = startAt + audioBuffer.duration;

    activePlaybackSources.add(source);
    source.onended = () => {
      activePlaybackSources.delete(source);
      if (activePlaybackSources.size === 0) {
        nextPlayTime = 0;
        cancelPlaybackDoneTimer();
        playbackDoneTimer = setTimeout(() => {
          playbackDoneTimer = null;
          if (activePlaybackSources.size !== 0) {
            return;
          }
          const rec = roomSessions.get(roomId);
          if (rec && rec.ws && rec.ws.readyState === WebSocket.OPEN && rec.state === "speaking") {
            rec.ws.send(JSON.stringify({ type: "playback_done" }));
          }
        }, PLAYBACK_DONE_DEBOUNCE_MS);
      }
    };
    source.start(startAt);
  }

  async function startMicCapture(roomId, { activateImmediately = true } = {}) {
    micRoomId = roomId;
    if (micActive && micStream) {
      return;
    }
    const ctx = ensureAudioContext();
    micStream = await navigator.mediaDevices.getUserMedia({
      audio: {
        channelCount: 1,
        echoCancellation: true,
        noiseSuppression: true,
        autoGainControl: true,
      },
      video: false,
    });

    micSourceNode = ctx.createMediaStreamSource(micStream);

    if (ctx.audioWorklet) {
      if (!workletLoaded) {
        await ctx.audioWorklet.addModule("/static/audio-worklet.js");
        workletLoaded = true;
      }
      const workletNode = new AudioWorkletNode(ctx, "pcm24k-capture-processor");
      workletNode.port.onmessage = (event) => {
        const rec = micRoomId ? roomSessions.get(micRoomId) : null;
        if (micActive && rec && rec.ws && rec.ws.readyState === WebSocket.OPEN) {
          rec.ws.send(event.data);
        }
      };
      micSourceNode.connect(workletNode);
      captureNode = workletNode;
    } else {
      const processor = ctx.createScriptProcessor(2048, 1, 1);
      const ratio = ctx.sampleRate / TARGET_SAMPLE_RATE;
      processor.onaudioprocess = (event) => {
        const rec = micRoomId ? roomSessions.get(micRoomId) : null;
        if (!micActive || !rec || !rec.ws || rec.ws.readyState !== WebSocket.OPEN) {
          return;
        }
        const input = event.inputBuffer.getChannelData(0);
        const outLen = Math.floor(input.length / ratio);
        const out = new Int16Array(outLen);
        for (let i = 0; i < outLen; i++) {
          const sample = Math.max(-1, Math.min(1, input[Math.floor(i * ratio)]));
          out[i] = sample < 0 ? sample * 0x8000 : sample * 0x7fff;
        }
        rec.ws.send(out.buffer);
      };
      micSourceNode.connect(processor);
      processor.connect(ctx.destination);
      captureNode = processor;
    }

    if (activateImmediately) {
      micActive = true;
    }
  }

  function stopMicCapture(onlyIfRoomId = null) {
    if (onlyIfRoomId && micRoomId !== onlyIfRoomId) {
      return;
    }
    micActive = false;
    micRoomId = null;
    if (captureNode) {
      try {
        captureNode.disconnect();
      } catch (_err) {
        // Ignore disconnect error.
      }
      captureNode = null;
    }
    if (micSourceNode) {
      try {
        micSourceNode.disconnect();
      } catch (_err) {
        // Ignore disconnect error.
      }
      micSourceNode = null;
    }
    if (micStream) {
      for (const track of micStream.getTracks()) {
        track.stop();
      }
      micStream = null;
    }
  }

  function applyRoomsSnapshot(roomsMap) {
    if (!roomsMap || typeof roomsMap !== "object") {
      return;
    }
    for (const [rid, info] of Object.entries(roomsMap)) {
      if (!info || typeof info !== "object") {
        continue;
      }
      const rec = getOrCreateRoomRecord(rid, info.device_id || undefined);
      rec.hasActiveConversation = Boolean(info.has_active_conversation);
      rec.hasBackgroundConversation = Boolean(info.has_background_conversation);
      rec.backgroundExpired = Boolean(info.background_expired);
      if (typeof info.state === "string") {
        rec.state = info.state;
      }
      if (info.live) {
        liveRoomId = rid;
      } else if (liveRoomId === rid) {
        liveRoomId = null;
      }
    }
    renderAllUI();
  }

  function disconnectRoom(roomId) {
    const rec = roomSessions.get(roomId);
    if (!rec) {
      return;
    }
    stopMicCapture(roomId);
    if (liveRoomId === roomId) {
      flushPlayback();
      liveRoomId = null;
    }
    if (rec.ws) {
      const closing = rec.ws;
      rec.ws = null;
      closing.close();
    }
    rec.connected = false;
    rec.state = "idle";
    renderAllUI();
  }

  function connectRoom(roomId, deviceId) {
    const targetRoom = (roomId || currentRoomId()).trim();
    if (!targetRoom) {
      return;
    }
    const targetDevice = (deviceId || DEFAULT_ROOMS[targetRoom] || `${targetRoom}-sim`).trim();
    const rec = getOrCreateRoomRecord(targetRoom, targetDevice);
    if (rec.ws && (rec.ws.readyState === WebSocket.OPEN || rec.ws.readyState === WebSocket.CONNECTING)) {
      return;
    }

    const proto = window.location.protocol === "https:" ? "wss:" : "ws:";
    const url = `${proto}//${window.location.host}/ws/room/${encodeURIComponent(targetRoom)}?device_id=${encodeURIComponent(targetDevice)}`;
    const ws = new WebSocket(url);
    ws.binaryType = "arraybuffer";
    rec.ws = ws;

    ws.addEventListener("open", () => {
      rec.connected = true;
      appendTranscript("system", `Connected as "${targetDevice}".`, targetRoom);
      renderAllUI();
    });

    ws.addEventListener("close", () => {
      stopMicCapture(targetRoom);
      if (liveRoomId === targetRoom) {
        flushPlayback();
        liveRoomId = null;
      }
      if (rec.ws === ws) {
        rec.ws = null;
      }
      rec.connected = false;
      rec.state = "idle";
      appendTranscript("system", "Room WebSocket closed.", targetRoom);
      renderAllUI();
    });

    ws.addEventListener("error", () => {
      showAlert("voice_error", `Room "${targetRoom}" WebSocket connection error.`);
    });

    ws.addEventListener("message", (event) => {
      if (event.data instanceof ArrayBuffer) {
        schedulePcm16Playback(targetRoom, event.data);
        return;
      }
      let frame;
      try {
        frame = JSON.parse(event.data);
      } catch (_err) {
        return;
      }
      if (!frame || typeof frame !== "object") {
        return;
      }

      switch (frame.type) {
        case "state": {
          const nextState = frame.state || "idle";
          rec.state = nextState;
          if (nextState !== "idle") {
            if (liveRoomId && liveRoomId !== targetRoom) {
              showSwitchNotice(liveRoomId, targetRoom);
            }
            liveRoomId = targetRoom;
          } else {
            if (liveRoomId === targetRoom) {
              liveRoomId = null;
            }
            stopMicCapture(targetRoom);
          }
          renderAllUI();
          break;
        }
        case "room_status": {
          if (frame.active_room_id !== undefined) {
            liveRoomId = frame.active_room_id || null;
          }
          if (frame.rooms) {
            applyRoomsSnapshot(frame.rooms);
          } else {
            renderAllUI();
          }
          break;
        }
        case "transcript":
          if (frame.text) {
            appendTranscript(
              frame.speaker === "user" ? "user" : "assistant",
              frame.text,
              targetRoom,
            );
          }
          break;
        case "playback_flush":
          if (liveRoomId === targetRoom) {
            flushPlayback();
          }
          break;
        case "alert":
          showAlert(frame.code || "voice_error", `[${targetRoom}] ${frame.message || "Voice alert"}`);
          break;
        case "session_ended": {
          stopMicCapture(targetRoom);
          if (liveRoomId === targetRoom) {
            flushPlayback();
            liveRoomId = null;
          }
          rec.state = "idle";
          const reason = frame.reason || "closed";
          appendTranscript("system", `Live voice connection ended (${reason}).`, targetRoom);
          if (reason === "switched_room") {
            appendTranscript(
              "system",
              "Active audio device switched to another room (this room's conversation stays independent).",
              targetRoom,
            );
          }
          renderAllUI();
          break;
        }
        case "admin_command": {
          const cmd = frame.command || "";
          if (cmd === "set_volume" && typeof frame.volume === "number") {
            outputVolume = Math.max(0, Math.min(1, frame.volume / 100));
            if (outputGainNode) {
              outputGainNode.gain.value = outputVolume;
            }
            appendTranscript("system", `Admin set speaker volume to ${frame.volume}%.`, targetRoom);
          } else if (cmd === "play_test_audio") {
            playAdminChime();
            appendTranscript("system", "Admin triggered test audio chime.", targetRoom);
          } else if (cmd === "set_wake_sensitivity" && typeof frame.wake_sensitivity === "number") {
            appendTranscript(
              "system",
              `Admin updated wake-word sensitivity to ${frame.wake_sensitivity.toFixed(2)}.`,
              targetRoom,
            );
          } else if (cmd === "assign_room" && frame.room_id) {
            appendTranscript(
              "system",
              `Admin assigned this speaker to room "${frame.room_id}".`,
              targetRoom,
            );
          }
          break;
        }
        default:
          break;
      }
    });
  }

  function selectRoom(roomId) {
    selectedRoomId = roomId;
    if (roomId === "kitchen" || roomId === "office") {
      roomSelect.value = roomId;
      customRoomField.classList.add("hidden");
    } else {
      roomSelect.value = "custom";
      customRoomField.classList.remove("hidden");
      customRoomInput.value = roomId;
    }
    const rec = getOrCreateRoomRecord(roomId);
    deviceInput.value = rec.deviceId;
    renderAllUI();
  }

  async function wakeRoom(roomId) {
    const rec = getOrCreateRoomRecord(roomId);
    if (!rec.ws || rec.ws.readyState !== WebSocket.OPEN) {
      connectRoom(roomId, rec.deviceId);
      showAlert("voice_error", `Room "${roomId}" is connecting — press Wake again once connected.`);
      return;
    }
    hideAlert();
    if (liveRoomId && liveRoomId !== roomId) {
      flushPlayback();
      showSwitchNotice(liveRoomId, roomId);
    } else {
      hideSwitchNotice();
    }
    selectRoom(roomId);
    const deviceId =
      roomId === selectedRoomId
        ? deviceInput.value.trim() || rec.deviceId
        : rec.deviceId;
    rec.deviceId = deviceId;
    try {
      await startMicCapture(roomId, { activateImmediately: false });
      rec.ws.send(JSON.stringify({ type: "wake", device_id: deviceId }));
      micActive = true;
    } catch (err) {
      stopMicCapture(roomId);
      showAlert("voice_error", `Microphone error: ${err.message || err}`);
    }
  }

  // Wire room cards (Kitchen / Office).
  document.querySelectorAll("[data-select-room]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const rid = btn.getAttribute("data-select-room");
      if (rid) {
        selectRoom(rid);
      }
    });
  });

  document.querySelectorAll("[data-wake-room]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const rid = btn.getAttribute("data-wake-room");
      if (rid) {
        wakeRoom(rid);
      }
    });
  });

  roomSelect.addEventListener("change", () => {
    if (roomSelect.value === "custom") {
      customRoomField.classList.remove("hidden");
      const custom = (customRoomInput.value || "").trim() || "living-room";
      customRoomInput.value = custom;
      selectedRoomId = custom;
      const rec = getOrCreateRoomRecord(custom);
      deviceInput.value = rec.deviceId;
    } else {
      customRoomField.classList.add("hidden");
      selectRoom(roomSelect.value);
    }
    renderAllUI();
  });

  customRoomInput.addEventListener("input", () => {
    if (roomSelect.value === "custom") {
      const custom = (customRoomInput.value || "").trim();
      if (custom) {
        selectedRoomId = custom;
        deviceInput.value = `${custom}-sim`;
        renderAllUI();
      }
    }
  });

  connectBtn.addEventListener("click", () => {
    const rid = currentRoomId();
    selectedRoomId = rid;
    const rec = getOrCreateRoomRecord(rid, deviceInput.value.trim() || `${rid}-sim`);
    if (rec.connected) {
      disconnectRoom(rid);
    } else {
      connectRoom(rid, deviceInput.value.trim() || rec.deviceId);
    }
  });

  wakeBtn.addEventListener("click", () => {
    wakeRoom(selectedRoomId);
  });

  bargeInBtn.addEventListener("click", () => {
    const targetId = liveRoomId || selectedRoomId;
    const rec = roomSessions.get(targetId);
    if (!rec || !rec.ws || rec.ws.readyState !== WebSocket.OPEN) {
      return;
    }
    flushPlayback();
    rec.ws.send(JSON.stringify({ type: "barge_in" }));
  });

  hangupBtn.addEventListener("click", () => {
    const targetId = liveRoomId || selectedRoomId;
    stopMicCapture(targetId);
    flushPlayback();
    const rec = roomSessions.get(targetId);
    if (rec && rec.ws && rec.ws.readyState === WebSocket.OPEN) {
      rec.ws.send(JSON.stringify({ type: "hangup" }));
    }
  });

  clearLogBtn.addEventListener("click", () => {
    transcriptLogEl.innerHTML = "";
    hideSwitchNotice();
  });

  alertDismissEl.addEventListener("click", hideAlert);

  // Auto-connect both default simulated rooms (kitchen & office) for instant two-room testing.
  connectRoom("kitchen", DEFAULT_ROOMS.kitchen);
  connectRoom("office", DEFAULT_ROOMS.office);
  selectRoom("kitchen");
})();
