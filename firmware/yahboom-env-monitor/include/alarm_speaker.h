#pragma once

#include <Arduino.h>
#include <cmath>
#include <driver/i2s.h>
#include <es8311.h>
#include "monitor_display.h"

namespace AlarmSpeaker {
constexpr unsigned kRate = 16000;
constexpr unsigned kSamples = kRate / 10;
constexpr unsigned kRamp = kRate / 100;
constexpr unsigned kRepeatMs = 8000;
static bool ready;
static bool sounding;
static uint32_t lastTone;

inline bool begin() {
  // Leave the amplifier off until clocks, silence and the quiet DAC gain are set.
  if (!MonitorDisplay::writeControl(0x12, 0)) return false;
  i2s_config_t config{};
  config.mode = static_cast<i2s_mode_t>(I2S_MODE_MASTER | I2S_MODE_TX);
  config.sample_rate = kRate;
  config.bits_per_sample = I2S_BITS_PER_SAMPLE_16BIT;
  config.channel_format = I2S_CHANNEL_FMT_RIGHT_LEFT;
  config.communication_format = I2S_COMM_FORMAT_STAND_I2S;
  config.dma_buf_count = 4;
  config.dma_buf_len = 64;
  config.tx_desc_auto_clear = true;
  config.mclk_multiple = I2S_MCLK_MULTIPLE_256;
  if (i2s_driver_install(I2S_NUM_0, &config, 0, nullptr) != ESP_OK) return false;

  i2s_pin_config_t pins{};
  pins.mck_io_num = 15;
  pins.bck_io_num = 16;
  pins.ws_io_num = 18;
  pins.data_out_num = 8;
  pins.data_in_num = I2S_PIN_NO_CHANGE;
  es8311_clock_config_t clock{};
  clock.mclk_from_mclk_pin = true;
  clock.mclk_frequency = kRate * 256;
  clock.sample_frequency = kRate;
  auto codec = es8311_create(I2C_NUM_1, ES8311_ADDRESS_0);
  ready = codec && i2s_set_pin(I2S_NUM_0, &pins) == ESP_OK &&
          i2s_zero_dma_buffer(I2S_NUM_0) == ESP_OK &&
          es8311_init(codec, &clock, ES8311_RESOLUTION_16, ES8311_RESOLUTION_16) == ESP_OK &&
          es8311_voice_volume_set(codec, 65, nullptr) == ESP_OK &&
          es8311_voice_mute(codec, false) == ESP_OK && MonitorDisplay::writeControl(0x12, 1);
  if (codec) es8311_delete(codec);
  if (!ready) i2s_driver_uninstall(I2S_NUM_0);
  return ready;
}

inline bool play() {
  constexpr float kPhaseStep = 2.0f * PI * 760.0f / kRate;
  int16_t stereo[64 * 2];
  for (unsigned start = 0; start < kSamples; start += 64) {
    for (unsigned j = 0; j < 64; ++j) {
      const unsigned i = start + j;
      const float envelope = static_cast<float>(min(kRamp, min(i, kSamples - 1 - i))) / kRamp;
      stereo[j * 2] = stereo[j * 2 + 1] = static_cast<int16_t>(5000 * envelope * sinf(i * kPhaseStep));
    }
    size_t written = 0;
    if (i2s_write(I2S_NUM_0, stereo, sizeof(stereo), &written, pdMS_TO_TICKS(60)) != ESP_OK ||
        written != sizeof(stereo)) return false;
  }
  return true;
}

inline void update(bool active, uint32_t now) {
  if (ready && active && (!sounding || now - lastTone >= kRepeatMs)) {
    lastTone = now;
    Serial.println(play() ? "Alarm tone played" : "Alarm tone write failed");
  }
  sounding = active;
}
}  // namespace AlarmSpeaker
