// Copyright (c) 2026 tarkilhk
// SPDX-License-Identifier: GPL-3.0-or-later

#ifdef USE_ESP32

#include "hermes_voice_bridge.h"

#include <algorithm>
#include <cstdio>
#include <cstring>

#include "esphome/components/audio/audio.h"
#include "esphome/components/json/json_util.h"
#include "esphome/components/network/util.h"
#include "esphome/core/hal.h"
#include "esphome/core/log.h"

namespace esphome::hermes_voice_bridge {

static const char *const TAG = "hermes_voice_bridge";

// 96 KB PSRAM uplink ring buffer (~3.0 s of 16 kHz mono 16-bit PCM for one-breath wake)
static constexpr size_t UPLINK_RING_BYTES = 96 * 1024;
// 192 KB PSRAM downlink ring buffer (~4.0 s of 24 kHz mono 16-bit PCM reply audio)
static constexpr size_t DOWNLINK_RING_BYTES = 192 * 1024;
// Uplink chunk size: 40 ms @ 16 kHz mono PCM16 = 1280 bytes
static constexpr size_t UPLINK_CHUNK_BYTES = 1280;
// Downlink chunk size: 20 ms @ 24 kHz mono PCM16 = 960 bytes
static constexpr size_t DOWNLINK_CHUNK_BYTES = 960;
// Max inbound JSON control frame size
static constexpr size_t MAX_TEXT_FRAME_BYTES = 4096;
// Quiet window after last downlink PCM chunk + empty speaker buffer before emitting playback_done
static constexpr uint32_t PLAYBACK_DONE_SETTLE_MS = 350;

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
      if (!this->call_active_.load(std::memory_order_relaxed) ||
          this->muted_.load(std::memory_order_relaxed)) {
        return;
      }
      if (!capture.data.empty() && this->uplink_ring_ != nullptr) {
        this->uplink_ring_->write(capture.data.data(), capture.data.size());
      }
    });
  }

  if (this->mww_ != nullptr) {
    this->mww_->add_on_wake_word_detected_callback([this](const micro_wake_word::DetectionEvent &event) {
      if (!event.detected) {
        return;
      }
      std::string wake_word;
      if (event.wake_word != nullptr && !event.wake_word->empty()) {
        wake_word = *event.wake_word;
      } else if (event.id != nullptr) {
        wake_word = *event.id;
      }
      ESP_LOGI(TAG, "Local microWakeWord detected: %s", wake_word.c_str());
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
         "?name=" + url_encode_(this->display_name_) + "&in_rate=16000&out_rate=24000";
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

void HermesVoiceBridge::stop_ws_client_() {
  if (this->ws_client_ == nullptr) {
    return;
  }
  this->ws_connected_.store(false, std::memory_order_relaxed);
  esp_websocket_client_stop(this->ws_client_);
  esp_websocket_client_destroy(this->ws_client_);
  this->ws_client_ = nullptr;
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
      this->text_rx_accum_.clear();
      break;

    case WEBSOCKET_EVENT_DISCONNECTED:
    case WEBSOCKET_EVENT_CLOSED:
      this->ws_connected_.store(false, std::memory_order_relaxed);
      this->ws_just_disconnected_.store(true, std::memory_order_relaxed);
      this->text_rx_accum_.clear();
      break;

    case WEBSOCKET_EVENT_DATA:
      if (data == nullptr || data->data_len <= 0 || data->data_ptr == nullptr) {
        break;
      }
      if (data->op_code == 0x02) {
        // Binary frame: 24 kHz mono PCM16 downlink audio from GPT-Live via bridge
        if (this->downlink_ring_ != nullptr) {
          this->downlink_ring_->write(data->data_ptr, static_cast<size_t>(data->data_len));
          this->last_downlink_ms_.store(millis(), std::memory_order_relaxed);
        }
      } else if (data->op_code == 0x01 || data->op_code == 0x00) {
        // Text JSON control frame (handles fragmented payloads up to MAX_TEXT_FRAME_BYTES)
        if (data->payload_offset == 0) {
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

  if (this->flush_requested_.exchange(false, std::memory_order_relaxed)) {
    this->flush_playback_();
  }

  this->pump_uplink_audio_();
  this->pump_downlink_audio_();

  const uint32_t now = millis();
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
  if (this->uplink_ring_ != nullptr) {
    this->uplink_ring_->reset();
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
  if (this->mic_source_ != nullptr && this->mic_source_->is_running()) {
    this->mic_source_->stop();
  }
  if (this->uplink_ring_ != nullptr) {
    this->uplink_ring_->reset();
  }
  if (reset_speaker) {
    this->flush_playback_();
  }
}

void HermesVoiceBridge::flush_playback_() {
  if (this->downlink_ring_ != nullptr) {
    this->downlink_ring_->reset();
  }
  if (this->speaker_ != nullptr && !this->speaker_->is_stopped()) {
    this->speaker_->stop();
  }
  this->playback_active_ = false;
  this->playback_done_sent_ = true;
}

void HermesVoiceBridge::pump_uplink_audio_() {
  if (!this->ws_connected_.load(std::memory_order_relaxed) ||
      !this->call_active_.load(std::memory_order_relaxed) ||
      this->muted_.load(std::memory_order_relaxed) ||
      this->uplink_ring_ == nullptr ||
      this->ws_client_ == nullptr) {
    return;
  }

  uint8_t buf[UPLINK_CHUNK_BYTES];
  // Send up to 4 chunks per loop tick to drain pre-connect buffered speech swiftly
  for (int i = 0; i < 4; ++i) {
    if (this->uplink_ring_->available() < 320) {
      break;
    }
    size_t read_len = this->uplink_ring_->read(buf, sizeof(buf), 0);
    if (read_len == 0) {
      break;
    }
    int sent = esp_websocket_client_send_bin(
        this->ws_client_, reinterpret_cast<const char *>(buf), static_cast<int>(read_len), pdMS_TO_TICKS(50));
    if (sent < 0) {
      ESP_LOGW(TAG, "Failed to send uplink PCM frame (%zu bytes)", read_len);
      break;
    }
  }
}

void HermesVoiceBridge::pump_downlink_audio_() {
  if (this->downlink_ring_ == nullptr || this->speaker_ == nullptr) {
    return;
  }

  const size_t avail = this->downlink_ring_->available();
  if (avail > 0) {
    if (this->speaker_->is_stopped()) {
      this->speaker_->set_audio_stream_info(audio::AudioStreamInfo(16, 1, 24000));
      this->speaker_->start();
    }
    this->playback_active_ = true;
    this->playback_done_sent_ = false;

    uint8_t buf[DOWNLINK_CHUNK_BYTES];
    for (int i = 0; i < 4; ++i) {
      size_t to_read = std::min(sizeof(buf), this->downlink_ring_->available());
      to_read &= ~static_cast<size_t>(1);  // keep 16-bit sample alignment
      if (to_read == 0) {
        break;
      }
      size_t read_len = this->downlink_ring_->read(buf, to_read, 0);
      if (read_len == 0) {
        break;
      }
      size_t written = this->speaker_->play(buf, read_len, pdMS_TO_TICKS(20));
      if (written < read_len) {
        // Speaker ring buffer full; try again next loop tick
        break;
      }
    }
    return;
  }

  // Detect clean end-of-playback so bridge starts the post-playback silence timer
  if (this->playback_active_ && !this->playback_done_sent_) {
    const uint32_t quiet_ms = millis() - this->last_downlink_ms_.load(std::memory_order_relaxed);
    if (quiet_ms >= PLAYBACK_DONE_SETTLE_MS && !this->speaker_->has_buffered_data()) {
      this->playback_active_ = false;
      this->playback_done_sent_ = true;
      if (this->ws_connected_.load(std::memory_order_relaxed) &&
          this->call_active_.load(std::memory_order_relaxed)) {
        this->send_json_("{\"type\":\"playback_done\"}");
      }
    }
  }
}

void HermesVoiceBridge::send_json_(const std::string &json_str) {
  if (!this->ws_connected_.load(std::memory_order_relaxed) || this->ws_client_ == nullptr) {
    return;
  }
  esp_websocket_client_send_text(
      this->ws_client_, json_str.c_str(), static_cast<int>(json_str.size()), pdMS_TO_TICKS(50));
}

void HermesVoiceBridge::send_telemetry_(const char *capture_mode_override) {
  if (!this->ws_connected_.load(std::memory_order_relaxed)) {
    return;
  }
  this->last_telemetry_ms_ = millis();

  const char *capture_mode = capture_mode_override;
  if (capture_mode == nullptr) {
    if (this->muted_.load(std::memory_order_relaxed) || !this->call_active_.load(std::memory_order_relaxed)) {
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
