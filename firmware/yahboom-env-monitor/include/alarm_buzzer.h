#pragma once

#include <Arduino.h>
#include "monitor_display.h"

namespace AlarmBuzzer {
// STC8H companion on the display I2C bus controls the onboard buzzer.
constexpr uint8_t kRegister = 0x17;
constexpr uint32_t kPulseMs = 100;
constexpr uint32_t kRepeatMs = 8000;
static bool ready;
static bool alarmWasActive;
static bool needsOff;
static uint32_t lastPulse;
static uint32_t lastOffAttempt;

inline bool silence() {
  needsOff = !MonitorDisplay::writeControl(kRegister, 0);
  return !needsOff;
}

inline bool begin() {
  ready = silence();
  return ready;
}

inline void update(bool active, uint32_t now) {
  if (needsOff && now - lastOffAttempt >= 250) {
    lastOffAttempt = now;
    silence();
  }
  if (ready && !needsOff && active && (!alarmWasActive || now - lastPulse >= kRepeatMs)) {
    lastPulse = now;
    const bool started = MonitorDisplay::writeControl(kRegister, 1);
    if (started) delay(kPulseMs);
    const bool stopped = silence();
    Serial.println(started && stopped ? "Buzzer pulse confirmed" : "Buzzer control failed");
  }
  alarmWasActive = active;
}
}  // namespace AlarmBuzzer
