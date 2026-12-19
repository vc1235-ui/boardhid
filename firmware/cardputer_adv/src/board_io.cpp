#include "board_io.h"

#include <M5Cardputer.h>
#include <string.h>

void board_begin() {
  m5::M5Unified::config_t config;
  // The Adv's keyboard controller answers on I2C; when nothing answers, assume this board anyway. Without a
  // board type the library falls back to the original Cardputer.
  config.fallback_board = m5::board_t::board_M5CardputerADV;
  config.internal_mic = false;  // neither is used, and both take pins and power
  config.internal_spk = false;
  M5Cardputer.begin(config, false);  // no keyboard: nothing typed on the board itself may become HID output
  M5Cardputer.Display.setFont(&fonts::Font0);
  M5Cardputer.Display.setTextDatum(textdatum_t::top_left);
  M5Cardputer.Display.setTextColor(TFT_WHITE, TFT_BLACK);
}

bool stop_key_down() {
  M5Cardputer.update();  // only this task may call it
  return M5Cardputer.BtnA.isPressed();  // G0, read active-low
}

namespace {

void copy_display_line(char* out, size_t size, const char* source) {
  size_t i = 0;
  for (; i + 1 < size && source[i]; ++i) {
    const unsigned char c = source[i];
    out[i] = c < 32 || c > 126 ? ' ' : static_cast<char>(c);
  }
  out[i] = '\0';
}

}  // namespace

void show_status(const Status& s) {
  auto& display = M5Cardputer.Display;
  display.startWrite();
  display.fillScreen(TFT_BLACK);
  display.setTextSize(2);
  display.setTextWrap(false);
  display.setCursor(0, 0);
  display.setTextColor(s.latched ? TFT_RED : TFT_WHITE, TFT_BLACK);
  display.printf("%s USB:%s\n", s.latched ? "LATCHED" : s.armed ? "ARMED" : "DISARMED",
                 s.usb_mounted ? "host" : "none");
  display.setTextColor(TFT_WHITE, TFT_BLACK);
  display.printf("Op %.17s\n", s.last_op);
  display.printf("WiFi %.15s\n", s.ip);
  display.printf("Link %.14s\n", s.session[0] ? s.session : "-");
  display.printf("E%lu H%u Q%u\n", static_cast<unsigned long>(s.epoch),
                 static_cast<unsigned>(s.held), static_cast<unsigned>(s.hid_pending));
  // Six 16 px rows occupy y=0..95. Stop continuation is compact when
  // latched so neither it nor the log can share pixels with the G0 reminder.
  char reason[56];
  copy_display_line(reason, sizeof(reason), s.stop_reason ? s.stop_reason : "-");
  display.printf("Stop %.15s\n", reason);
  if (strlen(reason) > 15) {
    display.setTextSize(s.latched ? 1 : 2);
    display.setCursor(0, 96);
    display.printf(s.latched ? "%.40s" : "%.20s", reason + 15);
  }
  if (s.latched) {
    display.setTextSize(2);
    display.setTextColor(TFT_RED, TFT_BLACK);
    display.setCursor(0, 105);
    display.print("Hold G0 2s to reset");
  }
  char last[37];
  copy_display_line(last, sizeof(last), s.last_log);
  display.setTextColor(TFT_WHITE, TFT_BLACK);
  display.setTextSize(1);
  display.setCursor(0, 127);
  display.printf("Log %s", last);
  display.endWrite();
}
