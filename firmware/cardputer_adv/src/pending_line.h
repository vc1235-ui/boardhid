#pragma once

#include <stddef.h>
#include <stdint.h>

namespace adv {

// One JSON line owns the TLS write until it completes or the link is closed.
template <size_t Capacity>
struct PendingLine {
  enum class State { Idle, Pending, Sent, TimedOut, Failed };
  char bytes[Capacity];
  size_t length = 0, offset = 0;
  uint32_t started_ms = 0;

  bool active() const { return length != 0; }
  void clear() { length = offset = 0; }
  void start(size_t size, uint32_t now_ms) {
    length = size;
    offset = 0;
    started_ms = now_ms;
  }

  // Contract: >0 bytes consumed, 0 try again with identical arguments, <0 fatal.
  template <typename WriteOnce>
  State step(uint32_t now_ms, uint32_t budget_ms, WriteOnce write_once) {
    if (!active()) return State::Idle;
    if (uint32_t(now_ms - started_ms) >= budget_ms) return State::TimedOut;
    int written = write_once(bytes + offset, length - offset);
    if (written < 0 || size_t(written) > length - offset) return State::Failed;
    offset += size_t(written);
    if (offset != length) return State::Pending;
    clear();
    return State::Sent;
  }
};

}  // namespace adv
