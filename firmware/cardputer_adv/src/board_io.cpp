#include "board_io.h"

#include <M5Cardputer.h>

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

void show_status(const Status& s) {
  auto& display = M5Cardputer.Display;
  display.startWrite();
  display.fillScreen(TFT_BLACK);
  display.setCursor(0, 0);
  display.setTextColor(TFT_WHITE, TFT_BLACK);
  display.printf("Cardputer Adv  usb:%s\n", s.usb_mounted ? "host" : "none");
  display.printf("wifi %s\n", s.ip);
  display.printf("link %.12s%s\n", s.session, s.session[0] ? "" : "(none)");
  display.printf("epoch %lu  %s\n", static_cast<unsigned long>(s.epoch), s.armed ? "ARMED" : "DISARMED");
  if (s.latched) {
    display.setTextColor(TFT_RED, TFT_BLACK);
    display.printf("LATCHED: hold G0 2 s\nto clear the latch\n");
    display.setTextColor(TFT_WHITE, TFT_BLACK);
  }
  display.printf("held %u  out %u\n", static_cast<unsigned>(s.held), static_cast<unsigned>(s.hid_pending));
  display.printf("stop %s\n", s.stop_reason ? s.stop_reason : "-");
  display.printf("%.40s\n", s.last);
  display.endWrite();
}
