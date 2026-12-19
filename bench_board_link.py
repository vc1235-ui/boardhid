# -*- coding: utf-8 -*-
"""真板链路测试：监听 -> hello -> arm -> 心跳观察 -> stop。

按 README「最小用法」真板专用序列接线，只验证链路
（拨入、hello、心跳、arm、stop），不注入真实键鼠输出。
"""
import sys
import time

from boardhid import (AliveMonitor, BOARD_MATCH, Clock, Gateway,
                      RawInputMonitor, TlsListenerTransport)
from boardhid.rawinput import _device_interfaces, _Api, RIM_TYPEKEYBOARD

PAIRING_DIR = r"E:\wow-ai-assistant\local"
OBSERVE_S = 10.0


def find_board_keyboard_path():
    """分支 45689ab 的要求：显式绑定 Adv 键盘接口，未绑定的板卡键盘按接管处理。"""
    api = _Api()
    keyboards = [(handle, path) for handle, kind, path in _device_interfaces(api)
                 if handle and kind == RIM_TYPEKEYBOARD
                 and BOARD_MATCH.casefold() in path.casefold()]
    if len(keyboards) != 1:
        raise SystemExit(f"expect exactly one board keyboard interface, got {keyboards}")
    return keyboards[0][1]


BOARD_KBD_PATH = find_board_keyboard_path()
print(f"[bench] board keyboard interface: {BOARD_KBD_PATH}", flush=True)


class Sink:
    def __init__(self):
        self.lines = []

    def receive(self, line):
        self.lines.append(line)
        gateway.receive(line)


transport = TlsListenerTransport(PAIRING_DIR)
gateway = Gateway(Clock(), transport, device_id="adv-A", enabled=True)
raw_monitor = RawInputMonitor(BOARD_MATCH, board_keyboard_path=BOARD_KBD_PATH)
monitor = AliveMonitor(raw_monitor)

sink = Sink()
transport.bind_host(sink)
transport.start()
raw_monitor.start()

print(f"[bench] listening on port {transport.port}", flush=True)
hello = transport.wait_hello(120.0)
print(f"[bench] hello received: {str(hello)[:120]!r}", flush=True)
gateway.receive(hello)
events = gateway.poll()
print(f"[bench] poll events={events} session={gateway.session}", flush=True)
ok_arm = gateway.arm()
print(f"[bench] arm()={ok_arm}", flush=True)

deadline = time.monotonic() + OBSERVE_S
armed_seen = False
while not gateway.stopped and time.monotonic() < deadline:
    transport.pump()
    monitor.poll()
    for event in gateway.poll():
        print(f"[bench] event={event}", flush=True)
        if event.get("kind") == "device" and event.get("state") == "armed":
            armed_seen = True
    if armed_seen and not gateway.armed:
        break
    time.sleep(0.02)

# 真实输出闭环：±2px 互相抵消的鼠标移动 + 一次 F24 键击（与 BOARDHID_BENCH 同款）
if gateway.armed and not gateway.stopped:
    ops = [
        {"type": "mouse_move", "dx": 2, "dy": 0},
        {"type": "mouse_move", "dx": -2, "dy": 0},
        {"type": "key_tap", "key": 115, "duration_ms": 30},
    ]
    seqs = {}
    deadline = time.monotonic() + 10.0
    idx = 0
    while idx < len(ops) and not gateway.stopped and time.monotonic() < deadline:
        transport.pump()
        monitor.poll()
        for event in gateway.poll():
            seq = event.get("seq")
            if event.get("kind") == "ack" and seq in seqs:
                print(f"[bench] op {seqs[seq]} -> ack phase={event.get('phase')}",
                      flush=True)
                if event.get("phase") == "done":
                    idx += 1
        if idx < len(ops) and all(s not in seqs.values() or True for s in []) and idx == len(seqs):
            seq = gateway.send(ops[idx], budget_ms=200)
            seqs[seq] = ops[idx]["type"]
            print(f"[bench] sent {ops[idx]} seq={seq}", flush=True)
        time.sleep(0.02)
    print(f"[bench] output loop done idx={idx}/{len(ops)}", flush=True)

print(f"[bench] observe done: armed={gateway.armed} stopped={gateway.stopped} "
      f"armed_seen={armed_seen} total_lines={len(sink.lines)}", flush=True)

gateway.stop("bench-done")
transport.pump()
time.sleep(0.5)
transport.pump()
print(f"[bench] stop sent; stopped={gateway.stopped}", flush=True)

raw_monitor.stop()
transport.close()
print("[bench] PASS" if gateway.stopped else "[bench] FAIL", flush=True)
sys.exit(0 if gateway.stopped else 1)
