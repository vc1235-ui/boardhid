// What the board needs from JSON. Written against contracts/command.schema.json and docs/protocol.md,
// because there is no schema library on the board: a schema change has to be mirrored here.
// tests/test_firmware_core.py feeds this core and host/core/hid.py the same scripts and wants the same answers.
#pragma once

#include <math.h>
#include <stddef.h>
#include <stdint.h>
#include <string.h>

#define ARDUINOJSON_USE_LONG_LONG 1  // the same number storage on the board and in the host test build
#define ARDUINOJSON_USE_DOUBLE 1
#define ARDUINOJSON_DECODE_UNICODE 1  // \u escapes become UTF-8, as Python's json.loads reads them
#include <ArduinoJson.h>

namespace adv {

constexpr int64_t INT32_LIMIT = 2147483647;

// host/core/session.py is_int(): an integer literal. A bool or a float is never one, however it would convert.
inline bool is_int(JsonVariantConst v, int64_t& out) {
  if (v.is<int64_t>()) {
    out = v.as<int64_t>();
    return true;
  }
  return v.is<uint64_t>() && v.as<uint64_t>() <= INT64_MAX;
}

// The schema's "integer": any whole number, 4.0 and 1e2 included, between lo and hi.
inline bool whole_number(JsonVariantConst v, int64_t lo, int64_t hi, int64_t& out) {
  if (v.is<bool>()) return false;
  if (is_int(v, out)) return out >= lo && out <= hi;
  if (v.is<double>() && !v.is<uint64_t>()) {  // a float literal: is<double>() alone is true for integers too
    double d = v.as<double>();
    if (d != floor(d) || d < static_cast<double>(lo) || d > static_cast<double>(hi)) return false;
    out = static_cast<int64_t>(d);
    return true;
  }
  return false;
}

inline bool is_key(JsonVariantConst v) {
  int64_t n;
  return whole_number(v, 4, 115, n) || whole_number(v, 224, 231, n);
}

inline bool is_button(JsonVariantConst v) {
  if (!v.is<const char*>()) return false;
  const char* s = v.as<const char*>();
  return !strcmp(s, "left") || !strcmp(s, "right") || !strcmp(s, "middle");
}

inline bool has_only(JsonObjectConst o, const char* const* allowed) {
  for (JsonPairConst p : o) {
    bool known = false;
    for (const char* const* a = allowed; *a && !known; a++) known = !strcmp(p.key().c_str(), *a);
    if (!known) return false;
  }
  return true;
}

// Violations of one op, as host/core/events.py op_errors() sees them. nullptr when the op is valid.
inline const char* op_error(JsonVariantConst op) {
  static const char* kTap[] = {"type", "key", "duration_ms", nullptr};
  static const char* kDown[] = {"type", "key", "max_hold_ms", nullptr};
  static const char* kUp[] = {"type", "key", nullptr};
  static const char* kCombo[] = {"type", "keys", "duration_ms", nullptr};
  static const char* kMove[] = {"type", "dx", "dy", nullptr};
  static const char* kWheel[] = {"type", "steps", nullptr};
  static const char* kClick[] = {"type", "button", "duration_ms", nullptr};
  static const char* kHold[] = {"type", "button", "max_hold_ms", nullptr};
  static const char* kRelease[] = {"type", "button", nullptr};
  static const char* kAll[] = {"type", nullptr};
  if (!op.is<JsonObjectConst>()) return "op: not an object";
  JsonObjectConst o = op.as<JsonObjectConst>();
  if (!o["type"].is<const char*>()) return "op/type: not a command name";
  const char* t = o["type"].as<const char*>();
  int64_t n;
  if (!strcmp(t, "key_tap")) return has_only(o, kTap) && is_key(o["key"]) && whole_number(o["duration_ms"], 1, 1000, n) ? nullptr : "op: key_tap";
  if (!strcmp(t, "key_down")) return has_only(o, kDown) && is_key(o["key"]) && whole_number(o["max_hold_ms"], 1, 1000, n) ? nullptr : "op: key_down";
  if (!strcmp(t, "key_up")) return has_only(o, kUp) && is_key(o["key"]) ? nullptr : "op: key_up";
  if (!strcmp(t, "combo")) {
    if (!o["keys"].is<JsonArrayConst>() || !has_only(o, kCombo) || !whole_number(o["duration_ms"], 1, 1000, n)) return "op: combo";
    JsonArrayConst keys = o["keys"].as<JsonArrayConst>();
    if (keys.size() < 2 || keys.size() > 4) return "op: combo: 2 to 4 keys";
    for (JsonVariantConst key : keys)
      if (!is_key(key)) return "op: combo: not a key";
    for (size_t i = 0; i < keys.size(); i++)  // uniqueItems: Python's 4 and 4.0 are one item
      for (size_t j = i + 1; j < keys.size(); j++) {
        int64_t x = 0, y = 0;
        whole_number(keys[i], 4, 231, x);
        whole_number(keys[j], 4, 231, y);
        if (x == y) return "op: combo: repeated key";
      }
    return nullptr;
  }
  if (!strcmp(t, "mouse_move")) return has_only(o, kMove) && whole_number(o["dx"], -127, 127, n) && whole_number(o["dy"], -127, 127, n) ? nullptr : "op: mouse_move";
  if (!strcmp(t, "mouse_wheel")) return has_only(o, kWheel) && whole_number(o["steps"], -8, 8, n) ? nullptr : "op: mouse_wheel";
  if (!strcmp(t, "mouse_click")) return has_only(o, kClick) && is_button(o["button"]) && whole_number(o["duration_ms"], 1, 1000, n) ? nullptr : "op: mouse_click";
  if (!strcmp(t, "mouse_down")) return has_only(o, kHold) && is_button(o["button"]) && whole_number(o["max_hold_ms"], 1, 1000, n) ? nullptr : "op: mouse_down";
  if (!strcmp(t, "mouse_up")) return has_only(o, kRelease) && is_button(o["button"]) ? nullptr : "op: mouse_up";
  if (!strcmp(t, "release_all")) return has_only(o, kAll) ? nullptr : "op: release_all";
  return "op/type: unknown command";
}

// The rest of the cmd frame schema, for a frame that has already passed the session gates.
inline const char* cmd_frame_error(JsonObjectConst f) {
  static const char* kFrame[] = {"v", "kind", "session", "epoch", "seq", "ticket", "ticket_age_limit_ms", "op", nullptr};
  if (!has_only(f, kFrame)) return "frame: unknown field";
  int64_t n;
  if (strlen(f["session"].as<const char*>()) > 64) return "session: longer than 64";
  if (!is_int(f["epoch"], n) || n < 1 || n > INT32_LIMIT) return "epoch";
  if (!is_int(f["seq"], n) || n < 1 || n > INT32_LIMIT) return "seq";
  if (!is_int(f["ticket"], n) || n < 1 || n > INT32_LIMIT) return "ticket";
  if (!is_int(f["ticket_age_limit_ms"], n) || n < 1 || n > 250) return "ticket_age_limit_ms";
  return op_error(f["op"]);
}

// Equality of two parsed values as Python sees it: key order and 4 versus 4.0 do not matter, and true == 1.
inline bool json_equal(JsonVariantConst a, JsonVariantConst b) {
  if (a.isNull() || b.isNull()) return a.isNull() && b.isNull();
  if (a.is<JsonObjectConst>() && b.is<JsonObjectConst>()) {
    JsonObjectConst x = a.as<JsonObjectConst>(), y = b.as<JsonObjectConst>();
    if (x.size() != y.size()) return false;
    for (JsonPairConst p : x) {
      bool same = false;
      for (JsonPairConst q : y)
        if (!strcmp(p.key().c_str(), q.key().c_str())) {
          same = json_equal(p.value(), q.value());
          break;
        }
      if (!same) return false;
    }
    return true;
  }
  if (a.is<JsonArrayConst>() && b.is<JsonArrayConst>()) {
    JsonArrayConst x = a.as<JsonArrayConst>(), y = b.as<JsonArrayConst>();
    if (x.size() != y.size()) return false;
    auto ib = y.begin();
    for (JsonVariantConst item : x) {
      if (!json_equal(item, *ib)) return false;
      ++ib;
    }
    return true;
  }
  if (a.is<bool>() || b.is<bool>()) {
    if (a.is<bool>() && b.is<bool>()) return a.as<bool>() == b.as<bool>();
    JsonVariantConst number = a.is<bool>() ? b : a;
    return number.is<double>() && number.as<double>() == ((a.is<bool>() ? a : b).as<bool>() ? 1.0 : 0.0);
  }
  if (a.is<const char*>() && b.is<const char*>()) return !strcmp(a.as<const char*>(), b.as<const char*>());
  if (!a.is<double>() || !b.is<double>()) return false;  // every number passes is<double>()
  if ((a.is<uint64_t>() && !a.is<int64_t>()) || (b.is<uint64_t>() && !b.is<int64_t>())) {
    return a.is<uint64_t>() && b.is<uint64_t>() && a.as<uint64_t>() == b.as<uint64_t>();
  }
  if (a.is<int64_t>() && b.is<int64_t>()) return a.as<int64_t>() == b.as<int64_t>();
  return a.as<double>() == b.as<double>();
}

// Strict UTF-8, as bytes.decode("utf-8") reads a line on the host: no overlong form, no surrogate, nothing above U+10FFFF.
inline bool valid_utf8(const uint8_t* s, size_t n) {
  for (size_t i = 0; i < n;) {
    uint8_t c = s[i++];
    if (c < 0x80) continue;
    int extra;
    uint32_t cp;
    if ((c & 0xE0) == 0xC0) {
      extra = 1, cp = c & 0x1F;
    } else if ((c & 0xF0) == 0xE0) {
      extra = 2, cp = c & 0x0F;
    } else if ((c & 0xF8) == 0xF0) {
      extra = 3, cp = c & 0x07;
    } else {
      return false;
    }
    if (i + extra > n) return false;
    for (int k = 0; k < extra; k++) {
      uint8_t d = s[i++];
      if ((d & 0xC0) != 0x80) return false;
      cp = (cp << 6) | (d & 0x3F);
    }
    if (extra == 1 && cp < 0x80) return false;
    if (extra == 2 && (cp < 0x800 || (cp >= 0xD800 && cp <= 0xDFFF))) return false;
    if (extra == 3 && (cp < 0x10000 || cp > 0x10FFFF)) return false;
  }
  return true;
}

// Every \u escape of a line is text the board keeps whole: no NUL (the board's strings end there) and no
// surrogate without its partner (the parser would drop or misread it). decode_line() refuses the same lines.
inline bool escapes_are_text(const uint8_t* s, size_t n) {
  auto hex4 = [&](size_t at, unsigned& unit) {
    unit = 0;
    for (size_t k = 0; k < 4; k++) {
      uint8_t c = s[at + k];
      unsigned digit = c >= '0' && c <= '9' ? c - '0' : c >= 'a' && c <= 'f' ? c - 'a' + 10 : c >= 'A' && c <= 'F' ? c - 'A' + 10 : 16;
      if (digit == 16) return false;
      unit = unit * 16 + digit;
    }
    return true;
  };
  for (size_t i = 0; i + 1 < n; i++) {
    if (s[i] != 0x5C) continue;  // not a backslash
    if (s[i + 1] == 0x5C) {
      i++;  // an escaped backslash
      continue;
    }
    if (s[i + 1] != 'u') continue;
    unsigned unit;
    if (i + 6 > n || !hex4(i + 2, unit)) continue;  // not an escape the parser would accept
    if (unit == 0 || (unit >= 0xDC00 && unit <= 0xDFFF)) return false;
    if (unit >= 0xD800 && unit <= 0xDBFF) {  // a high surrogate needs its low one right behind it
      unsigned low;
      if (i + 12 > n || s[i + 6] != 0x5C || s[i + 7] != 'u' || !hex4(i + 8, low) || low < 0xDC00 || low > 0xDFFF) return false;
      i += 6;
    }
    i += 5;
  }
  return true;
}

}  // namespace adv
