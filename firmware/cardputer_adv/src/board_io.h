// What the firmware needs from the Cardputer Adv itself: the status screen and the local stop key (G0).
#pragma once

#include <stddef.h>
#include <stdint.h>

struct Status {
  const char* ip;         // "connecting", or the LAN address
  const char* session;    // "" while there is no link
  uint32_t epoch;
  bool armed;
  bool latched;
  const char* stop_reason;  // nullptr until the board has stopped once
  size_t held;
  size_t hid_pending;       // reports still waiting for the USB host, and those that were dropped
  bool usb_mounted;
  const char* last_log;    // display-only diagnostic from the network task
  char last_op[20];         // most recent confirmed USB report, or "-"
};

void board_begin();
bool stop_key_down();
void show_status(const Status& status);
