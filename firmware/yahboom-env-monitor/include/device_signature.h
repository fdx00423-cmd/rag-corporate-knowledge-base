#pragma once
#include <Arduino.h>
#include <HTTPClient.h>
#include <esp_system.h>
#include <mbedtls/md.h>
#include <ctime>

inline String digestHex(const unsigned char* bytes, size_t length) {
  static const char hex[] = "0123456789abcdef";
  String result;
  result.reserve(length * 2);
  for (size_t i = 0; i < length; ++i) { result += hex[bytes[i] >> 4]; result += hex[bytes[i] & 15]; }
  return result;
}

// Exact UTF-8 wire bytes; no JSON reserialization after this function.
struct DeviceSignature {
  String timestamp;
  String nonce;
  String signature;
};

inline bool makeDeviceSignature(const char* id, const char* key, const String& path,
                                const String& body, DeviceSignature& result) {
  if (time(nullptr) < 1700000000 || strlen(id) != 32 || strlen(key) != 43) return false;
  unsigned char random[16], hash[32], signature[32];
  esp_fill_random(random, sizeof(random));
  String nonce = digestHex(random, sizeof(random));
  String timestamp = String(static_cast<unsigned long>(time(nullptr)));
  const auto* info = mbedtls_md_info_from_type(MBEDTLS_MD_SHA256);
  if (mbedtls_md(info, reinterpret_cast<const unsigned char*>(body.c_str()), body.length(), hash) != 0) return false;
  String canonical = "env-v1\nPOST\n" + path + "\n" + timestamp + "\n" + nonce + "\n" + digestHex(hash, 32);
  if (mbedtls_md_hmac(info, reinterpret_cast<const unsigned char*>(key), strlen(key),
                     reinterpret_cast<const unsigned char*>(canonical.c_str()), canonical.length(), signature) != 0) return false;
  result = {timestamp, nonce, digestHex(signature, 32)};
  return true;
}

inline bool signDeviceRequest(HTTPClient& http, const char* id, const char* key,
                              const String& path, const String& body) {
  DeviceSignature result;
  if (!makeDeviceSignature(id, key, path, body, result)) return false;
  http.addHeader("X-Device-Id", id);
  http.addHeader("X-Device-Timestamp", result.timestamp);
  http.addHeader("X-Device-Nonce", result.nonce);
  http.addHeader("X-Device-Signature", result.signature);
  return true;
}
