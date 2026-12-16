#pragma once
#include <Adafruit_GFX.h>
#include <Fonts/FreeSansBold24pt7b.h>
#include <Wire.h>
#include <driver/spi_master.h>
#include <esp_lcd_panel_io.h>
#include <esp_lcd_panel_ops.h>
#include <esp_lcd_panel_vendor.h>
#include "display_labels.h"

namespace MonitorDisplay {
enum class State { Startup, Local, Normal, Alarm, Fault };
constexpr uint16_t kBackground = 0x0863, kText = 0xF7BE, kMuted = 0x9CD3;
static GFXcanvas16 lcd(320, 240);
static esp_lcd_panel_handle_t panel;
static esp_lcd_panel_io_handle_t io;
static SemaphoreHandle_t transferred;
static constexpr size_t kRows = 6;
static DMA_ATTR uint16_t stripe[320 * kRows];
static bool ready = false;
static State lastState = State::Startup;

inline bool writeControl(uint8_t address, uint8_t value) {
  for (unsigned attempt = 0; attempt < 3; ++attempt) {
    Wire1.beginTransmission(0x11);
    Wire1.write(address);
    Wire1.write(value);
    if (Wire1.endTransmission() == 0) {
      delay(2);
      Wire1.beginTransmission(0x11);
      Wire1.write(address);
      if (Wire1.endTransmission(false) == 0 &&
          Wire1.requestFrom(uint8_t(0x11), size_t(1)) == 1 && Wire1.read() == value) return true;
    }
    delay(8);
  }
  Serial.printf("LCD: control 0x%02X did not confirm %u\n", address, value);
  return false;
}

inline void label(int x, int y, const Labels::Label& item, uint16_t color) {
  lcd.drawBitmap(x, y, item.pixels, item.width, item.height, color);
}

inline void status(State state) {
  lastState = state;
  const Labels::Label* caption = &Labels::kLocal;
  uint16_t color = 0x3450;
  if (state == State::Normal) { caption = &Labels::kNormal; color = 0x046D; }
  if (state == State::Alarm) { caption = &Labels::kAlarm; color = 0xA923; }
  if (state == State::Fault) { caption = &Labels::kFault; color = 0x82C0; }
  if (state == State::Startup) caption = &Labels::kStartup;
  lcd.fillRect(0, 192, 320, 48, color);
  label(18, 207, *caption, 0xFFFF);
}

static bool IRAM_ATTR transferDone(esp_lcd_panel_io_handle_t, esp_lcd_panel_io_event_data_t*, void*) {
  BaseType_t wake = pdFALSE;
  xSemaphoreGiveFromISR(transferred, &wake);
  return wake == pdTRUE;
}

inline bool flushFrame() {
  for (size_t y = 0; y < 240; y += kRows) {
    const uint16_t* src = lcd.getBuffer() + y * 320;
    for (size_t i = 0; i < 320 * kRows; ++i) stripe[i] = __builtin_bswap16(src[i]);
    if (esp_lcd_panel_draw_bitmap(panel, 0, y, 320, y + kRows, stripe) != ESP_OK ||
        xSemaphoreTake(transferred, pdMS_TO_TICKS(250)) != pdTRUE) {
      Serial.println("LCD: incomplete pixel transfer");
      return false;
    }
  }
  return true;
}

inline bool initPanel() {
  spi_bus_config_t bus{};
  bus.sclk_io_num = 13;
  bus.mosi_io_num = 14;
  bus.miso_io_num = bus.quadwp_io_num = bus.quadhd_io_num = -1;
  bus.data4_io_num = bus.data5_io_num = bus.data6_io_num = bus.data7_io_num = -1;
  bus.max_transfer_sz = sizeof(stripe);
  if (spi_bus_initialize(SPI2_HOST, &bus, SPI_DMA_CH_AUTO) != ESP_OK) return false;
  esp_lcd_panel_io_spi_config_t spi{};
  spi.cs_gpio_num = -1;
  spi.dc_gpio_num = 21;
  spi.spi_mode = 3;
  spi.pclk_hz = 60000000;
  spi.trans_queue_depth = 2;
  spi.lcd_cmd_bits = spi.lcd_param_bits = 8;
  spi.on_color_trans_done = transferDone;
  transferred = xSemaphoreCreateBinary();
  if (!transferred || esp_lcd_new_panel_io_spi((esp_lcd_spi_bus_handle_t)SPI2_HOST, &spi, &io) != ESP_OK) return false;
  esp_lcd_panel_dev_config_t config{};
  config.reset_gpio_num = -1;
  config.color_space = ESP_LCD_COLOR_SPACE_RGB;
  config.bits_per_pixel = 16;
  return esp_lcd_new_panel_st7789(io, &config, &panel) == ESP_OK &&
         esp_lcd_panel_init(panel) == ESP_OK;
}

inline void begin() {
  if (!lcd.getBuffer() || !Wire1.begin(47, 45, 100000)) {
    Serial.println("LCD: framebuffer or control bus unavailable");
    return;
  }
  // Match the board's factory sequence, including CS edges on a warm reboot.
  if (!writeControl(0x10, 1) || !writeControl(0x18, 1)) return;
  delay(20);
  if (!writeControl(0x18, 0) || !writeControl(0x11, 1)) return;
  delay(20);
  if (!writeControl(0x11, 0)) return;
  delay(20);
  if (!writeControl(0x11, 1)) return;
  delay(120);
  if (!initPanel()) { Serial.println("LCD: native SPI setup failed"); return; }
  // The onboard glass uses this porch, voltage and gamma configuration.
  static const struct { uint8_t command, length, data[14]; } setup[] = {
    {0xB2,5,{0x0C,0x0C,0x00,0x33,0x33}}, {0xB7,1,{0x35}}, {0xBB,1,{0x29}},
    {0xC2,1,{0x01}}, {0xC3,1,{0x19}}, {0xC4,1,{0x20}}, {0xC5,1,{0x1A}},
    {0xC6,1,{0x1F}}, {0xD0,2,{0xA4,0xA1}},
    {0xE0,14,{0xD0,0x08,0x0E,0x09,0x09,0x05,0x31,0x33,0x48,0x17,0x14,0x15,0x31,0x34}},
    {0xE1,14,{0xD0,0x08,0x0E,0x09,0x09,0x15,0x31,0x33,0x48,0x17,0x14,0x15,0x31,0x34}},
  };
  for (const auto& reg : setup) {
    if (esp_lcd_panel_io_tx_param(io, reg.command, reg.data, reg.length) != ESP_OK) return;
  }
  if (esp_lcd_panel_swap_xy(panel, true) != ESP_OK || esp_lcd_panel_mirror(panel, true, false) != ESP_OK ||
      esp_lcd_panel_invert_color(panel, true) != ESP_OK || esp_lcd_panel_disp_on_off(panel, true) != ESP_OK) return;
  lcd.fillScreen(kBackground);
  label(18, 12, Labels::kTitle, kText);
  lcd.drawFastHLine(18, 46, 284, kMuted);
  label(18, 73, Labels::kTemperature, kMuted);
  label(18, 143, Labels::kHumidity, kMuted);
  lcd.setTextSize(2);
  lcd.setTextColor(kMuted);
  lcd.drawCircle(255, 75, 3, kMuted);
  lcd.setCursor(263, 76);
  lcd.print("C");
  lcd.setCursor(256, 145);
  lcd.print("%");
  lcd.setFont(&FreeSansBold24pt7b);
  lcd.setTextSize(1);
  lcd.setTextColor(kText);
  lcd.setTextWrap(false);
  status(State::Startup);
  ready = flushFrame() && writeControl(0x10, 0);
  if (ready) Serial.println("LCD: first full frame transferred by SPI2 DMA, backlight enabled");
}

inline void number(int y, float value, bool valid) {
  lcd.fillRect(96, y, 142, 48, kBackground);
  lcd.setCursor(97, y + 38);
  if (valid) lcd.print(value, 1);
  else lcd.print("--");
}

inline void update(float temperature, float humidity, State state) {
  if (!ready) return;
  number(61, temperature, state != State::Fault);
  number(131, humidity, state != State::Fault);
  if (state != lastState) status(state);
  ready = flushFrame();
}
}  // namespace MonitorDisplay
