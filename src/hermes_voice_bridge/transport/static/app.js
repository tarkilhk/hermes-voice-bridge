/* Dependency-free browser room audio simulator for Hermes Voice Bridge.
 * Connects ONLY to the bridge's /ws/room/{room_id} endpoint; never talks to GPT-Live directly.
 * Zero local audio recordings — all buffers stay bounded in memory and discard immediately.
 */

(() => {
  "use strict";

  const TARGET_SAMPLE_RATE = 24000;

  const roomSelect = document.getElementById("room-select");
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

  let ws = null;
  let callState = "idle";
  let micActive = false;

  // Web Audio capture & playback state (ephemeral in-memory only).
  let audioCtx = null;
  let micStream = null;
  let micSourceNode = null;
  let captureNode = null;
  let nextPlayTime = 0;
  const activePlaybackSources = new Set();

  function ensureAudioContext() {
    if (!audioCtx) {
      const AudioCtx = window.AudioContext || window.webkitAudioContext;
      audioCtx = new AudioCtx({ sampleRate: TARGET_SAMPLE_RATE });
    }
    if (audioCtx.state === "suspended") {
      audioCtx.resume();
    }
    return audioCtx;
  }

  function setWsConnected(connected) {
    wsStatusEl.textContent = connected ? "WS: connected" : "WS: disconnected";
    wsStatusEl.className = connected ? "badge badge-connected" : "badge badge-muted";
    connectBtn.textContent = connected ? "Disconnect" : "Connect Room";
    updateButtons();
  }

  function setCallState(nextState) {
    callState = nextState;
    callStateEl.textContent = nextState;
    callStateEl.dataset.state = nextState;

    listenDotEl.className = "listen-dot";
    if (nextState === "connecting") {
      listenDotEl.classList.add("connecting");
      statusHintEl.textContent = "Connecting to Voice — keep speaking, early audio is buffered.";
    } else if (nextState === "listening") {
      listenDotEl.classList.add("active");
      statusHintEl.textContent = "Listening live.";
    } else if (nextState === "thinking") {
      listenDotEl.classList.add("active");
      statusHintEl.textContent = "Hermes is working on your request...";
    } else if (nextState === "speaking") {
      listenDotEl.classList.add("active");
      statusHintEl.textContent = "Speaking reply. Click Barge In or speak to interrupt.";
    } else {
      statusHintEl.textContent = "Ready. Press Wake and speak immediately in one breath.";
    }
    updateButtons();
  }

  function updateButtons() {
    const wsOpen = ws !== null && ws.readyState === WebSocket.OPEN;
    const active = callState !== "idle";
    wakeBtn.disabled = !wsOpen || active;
    bargeInBtn.disabled = !wsOpen || !active;
    hangupBtn.disabled = !wsOpen || !active;
  }

  function appendTranscript(speaker, text) {
    const item = document.createElement("li");
    item.className = `transcript-item ${speaker}`;
    if (speaker === "system") {
      item.textContent = text;
    } else {
      const label = document.createElement("span");
      label.className = "speaker";
      label.textContent = speaker === "user" ? "You:" : "Hermes:";
      const body = document.createElement("span");
      body.textContent = text;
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

  function flushPlayback() {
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

  function schedulePcm16Playback(arrayBuffer) {
    if (!arrayBuffer || arrayBuffer.byteLength < 2) {
      return;
    }
    const ctx = ensureAudioContext();
    const int16 = new Int16Array(arrayBuffer);
    const audioBuffer = ctx.createBuffer(1, int16.length, TARGET_SAMPLE_RATE);
    const channelData = audioBuffer.getChannelData(0);
    for (let i = 0; i < int16.length; i++) {
      channelData[i] = int16[i] / 32768;
    }

    const source = ctx.createBufferSource();
    source.buffer = audioBuffer;
    source.connect(ctx.destination);

    const now = ctx.currentTime;
    const startAt = Math.max(now + 0.01, nextPlayTime);
    nextPlayTime = startAt + audioBuffer.duration;

    activePlaybackSources.add(source);
    source.onended = () => {
      activePlaybackSources.delete(source);
      if (activePlaybackSources.size === 0 && ws && ws.readyState === WebSocket.OPEN) {
        nextPlayTime = 0;
        if (callState === "speaking") {
          ws.send(JSON.stringify({ type: "playback_done" }));
        }
      }
    };
    source.start(startAt);
  }

  async function startMicCapture({ activateImmediately = true } = {}) {
    if (micActive) {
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
      await ctx.audioWorklet.addModule("/static/audio-worklet.js");
      const workletNode = new AudioWorkletNode(ctx, "pcm24k-capture-processor");
      workletNode.port.onmessage = (event) => {
        if (micActive && ws && ws.readyState === WebSocket.OPEN) {
          ws.send(event.data);
        }
      };
      micSourceNode.connect(workletNode);
      captureNode = workletNode;
    } else {
      // Fallback for non-secure local contexts where AudioWorklet is unavailable.
      const processor = ctx.createScriptProcessor(2048, 1, 1);
      const ratio = ctx.sampleRate / TARGET_SAMPLE_RATE;
      processor.onaudioprocess = (event) => {
        if (!micActive || !ws || ws.readyState !== WebSocket.OPEN) {
          return;
        }
        const input = event.inputBuffer.getChannelData(0);
        const outLen = Math.floor(input.length / ratio);
        const out = new Int16Array(outLen);
        for (let i = 0; i < outLen; i++) {
          const sample = Math.max(-1, Math.min(1, input[Math.floor(i * ratio)]));
          out[i] = sample < 0 ? sample * 0x8000 : sample * 0x7fff;
        }
        ws.send(out.buffer);
      };
      micSourceNode.connect(processor);
      processor.connect(ctx.destination);
      captureNode = processor;
    }

    if (activateImmediately) {
      micActive = true;
    }
  }

  function stopMicCapture() {
    micActive = false;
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

  function disconnectRoom() {
    stopMicCapture();
    flushPlayback();
    if (ws) {
      const closing = ws;
      ws = null;
      closing.close();
    }
    setWsConnected(false);
    setCallState("idle");
  }

  function connectRoom() {
    if (ws) {
      disconnectRoom();
      return;
    }
    const roomId = roomSelect.value.trim();
    const deviceId = deviceInput.value.trim() || `${roomId}-browser-1`;
    const proto = window.location.protocol === "https:" ? "wss:" : "ws:";
    const url = `${proto}//${window.location.host}/ws/room/${encodeURIComponent(roomId)}?device_id=${encodeURIComponent(deviceId)}`;

    ws = new WebSocket(url);
    ws.binaryType = "arraybuffer";

    ws.addEventListener("open", () => {
      setWsConnected(true);
      appendTranscript("system", `Connected to room "${roomId}" as "${deviceId}".`);
    });

    ws.addEventListener("close", () => {
      stopMicCapture();
      flushPlayback();
      ws = null;
      setWsConnected(false);
      setCallState("idle");
      appendTranscript("system", "Room WebSocket closed.");
    });

    ws.addEventListener("error", () => {
      showAlert("voice_error", "Room WebSocket connection error.");
    });

    ws.addEventListener("message", (event) => {
      if (event.data instanceof ArrayBuffer) {
        schedulePcm16Playback(event.data);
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
        case "state":
          setCallState(frame.state || "idle");
          if (frame.state === "idle") {
            stopMicCapture();
          }
          break;
        case "transcript":
          if (frame.text) {
            appendTranscript(frame.speaker === "user" ? "user" : "assistant", frame.text);
          }
          break;
        case "playback_flush":
          flushPlayback();
          break;
        case "alert":
          showAlert(frame.code || "voice_error", frame.message || "Voice alert");
          break;
        case "session_ended":
          stopMicCapture();
          flushPlayback();
          appendTranscript("system", `Live voice connection ended (${frame.reason || "closed"}).`);
          break;
        default:
          break;
      }
    });
  }

  roomSelect.addEventListener("change", () => {
    deviceInput.value = `${roomSelect.value}-browser-1`;
    if (ws) {
      disconnectRoom();
      connectRoom();
    }
  });

  connectBtn.addEventListener("click", connectRoom);

  wakeBtn.addEventListener("click", async () => {
    if (!ws || ws.readyState !== WebSocket.OPEN) {
      return;
    }
    hideAlert();
    const deviceId = deviceInput.value.trim() || `${roomSelect.value}-browser-1`;
    try {
      // Prepare mic capture, send wake first so bridge enters connecting & buffers early PCM16,
      // then enable immediate audio streaming for one-breath wake-and-speak.
      await startMicCapture({ activateImmediately: false });
      ws.send(JSON.stringify({ type: "wake", device_id: deviceId }));
      micActive = true;
    } catch (err) {
      stopMicCapture();
      showAlert("voice_error", `Microphone error: ${err.message || err}`);
    }
  });

  bargeInBtn.addEventListener("click", () => {
    if (!ws || ws.readyState !== WebSocket.OPEN) {
      return;
    }
    flushPlayback();
    ws.send(JSON.stringify({ type: "barge_in" }));
  });

  hangupBtn.addEventListener("click", () => {
    stopMicCapture();
    flushPlayback();
    if (ws && ws.readyState === WebSocket.OPEN) {
      ws.send(JSON.stringify({ type: "hangup" }));
    }
  });

  clearLogBtn.addEventListener("click", () => {
    transcriptLogEl.innerHTML = "";
  });

  alertDismissEl.addEventListener("click", hideAlert);

  // Auto-connect to the default room on page load for smooth single-click testing.
  connectRoom();
})();
