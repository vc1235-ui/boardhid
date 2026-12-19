#include "board.h"

#include <stdio.h>

namespace adv {

namespace {

const char* const kInbound[] = {"arm", "heartbeat", "cmd", "stop"};

bool is_inbound(const char* kind) {
  for (const char* k : kInbound)
    if (!strcmp(kind, k)) return true;
  return false;
}

void copy(char* out, size_t size, const char* text) {
  size_t i = 0;
  for (; text && i + 1 < size && text[i]; i++) out[i] = text[i];
  out[i] = 0;
}

// No control character outside a string but a tab, and none at all inside one: the strict reading Python takes.
bool no_raw_controls(const uint8_t* s, size_t n) {
  bool in_string = false;
  for (size_t i = 0; i < n; i++) {
    uint8_t c = s[i];
    if (c == 0x22) in_string = !in_string;
    else if (in_string && c == 0x5C) i++;
    else if (c < 0x20 && (in_string || c != 0x09)) return false;
  }
  return true;
}

Step make_step(Decision decision, const char* reason = nullptr) {
  Step step;
  step.decision = decision, step.reason = reason;
  return step;
}

}  // namespace

// ---- lifecycle ----

void Board::connect(const char* session, uint32_t now_ms, const char* device_id, const char* fw_version,
                    const char* const* capabilities, size_t capability_count) {
  // Whatever is still held goes out first; then a new session at epoch 0 says hello. The latch stays.
  release_held(nullptr, now_ms);
  timer_count_ = 0;
  results_[0].used = results_[1].used = false;
  expected_seq_ = 1;
  has_session_ = true;
  copy(session_, sizeof(session_), session);
  epoch_ = 0;
  armed_ = false;
  next_ticket_ = 0;
  ticket_count_ = 0;
  has_last_renewed_ticket_ = false;
  has_last_renewed_ = false;
  line_len_ = 0;
  skipping_ = false;
  JsonDocument doc;
  JsonObject hello = envelope(doc, "hello");
  hello["device_id"] = device_id;
  hello["fw_version"] = fw_version;
  JsonArray caps = hello["capabilities"].to<JsonArray>();
  for (size_t i = 0; i < capability_count; i++) caps.add(capabilities[i]);
  char line[512];
  flush(doc, now_ms, line, sizeof(line));
}

void Board::drop(uint32_t now_ms) {
  release_held(nullptr, now_ms);
  timer_count_ = 0;
  results_[0].used = results_[1].used = false;
  expected_seq_ = 1;
  has_session_ = false;
  armed_ = false;
  epoch_ = 0;  // as on a fresh board: the next connection starts over
  next_ticket_ = 0;
  ticket_count_ = 0;
  has_last_renewed_ticket_ = false;
  has_last_renewed_ = false;
  line_len_ = 0;
  skipping_ = false;
  stop_reason_ = "link_lost";  // there is no link left to report it on
  stop_reason_json_.clear();
}

void Board::local_stop(uint32_t now_ms) {
  latched_ = true;
  stop("local_stop", now_ms);
}

void Board::output_lost(uint32_t now_ms) {
  latched_ = true;
  stop("hid_output_unconfirmed", now_ms);
}

// ---- time ----

void Board::tick(uint32_t now_ms) {
  JsonDocument doc;
  envelope(doc, "tick")["ticket"] = issue_ticket(now_ms);
  char line[256];
  flush(doc, now_ms, line, sizeof(line));
}

bool Board::next_deadline_ms(uint32_t& out) const {
  bool found = false;
  for (size_t i = 0; i < timer_count_; i++)
    if (!found || timers_[i].at_ms < out) out = timers_[i].at_ms, found = true;
  if (armed_ && has_last_renewed_) {
    uint32_t lease = last_renewed_ms_ + LEASE_LIMIT_MS;
    if (!found || lease < out) out = lease, found = true;
  }
  return found;
}

void Board::advance_to(uint32_t now_ms) {
  for (;;) {
    uint32_t deadline;
    if (!next_deadline_ms(deadline) || static_cast<int32_t>(deadline - now_ms) > 0) return;
    size_t first = timer_count_;
    for (size_t i = 0; i < timer_count_; i++)  // of one instant, the action goes before the lease ends
      if (timers_[i].at_ms == deadline && (first == timer_count_ || timers_[i].order < timers_[first].order)) first = i;
    if (first == timer_count_) {
      stop("lease_expired", deadline);
      continue;
    }
    Timer timer = timers_[first];
    for (size_t i = first; i + 1 < timer_count_; i++) timers_[i] = timers_[i + 1];
    timer_count_--;
    fire(timer);
  }
}

// ---- inbound ----

size_t Board::feed(const uint8_t* data, size_t size, uint32_t now_ms, Step* out, size_t out_capacity) {
  size_t steps = 0;
  auto push = [&](Step step) {
    if (steps < out_capacity) out[steps] = step;
    steps++;
  };
  for (size_t i = 0; i < size; i++) {
    uint8_t byte = data[i];
    if (byte == '\n') {
      size_t length = line_len_;
      line_len_ = 0;
      if (skipping_) {  // longer than the wire limit: the whole line is refused
        skipping_ = false;
        push(refused_line(now_ms));
      } else {
        if (length && line_[length - 1] == '\r') length--;
        push(parse_line(length, now_ms));
      }
    } else if (line_len_ < sizeof(line_)) {
      line_[line_len_++] = byte;
    } else {
      skipping_ = true;  // 2047 bytes without a newline: one more byte is over the limit
    }
  }
  return steps;
}

Step Board::handle(JsonObjectConst frame, uint32_t now_ms) {
  int64_t version;
  if (!is_int(frame["v"], version) || version != 1 || !frame["kind"].is<const char*>() ||
      !is_inbound(frame["kind"].as<const char*>()))
    return refuse(frame, "bad_frame", now_ms, false);  // protocol.md: a version violation stops an armed board
  if (!has_session_ || !frame["session"].is<const char*>() || strcmp(frame["session"].as<const char*>(), session_))
    return refuse(frame, "bad_session", now_ms, false);
  const char* kind = frame["kind"].as<const char*>();
  if (!strcmp(kind, "arm")) {
    bool was_armed = armed_;
    const char* reason = arm(frame["epoch"], now_ms);
    if (reason) return make_step(Decision::Reject, reason);
    if (!was_armed) {  // a resent arm must not restart seq numbering
      results_[0].used = results_[1].used = false;
      expected_seq_ = 1;
    }
    JsonDocument doc;
    envelope(doc, "armed");
    char line[256];
    flush(doc, now_ms, line, sizeof(line));
    return make_step(Decision::Arm);
  }
  if (!strcmp(kind, "stop")) {
    JsonVariantConst reason = frame["reason"];
    stop_json(reason, now_ms);
    Step step = make_step(Decision::Stop);
    step.reason_json = reason;
    return step;
  }
  int64_t frame_epoch;
  if (!is_int(frame["epoch"], frame_epoch) || frame_epoch != static_cast<int64_t>(epoch_))
    // protocol.md names session and epoch together as the session identity, so this is a constraint violation
    // like a foreign session: the frame is refused and an armed board stops.
    return refuse(frame, "bad_epoch", now_ms, !strcmp(kind, "cmd"));
  if (!strcmp(kind, "heartbeat")) {
    const char* reason = renew(frame["ticket"], now_ms);
    return make_step(reason ? Decision::Reject : Decision::Renew, reason);
  }
  return command(frame, now_ms);
}

Step Board::command(JsonObjectConst frame, uint32_t now_ms) {
  // Gate order from protocol.md: session, epoch, armed, ticket age, seq, then the action fields.
  JsonVariantConst seqv = frame["seq"], op = frame["op"];
  if (!has_session_ || !frame["session"].is<const char*>() || strcmp(frame["session"].as<const char*>(), session_))
    return refuse(frame, "bad_session", now_ms, false);
  int64_t frame_epoch;
  if (!is_int(frame["epoch"], frame_epoch) || frame_epoch != static_cast<int64_t>(epoch_))
    return refuse(frame, "bad_epoch", now_ms, true);
  if (!armed_) return reject(seqv, "not_armed", now_ms);
  JsonVariantConst ticket = frame["ticket"];
  if (ticket.isNull()) return reject(seqv, "invalid_command", now_ms);
  int64_t age_ms;
  if (!ticket_age_ms(ticket, now_ms, age_ms)) return reject(seqv, "unknown_ticket", now_ms);
  int64_t limit_ms;
  if (!is_int(frame["ticket_age_limit_ms"], limit_ms)) return reject(seqv, "invalid_command", now_ms);
  if (age_ms > limit_ms) return reject(seqv, "ticket_expired", now_ms);
  int64_t seq;
  if (!is_int(seqv, seq) || seq < 1) return reject(seqv, "invalid_command", now_ms);
  if (Result* cached = result_of(seq)) {
    if (!json_equal(cached->op.as<JsonVariantConst>(), op)) return reject(seqv, "seq_conflict", now_ms);
    // a retransmission gets the recorded answer and nothing is output again
    const char* phase = cached->ack[cached->acks - 1].phase;
    const char* reason = cached->ack[cached->acks - 1].reason[0] ? cached->ack[cached->acks - 1].reason : nullptr;
    send_ack(seq, phase, reason, now_ms);
    Step step = make_step(Decision::Replay);
    step.seq = seq, step.has_seq = true, step.ack_phase = phase;
    return step;
  }
  if (seq < expected_seq_) return reject(seqv, "stale_seq", now_ms);
  if (seq > expected_seq_) return reject(seqv, "seq_gap", now_ms);
  if (cmd_frame_error(frame)) return burn(seq, op, now_ms);  // nothing is output and the seq is used up
  // Only the board has this limit: the host keeps one command in flight, so a board that cannot time its
  // actions is one that is being flooded. Refusing is the safe answer.
  const char* type = op["type"].as<const char*>();
  size_t timers_needed = !strcmp(type, "combo") ? op["keys"].as<JsonArrayConst>().size() : 1;
  if (!strcmp(type, "mouse_move") || !strcmp(type, "mouse_wheel") || !strcmp(type, "release_all") ||
      !strcmp(type, "key_up") || !strcmp(type, "mouse_up"))
    timers_needed = 0;
  if (timer_count_ + timers_needed > MAX_TIMERS) return burn(seq, op, now_ms);
  open_result(seq, op);
  expected_seq_ = seq + 1;
  record_ack(seq, "accepted", nullptr, now_ms);
  bool done_now = execute(seq, op.as<JsonObjectConst>(), now_ms);
  if (done_now) record_ack(seq, "done", nullptr, now_ms);
  Step step = make_step(Decision::Admit);
  step.seq = seq, step.has_seq = true, step.ack_phase = done_now ? "done" : "accepted";
  return step;
}

Step Board::refuse(JsonObjectConst frame, const char* reason, uint32_t now_ms, bool answer) {
  // A frame that breaks a session-level rule. `answer` adds the rejected ACK; an armed board stops.
  Step step = make_step(Decision::Reject, reason);
  int64_t seq;
  if (answer && is_int(frame["seq"], seq) && seq >= 1) {
    step.seq = seq, step.has_seq = true, step.ack_phase = "rejected";
    send_ack(seq, "rejected", reason, now_ms);
  }
  if (armed_) stop(reason, now_ms);
  return step;
}

Step Board::reject(JsonVariantConst seqv, const char* reason, uint32_t now_ms) {
  Step step = make_step(Decision::Reject, reason);
  int64_t seq;
  if (is_int(seqv, seq) && seq >= 1) {  // without a valid seq there is nothing to answer
    step.seq = seq, step.has_seq = true, step.ack_phase = "rejected";
    send_ack(seq, "rejected", reason, now_ms);
  }
  return step;
}

Step Board::burn(int64_t seq, JsonVariantConst op, uint32_t now_ms) {
  // A new command with invalid action fields: nothing is output and the seq is used up.
  open_result(seq, op);
  expected_seq_ = seq + 1;
  record_ack(seq, "rejected", "invalid_command", now_ms);
  Step step = make_step(Decision::Reject, "invalid_command");
  step.seq = seq, step.has_seq = true, step.ack_phase = "rejected";
  return step;
}

Result* Board::result_of(int64_t seq) {
  for (Result& result : results_)
    if (result.used && result.seq == seq) return &result;
  return nullptr;
}

void Board::open_result(int64_t seq, JsonVariantConst op) {
  // Start the result record for a new command; only it and the previous one are kept.
  Result* slot = nullptr;
  for (Result& result : results_) {
    if (result.used) {
      if (result.seq == seq || result.seq == seq - 1) continue;
      result.used = false;
    }
    slot = &result;
  }
  slot->used = true;
  slot->seq = seq;
  slot->op.set(op);
  slot->acks = 0;
}

const char* Board::arm(JsonVariantConst epoch, uint32_t now_ms) {
  int64_t wanted;
  if (latched_) return "latched";
  if (!is_int(epoch, wanted)) return "bad_epoch";
  if (armed_) return wanted == static_cast<int64_t>(epoch_) ? nullptr : "bad_epoch";  // a resent arm changes nothing
  if (wanted != static_cast<int64_t>(epoch_) + 1) return "bad_epoch";
  armed_ = true;
  epoch_ = static_cast<uint32_t>(wanted);
  last_renewed_ms_ = now_ms;  // arming grants the first lease
  has_last_renewed_ = true;
  return nullptr;
}

const char* Board::renew(JsonVariantConst ticket, uint32_t now_ms) {
  // Only a ticket that is new to the lease and still young extends it.
  if (!armed_) return "not_armed";
  int64_t age_ms;
  if (!ticket_age_ms(ticket, now_ms, age_ms)) return "unknown_ticket";
  if (age_ms > TICKET_AGE_LIMIT_MS) return "ticket_expired";
  int64_t number = ticket.as<int64_t>();
  if (has_last_renewed_ticket_ && number <= last_renewed_ticket_) return "stale_ticket";
  last_renewed_ticket_ = number, has_last_renewed_ticket_ = true;
  last_renewed_ms_ = now_ms, has_last_renewed_ = true;
  return nullptr;
}

bool Board::ticket_age_ms(JsonVariantConst ticket, uint32_t now_ms, int64_t& age_ms) {
  int64_t number;
  if (!is_int(ticket, number)) return false;
  for (size_t i = 0; i < ticket_count_; i++)
    if (tickets_[i].number == number) {
      age_ms = static_cast<int64_t>(now_ms) - static_cast<int64_t>(tickets_[i].issued_ms);
      return true;
    }
  return false;
}

int64_t Board::issue_ticket(uint32_t now_ms) {
  int64_t ticket = next_ticket_ + 1;
  next_ticket_ = ticket;
  // A ticket older than the age limit can never be young again; nothing younger is forgotten.
  size_t kept = 0;
  for (size_t i = 0; i < ticket_count_; i++)
    if (static_cast<int64_t>(now_ms) - static_cast<int64_t>(tickets_[i].issued_ms) <= TICKET_AGE_LIMIT_MS)
      tickets_[kept++] = tickets_[i];
  ticket_count_ = kept;
  if (ticket_count_ == MAX_TICKETS) {  // never reached at one tick per 100 ms
    for (size_t i = 0; i + 1 < ticket_count_; i++) tickets_[i] = tickets_[i + 1];
    ticket_count_--;
  }
  tickets_[ticket_count_++] = Ticket{ticket, now_ms};
  return ticket;
}

// ---- stops ----

void Board::stop(const char* reason, uint32_t now_ms) {
  armed_ = false;
  stop_reason_ = reason;
  stop_reason_json_.clear();
  release_held(nullptr, now_ms);
  timer_count_ = 0;
  JsonDocument doc;
  envelope(doc, "stopped")["reason"] = reason;
  char line[256];
  flush(doc, now_ms, line, sizeof(line));
}

void Board::stop_json(JsonVariantConst reason, uint32_t now_ms) {
  armed_ = false;
  stop_reason_ = nullptr;
  stop_reason_json_.clear();
  stop_reason_json_.set(reason);
  release_held(nullptr, now_ms);
  timer_count_ = 0;
  JsonDocument doc;
  JsonObject stopped = envelope(doc, "stopped");
  if (measureJson(reason) <= MAX_ECHO) stopped["reason"].set(reason);
  else stopped["reason"] = "reason too long";
  char line[256];
  flush(doc, now_ms, line, sizeof(line));
}

Step Board::refused_line(uint32_t now_ms) {
  // A line that never became a frame. protocol.md: too long, badly encoded or the wrong version stops an
  // armed board.
  Step step = make_step(Decision::Reject, "bad_frame");
  if (armed_) stop("bad_frame", now_ms);
  return step;
}

Step Board::parse_line(size_t length, uint32_t now_ms) {
  if (!valid_utf8(line_, length) || !no_raw_controls(line_, length) || !escapes_are_text(line_, length))
    return refused_line(now_ms);
  frame_doc_.clear();
  if (deserializeJson(frame_doc_, reinterpret_cast<const char*>(line_), length)) return refused_line(now_ms);
  if (!frame_doc_.is<JsonObject>()) return refused_line(now_ms);
  return handle(frame_doc_.as<JsonObjectConst>(), now_ms);
}

// ---- outbound ----

void Board::send_ack(int64_t seq, const char* phase, const char* reason, uint32_t at_ms) {
  last_ack_phase_ = phase;
  JsonDocument doc;
  JsonObject ack = envelope(doc, "ack");
  ack["seq"] = seq;
  ack["phase"] = phase;
  if (reason) ack["reason"] = reason;
  char line[256];
  flush(doc, at_ms, line, sizeof(line));
}

void Board::record_ack(int64_t seq, const char* phase, const char* reason, uint32_t at_ms) {
  if (Result* result = result_of(seq); result && result->acks < 2) {
    result->ack[result->acks].phase = phase;
    copy(result->ack[result->acks].reason, sizeof(result->ack[result->acks].reason), reason);
    result->acks++;
  }
  send_ack(seq, phase, reason, at_ms);
}

JsonObject Board::envelope(JsonDocument& doc, const char* kind) {
  JsonObject message = doc.to<JsonObject>();
  message["v"] = 1;
  message["session"] = session_;
  message["epoch"] = epoch_;
  message["kind"] = kind;
  return message;
}

void Board::flush(JsonDocument& doc, uint32_t at_ms, char* buffer, size_t size) {
  size_t length = serializeJson(doc, buffer, size);
  if (length < size) {
    event_at_ms_ = at_ms;
    sink_.wire(buffer);
  } else {
    dropped_lines_++;  // cannot happen with the board's own strings; the host times out and stops
  }
}

void Board::report(uint32_t at_ms, ReportKind kind, const char* target, int64_t seq, bool forced, int16_t dx,
                   int16_t dy, int16_t steps, DisplayOp display) {
  Report report;
  report.at_ms = at_ms, report.kind = kind, report.seq = seq, report.forced = forced;
  report.display = display;
  report.dx = dx, report.dy = dy, report.steps = steps;
  copy(report.target, sizeof(report.target), target);
  emit(report);
}

// ---- actions ----

bool Board::execute(int64_t seq, JsonObjectConst op, uint32_t now_ms) {
  // Output one op. Returns whether the output flow is already finished.
  const char* type = op["type"].as<const char*>();
  int64_t number = 0, duration = 0;
  char target[MAX_TARGET];
  const bool tap = !strcmp(type, "key_tap");
  if (tap || !strcmp(type, "combo")) {
    int64_t keys[4] = {0, 0, 0, 0};
    size_t count = 1;
    whole_number(op["key"], 4, 231, keys[0]);
    if (!strcmp(type, "combo")) {
      JsonArrayConst list = op["keys"].as<JsonArrayConst>();
      count = 0;
      for (JsonVariantConst key : list) whole_number(key, 4, 231, keys[count++]);
    }
    whole_number(op["duration_ms"], 1, 1000, duration);
    for (size_t i = 0; i < count; i++) {
      name_key(target, keys[i]);
      press(target, seq, now_ms, static_cast<uint32_t>(duration), false, tap ? DisplayOp::Deferred : DisplayOp::Report);
    }
    for (size_t i = count; i-- > 0;) {  // released last key first; the first key's release completes the command
      name_key(target, keys[i]);
      schedule(now_ms + static_cast<uint32_t>(duration), seq, target, false, i == 0,
               tap ? DisplayOp::Tap : DisplayOp::Report);
    }
    if (tap) tap_count_++;
    return false;
  }
  if (!strcmp(type, "key_down")) {
    whole_number(op["key"], 4, 231, number), whole_number(op["max_hold_ms"], 1, 1000, duration);
    name_key(target, number);
    press(target, seq, now_ms, static_cast<uint32_t>(duration), true);
  } else if (!strcmp(type, "key_up")) {
    whole_number(op["key"], 4, 231, number);
    name_key(target, number);
    let_go(target, seq, now_ms);
  } else if (!strcmp(type, "mouse_down")) {
    name_button(target, op["button"].as<const char*>());
    whole_number(op["max_hold_ms"], 1, 1000, duration);
    press(target, seq, now_ms, static_cast<uint32_t>(duration), true);
  } else if (!strcmp(type, "mouse_click")) {
    name_button(target, op["button"].as<const char*>());
    whole_number(op["duration_ms"], 1, 1000, duration);
    press(target, seq, now_ms, static_cast<uint32_t>(duration), false, DisplayOp::Deferred);
    schedule(now_ms + static_cast<uint32_t>(duration), seq, target, false, true, DisplayOp::Click);
    click_count_++;
    return false;
  } else if (!strcmp(type, "mouse_up")) {
    name_button(target, op["button"].as<const char*>());
    let_go(target, seq, now_ms);
  } else if (!strcmp(type, "mouse_move")) {
    int64_t dy = 0;
    whole_number(op["dx"], -127, 127, number), whole_number(op["dy"], -127, 127, dy);
    report(now_ms, ReportKind::MouseMove, "", seq, false, static_cast<int16_t>(number), static_cast<int16_t>(dy), 0);
  } else if (!strcmp(type, "mouse_wheel")) {
    whole_number(op["steps"], -8, 8, number);
    report(now_ms, ReportKind::MouseWheel, "", seq, false, 0, 0, static_cast<int16_t>(number));
  } else if (!strcmp(type, "release_all")) {
    release_held(&seq, now_ms);
  }
  return true;
}

int Board::held_index(const char* name) const {
  for (size_t i = 0; i < held_count_; i++)
    if (!strcmp(held_[i].target, name)) return static_cast<int>(i);
  return -1;
}

void Board::press(const char* name, int64_t seq, uint32_t now_ms, uint32_t hold_ms, bool deadline, DisplayOp display) {
  if (held_index(name) < 0) {  // a repeated down does not extend the old deadline
    copy(held_[held_count_].target, sizeof(held_[held_count_].target), name);
    held_[held_count_].seq = seq;
    held_count_++;
    if (deadline) schedule(now_ms + hold_ms, seq, name, true, false);
  }
  report(now_ms, name[0] == 'k' ? ReportKind::KeyDown : ReportKind::MouseDown, name, seq, false, 0, 0, 0, display);
}

void Board::let_go(const char* name, int64_t seq, uint32_t now_ms) {
  // An explicit up: the key's forced-release deadline is no longer needed.
  size_t kept = 0;
  for (size_t i = 0; i < timer_count_; i++)
    if (!(timers_[i].forced && !strcmp(timers_[i].target, name))) timers_[kept++] = timers_[i];
  timer_count_ = kept;
  release(name, seq, now_ms, false);
}

void Board::release(const char* name, int64_t seq, uint32_t at_ms, bool forced, DisplayOp display) {
  char target[MAX_TARGET];  // name can point into held_, which the removal below moves
  copy(target, sizeof(target), name);
  int index = held_index(target);
  if (index >= 0) {
    for (size_t i = static_cast<size_t>(index); i + 1 < held_count_; i++) held_[i] = held_[i + 1];
    held_count_--;
  }
  report(at_ms, target[0] == 'k' ? ReportKind::KeyUp : ReportKind::MouseUp, target, seq, forced, 0, 0, 0, display);
}

void Board::release_held(const int64_t* seq, uint32_t now_ms) {
  // Force-release every held key and button and drop their own deadlines.
  // Without a causing seq (a stop) each release names the command that pressed the key.
  while (held_count_) release(held_[0].target, seq ? *seq : held_[0].seq, now_ms, true);
  size_t kept = 0;
  for (size_t i = 0; i < timer_count_; i++)
    if (timers_[i].completes) timers_[kept++] = timers_[i];
  timer_count_ = kept;
}

void Board::schedule(uint32_t at_ms, int64_t seq, const char* target, bool forced, bool completes,
                     DisplayOp display) {
  Timer& timer = timers_[timer_count_++];
  timer.at_ms = at_ms, timer.order = ++timer_order_, timer.seq = seq;
  copy(timer.target, sizeof(timer.target), target);
  timer.forced = forced, timer.completes = completes, timer.display = display;
}

void Board::fire(const Timer& timer) {
  const int index = held_index(timer.target);
  if (index >= 0) {
    // A timer can release a target now held by another command. Keep the
    // existing release and ack behavior, but do not label it a finished tap.
    release(timer.target, timer.seq, timer.at_ms, timer.forced,
            held_[index].seq == timer.seq ? timer.display : DisplayOp::Report);
  }
  if (timer.completes) {
    if (result_of(timer.seq)) record_ack(timer.seq, "done", nullptr, timer.at_ms);
    else send_ack(timer.seq, "done", nullptr, timer.at_ms);  // newer commands pushed its result out; done is still owed
  }
}

void Board::name_key(char* out, int64_t key) {
  snprintf(out, MAX_TARGET, "key:%lld", static_cast<long long>(key));
}

void Board::name_button(char* out, const char* button) {
  snprintf(out, MAX_TARGET, "mouse:%s", button);
}

}  // namespace adv
