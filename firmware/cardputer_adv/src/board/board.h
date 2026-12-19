// The Cardputer Adv protocol core of T02: line framing, session gate, seq de-duplication, timed HID output,
// ACK records, the lease and the local stop. No Arduino, no I/O and no clock: the caller passes now_ms and
// receives wire lines and HID reports.
//
// host/core/hid.py (VirtualHID) is the readable reference and this class follows it statement by statement.
// tests/test_firmware_core.py feeds both the same scripts and requires the same output, so a change there
// or here has to be made in both.
#pragma once

#include "jsonx.h"

namespace adv {

constexpr size_t MAX_LINE_BYTES = 2048;  // protocol.md: per-line limit, the newline included
constexpr uint32_t TICKET_AGE_LIMIT_MS = 250;
constexpr uint32_t LEASE_LIMIT_MS = 1500;
constexpr size_t MAX_TARGET = 16;   // "mouse:middle" is the longest name
constexpr size_t MAX_HELD = 123;    // 112 keys, 8 modifiers, 3 buttons: everything the schema knows
constexpr size_t MAX_TIMERS = 64;
constexpr size_t MAX_TICKETS = 16;  // the tickets of the last 250 ms; at one per 100 ms there are never four
constexpr size_t MAX_ECHO = 96;     // bytes of a stop reason that stopped echoes back

enum class ReportKind : uint8_t { KeyDown, KeyUp, MouseDown, MouseUp, MouseMove, MouseWheel };

enum class DisplayOp : uint8_t { Report, Deferred, Tap, Click };

struct Report {
  uint32_t at_ms;
  ReportKind kind;
  int64_t seq;
  char target[MAX_TARGET];  // "" for a move or a wheel
  int16_t dx, dy, steps;
  DisplayOp display;  // local screen metadata, not part of the protocol
  bool forced;  // released by a deadline, release_all or a stop rather than by its own up
};

enum class Decision : uint8_t { Arm, Renew, Admit, Replay, Reject, Stop };

struct Step {
  Decision decision;
  const char* reason = nullptr;    // one of the board's constants ...
  JsonVariantConst reason_json;    // ... or the reason a stop frame carried, when reason is nullptr and this is not null
  int64_t seq = 0;
  bool has_seq = false;
  const char* ack_phase = nullptr;  // the latest ACK sent for seq in this step
};

class BoardSink {
 public:
  virtual ~BoardSink() = default;
  virtual void wire(const char* line) = 0;  // one JSON line, without its newline
  virtual void output(const Report& report) = 0;
};

struct Held {
  char target[MAX_TARGET];
  int64_t seq;
};

struct Timer {
  uint32_t at_ms;
  uint32_t order;
  int64_t seq;
  char target[MAX_TARGET];  // "" for a timer that only completes its command
  bool forced;
  DisplayOp display;
  bool completes;  // sends the done ACK for seq when it fires
};

struct Ticket {
  int64_t number;
  uint32_t issued_ms;
};

struct Result {
  bool used = false;
  int64_t seq = 0;
  JsonDocument op;
  uint8_t acks = 0;  // accepted then done, or one rejection
  struct {
    const char* phase;
    char reason[16];
  } ack[2];
};

class Board {
 public:
  explicit Board(BoardSink& sink) : sink_(sink) {}

  // ---- lifecycle ----
  void connect(const char* session, uint32_t now_ms, const char* device_id, const char* fw_version,
               const char* const* capabilities, size_t capability_count);
  void reset() { latched_ = false; armed_ = false; }  // the manual local reset: clears the latch, back to DISARMED
  void drop(uint32_t now_ms);                         // the link is lost: stop at once, report nothing
  void local_stop(uint32_t now_ms);                   // the local stop key: stop, and stay latched until reset()
  void output_lost(uint32_t now_ms);                  // the USB adapter could not confirm output

  // ---- time ----
  void tick(uint32_t now_ms);  // the 100 ms tick: issue the next ticket
  bool next_deadline_ms(uint32_t& out) const;
  void advance_to(uint32_t now_ms);  // run every deadline up to and including now_ms, in time order

  // ---- inbound ----
  // Bytes from the PC. Each complete line is one frame; every step a line produces is written to out.
  size_t feed(const uint8_t* data, size_t size, uint32_t now_ms, Step* out, size_t out_capacity);
  Step handle(JsonObjectConst frame, uint32_t now_ms);

  // ---- state ----
  const char* session() const { return has_session_ ? session_ : nullptr; }
  uint32_t epoch() const { return epoch_; }
  bool armed() const { return armed_; }
  bool latched() const { return latched_; }
  int64_t expected_seq() const { return expected_seq_; }
  int64_t tap_count() const { return tap_count_; }
  int64_t click_count() const { return click_count_; }
  const char* last_ack_phase() const { return last_ack_phase_; }
  const char* stop_reason() const { return stop_reason_; }
  JsonVariantConst stop_reason_json() const { return stop_reason_json_.as<JsonVariantConst>(); }
  size_t held_count() const { return held_count_; }
  const Held& held(size_t i) const { return held_[i]; }
  size_t ticket_count() const { return ticket_count_; }
  Ticket ticket(size_t i) const { return tickets_[i]; }
  bool has_renewed() const { return has_last_renewed_ticket_; }
  int64_t last_renewed_ticket() const { return last_renewed_ticket_; }
  size_t timer_count() const { return timer_count_; }
  uint32_t event_at_ms() const { return event_at_ms_; }  // at_ms of the line or report the sink was just given
  uint32_t dropped_lines() const { return dropped_lines_; }

 private:
  Step command(JsonObjectConst frame, uint32_t now_ms);
  Step refuse(JsonObjectConst frame, const char* reason, uint32_t now_ms, bool answer);
  Step reject(JsonVariantConst seq, const char* reason, uint32_t now_ms);
  Step burn(int64_t seq, JsonVariantConst op, uint32_t now_ms);
  Result* result_of(int64_t seq);
  void open_result(int64_t seq, JsonVariantConst op);
  const char* arm(JsonVariantConst epoch, uint32_t now_ms);
  const char* renew(JsonVariantConst ticket, uint32_t now_ms);
  bool ticket_age_ms(JsonVariantConst ticket, uint32_t now_ms, int64_t& age_ms);
  void stop(const char* reason, uint32_t now_ms);
  void stop_json(JsonVariantConst reason, uint32_t now_ms);
  void send_ack(int64_t seq, const char* phase, const char* reason, uint32_t at_ms);
  void record_ack(int64_t seq, const char* phase, const char* reason, uint32_t at_ms);
  JsonObject envelope(JsonDocument& doc, const char* kind);
  void flush(JsonDocument& doc, uint32_t at_ms, char* buffer, size_t size);
  void emit(const Report& report) { sink_.output(report); }
  void report(uint32_t at_ms, ReportKind kind, const char* target, int64_t seq, bool forced, int16_t dx, int16_t dy, int16_t steps,
              DisplayOp display = DisplayOp::Report);
  bool execute(int64_t seq, JsonObjectConst op, uint32_t now_ms);  // returns whether the output flow is already over
  void press(const char* name, int64_t seq, uint32_t now_ms, uint32_t hold_ms, bool deadline, DisplayOp display = DisplayOp::Report);
  void let_go(const char* name, int64_t seq, uint32_t now_ms);
  void release(const char* name, int64_t seq, uint32_t at_ms, bool forced, DisplayOp display = DisplayOp::Report);
  void release_held(const int64_t* seq, uint32_t now_ms);
  void schedule(uint32_t at_ms, int64_t seq, const char* target, bool forced, bool completes,
                DisplayOp display = DisplayOp::Report);
  void fire(const Timer& timer);
  Step refused_line(uint32_t now_ms);
  Step parse_line(size_t length, uint32_t now_ms);
  int held_index(const char* name) const;
  int64_t issue_ticket(uint32_t now_ms);
  static void name_key(char* out, int64_t key);
  static void name_button(char* out, const char* button);

  BoardSink& sink_;
  char session_[65] = {0};
  bool has_session_ = false;
  uint32_t epoch_ = 0;
  bool armed_ = false;
  bool latched_ = false;
  int64_t expected_seq_ = 1;
  int64_t tap_count_ = 0, click_count_ = 0;
  const char* last_ack_phase_ = nullptr;
  const char* stop_reason_ = nullptr;
  JsonDocument stop_reason_json_;
  int64_t next_ticket_ = 0;
  Ticket tickets_[MAX_TICKETS];
  size_t ticket_count_ = 0;
  int64_t last_renewed_ticket_ = 0;
  bool has_last_renewed_ticket_ = false;
  uint32_t last_renewed_ms_ = 0;
  bool has_last_renewed_ = false;
  Held held_[MAX_HELD];
  size_t held_count_ = 0;
  Timer timers_[MAX_TIMERS];
  size_t timer_count_ = 0;
  uint32_t timer_order_ = 0;
  Result results_[2];
  uint8_t line_[MAX_LINE_BYTES - 1];
  size_t line_len_ = 0;
  bool skipping_ = false;
  JsonDocument frame_doc_;
  uint32_t event_at_ms_ = 0;
  uint32_t dropped_lines_ = 0;
};

}  // namespace adv
