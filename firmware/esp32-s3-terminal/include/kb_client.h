// Minimal HTTP client for /api/auth/login and /api/device/ask.
#pragma once

#include <Arduino.h>

struct Citation {
  int number = 0;
  String filename;
  String location;
};

struct AskResult {
  bool ok = false;
  int httpStatus = 0;
  String error;  // shown to the user, already human readable
  String conversationId;
  String answer;
  String citationStatus;
  String confidenceLevel;
  int confidenceScore = -1;
  bool truncated = false;
  int elapsedMs = 0;
  Citation citations[6];
  int citationCount = 0;
};

class KbClient {
 public:
  void begin(const char* baseUrl);

  // Logs in and stores the JWT. Returns false and fills `error` on failure.
  bool login(const char* username, const char* password, String& error);

  // Reuses the current token; logs in only when there is none.
  bool ensureLogin(const char* username, const char* password, String& error);

  // GET /api/kbs, raw JSON for the caller to print or parse.
  bool fetchKbs(String& rawJson, String& error);

  // POST /api/device/ask. Never throws; check AskResult::ok.
  AskResult ask(const String& kbId, const String& question, const String& conversationId);

  const String& token() const { return token_; }
  void setToken(const String& token) { token_ = token; }
  void clearToken() { token_ = ""; }

 private:
  struct RawResponse {
    bool transportOk = false;
    int status = 0;
    String body;
    String error;
  };

  RawResponse postJson(const String& path, const String& body, bool authorized);
  RawResponse get(const String& path, bool authorized);
  String url(const String& path) const;

  String base_;
  String token_;
};
