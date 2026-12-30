# Copyright (c) 2026 tarkilhk
# SPDX-License-Identifier: MIT

import esphome.codegen as cg
from esphome import automation
from esphome.components import esp32, micro_wake_word, microphone, socket, speaker
import esphome.config_validation as cv
from esphome.const import (
    CONF_ID,
    CONF_MICROPHONE,
    CONF_SPEAKER,
    CONF_TRIGGER_ID,
)

CODEOWNERS = ["@tarkilhk"]
DEPENDENCIES = ["network"]
AUTO_LOAD = ["json", "ring_buffer", "microphone", "speaker"]

CONF_BRIDGE_URL = "bridge_url"
CONF_DEVICE_ID = "device_id"
CONF_DISPLAY_NAME = "display_name"
CONF_MICRO_WAKE_WORD = "micro_wake_word"
CONF_TELEMETRY_INTERVAL_MS = "telemetry_interval_ms"
CONF_ON_WAKE_DETECTED = "on_wake_detected"
CONF_ON_STATE_CHANGE = "on_state_change"
CONF_ON_ALERT = "on_alert"
CONF_ON_VOLUME_COMMAND = "on_volume_command"
CONF_ON_TEST_AUDIO = "on_test_audio"
CONF_ON_IDENTIFY = "on_identify"
CONF_ON_WAKE_SENSITIVITY_COMMAND = "on_wake_sensitivity_command"

hermes_ns = cg.esphome_ns.namespace("hermes_voice_bridge")
HermesVoiceBridge = hermes_ns.class_("HermesVoiceBridge", cg.Component)

WakeDetectedTrigger = hermes_ns.class_(
    "WakeDetectedTrigger", automation.Trigger.template(cg.std_string)
)

StateChangeTrigger = hermes_ns.class_(
    "StateChangeTrigger", automation.Trigger.template(cg.std_string)
)
AlertTrigger = hermes_ns.class_(
    "AlertTrigger", automation.Trigger.template(cg.std_string)
)
VolumeCommandTrigger = hermes_ns.class_(
    "VolumeCommandTrigger", automation.Trigger.template(cg.int_)
)
TestAudioTrigger = hermes_ns.class_("TestAudioTrigger", automation.Trigger.template())
IdentifyTrigger = hermes_ns.class_("IdentifyTrigger", automation.Trigger.template())
WakeSensitivityCommandTrigger = hermes_ns.class_(
    "WakeSensitivityCommandTrigger", automation.Trigger.template(cg.float_)
)

CONFIG_SCHEMA = cv.All(
    cv.Schema(
        {
            cv.GenerateID(): cv.declare_id(HermesVoiceBridge),
            cv.Required(CONF_BRIDGE_URL): cv.string,
            cv.Required(CONF_DEVICE_ID): cv.string,
            cv.Optional(CONF_DISPLAY_NAME, default=""): cv.string,
            cv.Required(CONF_MICROPHONE): microphone.microphone_source_schema(
                min_bits_per_sample=16,
                max_bits_per_sample=16,
                min_channels=1,
                max_channels=1,
            ),
            cv.Required(CONF_SPEAKER): cv.use_id(speaker.Speaker),
            cv.Optional(CONF_MICRO_WAKE_WORD): cv.use_id(micro_wake_word.MicroWakeWord),
            cv.Optional(CONF_TELEMETRY_INTERVAL_MS, default=5000): cv.int_range(
                min=1000, max=60000
            ),
            cv.Optional(CONF_ON_WAKE_DETECTED): automation.validate_automation(
                {cv.GenerateID(CONF_TRIGGER_ID): cv.declare_id(WakeDetectedTrigger)}
            ),
            cv.Optional(CONF_ON_STATE_CHANGE): automation.validate_automation(
                {cv.GenerateID(CONF_TRIGGER_ID): cv.declare_id(StateChangeTrigger)}
            ),
            cv.Optional(CONF_ON_ALERT): automation.validate_automation(
                {cv.GenerateID(CONF_TRIGGER_ID): cv.declare_id(AlertTrigger)}
            ),
            cv.Optional(CONF_ON_VOLUME_COMMAND): automation.validate_automation(
                {cv.GenerateID(CONF_TRIGGER_ID): cv.declare_id(VolumeCommandTrigger)}
            ),
            cv.Optional(CONF_ON_TEST_AUDIO): automation.validate_automation(
                {cv.GenerateID(CONF_TRIGGER_ID): cv.declare_id(TestAudioTrigger)}
            ),
            cv.Optional(CONF_ON_IDENTIFY): automation.validate_automation(
                {cv.GenerateID(CONF_TRIGGER_ID): cv.declare_id(IdentifyTrigger)}
            ),
            cv.Optional(CONF_ON_WAKE_SENSITIVITY_COMMAND): automation.validate_automation(
                {
                    cv.GenerateID(CONF_TRIGGER_ID): cv.declare_id(
                        WakeSensitivityCommandTrigger
                    )
                }
            ),
        }
    ).extend(cv.COMPONENT_SCHEMA),
    socket.consume_sockets(1, "hermes_voice_bridge"),
)


async def to_code(config):
    var = cg.new_Pvariable(config[CONF_ID])
    await cg.register_component(var, config)

    esp32.add_idf_component(name="espressif/esp_websocket_client", ref="^1.4.0")

    cg.add(var.set_bridge_url(config[CONF_BRIDGE_URL]))
    cg.add(var.set_device_id(config[CONF_DEVICE_ID]))
    display_name = config[CONF_DISPLAY_NAME] or config[CONF_DEVICE_ID]
    cg.add(var.set_display_name(display_name))
    cg.add(var.set_telemetry_interval_ms(config[CONF_TELEMETRY_INTERVAL_MS]))

    mic_source = await microphone.microphone_source_to_code(config[CONF_MICROPHONE])
    cg.add(var.set_microphone_source(mic_source))

    spk = await cg.get_variable(config[CONF_SPEAKER])
    cg.add(var.set_speaker(spk))

    if CONF_MICRO_WAKE_WORD in config:
        mww = await cg.get_variable(config[CONF_MICRO_WAKE_WORD])
        cg.add(var.set_micro_wake_word(mww))

    for conf in config.get(CONF_ON_WAKE_DETECTED, []):
        trigger = cg.new_Pvariable(conf[CONF_TRIGGER_ID], var)
        await automation.build_automation(trigger, [(cg.std_string, "wake_word")], conf)

    for conf in config.get(CONF_ON_STATE_CHANGE, []):
        trigger = cg.new_Pvariable(conf[CONF_TRIGGER_ID], var)
        await automation.build_automation(trigger, [(cg.std_string, "state")], conf)

    for conf in config.get(CONF_ON_ALERT, []):
        trigger = cg.new_Pvariable(conf[CONF_TRIGGER_ID], var)
        await automation.build_automation(trigger, [(cg.std_string, "code")], conf)

    for conf in config.get(CONF_ON_VOLUME_COMMAND, []):
        trigger = cg.new_Pvariable(conf[CONF_TRIGGER_ID], var)
        await automation.build_automation(trigger, [(cg.int_, "volume")], conf)

    for conf in config.get(CONF_ON_TEST_AUDIO, []):
        trigger = cg.new_Pvariable(conf[CONF_TRIGGER_ID], var)
        await automation.build_automation(trigger, [], conf)

    for conf in config.get(CONF_ON_IDENTIFY, []):
        trigger = cg.new_Pvariable(conf[CONF_TRIGGER_ID], var)
        await automation.build_automation(trigger, [], conf)

    for conf in config.get(CONF_ON_WAKE_SENSITIVITY_COMMAND, []):
        trigger = cg.new_Pvariable(conf[CONF_TRIGGER_ID], var)
        await automation.build_automation(trigger, [(cg.float_, "sensitivity")], conf)
