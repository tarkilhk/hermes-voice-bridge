// Copyright (c) 2026 tarkilhk
// SPDX-License-Identifier: GPL-3.0-or-later

#pragma once

#ifdef USE_ESP32

#include <atomic>
#include <cstdint>
#include <deque>
#include <memory>
#include <mutex>
#include <string>

#include <esp_websocket_client.h>
#include <freertos/FreeRTOS.h>
#include <freertos/semphr.h>
#include <freertos/task.h>

#include "esphome/components/micro_wake_word/micro_wake_word.h"
#include "esphome/components/microphone/microphone_source.h"
#include "esphome/components/ring_buffer/ring_buffer.h"
#include "esphome/components/speaker/speaker.h"
#include "esphome/core/automation.h"
#include "esphome/core/component.h"

namespace esphome::hermes_voice_bridge {

class HermesVoiceBridge : public Component {
 public:
  void setup() override;
  void loop() override;
  void dump_config() override;
  float get_setup_priority() const override { return setup_priority::AFTER_WIFI; }

  void set_bridge_url(const std::string &url);
  void set_device_id(const std::string &device_id) { this->device_id_ = device_id; }
  void set_display_name(const std::string &name) { this->display_name_ = name; }
  void set_telemetry_interval_ms(uint32_t interval_ms) { this->telemetry_interval_ms_ = interval_ms; }
  void set_microphone_source(microphone::MicrophoneSource *mic_source) { this->mic_source_ = mic_source; }
  void set_speaker(speaker::Speaker *spk) { this->speaker_ = spk; }
  void set_micro_wake_word(micro_wake_word::MicroWakeWord *mww) { this->mww_ = mww; }

  // Public actions callable from ESPHome lambdas/automations
  void trigger_wake();
  void trigger_hangup();
  void set_muted(bool muted);
  void report_volume(int volume_pct);
  void report_wake_sensitivity(float sensitivity);

  bool is_connected() const { return this->ws_connected_.load(std::memory_order_relaxed); }
  bool is_call_active() const { return this->call_active_.load(std::memory_order_relaxed); }
  const std::string &current_state() const { return this->bridge_state_; }
  const std::string &bridge_url() const { return this->bridge_url_; }

  void add_on_wake_detected_callback(std::function<void(std::string)> &&cb) {
    this->wake_detected_callbacks_.add(std::move(cb));
  }
  void add_on_state_change_callback(std::function<void(std::string)> &&cb) {
    this->state_change_callbacks_.add(std::move(cb));
  }
  void add_on_alert_callback(std::function<void(std::string)> &&cb) {
    this->alert_callbacks_.add(std::move(cb));
  }
  void add_on_volume_command_callback(std::function<void(int)> &&cb) {
    this->volume_callbacks_.add(std::move(cb));
  }
  void add_on_test_audio_callback(std::function<void()> &&cb) {
    this->test_audio_callbacks_.add(std::move(cb));
  }
  void add_on_identify_callback(std::function<void()> &&cb) {
    this->identify_callbacks_.add(std::move(cb));
  }
  void add_on_wake_sensitivity_command_callback(std::function<void(float)> &&cb) {
    this->wake_sensitivity_callbacks_.add(std::move(cb));
  }

 protected:
  static void ws_event_handler_(void *handler_args, esp_event_base_t base, int32_t event_id, void *event_data);
  void handle_ws_event_(int32_t event_id, esp_websocket_event_data_t *data);

  void start_ws_client_();
  void stop_ws_client_();
  void start_ws_tx_task_();
  static void ws_tx_task_entry_(void *arg);
  void ws_tx_loop_();
  void notify_tx_();
  void start_audio_playback_task_();
  static void audio_playback_task_entry_(void *arg);
  void audio_playback_loop_();
  void notify_playback_();
  std::string build_ws_uri_() const;
  std::string build_http_url_(const std::string &path) const;
  static std::string url_encode_(const std::string &value);

  bool select_wake_word_(
      const std::string &model_id,
      const std::string &wake_word_label,
      const std::string &model_url,
      float probability_cutoff,
      size_t sliding_window_size,
      size_t tensor_arena_size);
  void refresh_active_wake_word_();

  void send_json_(const std::string &json_str);
  void send_telemetry_(const char *capture_mode_override = nullptr);
  void handle_inbound_json_(const std::string &raw);
  void set_bridge_state_(const std::string &new_state);
  void end_call_local_(bool reset_speaker);
  void flush_playback_();

  std::string bridge_url_{};
  std::string device_id_{"voice-pe"};
  std::string display_name_{"Home Assistant Voice PE"};
  std::string room_id_{};
  std::string bridge_state_{"idle"};
  uint32_t telemetry_interval_ms_{5000};

  microphone::MicrophoneSource *mic_source_{nullptr};
  speaker::Speaker *speaker_{nullptr};
  micro_wake_word::MicroWakeWord *mww_{nullptr};
  std::unique_ptr<ring_buffer::RingBuffer> uplink_ring_{};
  std::unique_ptr<ring_buffer::RingBuffer> downlink_ring_{};

  esp_websocket_client_handle_t ws_client_{nullptr};
  TaskHandle_t ws_tx_task_{nullptr};
  SemaphoreHandle_t tx_sem_{nullptr};
  TaskHandle_t audio_playback_task_{nullptr};
  SemaphoreHandle_t rx_audio_sem_{nullptr};
  std::mutex ws_client_mutex_{};
  std::mutex tx_mutex_{};
  std::mutex uplink_read_mutex_{};
  std::mutex downlink_mutex_{};
  std::deque<std::string> pending_tx_json_{};
  std::atomic<bool> local_capture_finish_pending_{false};
  std::atomic<bool> ws_connected_{false};
  std::atomic<bool> ws_just_connected_{false};
  std::atomic<bool> ws_just_disconnected_{false};
  std::atomic<bool> ws_reconnect_needed_{false};
  std::atomic<bool> call_active_{false};
  std::atomic<bool> muted_{false};
  std::atomic<bool> flush_requested_{false};
  std::atomic<uint32_t> last_downlink_ms_{0};

  uint8_t ws_rx_opcode_{0};
  uint8_t downlink_odd_byte_{0};
  bool downlink_odd_valid_{false};
  uint32_t downlink_first_rx_ms_{0};
  uint8_t downlink_pending_buf_[1920]{};
  bool wake_test_mode_{false};
  uint32_t wake_test_started_ms_{0};
  std::atomic<bool> local_capture_mode_{false};
  uint32_t local_capture_end_ms_{0};
  std::string active_wake_word_id_{"hey_alfred"};
  int volume_pct_{70};
  float wake_sensitivity_{0.5f};
  uint32_t last_telemetry_ms_{0};

  std::string text_rx_accum_{};
  std::mutex rx_mutex_{};
  std::deque<std::string> pending_rx_json_{};

  CallbackManager<void(std::string)> wake_detected_callbacks_{};
  CallbackManager<void(std::string)> state_change_callbacks_{};
  CallbackManager<void(std::string)> alert_callbacks_{};
  CallbackManager<void(int)> volume_callbacks_{};
  CallbackManager<void()> test_audio_callbacks_{};
  CallbackManager<void()> identify_callbacks_{};
  CallbackManager<void(float)> wake_sensitivity_callbacks_{};
};

class WakeDetectedTrigger : public Trigger<std::string> {
 public:
  explicit WakeDetectedTrigger(HermesVoiceBridge *parent) {
    parent->add_on_wake_detected_callback([this](std::string wake_word) { this->trigger(wake_word); });
  }
};

class StateChangeTrigger : public Trigger<std::string> {
 public:
  explicit StateChangeTrigger(HermesVoiceBridge *parent) {
    parent->add_on_state_change_callback([this](std::string state) { this->trigger(state); });
  }
};

class AlertTrigger : public Trigger<std::string> {
 public:
  explicit AlertTrigger(HermesVoiceBridge *parent) {
    parent->add_on_alert_callback([this](std::string code) { this->trigger(code); });
  }
};

class VolumeCommandTrigger : public Trigger<int> {
 public:
  explicit VolumeCommandTrigger(HermesVoiceBridge *parent) {
    parent->add_on_volume_command_callback([this](int vol) { this->trigger(vol); });
  }
};

class TestAudioTrigger : public Trigger<> {
 public:
  explicit TestAudioTrigger(HermesVoiceBridge *parent) {
    parent->add_on_test_audio_callback([this]() { this->trigger(); });
  }
};

class IdentifyTrigger : public Trigger<> {
 public:
  explicit IdentifyTrigger(HermesVoiceBridge *parent) {
    parent->add_on_identify_callback([this]() { this->trigger(); });
  }
};

class WakeSensitivityCommandTrigger : public Trigger<float> {
 public:
  explicit WakeSensitivityCommandTrigger(HermesVoiceBridge *parent) {
    parent->add_on_wake_sensitivity_command_callback([this](float sens) { this->trigger(sens); });
  }
};

}  // namespace esphome::hermes_voice_bridge

#endif  // USE_ESP32
