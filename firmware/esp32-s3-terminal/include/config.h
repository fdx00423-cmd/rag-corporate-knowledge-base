// Board configuration. Edit this file, then `pio run -t upload`.
#pragma once

// ---- WiFi ----
// The ESP32-S3 only talks 2.4 GHz. Keep the device on the same LAN as the
// FastAPI host; a guest/VLAN network will block the request.
#define WIFI_SSID "your-ssid"
#define WIFI_PASSWORD "your-password"

// ---- Backend ----
// Use the host's LAN IP, never 127.0.0.1. The server must listen on 0.0.0.0:
//   python -m uvicorn main:app --app-dir backend --host 0.0.0.0 --port 8000
#define API_BASE_URL "https://kb.example.test"
// HMAC credential issued by an administrator and bound to DEVICE_USERNAME's account.
#define DEVICE_ID ""
#define DEVICE_SIGNING_KEY ""
// Issuing CA PEM for HTTPS. HTTPS requests fail closed when this is empty.
#define API_CA_CERT ""

// ---- Device account ----
// Create a dedicated account (e.g. 管理员 → 用户管理). The account's department
// is what the terminal is allowed to read; the board cannot widen it.
#define DEVICE_USERNAME "device_terminal"
#define DEVICE_PASSWORD "change-me"

// ---- Knowledge base ----
// Empty means: print the accessible list on boot and ask which one to use.
// Set it to a specific kb id for a fixed kiosk.
#define DEFAULT_KB_ID ""

// Keep one conversation across questions and reboots so follow-up questions
// such as "那需要谁审批？" resolve against the previous turn.
#define KEEP_CONVERSATION true

// Multiple-choice answers to 2000 chars, generation can take a few seconds.
#define HTTP_TIMEOUT_MS 45000
