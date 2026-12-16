#include "kb_client.h"

#include <ArduinoJson.h>
#include <HTTPClient.h>
#include <WiFi.h>
#include <WiFiClientSecure.h>

#include "config.h"
#include "device_signature.h"

namespace {

// FastAPI returns {"detail": "..."} for HTTPException and
// {"detail": [{"msg": "..."}]} for request validation errors.
String httpError(const String& body, int status) {
  JsonDocument document;
  if (deserializeJson(document, body) == DeserializationError::Ok) {
    JsonVariant detail = document["detail"];
    if (detail.is<const char*>()) {
      String message = detail.as<const char*>();
      if (!message.isEmpty()) return message;
    }
    if (detail.is<JsonArray>() && detail.size() > 0) {
      String message = detail[0]["msg"].as<String>();
      if (!message.isEmpty()) return message;
    }
  }
  return String("HTTP ") + status;
}

bool beginsWithTls(const String& url) { return url.startsWith("https://"); }

}  // namespace

void KbClient::begin(const char* baseUrl) {
  base_ = baseUrl;
  base_.trim();
  while (base_.endsWith("/")) base_ = base_.substring(0, base_.length() - 1);
}

String KbClient::url(const String& path) const { return base_ + path; }

KbClient::RawResponse KbClient::postJson(const String& path, const String& body, bool authorized) {
  RawResponse response;
  WiFiClient plain;
  WiFiClientSecure secure;
  HTTPClient http;

  http.setTimeout(HTTP_TIMEOUT_MS);
  http.setConnectTimeout(10000);
  if (beginsWithTls(base_)) {
    if (!strlen(API_CA_CERT) || time(nullptr) < 1700000000) { response.error = "HTTPS CA or clock unavailable"; return response; }
    secure.setCACert(API_CA_CERT);
  }

  bool started = beginsWithTls(base_) ? http.begin(secure, url(path)) : http.begin(plain, url(path));
  if (!started) {
    response.error = "连接失败，检查 API_BASE_URL";
    return response;
  }
  http.addHeader("Content-Type", "application/json");
  http.addHeader("Accept", "application/json");
  if (authorized) http.addHeader("Authorization", String("Bearer ") + token_);
  if (path == "/api/device/ask" && !signDeviceRequest(http, DEVICE_ID, DEVICE_SIGNING_KEY, path, body)) {
    http.end(); response.error = "Device signing credential or clock unavailable"; return response;
  }

  response.status = http.POST(body);
  if (response.status > 0) {
    response.body = http.getString();
    response.transportOk = true;
  } else {
    response.error = http.errorToString(response.status);
  }
  http.end();
  return response;
}

KbClient::RawResponse KbClient::get(const String& path, bool authorized) {
  RawResponse response;
  WiFiClient plain;
  WiFiClientSecure secure;
  HTTPClient http;

  http.setTimeout(HTTP_TIMEOUT_MS);
  http.setConnectTimeout(10000);
  if (beginsWithTls(base_)) {
    if (!strlen(API_CA_CERT) || time(nullptr) < 1700000000) { response.error = "HTTPS CA or clock unavailable"; return response; }
    secure.setCACert(API_CA_CERT);
  }

  bool started = beginsWithTls(base_) ? http.begin(secure, url(path)) : http.begin(plain, url(path));
  if (!started) {
    response.error = "连接失败，检查 API_BASE_URL";
    return response;
  }
  http.addHeader("Accept", "application/json");
  if (authorized) http.addHeader("Authorization", String("Bearer ") + token_);

  response.status = http.GET();
  if (response.status > 0) {
    response.body = http.getString();
    response.transportOk = true;
  } else {
    response.error = http.errorToString(response.status);
  }
  http.end();
  return response;
}

bool KbClient::login(const char* username, const char* password, String& error) {
  JsonDocument request;
  request["username"] = username;
  request["password"] = password;
  String body;
  serializeJson(request, body);

  RawResponse response = postJson("/api/auth/login", body, false);
  if (!response.transportOk) {
    error = response.error;
    return false;
  }
  if (response.status != 200) {
    error = httpError(response.body, response.status);
    return false;
  }

  JsonDocument document;
  if (deserializeJson(document, response.body) != DeserializationError::Ok) {
    error = "登录响应不是合法 JSON";
    return false;
  }
  token_ = document["token"].as<String>();
  if (token_.isEmpty()) {
    error = "登录响应缺少 token";
    return false;
  }
  return true;
}

bool KbClient::ensureLogin(const char* username, const char* password, String& error) {
  if (!token_.isEmpty()) return true;
  return login(username, password, error);
}

bool KbClient::fetchKbs(String& rawJson, String& error) {
  RawResponse response = get("/api/kbs", true);
  if (!response.transportOk) {
    error = response.error;
    return false;
  }
  if (response.status != 200) {
    error = httpError(response.body, response.status);
    return false;
  }
  rawJson = response.body;
  return true;
}

AskResult KbClient::ask(const String& kbId, const String& question, const String& conversationId) {
  AskResult result;

  JsonDocument request;
  request["kb_id"] = kbId;
  request["question"] = question;
  if (!conversationId.isEmpty()) request["conversation_id"] = conversationId;
  String body;
  serializeJson(request, body);

  RawResponse response = postJson("/api/device/ask", body, true);
  result.httpStatus = response.status;
  if (!response.transportOk) {
    result.error = response.error;
    return result;
  }
  if (response.status != 200) {
    result.error = httpError(response.body, response.status);
    return result;
  }

  JsonDocument document;
  if (deserializeJson(document, response.body) != DeserializationError::Ok) {
    result.error = "回答响应不是合法 JSON";
    return result;
  }

  result.ok = true;
  result.answer = document["answer"].as<String>();
  result.conversationId = document["conversation_id"].as<String>();
  result.citationStatus = document["citation_status"].as<String>();
  result.confidenceLevel = document["confidence"]["level"].as<String>();
  result.confidenceScore = document["confidence"]["score"] | -1;
  result.truncated = document["truncated"] | false;
  result.elapsedMs = (int)(document["elapsed_ms"] | 0.0);

  JsonArray citations = document["citations"].as<JsonArray>();
  for (JsonObject item : citations) {
    if (result.citationCount >= 6) break;
    Citation& citation = result.citations[result.citationCount++];
    citation.number = item["number"] | 0;
    citation.filename = item["filename"].as<String>();
    citation.location = item["location"].as<String>();
  }
  return result;
}
