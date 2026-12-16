#include <Arduino.h>
#include <ArduinoJson.h>
#include <HTTPClient.h>
#include <WiFi.h>
#include <WiFiClientSecure.h>
#include <Wire.h>
#include <cmath>
#include <cstring>
#include <ctime>
#include <sys/time.h>
#include "device_signature.h"
#include "monitor_display.h"
#include "alarm_buzzer.h"

#if __has_include("environment.local.h")
#include "environment.local.h"
#else
#include "config.example.h"
#endif

#if ENV_SENSOR_TYPE == 1
#include <Adafruit_AHTX0.h>
#elif ENV_SENSOR_TYPE == 2
#include <Adafruit_SHT31.h>
#elif ENV_SENSOR_TYPE == 3
#include <Adafruit_SHT4x.h>
#endif

namespace {
constexpr bool kSensorConfigured = ENV_SENSOR_TYPE != 0 && ENV_I2C_SDA >= 0 && ENV_I2C_SCL >= 0;
constexpr uint32_t kReconnectMs = 5000;
constexpr uint32_t kTimeoutMs = 2200;
constexpr uint32_t kAlarmFreshMs = 15000;
constexpr uint32_t kDebounceMs = 35;
constexpr int kBuzzerChannel = 0;
uint32_t lastConnect = 0;
uint32_t nextReading = 0;
uint32_t lastReport = 0;
uint32_t keyChanged = 0;
uint32_t sampleMs = 2000;
// USB sampling leaves a small margin for network jitter at a 3-second hold.
constexpr uint32_t kUsbSampleMs = 3150;
float lastTemperature = 0, lastHumidity = 0;
bool haveReading = false;
bool sensorReady = false;
bool pressed = false;
bool stablePressed = false;
bool buzzerOn = false;
bool reported = false;
bool usbViewReceived = false;
bool usbViewAlarm = false;
bool usbMuted = false;
uint32_t usbViewAt = 0;
bool unmutedAlarm = false;
bool uploadConfigured = false;
bool useTls = false;
String alarmIds;
String mutedIds;
String endpoint;

#if ENV_SENSOR_TYPE == 1
Adafruit_AHTX0 sensor;
#elif ENV_SENSOR_TYPE == 2
Adafruit_SHT31 sensor;
#elif ENV_SENSOR_TYPE == 3
Adafruit_SHT4x sensor;
#endif

bool initSensor() {
#if ENV_SENSOR_TYPE != 0
  if (ENV_I2C_SDA < 0 || ENV_I2C_SCL < 0 || !Wire.begin(ENV_I2C_SDA, ENV_I2C_SCL)) return false;
#if ENV_SENSOR_TYPE == 2
  return sensor.begin(ENV_SHT3X_ADDRESS);
#else
  return sensor.begin();
#endif
#else
  return false;
#endif
}

bool readSensor(float& temperature, float& humidity) {
#if ENV_SENSOR_TYPE == 1 || ENV_SENSOR_TYPE == 3
  sensors_event_t hum, temp;
  if (!sensor.getEvent(&hum, &temp)) return false;
  temperature = temp.temperature;
  humidity = hum.relative_humidity;
#elif ENV_SENSOR_TYPE == 2
  if (!sensor.readBoth(&temperature, &humidity)) return false;
#else
  return false;
#endif
  return std::isfinite(temperature) && std::isfinite(humidity) &&
         temperature >= -40 && temperature <= 85 && humidity >= 0 && humidity <= 100;
}

void setBuzzer(bool on) {
  if (on == buzzerOn || ENV_BUZZER_PIN < 0) return;
  buzzerOn = on;
#if ENV_BUZZER_HZ > 0
  ledcWriteTone(kBuzzerChannel, on ? ENV_BUZZER_HZ : 0);
#else
  digitalWrite(ENV_BUZZER_PIN, on == static_cast<bool>(ENV_BUZZER_ACTIVE_HIGH) ? HIGH : LOW);
#endif
}

void updateIndicators(uint32_t now, bool redrawReading = false) {
  if (ENV_MUTE_PIN >= 0) {
    const bool current = digitalRead(ENV_MUTE_PIN) == (ENV_MUTE_ACTIVE_LOW ? LOW : HIGH);
    if (current != pressed) {
      pressed = current;
      keyChanged = now;
    }
    if (pressed != stablePressed && now - keyChanged >= kDebounceMs) {
      stablePressed = pressed;
      if (pressed) {
        usbMuted = usbViewAlarm;
        mutedIds = alarmIds;
        unmutedAlarm = false;
      }
    }
  }
  const bool usbFresh = usbViewReceived && now - usbViewAt < kAlarmFreshMs;
  if (!usbFresh) usbMuted = false;
  const bool fresh = uploadConfigured ? (reported && now - lastReport < kAlarmFreshMs) : usbFresh;
  const bool alarm = fresh && (uploadConfigured ? !alarmIds.isEmpty() : usbViewAlarm);
  if (haveReading) {
    const auto state = !fresh ? MonitorDisplay::State::Local :
                       alarm ? MonitorDisplay::State::Alarm : MonitorDisplay::State::Normal;
    if (redrawReading || state != MonitorDisplay::lastState)
      MonitorDisplay::update(lastTemperature, lastHumidity, state);
  }
  const bool active = alarm && (uploadConfigured ? unmutedAlarm : !usbMuted);
  AlarmBuzzer::update(active, now);
  setBuzzer(active && now % 1000 < 220);
}

// The USB gateway supplies wall time. Signing is limited to samples read by this board.
void pollUsbGateway() {
  static char line[24];
  static size_t used = 0;
  while (Serial.available()) {
    const char c = Serial.read();
    if (c != '\n') {
      if (used < sizeof(line)) line[used++] = c;
      continue;
    }
    const bool viewNormal = used == 7 && memcmp(line, "VIEW OK", 7) == 0;
    const bool viewAlarm = used == 10 && memcmp(line, "VIEW ALARM", 10) == 0;
    if (viewNormal || viewAlarm) {
      if (viewNormal || millis() - usbViewAt >= kAlarmFreshMs) usbMuted = false;
      usbViewReceived = true;
      usbViewAlarm = viewAlarm;
      usbViewAt = millis();
    } else if (used == 15 && memcmp(line, "TIME ", 5) == 0) {
      line[used] = 0;
      char* end = nullptr;
      const long long seconds = strtoll(line + 5, &end, 10);
      if (*end == 0 && seconds >= 1700000000 && seconds <= 2147483647) {
        timeval clock = {static_cast<time_t>(seconds), 0};
        settimeofday(&clock, nullptr);
      }
    }
    used = 0;
  }
}

void signUsbSample(JsonDocument& sample) {
  String body;
  serializeJson(sample, body);
  DeviceSignature signature;
  if (!makeDeviceSignature(ENV_DEVICE_ID, ENV_DEVICE_KEY,
                           "/api/environment/devices/" ENV_DEVICE_ID "/telemetry", body, signature)) return;
  sample["body"] = body;
  sample["device_id"] = ENV_DEVICE_ID;
  sample["timestamp"] = signature.timestamp;
  sample["nonce"] = signature.nonce;
  sample["signature"] = signature.signature;
}

// A bounded HTTP request keeps the button responsive between uploads.
bool upload(float temperature, float humidity) {
  WiFiClient wifi;
  WiFiClientSecure tls;
  if (useTls) {
    if (time(nullptr) < 1700000000) {
      Serial.println("Waiting for clock sync for HTTPS");
      return false;
    }
    tls.setCACert(ENV_CA_CERT);
    tls.setHandshakeTimeout(2);
  }
  HTTPClient http;
  http.setConnectTimeout(kTimeoutMs);
  http.setTimeout(kTimeoutMs);
  WiFiClient& transport = useTls ? static_cast<WiFiClient&>(tls) : wifi;
  if (!http.begin(transport, endpoint)) return false;
  http.addHeader("Content-Type", "application/json");
  JsonDocument request;
  request["temperature"] = temperature;
  request["humidity"] = humidity;
  String body;
  serializeJson(request, body);
  const String path = "/api/environment/devices/" ENV_DEVICE_ID "/telemetry";
  if (!signDeviceRequest(http, ENV_DEVICE_ID, ENV_DEVICE_KEY, path, body)) {
    http.end(); Serial.println("Signing credential or clock unavailable"); return false;
  }
  const int status = http.POST(body);
  if (status != 200) {
    http.end();
    Serial.printf("Upload failed (%d)\n", status);
    return false;
  }
  JsonDocument result;
  const auto error = deserializeJson(result, http.getString());
  http.end();
  if (error || !result["alarm_ids"].is<JsonArray>()) return false;
  alarmIds = "";
  unmutedAlarm = false;
  for (const char* id : result["alarm_ids"].as<JsonArray>()) {
    if (id == nullptr || strlen(id) != 32) continue;
    alarmIds += id;
    if (mutedIds.indexOf(id) < 0) unmutedAlarm = true;
  }
  if (alarmIds.isEmpty()) mutedIds = "";
  const unsigned seconds = result["sample_interval_seconds"] | 2;
  if (seconds >= 2 && seconds <= 5) {
    sampleMs = seconds * 1000;
  }
  lastReport = millis();
  reported = true;
  return true;
}
}  // namespace

void setup() {
  Serial.begin(115200);
  MonitorDisplay::begin();
  if (ENV_BUZZER_PIN < 0) {
    Serial.println(AlarmBuzzer::begin() ? "Alarm buzzer ready" : "Alarm buzzer unavailable");
  }
  endpoint = ENV_SERVER;
  useTls = endpoint.startsWith("https://");
  uploadConfigured = strlen(ENV_WIFI_SSID) && strlen(ENV_DEVICE_ID) == 32 && strlen(ENV_DEVICE_KEY) == 43 &&
               (useTls ? strlen(ENV_CA_CERT) > 0 : endpoint.startsWith("http://"));
  if (!kSensorConfigured) {
    Serial.println("Sensor profile missing: set ENV_SENSOR_TYPE, ENV_I2C_SDA and ENV_I2C_SCL");
    return;
  }
  while (endpoint.endsWith("/")) endpoint.remove(endpoint.length() - 1);
  endpoint += "/api/environment/devices/" ENV_DEVICE_ID "/telemetry";
  if (ENV_BUZZER_PIN >= 0) {
#if ENV_BUZZER_HZ > 0
    ledcSetup(kBuzzerChannel, ENV_BUZZER_HZ, 8);
    ledcAttachPin(ENV_BUZZER_PIN, kBuzzerChannel);
    ledcWriteTone(kBuzzerChannel, 0);
#else
    pinMode(ENV_BUZZER_PIN, OUTPUT);
    digitalWrite(ENV_BUZZER_PIN, ENV_BUZZER_ACTIVE_HIGH ? LOW : HIGH);
#endif
  }
  if (ENV_MUTE_PIN >= 0) pinMode(ENV_MUTE_PIN, ENV_MUTE_ACTIVE_LOW ? INPUT_PULLUP : INPUT_PULLDOWN);
  if (!uploadConfigured) {
    Serial.println("Serial acquisition active (115200 baud)");
    return;
  }
  WiFi.mode(WIFI_STA);
  WiFi.setAutoReconnect(true);
  WiFi.begin(ENV_WIFI_SSID, ENV_WIFI_PASSWORD);
  configTime(0, 0, "pool.ntp.org", "time.cloudflare.com");
}

void loop() {
  if (!kSensorConfigured) {
    delay(500);
    return;
  }
  if (!uploadConfigured) pollUsbGateway();
  const uint32_t now = millis();
  updateIndicators(now);
  if (uploadConfigured && WiFi.status() != WL_CONNECTED && now - lastConnect >= kReconnectMs) {
    lastConnect = now;
    WiFi.reconnect();
  }
  if (static_cast<int32_t>(now - nextReading) >= 0) {
    nextReading = now + (uploadConfigured ? sampleMs : kUsbSampleMs);
    if (!sensorReady) sensorReady = initSensor();
    float temp = 0, hum = 0;
    if (!sensorReady || !readSensor(temp, hum)) {
      sensorReady = false;
      haveReading = false;
      MonitorDisplay::update(0, 0, MonitorDisplay::State::Fault);
      Serial.println("Sensor reading failed; check the board sensor and I2C pins");
    } else {
      haveReading = true;
      lastTemperature = temp;
      lastHumidity = hum;
      JsonDocument sample;
      sample["temperature"] = temp;
      sample["humidity"] = hum;
      if (uploadConfigured) {
        const bool sent = WiFi.status() == WL_CONNECTED && upload(temp, hum);
        sample["status"] = sent ? (alarmIds.isEmpty() ? "OK" : "ALARM") : "OFFLINE";
      }
      if (!uploadConfigured) signUsbSample(sample);
      updateIndicators(millis(), true);
      serializeJson(sample, Serial);
      Serial.println();
    }
  }
  delay(10);
}
