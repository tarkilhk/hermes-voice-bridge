// Copyright (c) 2026 tarkilhk
// SPDX-License-Identifier: GPL-3.0-or-later

#ifdef USE_ESP32

#include "hermes_voice_bridge.h"

#include <algorithm>
#include <cstdio>
#include <cstring>
#include <vector>

#include <esp_http_client.h>

#include "esphome/components/audio/audio.h"
#include "esphome/components/json/json_util.h"
#include "esphome/components/micro_wake_word/model_data.h"
#include "esphome/components/network/util.h"
#include "esphome/core/hal.h"
#include "esphome/core/log.h"

namespace esphome::hermes_voice_bridge {

static const char *const TAG = "hermes_voice_bridge";

// 96 KB PSRAM uplink ring buffer (~3.0 s of 16 kHz mono 16-bit PCM for one-breath wake)
static constexpr size_t UPLINK_RING_BYTES = 96 * 1024;
// Downlink audio format: 48 kHz mono 16-bit PCM (matches Voice PE I2S/mixer directly,
// bypassing on-device priority-1 FIR resampling and saving ~20 KB internal RAM)
static constexpr uint32_t DOWNLINK_SAMPLE_RATE = 48000;
// 256 KB PSRAM downlink ring buffer (~2.73 s of 48 kHz mono 16-bit PCM reply audio)
static constexpr size_t DOWNLINK_RING_BYTES = 256 * 1024;
// Uplink chunk size: 40 ms @ 16 kHz mono PCM16 = 1280 bytes
static constexpr size_t UPLINK_CHUNK_BYTES = 1280;
// Downlink chunk size: 20 ms @ 48 kHz mono PCM16 = 1920 bytes
static constexpr size_t DOWNLINK_CHUNK_BYTES = 1920;
// Jitter pre-buffer before starting each utterance: 80 ms @ 48 kHz mono PCM16 = 7680 bytes
static constexpr size_t DOWNLINK_PREBUFFER_BYTES = 7680;
// Max wait while pre-buffering so very short replies (< 80 ms) play without delay
static constexpr uint32_t DOWNLINK_PREBUFFER_MAX_WAIT_MS = 100;
// Max inbound JSON control frame size
static constexpr size_t MAX_TEXT_FRAME_BYTES = 4096;
// Max queued outbound JSON control frames for dedicated TX task
static constexpr size_t MAX_PENDING_TX_JSON = 32;
// Generous WebSocket send timeout on the dedicated TX task so transient Wi-Fi/TCP
// jitter during full-duplex audio never triggers esp_websocket_client_abort_connection()
static constexpr uint32_t WS_TX_TIMEOUT_MS = 2000;
// Quiet window after last downlink PCM chunk + played-out speaker before emitting playback_done
static constexpr uint32_t PLAYBACK_DONE_SETTLE_MS = 450;
// Failsafe quiet window if speaker_->is_played_out() never settles
static constexpr uint32_t PLAYBACK_DONE_FAILSAFE_MS = 1500;
// Safety timeout for onboarding wake-word verification mode
static constexpr uint32_t WAKE_TEST_TIMEOUT_MS = 90000;
// Maximum runtime-downloaded TFLite model size (512 KB)
static constexpr size_t MAX_RUNTIME_MODEL_BYTES = 512 * 1024;

void HermesVoiceBridge::setup() {
  this->uplink_ring_ = ring_buffer::RingBuffer::create(
      UPLINK_RING_BYTES, ring_buffer::RingBuffer::MemoryPreference::EXTERNAL_FIRST);
  this->downlink_ring_ = ring_buffer::RingBuffer::create(
      DOWNLINK_RING_BYTES, ring_buffer::RingBuffer::MemoryPreference::EXTERNAL_FIRST);

  if (this->uplink_ring_ == nullptr || this->downlink_ring_ == nullptr) {
    ESP_LOGE(TAG, "Failed to allocate audio ring buffers in PSRAM");
    this->mark_failed();
    return;
  }

  if (this->mic_source_ != nullptr) {
    this->mic_source_->add_data_callback([this](const microphone::AudioCapture &capture) {
      bool capturing = this->call_active_.load(std::memory_order_relaxed) ||
                       this->local_capture_mode_.load(std::memory_order_relaxed);
      if (!capturing || this->muted_.load(std::memory_order_relaxed)) {
        return;
      }
      if (!capture.data.empty() && this->uplink_ring_ != nullptr) {
        this->uplink_ring_->write(capture.data.data(), capture.data.size());
        if (this->uplink_ring_->available() >= UPLINK_CHUNK_BYTES) {
          this->notify_tx_();
        }
      }
    });
  }

  this->tx_sem_ = xSemaphoreCreateBinary();
  this->start_ws_tx_task_();

  if (this->speaker_ != nullptr) {
    this->speaker_->set_audio_stream_info(audio::AudioStreamInfo(16, 1, DOWNLINK_SAMPLE_RATE));
  }
  this->rx_audio_sem_ = xSemaphoreCreateBinary();
  this->start_audio_playback_task_();

  if (this->mww_ != nullptr) {
    this->refresh_active_wake_word_();
    this->mww_->add_on_wake_word_detected_callback([this](const micro_wake_word::DetectionEvent &event) {
      if (!event.detected) {
        return;
      }
      std::string wake_word;
      std::string model_id;
      if (event.wake_word != nullptr && !event.wake_word->empty()) {
        wake_word = *event.wake_word;
      }
      if (event.id != nullptr && !event.id->empty()) {
        model_id = *event.id;
      }
      if (wake_word.empty()) {
        wake_word = model_id;
      }
      ESP_LOGI(TAG, "Local microWakeWord detected: %s (id=%s)", wake_word.c_str(), model_id.c_str());

      bool is_stop_word = (model_id == "stop" || wake_word == "stop" || wake_word == "Stop");
      if (is_stop_word) {
        // Keep 'stop' strictly for Home Assistant timers (managed by voice-pe-base.yaml);
        // never let the low-cutoff (0.50) Stop model hang up an active Hermes voice call.
        this->wake_detected_callbacks_.call(wake_word);
        return;
      }

      if (this->wake_test_mode_) {
        this->wake_test_mode_ = false;
        auto payload = json::build_json([&](JsonObject root) {
          root["type"] = "wake_test_detected";
          root["wake_word"] = wake_word;
          root["wake_word_id"] = model_id.empty() ? this->active_wake_word_id_ : model_id;
        });
        this->send_json_(std::string(payload.c_str(), payload.size()));
        this->identify_callbacks_.call();
        return;
      }

      this->wake_detected_callbacks_.call(wake_word);
    });
  }
}

void HermesVoiceBridge::dump_config() {
  ESP_LOGCONFIG(TAG, "Hermes Voice Bridge:");
  ESP_LOGCONFIG(TAG, "  Device ID: %s", this->device_id_.c_str());
  ESP_LOGCONFIG(TAG, "  Display Name: %s", this->display_name_.c_str());
  ESP_LOGCONFIG(TAG, "  Bridge URL: %s", this->bridge_url_.c_str());
  ESP_LOGCONFIG(TAG, "  Telemetry Interval: %u ms", this->telemetry_interval_ms_);
}

void HermesVoiceBridge::set_bridge_url(const std::string &url) {
  std::string trimmed = url;
  while (!trimmed.empty() && (trimmed.back() == ' ' || trimmed.back() == '/' || trimmed.back() == '\r' || trimmed.back() == '\n')) {
    trimmed.pop_back();
  }
  while (!trimmed.empty() && trimmed.front() == ' ') {
    trimmed.erase(trimmed.begin());
  }
  if (trimmed == this->bridge_url_) {
    return;
  }
  this->bridge_url_ = trimmed;
  if (this->ws_client_ != nullptr) {
    this->ws_reconnect_needed_.store(true, std::memory_order_relaxed);
  }
}

std::string HermesVoiceBridge::url_encode_(const std::string &value) {
  std::string out;
  out.reserve(value.size() + 16);
  for (unsigned char c : value) {
    if ((c >= 'A' && c <= 'Z') || (c >= 'a' && c <= 'z') || (c >= '0' && c <= '9') ||
        c == '-' || c == '_' || c == '.' || c == '~') {
      out.push_back(static_cast<char>(c));
    } else {
      char buf[4];
      std::snprintf(buf, sizeof(buf), "%%%02X", c);
      out.append(buf);
    }
  }
  return out;
}

std::string HermesVoiceBridge::build_ws_uri_() const {
  if (this->bridge_url_.empty()) {
    return "";
  }
  std::string base = this->bridge_url_;
  if (base.rfind("http://", 0) == 0) {
    base.replace(0, 7, "ws://");
  } else if (base.rfind("https://", 0) == 0) {
    base.replace(0, 8, "wss://");
  } else if (base.rfind("ws://", 0) != 0 && base.rfind("wss://", 0) != 0) {
    base = "ws://" + base;
  }

  if (base.find("/ws/device/") != std::string::npos) {
    return base;
  }
  return base + "/ws/device/" + url_encode_(this->device_id_) +
         "?name=" + url_encode_(this->display_name_) + "&in_rate=16000&out_rate=48000";
}

std::string HermesVoiceBridge::build_http_url_(const std::string &path) const {
  if (path.rfind("http://", 0) == 0 || path.rfind("https://", 0) == 0) {
    return path;
  }
  if (this->bridge_url_.empty()) {
    return "";
  }
  std::string base = this->bridge_url_;
  if (base.rfind("ws://", 0) == 0) {
    base.replace(0, 5, "http://");
  } else if (base.rfind("wss://", 0) == 0) {
    base.replace(0, 6, "https://");
  } else if (base.rfind("http://", 0) != 0 && base.rfind("https://", 0) != 0) {
    base = "http://" + base;
  }
  auto ws_pos = base.find("/ws/");
  if (ws_pos != std::string::npos) {
    base.erase(ws_pos);
  }
  if (!path.empty() && path.front() != '/') {
    return base + "/" + path;
  }
  return base + path;
}

void HermesVoiceBridge::refresh_active_wake_word_() {
  if (this->mww_ == nullptr) {
    return;
  }
  for (auto *model : this->mww_->get_wake_words()) {
    if (model != nullptr && !model->get_internal_only() && model->is_enabled()) {
      this->active_wake_word_id_ = model->get_id();
      return;
    }
  }
}

bool HermesVoiceBridge::select_wake_word_(
    const std::string &model_id,
    const std::string &wake_word_label,
    const std::string &model_url,
    float probability_cutoff,
    size_t sliding_window_size,
    size_t tensor_arena_size) {
  if (this->mww_ == nullptr || model_id.empty() || model_id == "stop") {
    return false;
  }

  auto *target = this->mww_->get_model_by_id(model_id);
  if (target == nullptr && !model_url.empty()) {
    std::string full_url = this->build_http_url_(model_url);
    ESP_LOGI(TAG, "Downloading custom microWakeWord model '%s' from %s", model_id.c_str(), full_url.c_str());

    esp_http_client_config_t http_cfg = {};
    http_cfg.url = full_url.c_str();
    http_cfg.timeout_ms = 10000;
    http_cfg.buffer_size = 4096;
    esp_http_client_handle_t client = esp_http_client_init(&http_cfg);
    if (client == nullptr) {
      ESP_LOGE(TAG, "esp_http_client_init failed for %s", model_id.c_str());
      return false;
    }

    bool ok = false;
    std::vector<uint8_t> downloaded;
    if (esp_http_client_open(client, 0) == ESP_OK) {
      int64_t content_len = esp_http_client_fetch_headers(client);
      int status = esp_http_client_get_status_code(client);
      if (status == 200 && content_len <= static_cast<int64_t>(MAX_RUNTIME_MODEL_BYTES)) {
        if (content_len > 0) {
          downloaded.reserve(static_cast<size_t>(content_len));
        }
        uint8_t chunk[2048];
        while (true) {
          int n = esp_http_client_read(client, reinterpret_cast<char *>(chunk), sizeof(chunk));
          if (n < 0) {
            downloaded.clear();
            break;
          }
          if (n == 0) {
            break;
          }
          if (downloaded.size() + static_cast<size_t>(n) > MAX_RUNTIME_MODEL_BYTES) {
            ESP_LOGE(TAG, "Custom model '%s' exceeded max size", model_id.c_str());
            downloaded.clear();
            break;
          }
          downloaded.insert(downloaded.end(), chunk, chunk + n);
        }
        ok = !downloaded.empty();
      } else {
        ESP_LOGE(TAG, "HTTP %d downloading custom wake word '%s'", status, model_id.c_str());
      }
      esp_http_client_close(client);
    }
    esp_http_client_cleanup(client);

    if (!ok) {
      return false;
    }

    auto model_data = std::make_shared<micro_wake_word::ModelData>();
    if (!model_data->allocate(downloaded.size())) {
      ESP_LOGE(TAG, "Failed to allocate %zu bytes for custom model '%s'", downloaded.size(), model_id.c_str());
      return false;
    }
    std::memcpy(model_data->get_write_pointer(), downloaded.data(), downloaded.size());
    if (!model_data->validate_and_mark_ready()) {
      ESP_LOGE(TAG, "Custom model '%s' failed TFLite validation", model_id.c_str());
      return false;
    }

    uint8_t cutoff_u8 = static_cast<uint8_t>(std::clamp(probability_cutoff * 255.0f, 1.0f, 255.0f));
    size_t window = std::clamp<size_t>(sliding_window_size, 1, 20);
    size_t arena = std::clamp<size_t>(tensor_arena_size, 8192, 262144);
    std::string label = wake_word_label.empty() ? model_id : wake_word_label;
    auto runtime_model = std::make_unique<micro_wake_word::WakeWordModel>(
        model_id,
        model_data,
        cutoff_u8,
        window,
        label,
        std::vector<std::string>{"en"},
        arena);
    if (!this->mww_->add_runtime_model(std::move(runtime_model))) {
      ESP_LOGE(TAG, "MicroWakeWord rejected runtime model '%s'", model_id.c_str());
      return false;
    }
    target = this->mww_->get_model_by_id(model_id);
  }

  if (target == nullptr) {
    ESP_LOGW(TAG, "Wake word model '%s' not available on device", model_id.c_str());
    return false;
  }

  for (auto *m : this->mww_->get_wake_words()) {
    if (m == nullptr || m->get_internal_only()) {
      continue;
    }
    if (m->get_id() == model_id) {
      m->enable();
    } else {
      m->disable();
    }
  }
  this->active_wake_word_id_ = model_id;
  ESP_LOGI(TAG, "Active wake word switched to '%s'", model_id.c_str());
  this->send_telemetry_();
  return true;
}

void HermesVoiceBridge::start_ws_client_() {
  if (this->ws_client_ != nullptr || this->bridge_url_.empty()) {
    return;
  }
  if (!network::is_connected()) {
    return;
  }

  std::string uri = this->build_ws_uri_();
  if (uri.empty()) {
    return;
  }

  ESP_LOGI(TAG, "Connecting to Hermes Voice Bridge: %s", uri.c_str());

  esp_websocket_client_config_t ws_cfg = {};
  ws_cfg.uri = uri.c_str();
  ws_cfg.reconnect_timeout_ms = 5000;
  ws_cfg.network_timeout_ms = 10000;
  ws_cfg.ping_interval_sec = 20;
  ws_cfg.pingpong_timeout_sec = 10;
  ws_cfg.buffer_size = 4096;
  ws_cfg.task_stack = 6144;

  {
    std::lock_guard<std::mutex> ws_lock(this->ws_client_mutex_);
    this->ws_client_ = esp_websocket_client_init(&ws_cfg);
    if (this->ws_client_ == nullptr) {
      ESP_LOGE(TAG, "esp_websocket_client_init failed");
      return;
    }
    esp_websocket_register_events(
        this->ws_client_, WEBSOCKET_EVENT_ANY, &HermesVoiceBridge::ws_event_handler_, this);
    esp_err_t err = esp_websocket_client_start(this->ws_client_);
    if (err != ESP_OK) {
      ESP_LOGE(TAG, "esp_websocket_client_start failed: %s", esp_err_to_name(err));
      esp_websocket_client_destroy(this->ws_client_);
      this->ws_client_ = nullptr;
    }
  }
}

void HermesVoiceBridge::stop_ws_client_() {
  this->ws_connected_.store(false, std::memory_order_relaxed);
  {
    std::lock_guard<std::mutex> lock(this->tx_mutex_);
    this->pending_tx_json_.clear();
  }
  std::lock_guard<std::mutex> ws_lock(this->ws_client_mutex_);
  if (this->ws_client_ == nullptr) {
    return;
  }
  esp_websocket_client_stop(this->ws_client_);
  esp_websocket_client_destroy(this->ws_client_);
  this->ws_client_ = nullptr;
}

void HermesVoiceBridge::start_ws_tx_task_() {
  if (this->ws_tx_task_ != nullptr) {
    return;
  }
  BaseType_t ok = xTaskCreate(
      &HermesVoiceBridge::ws_tx_task_entry_,
      "hvb_ws_tx",
      4096,
      this,
      4,
      &this->ws_tx_task_);
  if (ok != pdPASS) {
    ESP_LOGE(TAG, "Failed to start WebSocket TX task");
    this->ws_tx_task_ = nullptr;
  }
}

void HermesVoiceBridge::ws_tx_task_entry_(void *arg) {
  auto *self = static_cast<HermesVoiceBridge *>(arg);
  if (self != nullptr) {
    self->ws_tx_loop_();
  }
  vTaskDelete(nullptr);
}

void HermesVoiceBridge::notify_tx_() {
  if (this->tx_sem_ != nullptr) {
    xSemaphoreGive(this->tx_sem_);
  }
}

void HermesVoiceBridge::start_audio_playback_task_() {
  if (this->audio_playback_task_ != nullptr) {
    return;
  }
  BaseType_t ok = xTaskCreate(
      &HermesVoiceBridge::audio_playback_task_entry_,
      "hvb_audio_play",
      4096,
      this,
      6,
      &this->audio_playback_task_);
  if (ok != pdPASS) {
    ESP_LOGE(TAG, "Failed to start audio playback task");
    this->audio_playback_task_ = nullptr;
  }
}

void HermesVoiceBridge::audio_playback_task_entry_(void *arg) {
  auto *self = static_cast<HermesVoiceBridge *>(arg);
  if (self != nullptr) {
    self->audio_playback_loop_();
  }
  vTaskDelete(nullptr);
}

void HermesVoiceBridge::notify_playback_() {
  if (this->rx_audio_sem_ != nullptr) {
    xSemaphoreGive(this->rx_audio_sem_);
  }
}

void HermesVoiceBridge::ws_event_handler_(
    void *handler_args, esp_event_base_t /*base*/, int32_t event_id, void *event_data) {
  auto *self = static_cast<HermesVoiceBridge *>(handler_args);
  if (self != nullptr) {
    self->handle_ws_event_(event_id, static_cast<esp_websocket_event_data_t *>(event_data));
  }
}

void HermesVoiceBridge::handle_ws_event_(int32_t event_id, esp_websocket_event_data_t *data) {
  switch (event_id) {
    case WEBSOCKET_EVENT_CONNECTED:
      this->ws_connected_.store(true, std::memory_order_relaxed);
      this->ws_just_connected_.store(true, std::memory_order_relaxed);
      this->ws_rx_opcode_ = 0;
      this->text_rx_accum_.clear();
      break;

    case WEBSOCKET_EVENT_DISCONNECTED:
    case WEBSOCKET_EVENT_CLOSED:
      this->ws_connected_.store(false, std::memory_order_relaxed);
      this->ws_just_disconnected_.store(true, std::memory_order_relaxed);
      this->ws_rx_opcode_ = 0;
      this->text_rx_accum_.clear();
      break;

    case WEBSOCKET_EVENT_DATA: {
      if (data == nullptr || data->data_len <= 0 || data->data_ptr == nullptr) {
        break;
      }
      uint8_t effective_opcode = data->op_code;
      if (data->op_code != 0x00) {
        this->ws_rx_opcode_ = data->op_code;
      } else {
        effective_opcode = this->ws_rx_opcode_;
      }

      if (effective_opcode == 0x02) {
        // Binary frame: 48 kHz mono PCM16 downlink audio from GPT-Live via bridge.
        // Maintain strict 2-byte sample alignment across TCP splits and never discard odd bytes.
        const auto *src = reinterpret_cast<const uint8_t *>(data->data_ptr);
        size_t len = static_cast<size_t>(data->data_len);
        const uint32_t now = millis();
        {
          std::lock_guard<std::mutex> lock(this->downlink_mutex_);
          if (this->downlink_ring_ != nullptr && len > 0) {
            if (data->op_code == 0x02 && data->payload_offset == 0) {
              // Each bridge WS binary frame starts on a clean 16-bit sample boundary.
              this->downlink_odd_valid_ = false;
            }
            if (this->downlink_odd_valid_) {
              uint8_t pair[2] = {this->downlink_odd_byte_, src[0]};
              this->downlink_odd_valid_ = false;
              src += 1;
              len -= 1;
              this->downlink_ring_->write(pair, 2);
            }
            size_t even_len = len & ~static_cast<size_t>(1);
            if (even_len > 0) {
              this->downlink_ring_->write(src, even_len);
            }
            if ((len & 1U) != 0U) {
              this->downlink_odd_byte_ = src[even_len];
              this->downlink_odd_valid_ = true;
            }
            if (this->downlink_first_rx_ms_ == 0) {
              this->downlink_first_rx_ms_ = now;
            }
            this->last_downlink_ms_.store(now, std::memory_order_relaxed);
          }
        }
        this->notify_playback_();
      } else if (effective_opcode == 0x01) {
        // Text JSON control frame (handles fragmented payloads up to MAX_TEXT_FRAME_BYTES)
        if (data->op_code == 0x01 && data->payload_offset == 0) {
          this->text_rx_accum_.clear();
        }
        if (this->text_rx_accum_.size() + static_cast<size_t>(data->data_len) <= MAX_TEXT_FRAME_BYTES) {
          this->text_rx_accum_.append(data->data_ptr, static_cast<size_t>(data->data_len));
        }
        bool is_complete =
            (data->payload_offset + data->data_len >= data->payload_len) && (data->fin != 0);
        if (is_complete && !this->text_rx_accum_.empty()) {
          std::lock_guard<std::mutex> lock(this->rx_mutex_);
          if (this->pending_rx_json_.size() < 32) {
            this->pending_rx_json_.push_back(std::move(this->text_rx_accum_));
          }
          this->text_rx_accum_.clear();
        }
      }
      break;
    }

    case WEBSOCKET_EVENT_ERROR:
      ESP_LOGW(TAG, "WebSocket transport error");
      break;

    default:
      break;
  }
}

void HermesVoiceBridge::loop() {
  if (this->ws_reconnect_needed_.exchange(false, std::memory_order_relaxed)) {
    this->end_call_local_(true);
    this->stop_ws_client_();
  }

  if (this->ws_client_ == nullptr && !this->bridge_url_.empty() && network::is_connected()) {
    this->start_ws_client_();
  }

  if (this->ws_just_connected_.exchange(false, std::memory_order_relaxed)) {
    ESP_LOGI(TAG, "Connected to Hermes Voice Bridge");
    this->set_bridge_state_("idle");
    this->send_telemetry_("idle");
  }

  if (this->ws_just_disconnected_.exchange(false, std::memory_order_relaxed)) {
    ESP_LOGW(TAG, "Disconnected from Hermes Voice Bridge");
    {
      std::lock_guard<std::mutex> lock(this->tx_mutex_);
      this->pending_tx_json_.clear();
    }
    this->end_call_local_(true);
    this->set_bridge_state_("offline");
  }

  // Drain inbound JSON control messages on the main ESPHome loop thread
  while (true) {
    std::string raw;
    {
      std::lock_guard<std::mutex> lock(this->rx_mutex_);
      if (this->pending_rx_json_.empty()) {
        break;
      }
      raw = std::move(this->pending_rx_json_.front());
      this->pending_rx_json_.pop_front();
    }
    this->handle_inbound_json_(raw);
  }

  const uint32_t now = millis();
  if (this->wake_test_mode_ && (now - this->wake_test_started_ms_) >= WAKE_TEST_TIMEOUT_MS) {
    this->wake_test_mode_ = false;
  }
  if (this->local_capture_mode_.load(std::memory_order_relaxed) &&
      static_cast<int32_t>(now - this->local_capture_end_ms_) >= 0) {
    this->local_capture_mode_.store(false, std::memory_order_relaxed);
    if (!this->call_active_.load(std::memory_order_relaxed) &&
        this->mic_source_ != nullptr && this->mic_source_->is_running()) {
      this->mic_source_->stop();
    }
    this->local_capture_finish_pending_.store(true, std::memory_order_relaxed);
    this->notify_tx_();
    this->identify_callbacks_.call();
    this->send_telemetry_("idle");
  }
  if (this->ws_connected_.load(std::memory_order_relaxed) &&
      (now - this->last_telemetry_ms_) >= this->telemetry_interval_ms_) {
    this->send_telemetry_();
  }
}

void HermesVoiceBridge::trigger_wake() {
  if (this->muted_.load(std::memory_order_relaxed)) {
    ESP_LOGI(TAG, "Ignoring wake while muted");
    return;
  }
  if (!this->ws_connected_.load(std::memory_order_relaxed)) {
    ESP_LOGW(TAG, "Wake triggered while bridge is offline");
    this->alert_callbacks_.call("bridge_offline");
    return;
  }

  ESP_LOGI(TAG, "Wake triggered -> starting live voice call");
  this->flush_playback_();
  {
    std::lock_guard<std::mutex> lock(this->uplink_read_mutex_);
    if (this->uplink_ring_ != nullptr) {
      this->uplink_ring_->reset();
    }
  }
  this->call_active_.store(true, std::memory_order_relaxed);
  if (this->mic_source_ != nullptr && !this->mic_source_->is_running()) {
    this->mic_source_->start();
  }
  this->set_bridge_state_("listening");
  this->send_telemetry_("local_buffering");
  this->send_json_("{\"type\":\"wake\"}");
}

void HermesVoiceBridge::trigger_hangup() {
  bool was_active = this->call_active_.load(std::memory_order_relaxed);
  this->end_call_local_(true);
  if (was_active && this->ws_connected_.load(std::memory_order_relaxed)) {
    this->send_json_("{\"type\":\"hangup\"}");
  }
  this->set_bridge_state_(this->ws_connected_.load(std::memory_order_relaxed) ? "idle" : "offline");
  this->send_telemetry_("idle");
}

void HermesVoiceBridge::set_muted(bool muted) {
  bool prev = this->muted_.exchange(muted, std::memory_order_relaxed);
  if (prev == muted) {
    return;
  }
  ESP_LOGI(TAG, "Hardware/master mute changed: %s", muted ? "MUTED" : "UNMUTED");
  if (muted && this->call_active_.load(std::memory_order_relaxed)) {
    this->trigger_hangup();
    return;
  }
  if (this->ws_connected_.load(std::memory_order_relaxed)) {
    this->send_telemetry_(muted ? "idle" : nullptr);
  }
}

void HermesVoiceBridge::report_volume(int volume_pct) {
  this->volume_pct_ = std::clamp(volume_pct, 0, 100);
  if (this->ws_connected_.load(std::memory_order_relaxed)) {
    this->send_telemetry_();
  }
}

void HermesVoiceBridge::report_wake_sensitivity(float sensitivity) {
  this->wake_sensitivity_ = std::clamp(sensitivity, 0.0f, 1.0f);
  if (this->ws_connected_.load(std::memory_order_relaxed)) {
    this->send_telemetry_();
  }
}

void HermesVoiceBridge::end_call_local_(bool reset_speaker) {
  this->call_active_.store(false, std::memory_order_relaxed);
  this->local_capture_mode_.store(false, std::memory_order_relaxed);
  this->local_capture_finish_pending_.store(false, std::memory_order_relaxed);
  if (this->mic_source_ != nullptr && this->mic_source_->is_running()) {
    this->mic_source_->stop();
  }
  {
    std::lock_guard<std::mutex> lock(this->uplink_read_mutex_);
    if (this->uplink_ring_ != nullptr) {
      this->uplink_ring_->reset();
    }
  }
  if (reset_speaker) {
    this->flush_playback_();
  } else {
    this->notify_playback_();
  }
}

void HermesVoiceBridge::flush_playback_() {
  {
    std::lock_guard<std::mutex> lock(this->downlink_mutex_);
    if (this->downlink_ring_ != nullptr) {
      this->downlink_ring_->reset();
    }
    this->downlink_odd_valid_ = false;
    this->downlink_first_rx_ms_ = 0;
  }
  this->flush_requested_.store(true, std::memory_order_release);
  if (this->speaker_ != nullptr && !this->speaker_->is_stopped()) {
    this->speaker_->stop();
  }
  this->notify_playback_();
}

void HermesVoiceBridge::ws_tx_loop_() {
  uint8_t buf[UPLINK_CHUNK_BYTES];
  while (true) {
    if (this->tx_sem_ != nullptr) {
      xSemaphoreTake(this->tx_sem_, pdMS_TO_TICKS(20));
    } else {
      vTaskDelay(pdMS_TO_TICKS(10));
    }

    if (!this->ws_connected_.load(std::memory_order_relaxed)) {
      continue;
    }

    bool did_work = true;
    while (did_work && this->ws_connected_.load(std::memory_order_relaxed)) {
      did_work = false;

      // 1. Prioritize outbound JSON control/telemetry frames (wake, hangup, playback_done, telemetry)
      std::string json_frame;
      {
        std::lock_guard<std::mutex> lock(this->tx_mutex_);
        if (!this->pending_tx_json_.empty()) {
          json_frame = std::move(this->pending_tx_json_.front());
          this->pending_tx_json_.pop_front();
        }
      }
      if (!json_frame.empty()) {
        did_work = true;
        std::lock_guard<std::mutex> ws_lock(this->ws_client_mutex_);
        if (this->ws_client_ != nullptr && this->ws_connected_.load(std::memory_order_relaxed)) {
          int sent = esp_websocket_client_send_text(
              this->ws_client_,
              json_frame.c_str(),
              static_cast<int>(json_frame.size()),
              pdMS_TO_TICKS(WS_TX_TIMEOUT_MS));
          if (sent < 0) {
            ESP_LOGW(TAG, "Failed to send JSON frame (%zu bytes)", json_frame.size());
            break;
          }
        }
        continue;
      }

      // 2. Drain uplink PCM16 audio frames with a generous send timeout off the main loop thread
      bool capturing = this->call_active_.load(std::memory_order_relaxed) ||
                       this->local_capture_mode_.load(std::memory_order_relaxed);
      bool draining_local = this->local_capture_finish_pending_.load(std::memory_order_relaxed);
      if ((capturing || draining_local) &&
          !this->muted_.load(std::memory_order_relaxed) &&
          this->uplink_ring_ != nullptr) {
        size_t read_len = 0;
        {
          std::lock_guard<std::mutex> read_lock(this->uplink_read_mutex_);
          const size_t min_bytes = draining_local ? 2 : 320;
          if (this->uplink_ring_->available() >= min_bytes) {
            read_len = this->uplink_ring_->read(buf, sizeof(buf), 0);
            read_len &= ~static_cast<size_t>(1);  // keep 16-bit sample alignment
          }
        }
        if (read_len > 0) {
          did_work = true;
          std::lock_guard<std::mutex> ws_lock(this->ws_client_mutex_);
          if (this->ws_client_ != nullptr && this->ws_connected_.load(std::memory_order_relaxed)) {
            int sent = esp_websocket_client_send_bin(
                this->ws_client_,
                reinterpret_cast<const char *>(buf),
                static_cast<int>(read_len),
                pdMS_TO_TICKS(WS_TX_TIMEOUT_MS));
            if (sent < 0) {
              ESP_LOGW(TAG, "Failed to send uplink PCM frame (%zu bytes)", read_len);
              break;
            }
          }
          continue;
        }
        if (draining_local &&
            this->local_capture_finish_pending_.exchange(false, std::memory_order_relaxed)) {
          {
            std::lock_guard<std::mutex> read_lock(this->uplink_read_mutex_);
            this->uplink_ring_->reset();
          }
          this->send_json_("{\"type\":\"local_capture_done\"}");
          did_work = true;
        }
      }
    }
  }
}

void HermesVoiceBridge::audio_playback_loop_() {
  size_t pending_len = 0;
  size_t pending_offset = 0;
  bool prebuffering = true;
  bool playback_active = false;
  bool playback_done_sent = true;

  while (true) {
    if (this->flush_requested_.exchange(false, std::memory_order_acq_rel)) {
      pending_len = 0;
      pending_offset = 0;
      prebuffering = true;
      playback_active = false;
      playback_done_sent = true;
      {
        std::lock_guard<std::mutex> lock(this->downlink_mutex_);
        if (this->downlink_ring_ != nullptr) {
          this->downlink_ring_->reset();
        }
        this->downlink_odd_valid_ = false;
        this->downlink_first_rx_ms_ = 0;
      }
      if (this->speaker_ != nullptr && !this->speaker_->is_stopped()) {
        this->speaker_->stop();
      }
    }

    if (this->downlink_ring_ == nullptr || this->speaker_ == nullptr) {
      if (this->rx_audio_sem_ != nullptr) {
        xSemaphoreTake(this->rx_audio_sem_, pdMS_TO_TICKS(20));
      } else {
        vTaskDelay(pdMS_TO_TICKS(10));
      }
      continue;
    }

    // Stage next chunk from downlink_ring_ only once the previous staged chunk is fully accepted.
    // Never discard unwritten PCM bytes when the downstream speaker ring buffer is transiently full.
    if (pending_offset >= pending_len) {
      pending_len = 0;
      pending_offset = 0;

      size_t avail = 0;
      {
        std::lock_guard<std::mutex> lock(this->downlink_mutex_);
        avail = this->downlink_ring_->available();
        if (avail >= 2) {
          const uint32_t now = millis();
          const bool ready =
              !prebuffering ||
              avail >= DOWNLINK_PREBUFFER_BYTES ||
              (this->downlink_first_rx_ms_ != 0 &&
               (now - this->downlink_first_rx_ms_) >= DOWNLINK_PREBUFFER_MAX_WAIT_MS);
          if (ready) {
            prebuffering = false;
            size_t to_read =
                std::min(sizeof(this->downlink_pending_buf_), avail) & ~static_cast<size_t>(1);
            if (to_read >= 2) {
              pending_len = this->downlink_ring_->read(this->downlink_pending_buf_, to_read, 0);
              pending_len &= ~static_cast<size_t>(1);
            }
          }
        }
      }

      if (pending_len == 0) {
        if (avail >= 2 && prebuffering) {
          // Wait briefly for the remaining jitter pre-buffer frames to arrive.
          if (this->rx_audio_sem_ != nullptr) {
            xSemaphoreTake(this->rx_audio_sem_, pdMS_TO_TICKS(10));
          } else {
            vTaskDelay(pdMS_TO_TICKS(5));
          }
          continue;
        }

        // Detect clean end-of-playback once ring buffer is empty and DAC has played out.
        if (playback_active && !playback_done_sent) {
          const uint32_t quiet_ms =
              millis() - this->last_downlink_ms_.load(std::memory_order_relaxed);
          const bool played_out = this->speaker_->is_played_out();
          if (quiet_ms >= PLAYBACK_DONE_FAILSAFE_MS ||
              (quiet_ms >= PLAYBACK_DONE_SETTLE_MS && played_out)) {
            playback_active = false;
            playback_done_sent = true;
            prebuffering = true;
            {
              std::lock_guard<std::mutex> lock(this->downlink_mutex_);
              this->downlink_first_rx_ms_ = 0;
            }
            if (this->call_active_.load(std::memory_order_relaxed)) {
              // Keep the mixer input warm during an active call so the next sentence starts
              // with zero startup latency and zero stop/start clicks.
              if (this->ws_connected_.load(std::memory_order_relaxed)) {
                this->send_json_("{\"type\":\"playback_done\"}");
              }
            } else if (!this->speaker_->is_stopped()) {
              // Call ended gracefully (e.g. farewell finished); release mixer/I2S cleanly.
              this->speaker_->stop();
            }
          }
        } else if (!this->call_active_.load(std::memory_order_relaxed) &&
                   !this->speaker_->is_stopped() &&
                   this->speaker_->is_played_out()) {
          // Release warm mixer input once call becomes idle.
          this->speaker_->stop();
        }

        if (this->rx_audio_sem_ != nullptr) {
          xSemaphoreTake(this->rx_audio_sem_, pdMS_TO_TICKS(20));
        } else {
          vTaskDelay(pdMS_TO_TICKS(10));
        }
        continue;
      }
    }

    // Ensure the speaker is running before writing staged bytes; never drop while starting/stopping.
    if (!this->speaker_->is_running()) {
      if (this->speaker_->is_stopped()) {
        this->speaker_->set_audio_stream_info(audio::AudioStreamInfo(16, 1, DOWNLINK_SAMPLE_RATE));
        this->speaker_->start();
      }
      vTaskDelay(pdMS_TO_TICKS(5));
      continue;
    }

    size_t remaining = pending_len - pending_offset;
    size_t written = this->speaker_->play(
        this->downlink_pending_buf_ + pending_offset, remaining, pdMS_TO_TICKS(20));
    if (written > 0) {
      pending_offset += written;
      playback_active = true;
      playback_done_sent = false;
    } else {
      // Downstream speaker ring buffer full; retry the exact same staged bytes shortly.
      vTaskDelay(pdMS_TO_TICKS(5));
    }
  }
}

void HermesVoiceBridge::send_json_(const std::string &json_str) {
  if (!this->ws_connected_.load(std::memory_order_relaxed) || json_str.empty()) {
    return;
  }
  {
    std::lock_guard<std::mutex> lock(this->tx_mutex_);
    if (this->pending_tx_json_.size() >= MAX_PENDING_TX_JSON) {
      this->pending_tx_json_.pop_front();
    }
    this->pending_tx_json_.push_back(json_str);
  }
  this->notify_tx_();
}

void HermesVoiceBridge::send_telemetry_(const char *capture_mode_override) {
  if (!this->ws_connected_.load(std::memory_order_relaxed)) {
    return;
  }
  this->last_telemetry_ms_ = millis();

  const char *capture_mode = capture_mode_override;
  if (capture_mode == nullptr) {
    if (this->local_capture_mode_.load(std::memory_order_relaxed)) {
      capture_mode = "local_bridge_only";
    } else if (this->muted_.load(std::memory_order_relaxed) || !this->call_active_.load(std::memory_order_relaxed)) {
      capture_mode = "idle";
    } else if (this->bridge_state_ == "connecting") {
      capture_mode = "local_buffering";
    } else {
      capture_mode = "local_bridge_only";
    }
  }

  const std::string &reported_state =
      (this->bridge_state_ == "connecting") ? std::string("listening") : this->bridge_state_;

  auto payload = json::build_json([&](JsonObject root) {
    root["type"] = "device_telemetry";
    if (reported_state == "idle" || reported_state == "listening" ||
        reported_state == "thinking" || reported_state == "speaking") {
      root["state"] = reported_state;
    }
    root["capture_mode"] = capture_mode;
    root["volume"] = this->volume_pct_;
    root["wake_sensitivity"] = this->wake_sensitivity_;
    root["wake_word_id"] = this->active_wake_word_id_;
    root["muted"] = this->muted_.load(std::memory_order_relaxed);
  });
  this->send_json_(std::string(payload.c_str(), payload.size()));
}

void HermesVoiceBridge::set_bridge_state_(const std::string &new_state) {
  if (new_state == this->bridge_state_) {
    return;
  }
  this->bridge_state_ = new_state;
  ESP_LOGD(TAG, "Bridge state -> %s", new_state.c_str());
  this->state_change_callbacks_.call(new_state);
}

void HermesVoiceBridge::handle_inbound_json_(const std::string &raw) {
  json::parse_json(raw, [this](JsonObject root) -> bool {
    const char *type = root["type"] | "";
    if (std::strcmp(type, "state") == 0) {
      const char *st = root["state"] | "idle";
      std::string state_str(st);
      if (state_str == "idle") {
        this->end_call_local_(false);
      }
      this->set_bridge_state_(state_str);
      return true;
    }

    if (std::strcmp(type, "playback_flush") == 0) {
      ESP_LOGD(TAG, "Received playback_flush (barge-in)");
      this->flush_playback_();
      return true;
    }

    if (std::strcmp(type, "alert") == 0) {
      const char *code = root["code"] | "voice_error";
      ESP_LOGW(TAG, "Bridge alert: %s", code);
      this->end_call_local_(true);
      this->alert_callbacks_.call(std::string(code));
      return true;
    }

    if (std::strcmp(type, "admin_command") == 0) {
      const char *cmd = root["command"] | "";
      if (std::strcmp(cmd, "pair") == 0 || std::strcmp(cmd, "assign_room") == 0) {
        if (root["room_id"].is<const char *>()) {
          this->room_id_ = root["room_id"].as<const char *>();
          ESP_LOGI(TAG, "Assigned to room: %s", this->room_id_.c_str());
        }
      } else if (std::strcmp(cmd, "set_volume") == 0 && root["volume"].is<int>()) {
        int vol = std::clamp(root["volume"].as<int>(), 0, 100);
        this->volume_pct_ = vol;
        ESP_LOGI(TAG, "Admin set_volume -> %d%%", vol);
        this->volume_callbacks_.call(vol);
      } else if (std::strcmp(cmd, "play_test_audio") == 0) {
        ESP_LOGI(TAG, "Admin play_test_audio");
        this->test_audio_callbacks_.call();
      } else if (std::strcmp(cmd, "identify") == 0) {
        ESP_LOGI(TAG, "Admin identify (beep + LED flash)");
        this->identify_callbacks_.call();
      } else if (std::strcmp(cmd, "wake_test") == 0) {
        bool active = root["active"] | false;
        this->wake_test_mode_ = active;
        this->wake_test_started_ms_ = millis();
        ESP_LOGI(TAG, "Admin wake_test -> %s", active ? "ON" : "OFF");
      } else if (std::strcmp(cmd, "local_capture") == 0) {
        bool active = root["active"] | false;
        uint32_t dur_ms = std::clamp<uint32_t>(root["duration_ms"] | 3500, 1000, 8000);
        if (active && !this->muted_.load(std::memory_order_relaxed) &&
            !this->call_active_.load(std::memory_order_relaxed)) {
          {
            std::lock_guard<std::mutex> lock(this->uplink_read_mutex_);
            if (this->uplink_ring_ != nullptr) {
              this->uplink_ring_->reset();
            }
          }
          this->local_capture_finish_pending_.store(false, std::memory_order_relaxed);
          this->identify_callbacks_.call();
          this->local_capture_end_ms_ = millis() + dur_ms;
          this->local_capture_mode_.store(true, std::memory_order_relaxed);
          if (this->mic_source_ != nullptr && !this->mic_source_->is_running()) {
            this->mic_source_->start();
          }
          this->send_telemetry_("local_bridge_only");
          ESP_LOGI(TAG, "Started local-only enrollment capture (%u ms)", static_cast<unsigned>(dur_ms));
        } else {
          this->local_capture_mode_.store(false, std::memory_order_relaxed);
          this->local_capture_finish_pending_.store(false, std::memory_order_relaxed);
          if (!this->call_active_.load(std::memory_order_relaxed) &&
              this->mic_source_ != nullptr && this->mic_source_->is_running()) {
            this->mic_source_->stop();
          }
          {
            std::lock_guard<std::mutex> lock(this->uplink_read_mutex_);
            if (this->uplink_ring_ != nullptr) {
              this->uplink_ring_->reset();
            }
          }
          this->send_telemetry_("idle");
        }
      } else if (std::strcmp(cmd, "set_wake_word") == 0 &&
                 root["wake_word_id"].is<const char *>()) {
        std::string ww_id = root["wake_word_id"].as<const char *>();
        std::string ww_label = root["wake_word"] | "";
        std::string ww_url = root["model_url"] | "";
        float cutoff = root["probability_cutoff"] | 0.90f;
        size_t window = root["sliding_window_size"] | 5;
        size_t arena = root["tensor_arena_size"] | 30000;
        this->select_wake_word_(ww_id, ww_label, ww_url, cutoff, window, arena);
      } else if (std::strcmp(cmd, "set_wake_sensitivity") == 0 &&
                 root["wake_sensitivity"].is<float>()) {
        float sens = std::clamp(root["wake_sensitivity"].as<float>(), 0.0f, 1.0f);
        this->wake_sensitivity_ = sens;
        ESP_LOGI(TAG, "Admin set_wake_sensitivity -> %.2f", sens);
        this->wake_sensitivity_callbacks_.call(sens);
      }
      return true;
    }

    return true;
  });
}

}  // namespace esphome::hermes_voice_bridge

#endif  // USE_ESP32
