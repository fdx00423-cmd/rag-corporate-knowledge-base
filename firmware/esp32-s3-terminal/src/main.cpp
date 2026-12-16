// ESP32-S3 text terminal for the enterprise knowledge base.
//
// Flow: WiFi -> login -> pick a knowledge base -> type a question -> answer plus
// citations on the serial console. One HTTP round trip per question; the board
// never sees the streaming SSE protocol.
#include <Arduino.h>
#include <ArduinoJson.h>
#include <Preferences.h>
#include <WiFi.h>

#include "config.h"
#include "kb_client.h"

namespace {

constexpr uint32_t kWifiRetryMs = 5000;
constexpr size_t kMaxQuestionBytes = 2048;
constexpr int kMaxKbs = 8;

KbClient client;
Preferences preferences;

String kbIds[kMaxKbs];
String kbNames[kMaxKbs];
int kbCount = 0;
int selectedKb = -1;

String conversationId;
String input;
uint32_t lastWifiCheck = 0;

void printDivider() { Serial.println(F("------------------------------------------------------------")); }

void printHelp() {
  printDivider();
  Serial.println(F("命令:"));
  Serial.println(F("  /kbs          重新获取知识库列表"));
  Serial.println(F("  /kb <序号>     切换知识库"));
  Serial.println(F("  /new          开始新会话（清空上下文）"));
  Serial.println(F("  /help         显示本帮助"));
  Serial.println(F("直接输入问题并回车即可提问。"));
  printDivider();
}

// ---------------------------------------------------------------- WiFi / session

void connectWifi() {
  configTime(0, 0, "pool.ntp.org", "time.cloudflare.com");
  WiFi.mode(WIFI_STA);
  WiFi.setSleep(false);
  WiFi.setAutoReconnect(true);
  WiFi.begin(WIFI_SSID, WIFI_PASSWORD);
  Serial.print(F("WiFi 连接中"));
  for (int i = 0; i < 80 && WiFi.status() != WL_CONNECTED; i++) {
    delay(250);
    Serial.print('.');
  }
  Serial.println();
  if (WiFi.status() == WL_CONNECTED) {
    Serial.print(F("WiFi 已连接，IP: "));
    Serial.println(WiFi.localIP());
  } else {
    Serial.println(F("WiFi 连接失败，5 秒后重试"));
  }
}

void loadSession() {
  preferences.begin("kb-terminal", true);
  client.setToken(preferences.getString("token", ""));
  conversationId = preferences.getString("conversation", "");
  preferences.end();
}

void saveSession() {
  preferences.begin("kb-terminal", false);
  preferences.putString("token", client.token());
  preferences.putString("conversation", conversationId);
  preferences.end();
}

// ---------------------------------------------------------------- knowledge bases

bool loadKbs() {
  String raw;
  String error;
  if (!client.fetchKbs(raw, error)) {
    Serial.print(F("[错误] 获取知识库失败: "));
    Serial.println(error);
    return false;
  }

  JsonDocument document;
  if (deserializeJson(document, raw) != DeserializationError::Ok) {
    Serial.println(F("[错误] 知识库列表无法解析"));
    return false;
  }

  kbCount = 0;
  for (JsonObject item : document.as<JsonArray>()) {
    if (kbCount >= kMaxKbs) break;
    kbIds[kbCount] = item["id"].as<String>();
    kbNames[kbCount] = item["name"].as<String>();
    kbCount++;
  }
  if (kbCount == 0) {
    Serial.println(F("[错误] 该账号没有可访问的知识库"));
    return false;
  }
  return true;
}

void printKbs() {
  printDivider();
  Serial.println(F("可用知识库:"));
  for (int i = 0; i < kbCount; i++) {
    Serial.printf("  %d. %s%s\n", i + 1, kbNames[i].c_str(),
                  i == selectedKb ? "  <= 当前" : "");
  }
  printDivider();
}

void selectKb(int index) {
  if (index < 0 || index >= kbCount) {
    Serial.println(F("[错误] 序号超出范围，先用 /kbs 查看"));
    return;
  }
  selectedKb = index;
  conversationId = "";  // a conversation belongs to one knowledge base
  saveSession();
  Serial.print(F("已切换到知识库: "));
  Serial.println(kbNames[index]);
}

bool resolveKbFromConfig() {
  if (!loadKbs()) return false;
  if (!String(DEFAULT_KB_ID).isEmpty()) {
    for (int i = 0; i < kbCount; i++) {
      if (kbIds[i] == DEFAULT_KB_ID) {
        selectedKb = i;
        Serial.print(F("使用知识库: "));
        Serial.println(kbNames[i]);
        return true;
      }
    }
    Serial.println(F("[警告] DEFAULT_KB_ID 不在可访问列表中"));
  }
  if (kbCount == 1) {
    selectedKb = 0;
    Serial.print(F("使用唯一的可用知识库: "));
    Serial.println(kbNames[0]);
    return true;
  }
  printKbs();
  Serial.println(F("请用 /kb <序号> 选择知识库"));
  return false;
}

// ---------------------------------------------------------------- rendering

const char* confidenceLabel(const String& level) {
  if (level == "high") return "高";
  if (level == "medium") return "中";
  if (level == "low") return "低";
  return "-";
}

String citationStatusLabel(const String& status) {
  if (status == "verified") return "引用已核验";
  if (status == "withheld") return "资料不足，已保留意见";
  if (status == "no_evidence") return "库中未找到依据";
  if (status == "unavailable") return "依据已下线";
  return status;
}

void printResult(const AskResult& result) {
  printDivider();
  Serial.println(result.answer);
  if (result.truncated) Serial.println(F("（内容较长，已截断，完整答案见网页端）"));

  if (result.citationCount > 0) {
    Serial.println();
    Serial.println(F("来源:"));
    for (int i = 0; i < result.citationCount; i++) {
      Serial.printf("  [%d] %s / %s\n", i + 1, result.citations[i].filename.c_str(),
                    result.citations[i].location.c_str());
    }
  }

  Serial.println();
  Serial.printf("置信度: %s", confidenceLabel(result.confidenceLevel));
  if (result.confidenceScore >= 0) Serial.printf(" (%d)", result.confidenceScore);
  Serial.printf("  状态: %s  耗时: %d ms\n", citationStatusLabel(result.citationStatus).c_str(),
                result.elapsedMs);
  printDivider();
}

// ---------------------------------------------------------------- question

void ask(const String& question) {
  if (kbIds[selectedKb].isEmpty()) {
    Serial.println(F("[提示] 请先选择知识库"));
    return;
  }

  Serial.println(F("正在检索并生成答案，请稍候…"));
  AskResult result = client.ask(kbIds[selectedKb], question, conversationId);

  if (result.httpStatus == 401) {
    // Token expired or the account changed; log in once and retry.
    Serial.println(F("登录已失效，重新登录…"));
    client.clearToken();
    String error;
    if (!client.login(DEVICE_USERNAME, DEVICE_PASSWORD, error)) {
      Serial.print(F("[错误] 重新登录失败: "));
      Serial.println(error);
      return;
    }
    saveSession();
    result = client.ask(kbIds[selectedKb], question, conversationId);
  }

  if (!result.ok) {
    Serial.print(F("[错误] 提问失败: "));
    Serial.println(result.error);
    if (result.httpStatus == 404) {
      Serial.println(F("该知识库不存在或当前账号无权访问"));
    } else if (result.httpStatus == 422) {
      Serial.println(F("问题格式不合法（1-2000 字）"));
    }
    return;
  }

  if (KEEP_CONVERSATION && !result.conversationId.isEmpty()) {
    conversationId = result.conversationId;
    saveSession();
  }
  printResult(result);
}

// ---------------------------------------------------------------- serial input

void eraseLastCodePoint(String& buffer) {
  int length = buffer.length();
  if (length == 0) return;
  int index = length - 1;
  while (index > 0 && ((uint8_t)buffer[index] & 0xC0) == 0x80) index--;
  int bytes = length - index;
  buffer.remove(index);
  for (int i = 0; i < bytes; i++) Serial.print(F("\b \b"));
}

void handleLine(String line) {
  line.trim();
  if (line.isEmpty()) return;

  if (line == "/help") {
    printHelp();
    return;
  }
  if (line == "/kbs") {
    if (loadKbs()) printKbs();
    return;
  }
  if (line == "/new") {
    conversationId = "";
    saveSession();
    Serial.println(F("已开始新会话"));
    return;
  }
  if (line.startsWith("/kb ")) {
    selectKb(line.substring(4).toInt() - 1);
    return;
  }
  if (line.startsWith("/")) {
    Serial.println(F("未知命令，输入 /help 查看帮助"));
    return;
  }
  ask(line);
}

void pollSerial() {
  while (Serial.available()) {
    char c = (char)Serial.read();
    if (c == '\r') continue;
    if (c == '\n') {
      Serial.println();
      String line = input;
      input = "";
      handleLine(line);
      Serial.print(F("问题> "));
      continue;
    }
    if (c == 8 || c == 127) {
      eraseLastCodePoint(input);
      continue;
    }
    if (input.length() >= kMaxQuestionBytes) continue;
    input += c;
    Serial.write(c);  // echo the raw UTF-8 byte, the host terminal assembles it
  }
}

}  // namespace

void setup() {
  Serial.begin(115200);
  uint32_t waitStart = millis();
  while (!Serial && millis() - waitStart < 3000) delay(10);

  Serial.println();
  printDivider();
  Serial.println(F("企业知识库 · ESP32-S3 问答终端"));
  printDivider();

  connectWifi();
  loadSession();

  String error;
  if (!client.ensureLogin(DEVICE_USERNAME, DEVICE_PASSWORD, error)) {
    Serial.print(F("[错误] 登录失败: "));
    Serial.println(error);
    Serial.println(F("检查 DEVICE_USERNAME / DEVICE_PASSWORD 以及服务器地址"));
  } else {
    saveSession();
    resolveKbFromConfig();
  }

  Serial.println(F("输入 /help 查看命令"));
  Serial.print(F("问题> "));
}

void loop() {
  if (WiFi.status() != WL_CONNECTED) {
    uint32_t now = millis();
    if (now - lastWifiCheck > kWifiRetryMs) {
      lastWifiCheck = now;
      Serial.println(F("WiFi 已断开，正在重连…"));
      WiFi.reconnect();
    }
    delay(10);
    return;
  }
  pollSerial();
  delay(5);
}
