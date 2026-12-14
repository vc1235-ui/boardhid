#pragma once

#include <string.h>

#include "board/board.h"

namespace adv {

constexpr size_t kWireSlots = 16, kWireBytes = 512, kHidSlots = 64;

// ---- output queues: filled under the board mutex, emptied by the task that owns the device ----

struct WireQueue {
  char lines[kWireSlots][kWireBytes];
  size_t length[kWireSlots];
  uint64_t after_hid[kWireSlots];
  size_t head = 0, count = 0;
  bool failed = false;

  void push(const char* line, uint64_t submitted) {
    size_t bytes = strlen(line);
    if (count == kWireSlots || bytes >= kWireBytes) {
      failed = true;  // losing a line invalidates the session
      return;
    }
    size_t slot = (head + count) % kWireSlots;
    after_hid[slot] = submitted;
    length[slot] = bytes + 1;
    memcpy(lines[slot], line, bytes);
    lines[slot][bytes] = '\n';
    count++;
  }

  size_t pop_ready(uint64_t confirmed, char* line) {
    if (failed || count == 0 || after_hid[head] > confirmed) return 0;
    size_t bytes = length[head];
    memcpy(line, lines[head], bytes);
    head = (head + 1) % kWireSlots;
    count--;
    return bytes;
  }
  void clear() {
    head = count = 0;
    failed = false;
  }
};

struct HidQueue {
  Report reports[kHidSlots];
  size_t head = 0, count = 0;
  uint64_t submitted = 0, confirmed = 0;
  bool failed = false;

  void push(const Report& report) {
    if (count == kHidSlots) {
      failed = true;
      return;
    }
    reports[(head + count) % kHidSlots] = report;
    count++;
    submitted++;
  }

  void clear() {
    head = count = 0;
    submitted = confirmed = 0;
    failed = false;
  }

  Report pop() {
    Report report = reports[head];
    head = (head + 1) % kHidSlots, count--;
    return report;
  }
};

}  // namespace adv
