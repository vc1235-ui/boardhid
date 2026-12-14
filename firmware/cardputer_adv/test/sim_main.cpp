// Scripted simulator for the protocol core. Reads one JSON line per operation from stdin and prints what the
// board did, in the shape host/core/hid.py reports. tests/test_firmware_core.py runs both on one script and
// requires the same output, so this file only reports and decides nothing.
#include <stdio.h>
#include <assert.h>

#include <algorithm>
#include <iostream>
#include <string>
#include <vector>

#include "../src/board/board.h"
#include "../src/output_queues.h"

using namespace adv;

namespace {

Board* g_board = nullptr;

const char* name(Decision decision) {
  switch (decision) {
    case Decision::Arm: return "arm";
    case Decision::Renew: return "renew";
    case Decision::Admit: return "admit";
    case Decision::Replay: return "replay";
    case Decision::Reject: return "reject";
    case Decision::Stop: return "stop";
  }
  return "?";
}

const char* name(ReportKind kind) {
  switch (kind) {
    case ReportKind::KeyDown: return "key_down";
    case ReportKind::KeyUp: return "key_up";
    case ReportKind::MouseDown: return "mouse_down";
    case ReportKind::MouseUp: return "mouse_up";
    case ReportKind::MouseMove: return "mouse_move";
    case ReportKind::MouseWheel: return "mouse_wheel";
  }
  return "?";
}

struct Sink : BoardSink {
  std::vector<std::string> events;

  void wire(const char* line) override {
    events.push_back(std::string("{\"at_ms\":") + std::to_string(g_board->event_at_ms()) + ",\"message\":" + line + "}");
  }

  void output(const Report& r) override {
    JsonDocument doc;
    doc["at_ms"] = r.at_ms;
    doc["type"] = name(r.kind);
    doc["seq"] = r.seq;
    if (r.target[0]) doc["target"] = r.target;
    if (r.kind == ReportKind::MouseMove) doc["dx"] = r.dx, doc["dy"] = r.dy;
    if (r.kind == ReportKind::MouseWheel) doc["steps"] = r.steps;
    if (r.kind == ReportKind::KeyUp || r.kind == ReportKind::MouseUp) doc["forced"] = r.forced;
    char text[256];
    serializeJson(doc, text, sizeof(text));
    events.push_back(std::string("{\"at_ms\":") + std::to_string(r.at_ms) + ",\"report\":" + text + "}");
  }

  std::string take() {  // the events since the last take(), as a JSON array
    std::string out = "[";
    for (size_t i = 0; i < events.size(); i++) out += (i ? "," : "") + events[i];
    events.clear();
    return out + "]";
  }
};

std::string quoted_or_null(const char* text) {
  return text ? std::string("\"") + text + "\"" : "null";
}

std::string state(Board& board) {
  std::vector<std::string> held;
  for (size_t i = 0; i < board.held_count(); i++) held.push_back(board.held(i).target);
  std::sort(held.begin(), held.end());
  std::string out = std::string("{\"armed\":") + (board.armed() ? "true" : "false");
  out += ",\"latched\":" + std::string(board.latched() ? "true" : "false");
  out += ",\"session\":" + quoted_or_null(board.session());
  out += ",\"epoch\":" + std::to_string(board.epoch());
  out += ",\"expected_seq\":" + std::to_string(board.expected_seq());
  out += ",\"tap_count\":" + std::to_string(board.tap_count());
  out += ",\"click_count\":" + std::to_string(board.click_count());
  out += ",\"last_ack_phase\":" + quoted_or_null(board.last_ack_phase());
  if (board.stop_reason()) {
    out += ",\"stop_reason\":" + quoted_or_null(board.stop_reason());
  } else {
    char text[512];
    serializeJson(board.stop_reason_json(), text, sizeof(text));  // null when the board has not stopped
    out += std::string(",\"stop_reason\":") + text;
  }
  out += ",\"held\":[";
  for (size_t i = 0; i < held.size(); i++) out += (i ? ",\"" : "\"") + held[i] + "\"";
  out += "],\"tickets\":{";
  for (size_t i = 0; i < board.ticket_count(); i++)
    out += (i ? "," : "") + std::string("\"") + std::to_string(board.ticket(i).number) + "\":" +
           std::to_string(board.ticket(i).issued_ms);
  out += "},\"last_renewed_ticket\":" + (board.has_renewed() ? std::to_string(board.last_renewed_ticket()) : "null");
  uint32_t deadline;
  out += ",\"next_deadline_ms\":" + (board.next_deadline_ms(deadline) ? std::to_string(deadline) : "null");
  out += ",\"timer_count\":" + std::to_string(board.timer_count());
  out += ",\"dropped_lines\":" + std::to_string(board.dropped_lines());
  return out + "}";
}

std::string step_text(const Step& step, const std::string& events) {
  char reason[512];
  if (step.reason) {
    snprintf(reason, sizeof(reason), "\"%s\"", step.reason);
  } else {
    serializeJson(step.reason_json, reason, sizeof(reason));  // "null" when the step carries no reason
  }
  std::string out = std::string("{\"decision\":\"") + name(step.decision) + "\",\"reason\":" + reason;
  out += ",\"seq\":" + (step.has_seq ? std::to_string(step.seq) : "null");
  out += ",\"ack_phase\":" + quoted_or_null(step.ack_phase);
  return out + ",\"events\":" + events + "}";
}

std::vector<uint8_t> unbase64(const char* text) {
  std::vector<uint8_t> out;
  int bits = 0, acc = 0;
  for (; text && *text; text++) {
    int value = *text >= 'A' && *text <= 'Z'   ? *text - 'A'
                : *text >= 'a' && *text <= 'z' ? *text - 'a' + 26
                : *text >= '0' && *text <= '9' ? *text - '0' + 52
                : *text == '+'                 ? 62
                : *text == '/'                 ? 63
                                              : -1;
    if (value < 0) break;  // '=' padding
    acc = (acc << 6) | value, bits += 6;
    if (bits >= 8) bits -= 8, out.push_back(static_cast<uint8_t>((acc >> bits) & 0xFF));
  }
  return out;
}

}  // namespace

void check_output_queues() {
  WireQueue wire;
  HidQueue hid;
  char line[kWireBytes];
  // The buffer leaves room for a newline even at its maximum payload length.
  std::string hello(kWireBytes - 1, 'x');
  wire.push(hello.c_str(), hid.submitted);
  assert(wire.pop_ready(hid.confirmed, line) == kWireBytes);
  assert(std::string(line, kWireBytes) == hello + "\n");

  hid.push(Report{});
  wire.push("done", hid.submitted);
  assert(wire.pop_ready(hid.confirmed, line) == 0);
  hid.pop();  // scheduling the output is not confirmation
  assert(wire.pop_ready(hid.confirmed, line) == 0);
  hid.confirmed++;
  assert(wire.pop_ready(hid.confirmed, line) == 5);
  assert(std::string(line, 5) == "done\n");

  hid.push(Report{});
  wire.push("stopped", hid.submitted);
  for (size_t i = 0; i < kHidSlots; i++) hid.push(Report{});
  assert(hid.failed && wire.pop_ready(hid.confirmed, line) == 0);
  wire.clear();  // the adapter discards unconfirmed replies when the connection is revoked
  hid.clear();
  assert(!hid.failed && wire.pop_ready(hid.confirmed, line) == 0);

  for (size_t i = 0; i <= kWireSlots; i++) wire.push("tick", hid.submitted);
  assert(wire.failed && wire.pop_ready(hid.confirmed, line) == 0);
}

int main(int argc, char** argv) {
  if (argc == 2 && !strcmp(argv[1], "--check-output-queues")) {
    check_output_queues();
    return 0;
  }
  Sink sink;
  Board board(sink);
  g_board = &board;
  std::string line;
  while (std::getline(std::cin, line)) {
    if (!line.empty() && line.back() == '\r') line.pop_back();  // a Windows pipe ends lines with CRLF
    JsonDocument op;
    if (deserializeJson(op, line)) return 2;  // not a script this simulator understands
    const char* kind = op["op"].as<const char*>();
    uint32_t at_ms = op["at_ms"] | 0u;
    std::string steps = "[";
    if (!strcmp(kind, "connect")) {
      std::vector<const char*> capabilities;
      for (const char* capability : op["capabilities"].as<JsonArrayConst>()) capabilities.push_back(capability);
      board.connect(op["session"].as<const char*>(), at_ms, op["device_id"] | "virtual-board",
                    op["fw_version"] | "sim", capabilities.data(), capabilities.size());
    } else if (!strcmp(kind, "feed")) {
      std::vector<uint8_t> data = unbase64(op["data"].as<const char*>());
      Step step;
      for (uint8_t byte : data) {  // one byte at a time, so each completed line is reported on its own
        if (board.feed(&byte, 1, at_ms, &step, 1)) {
          steps += (steps.size() > 1 ? "," : "") + step_text(step, sink.take());
        }
      }
    } else if (!strcmp(kind, "tick")) {
      board.tick(at_ms);
    } else if (!strcmp(kind, "advance")) {
      board.advance_to(at_ms);
    } else if (!strcmp(kind, "drop")) {
      board.drop(at_ms);
    } else if (!strcmp(kind, "local_stop")) {
      board.local_stop(at_ms);
    } else if (!strcmp(kind, "reset")) {
      board.reset();
    } else if (strcmp(kind, "state")) {
      return 2;
    }
    steps += "]";
    std::cout << "{\"op\":\"" << kind << "\",\"steps\":" << steps << ",\"events\":" << sink.take()
              << ",\"state\":" << state(board) << "}\n";
  }
  return 0;
}
