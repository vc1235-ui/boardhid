// Cardputer Adv firmware (T02): a USB keyboard and mouse that acts only on commands from the paired PC.
//
// Three tasks, kept apart on purpose (implementation.md section 2: network processing, action timing and the
// local stop do not wait for one another):
//   hid_task   core 1  runs the board's deadlines and turns its reports into USB HID
//   key_task   core 1  reads the local stop key; nothing can keep it from latching a stop
//   net_task   core 0  WiFi, the TLS link, ticks, the status screen and the network log
// Every protocol decision is made by the pure core in src/board, which host/core/hid.py mirrors.
#include <esp_random.h>
#include <fcntl.h>
#include <esp_task_wdt.h>
#include <esp_timer.h>
#include <freertos/FreeRTOS.h>
#include <freertos/queue.h>
#include <freertos/semphr.h>
#include <freertos/task.h>
#include <stdarg.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include <ArduinoJson.h>
#include <NetworkClientSecure.h>
#include <USB.h>
#include <USBHIDKeyboard.h>
#include <USBHIDMouse.h>
#include <WiFi.h>
#include <WiFiUdp.h>

#include "board/board.h"
#include "output_queues.h"
#include "pending_line.h"
#include "board_io.h"
#include "secrets.h"  // generated locally: WiFi, the PC's address and the pairing certificates

static_assert(ARDUINO_USB_MODE == 0, "the USB port has to be the TinyUSB keyboard and mouse");
#ifndef ADV_WIFI_SSID
#error "secrets.h is missing: generate it locally (see firmware/cardputer_adv/README.md)"
#endif

namespace {

constexpr const char* kFwVersion = "0.2.0";
constexpr uint32_t kTlsWriteBudgetMs = 1000;  // bound a stalled line; never extend the lease
constexpr uint32_t kTickMs = 100;        // protocol.md: a tick every 100 ms
constexpr uint32_t kReconnectMs = 2000;  // wait this long before a new session after a lost link
constexpr uint32_t kWifiRetryMs = 10000;
constexpr uint32_t kDisplayMs = 200;
constexpr uint32_t kKeyPollMs = 5, kKeyDebounceMs = 30, kResetHoldMs = 2000;
// Together inside the 5 s task watchdog, so that one slow attempt cannot reboot the board.
constexpr int32_t kTlsConnectMs = 1500;
constexpr int kTlsHandshakeS = 3;
constexpr uint32_t kHidReportTimeoutMs = 20;
constexpr size_t kStepSlots = 8;

const char* const kCapabilities[] = {"key_tap", "key_down", "key_up", "combo", "mouse_move", "mouse_wheel",
                                     "mouse_click", "mouse_down", "mouse_up", "release_all"};
const char* const kDecision[] = {"arm", "renew", "admit", "replay", "reject", "stop"};

USBHIDKeyboard Keyboard;  // globals on purpose: each registers its HID interface in its constructor, and all
USBHIDMouse Mouse;        // of them have to exist before TinyUSB starts in setup()
USBHID Hid;               // sends on their registered report IDs and returns USB completion status

uint32_t ms() { return static_cast<uint32_t>(esp_timer_get_time() / 1000); }

adv::WireQueue g_wire;
adv::HidQueue g_hid;
char g_last[48] = "boot";    // written and shown by the network task
char g_session[65] = {0};    // the session of the current link, for the log
SemaphoreHandle_t g_board_mutex;
bool g_usb_ready = false;  // the HID task has confirmed a neutral report on both collections
uint32_t g_usb_generation = 0;

class QueuedSink : public adv::BoardSink {
 public:
  void wire(const char* line) override { g_wire.push(line, g_hid.submitted); }
  void output(const adv::Report& report) override { g_hid.push(report); }
};

QueuedSink g_sink;
adv::Board g_board(g_sink);

// ---- network log: one JSON datagram per line, to the paired PC ----

WiFiUDP g_log_socket;
QueueHandle_t g_logs;
struct LogLine {
  const char* level;
  uint32_t at_ms;
  char message[192];
};

void log_line(const char* level, const char* format, ...) {
  LogLine line{.level = level, .at_ms = ms()};
  va_list args;
  va_start(args, format);
  vsnprintf(line.message, sizeof(line.message), format, args);
  va_end(args);
  xQueueSend(g_logs, &line, 0);  // producers, including the local stop key, never wait for UDP
}

void flush_log() {
  LogLine record;
  if (xQueueReceive(g_logs, &record, 0) != pdTRUE) return;
  JsonDocument doc;
  JsonObject line = doc.to<JsonObject>();
  line["v"] = 1;
  line["t_ms"] = record.at_ms;
  line["device_id"] = ADV_DEVICE_ID;
  line["level"] = record.level;
  line["msg"] = record.message;
  char text[512];
  line["session"] = g_session[0] ? g_session : nullptr;
  size_t length = serializeJson(doc, text, sizeof(text));
  snprintf(g_last, sizeof(g_last), "%s", record.message);
  g_log_socket.beginPacket(ADV_HOST, ADV_LOG_PORT);
  g_log_socket.write(reinterpret_cast<const uint8_t*>(text), length);
  g_log_socket.endPacket();
}

// ---- the link ----

// Arduino-ESP32 3.3.9 send_ssl_data retries WANT_* internally. Keep its
// mutual-TLS handshake, but advance established I/O only once per loop.
// NetworkClientSecure's protected sslclient is pinned by platformio.ini.
class PilotTlsClient : public NetworkClientSecure {
 public:
  bool nonblocking() const {
    const int fd = sslclient->socket;
    const int flags = fd >= 0 ? fcntl(fd, F_GETFL, 0) : -1;
    return flags >= 0 && (flags & O_NONBLOCK);
  }

  int read_once(uint8_t* bytes, size_t size) {
    return mbedtls_ssl_read(&sslclient->ssl_ctx, bytes, size);
  }

  int write_once(const char* bytes, size_t size) {
    return mbedtls_ssl_write(&sslclient->ssl_ctx, reinterpret_cast<const uint8_t*>(bytes), size);
  }
};

bool tls_wait(int result) {
  return result == MBEDTLS_ERR_SSL_WANT_READ || result == MBEDTLS_ERR_SSL_WANT_WRITE;
}

PilotTlsClient g_client;
adv::PendingLine<adv::kWireBytes> g_tx;
uint8_t g_rx[adv::MAX_LINE_BYTES];
bool g_linked = false;
uint32_t g_next_connect_ms = 0, g_next_wifi_ms = 0, g_next_tick_ms = 0;
uint32_t g_link_usb_generation = 0;

// Call with the board mutex held.
bool usb_matches(uint32_t generation) {
  return g_usb_ready && !g_hid.failed && generation == g_usb_generation;
}

void drop_link(const char* why, uint32_t now_ms) {
  xSemaphoreTake(g_board_mutex, portMAX_DELAY);
  if (g_board.session()) g_board.drop(now_ms);
  g_wire.clear();
  xSemaphoreGive(g_board_mutex);
  g_tx.clear();
  g_client.stop();
  g_linked = false;
  g_next_connect_ms = now_ms + kReconnectMs;
  g_session[0] = 0;
  log_line("warn", "link lost (%s): output revoked, reconnecting", why);
}

bool open_link(uint32_t usb_generation) {
  // A session is a fresh non-repeating string for every connection (protocol.md).
  uint8_t random[16];
  esp_fill_random(random, sizeof(random));
  char session[33];
  for (size_t i = 0; i < sizeof(random); i++) snprintf(session + 2 * i, 3, "%02x", random[i]);
  g_client.setCACert(ADV_CA_CERT);          // the board checks the PC
  g_client.setCertificate(ADV_DEVICE_CERT);  // and proves itself to it
  g_client.setPrivateKey(ADV_DEVICE_KEY);
  g_client.setHandshakeTimeout(kTlsHandshakeS);
  if (!g_client.connect(ADV_HOST, ADV_PORT, kTlsConnectMs)) {
    log_line("error", "TLS connect to " ADV_HOST " failed");
    g_client.stop();
    return false;
  }
  if (!g_client.nonblocking()) {
    log_line("error", "TLS socket is not nonblocking");
    g_client.stop();
    return false;
  }
  g_tx.clear();
  xSemaphoreTake(g_board_mutex, portMAX_DELAY);
  if (!usb_matches(usb_generation)) {
    xSemaphoreGive(g_board_mutex);
    g_client.stop();
    return false;
  }
  uint32_t now_ms = ms();
  g_wire.clear();  // whatever the link was down for, the PC does not know the session it was said under
  g_board.connect(session, now_ms, ADV_DEVICE_ID, kFwVersion, kCapabilities,
                  sizeof(kCapabilities) / sizeof(kCapabilities[0]));
  xSemaphoreGive(g_board_mutex);
  g_next_tick_ms = now_ms + kTickMs;
  g_link_usb_generation = usb_generation;
  g_linked = true;
  snprintf(g_session, sizeof(g_session), "%s", session);
  log_line("info", "connected");
  return true;
}

const char* read_link() {
  const int size = g_client.read_once(g_rx, sizeof(g_rx));
  if (tls_wait(size)) return nullptr;
  if (size == 0 || size == MBEDTLS_ERR_SSL_PEER_CLOSE_NOTIFY) return "closed by the PC";
  if (size < 0) {
    log_line("warn", "TLS read error %d", size);
    return "TLS read failed";
  }
  const uint32_t now_ms = ms();
  adv::Step steps[kStepSlots];
  xSemaphoreTake(g_board_mutex, portMAX_DELAY);
  size_t count = usb_matches(g_link_usb_generation) ? g_board.feed(g_rx, size, now_ms, steps, kStepSlots) : 0;
  xSemaphoreGive(g_board_mutex);
  for (size_t i = 0; i < count && i < kStepSlots; i++) {
    const adv::Step& step = steps[i];
    if (step.decision == adv::Decision::Renew) continue;  // every tick renews: not worth a datagram
    char reason[96] = "";
    if (step.reason) snprintf(reason, sizeof(reason), " %s", step.reason);
    else if (step.reason_json.is<const char*>()) snprintf(reason, sizeof(reason), " %s", step.reason_json.as<const char*>());
    log_line(step.decision == adv::Decision::Reject ? "warn" : "info", "%s seq %lld%s",
             kDecision[static_cast<int>(step.decision)], static_cast<long long>(step.seq), reason);
  }
  return nullptr;
}

const char* write_link(uint32_t now_ms) {
  xSemaphoreTake(g_board_mutex, portMAX_DELAY);
  const bool ready = usb_matches(g_link_usb_generation) && !g_wire.failed;
  if (ready && !g_tx.active()) {
    // No queued ticks behind a pending write: sign a fresh tick only when
    // eligible to transmit, behind control lines (including HID-gated ACKs).
    if (g_wire.count == 0 && uint32_t(now_ms - g_next_tick_ms) < 0x80000000u) {
      g_board.tick(now_ms);
      g_next_tick_ms = now_ms + kTickMs;
    }
    const size_t size = g_wire.pop_ready(g_hid.confirmed, g_tx.bytes);
    if (size) g_tx.start(size, now_ms);
  }
  xSemaphoreGive(g_board_mutex);
  if (!ready) return "wire queue or USB output failed";
  using State = adv::PendingLine<adv::kWireBytes>::State;
  const State state = g_tx.step(now_ms, kTlsWriteBudgetMs, [](const char* bytes, size_t size) {
    const int written = g_client.write_once(bytes, size);
    if (tls_wait(written)) return 0;
    if (written <= 0) {
      log_line("warn", "TLS write error %d", written);
      return -1;
    }
    return written;
  });
  if (state == State::TimedOut) return "TLS write backpressure timed out";
  if (state == State::Failed) return "TLS write failed";
  return nullptr;
}

// ---- HID ----

uint8_t key_usage(const char* target) { return static_cast<uint8_t>(atoi(target + 4)); }

uint8_t mouse_button(const char* target) {
  return !strcmp(target, "mouse:left") ? MOUSE_LEFT : !strcmp(target, "mouse:right") ? MOUSE_RIGHT : MOUSE_MIDDLE;
}

hid_keyboard_report_t g_keys{};  // only the HID task updates the report state
uint8_t g_buttons = 0;

bool send_keys() {
  return Hid.SendReport(HID_REPORT_ID_KEYBOARD, &g_keys, sizeof(g_keys), kHidReportTimeoutMs);
}

bool send_mouse(int8_t x = 0, int8_t y = 0, int8_t wheel = 0) {
  hid_mouse_report_t report{.buttons = g_buttons, .x = x, .y = y, .wheel = wheel, .pan = 0};
  return Hid.SendReport(HID_REPORT_ID_MOUSE, &report, sizeof(report), kHidReportTimeoutMs);
}

bool send_key(uint8_t usage, bool down) {
  if (usage >= 224 && usage <= 231) {
    uint8_t mask = 1u << (usage - 224);
    if (down) g_keys.modifier |= mask;
    else g_keys.modifier &= ~mask;
  } else if (down) {
    size_t empty = sizeof(g_keys.keycode);
    for (size_t i = 0; i < sizeof(g_keys.keycode); i++) {
      if (g_keys.keycode[i] == usage) return send_keys();
      if (!g_keys.keycode[i] && empty == sizeof(g_keys.keycode)) empty = i;
    }
    if (empty == sizeof(g_keys.keycode)) return false;  // the keyboard descriptor has six non-modifier slots
    g_keys.keycode[empty] = usage;
  } else {
    for (size_t i = 0; i < sizeof(g_keys.keycode); i++)
      if (g_keys.keycode[i] == usage) g_keys.keycode[i] = 0;
  }
  return send_keys();
}

bool send_report(const adv::Report& report) {
  switch (report.kind) {
    case adv::ReportKind::KeyDown: return send_key(key_usage(report.target), true);
    case adv::ReportKind::KeyUp: return send_key(key_usage(report.target), false);
    case adv::ReportKind::MouseDown:
      g_buttons |= mouse_button(report.target);
      return send_mouse();
    case adv::ReportKind::MouseUp:
      g_buttons &= ~mouse_button(report.target);
      return send_mouse();
    case adv::ReportKind::MouseMove: return send_mouse(report.dx, report.dy);
    case adv::ReportKind::MouseWheel:  // one HID notch a step: 120 is what Windows counts as one
      for (int16_t step = 0; step < (report.steps > 0 ? report.steps : -report.steps); step++)
        if (!send_mouse(0, 0, report.steps > 0 ? 120 : -120)) return false;
      return true;
  }
  return false;
}

// Only updated after send_report succeeds; both tasks hold the board mutex.
char g_last_op[20] = "-";
void remember_report(const adv::Report& report) {
  switch (report.display) {
    case adv::DisplayOp::Deferred: return;
    case adv::DisplayOp::Tap: {
      const unsigned key = key_usage(report.target);
      if (key == 40) snprintf(g_last_op, sizeof(g_last_op), "Tap Enter");
      else snprintf(g_last_op, sizeof(g_last_op), "Tap key %u", key);
      return;
    }
    case adv::DisplayOp::Click:
      snprintf(g_last_op, sizeof(g_last_op), "Click %s", report.target + 6);
      return;
    case adv::DisplayOp::Report: break;
  }
  switch (report.kind) {
    case adv::ReportKind::KeyDown:
    case adv::ReportKind::KeyUp:
      snprintf(g_last_op, sizeof(g_last_op), "Key %u %s",
               unsigned(key_usage(report.target)), report.kind == adv::ReportKind::KeyDown ? "down" : "up");
      break;
    case adv::ReportKind::MouseDown:
    case adv::ReportKind::MouseUp:
      snprintf(g_last_op, sizeof(g_last_op), "%s %s", report.target + 6,
               report.kind == adv::ReportKind::MouseDown ? "down" : "up");
      break;
    case adv::ReportKind::MouseMove:
      snprintf(g_last_op, sizeof(g_last_op), "Move %d,%d", int(report.dx), int(report.dy));
      break;
    case adv::ReportKind::MouseWheel:
      snprintf(g_last_op, sizeof(g_last_op), "Wheel %d", int(report.steps));
      break;
  }
}

// Call with the board mutex held. An unknown release is never reported as stopped.
void lose_usb_output(uint32_t now_ms) {
  g_usb_ready = false;
  g_usb_generation++;
  if (g_board.session()) g_board.drop(now_ms);
  g_board.output_lost(now_ms);
  g_hid.clear();
  g_wire.clear();
}

// ---- tasks ----

void hid_task(void*) {
  esp_task_wdt_add(nullptr);
  for (;;) {
    uint32_t now_ms = ms();
    bool mounted = static_cast<bool>(USB);
    xSemaphoreTake(g_board_mutex, portMAX_DELAY);
    g_board.advance_to(now_ms);
    bool lost = g_hid.failed || (g_usb_ready && !mounted);
    if (lost) lose_usb_output(now_ms);
    bool ready = g_usb_ready;
    bool pending = ready && g_hid.count > 0;
    adv::Report report{};
    if (pending) report = g_hid.pop();
    xSemaphoreGive(g_board_mutex);
    if (lost) log_line("error", "USB output unconfirmed: stopped and latched");

    if (mounted && !ready) {
      g_keys = {};
      g_buttons = 0;
      if (send_keys() && send_mouse()) {
        xSemaphoreTake(g_board_mutex, portMAX_DELAY);
        g_usb_ready = true;
        xSemaphoreGive(g_board_mutex);
      }
    } else if (pending) {
      bool confirmed = send_report(report);
      xSemaphoreTake(g_board_mutex, portMAX_DELAY);
      if (confirmed) {
        g_hid.confirmed++;
        remember_report(report);
      } else {
        g_hid.failed = true;
      }
      xSemaphoreGive(g_board_mutex);
    }
    esp_task_wdt_reset();
    vTaskDelay(pdMS_TO_TICKS(1));
  }
}

void key_task(void*) {
  // The local stop key (G0). A press latches a stop at once. Holding it for kResetHoldMs while already
  // latched is the manual reset that clears the latch; the board stays disarmed until the PC arms it afresh.
  esp_task_wdt_add(nullptr);
  bool down = false, resetting = false;
  uint32_t down_ms = 0, changed_ms = ms();
  for (;;) {
    uint32_t now_ms = ms();
    bool pressed = stop_key_down();
    if (pressed != down && now_ms - changed_ms >= kKeyDebounceMs) {
      down = pressed, changed_ms = now_ms;
      resetting = false;
      if (down) {
        xSemaphoreTake(g_board_mutex, portMAX_DELAY);
        resetting = g_board.latched();  // a press while latched is a reset in the making, not another stop
        if (!resetting) g_board.local_stop(now_ms);
        xSemaphoreGive(g_board_mutex);
        if (resetting) down_ms = now_ms;
        else log_line("warn", "local stop key: stopped and latched");
      }
    }
    if (down && resetting && now_ms - down_ms >= kResetHoldMs) {
      xSemaphoreTake(g_board_mutex, portMAX_DELAY);
      bool ready = usb_matches(g_usb_generation);
      if (ready) g_board.reset();
      xSemaphoreGive(g_board_mutex);
      resetting = false;
      if (ready) log_line("info", "local reset: latch cleared, DISARMED until the PC arms again");
      else log_line("warn", "local reset refused: USB output is not ready");
    }
    esp_task_wdt_reset();
    vTaskDelay(pdMS_TO_TICKS(kKeyPollMs));
  }
}

void net_task(void*) {
  esp_task_wdt_add(nullptr);
  WiFi.begin(ADV_WIFI_SSID, ADV_WIFI_PASS);
  uint32_t next_display_ms = 0;
  for (;;) {
    uint32_t now_ms = ms();
    xSemaphoreTake(g_board_mutex, portMAX_DELAY);
    uint32_t usb_generation = g_usb_generation;
    bool usb_ready = usb_matches(usb_generation);
    xSemaphoreGive(g_board_mutex);
    bool wifi_up = WiFi.status() == WL_CONNECTED;
    if (!wifi_up) {
      if (g_linked) drop_link("wifi lost", now_ms);
      if (now_ms >= g_next_wifi_ms) {  // give up on a hopeless attempt and start over
        WiFi.disconnect();
        WiFi.begin(ADV_WIFI_SSID, ADV_WIFI_PASS);
        g_next_wifi_ms = now_ms + kWifiRetryMs;
      }
    } else if (g_linked && (!usb_ready || usb_generation != g_link_usb_generation)) {
      drop_link("USB output unconfirmed", now_ms);
    } else if (!g_linked) {
      if (usb_ready && now_ms >= g_next_connect_ms && !open_link(usb_generation)) g_next_connect_ms = ms() + kReconnectMs;
    } else {
      if (const char* reason = read_link()) drop_link(reason, ms());
    }
    if (g_linked) {
      if (const char* reason = write_link(ms())) drop_link(reason, ms());
    }
    flush_log();
    if (now_ms >= next_display_ms) {
      next_display_ms = now_ms + kDisplayMs;
      char ip[16] = "connecting";
      if (wifi_up) {
        String text = WiFi.localIP().toString();
        snprintf(ip, sizeof(ip), "%s", text.c_str());
      }
      xSemaphoreTake(g_board_mutex, portMAX_DELAY);
      Status status;
      status.ip = ip;
      status.session = g_session;
      status.epoch = g_board.epoch();
      status.armed = g_board.armed();
      status.latched = g_board.latched();
      status.stop_reason = g_board.stop_reason();
      status.held = g_board.held_count();
      status.hid_pending = g_hid.submitted - g_hid.confirmed;
      status.usb_mounted = static_cast<bool>(USB);
      status.last_log = g_last;
      memcpy(status.last_op, g_last_op, sizeof(status.last_op));
      xSemaphoreGive(g_board_mutex);
      show_status(status);  // the strings live on until here
    }
    esp_task_wdt_reset();
    vTaskDelay(pdMS_TO_TICKS(2));
  }
}

}  // namespace

void setup() {
  static_assert(ESP_ARDUINO_VERSION >= ESP_ARDUINO_VERSION_VAL(3, 0, 0), "needs the Arduino-ESP32 3.x USB and TLS API");
  g_board_mutex = xSemaphoreCreateMutex();
  g_logs = xQueueCreate(16, sizeof(LogLine));
  esp_task_wdt_config_t watchdog = {.timeout_ms = 5000, .idle_core_mask = 0, .trigger_panic = true};
  esp_task_wdt_reconfigure(&watchdog);  // a task that hangs reboots the board, and the USB port drops with it
  WiFi.mode(WIFI_STA);
  WiFi.setSleep(false);  // the lease leaves no room for a radio that wakes up late
  g_log_socket.begin(0);
  USB.manufacturerName("wow-ai-assistant");
  USB.productName("Cardputer Adv HID");
  USB.serialNumber(ADV_DEVICE_ID);
  Keyboard.begin();  // both register their interface here, before TinyUSB starts
  Mouse.begin();
  USB.begin();
  board_begin();
  xTaskCreatePinnedToCore(hid_task, "hid", 6144, nullptr, 10, nullptr, 1);
  xTaskCreatePinnedToCore(key_task, "key", 3072, nullptr, 11, nullptr, 1);
  xTaskCreatePinnedToCore(net_task, "net", 16384, nullptr, 5, nullptr, 0);
}

void loop() { vTaskDelay(portMAX_DELAY); }  // everything runs in its own task
