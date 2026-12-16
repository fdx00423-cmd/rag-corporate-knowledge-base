#pragma once

// Copy to environment.local.h. Use the computer's LAN address, reachable from the ESP32.
#define ENV_WIFI_SSID ""
#define ENV_WIFI_PASSWORD ""
#define ENV_SERVER "https://kb.example.test"
#define ENV_DEVICE_ID ""
#define ENV_DEVICE_KEY ""

// For HTTPS, supply the issuing CA PEM and ensure the board can reach NTP.
#define ENV_CA_CERT ""

// Yahboom ESP32-S3 KIT: onboard GXHT30 (SHT3x protocol), I2C address 0x44.
// 1 = AHT20/AHT21, 2 = SHT30/SHT31, 3 = SHT4x. 0 avoids probing unknown pins.
#define ENV_SENSOR_TYPE 2
#define ENV_I2C_SDA 2
#define ENV_I2C_SCL 1
#define ENV_SHT3X_ADDRESS 0x44
#define ENV_BUZZER_PIN -1
#define ENV_BUZZER_ACTIVE_HIGH 1
// 0 for a digital/on-off buzzer driver, or the frequency in Hz for a passive one.
#define ENV_BUZZER_HZ 0
#define ENV_MUTE_PIN -1
#define ENV_MUTE_ACTIVE_LOW 1
