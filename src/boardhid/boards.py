"""Virtual Cardputer Adv board: the device side of protocol v1 (wow-ai-assistant docs/protocol.md).

The board validates sessions, epochs, sequence numbers, ticket ages and the op
schema exactly as the protocol text demands, drives HID output events through an
optional callback, and keeps its own timers (tap release, force release, lease)
so that releases never wait on the network. Timers use clock.call_later when the
clock provides it (VirtualClock) and are checked lazily on receive/take_outbound/
held otherwise (a plain Clock, e.g. inside the TCP flush loop).
"""

import uuid
from itertools import count

from boardhid.gateway import PROTOCOL_V, TICKET_AGE_LIMIT_MS, load_cmd_validator

TICK_MS = 100        # tick period; the board records the issue time of every ticket
LEASE_MS = 1500      # without a valid renewal for this long -> local stop (2 s disconnect budget)


def _is_int(value):
    return isinstance(value, int) and not isinstance(value, bool)


class VirtualBoard:
    def __init__(self, clock, output=None):
        self._clock = clock
        self._output = output
        self._validator = load_cmd_validator()
        self._history = []               # HID output events, in order
        self._out = []                   # protocol messages pending delivery to the host
        self._timers = []
        self._order = count()
        self._use_clock_timers = hasattr(clock, "call_later")
        self.device_id = "virtual-cardputer-adv"
        self.fw_version = "v1-sim"
        self.capabilities = ["key_tap", "key_down", "key_up", "combo", "mouse_move",
                             "mouse_wheel", "mouse_click", "mouse_down", "mouse_up", "release_all"]
        self.session = None
        self.epoch = 0                   # current/last armed epoch, 0 before the first arm
        self.armed = False
        self.latched = False             # local stop latches until the operator resets
        self._closed = False
        self._last_epoch = 0
        self._epoch_had_cmds = False      # any cmd accepted in the current epoch
        self._next_seq = 1
        self._ack_cache = {}             # seq -> {"op": op, "ack": latest recorded ack}
        self._tickets = {}               # ticket -> issue time on the board clock
        self._ticket_no = 0
        self._last_renewed = 0           # last ticket used for a lease renewal
        self._lease_timer = None
        self._tick_timer = None
        self._held = set()               # "key:4" / "button:left"
        self._holds = {}                 # target -> {"timer": entry|None, "flow_seq": seq|None}
        self._flows = {}                 # seq -> {"members": [...], "pending": int, "timer": entry}

    # -- lifecycle ----------------------------------------------------------

    def start(self):
        """New connection: fresh session, hello, DISARMED, tick loop. Returns the hello line(s)."""
        if self._tick_timer is not None and not self._closed:
            raise ValueError("board already started; call close() first")
        self._closed = False
        self.session = uuid.uuid4().hex[:12]
        self.epoch = 0
        self._last_epoch = 0
        self._epoch_had_cmds = False
        self.armed = False
        # 无线重连不等于复位: only reset() clears the operator latch
        self._next_seq = 1
        self._ack_cache.clear()
        self._tickets.clear()
        self._ticket_no = 0
        self._last_renewed = 0
        self._cancel_lease()
        self._emit({"v": PROTOCOL_V, "kind": "hello", "session": self.session, "epoch": 0,
                    "device_id": self.device_id, "fw_version": self.fw_version,
                    "capabilities": list(self.capabilities)})
        self._schedule_tick()
        return self._drain_out()

    def close(self):
        """Transport gone: the board must stop locally instead of trusting the network."""
        if self._closed:
            return
        self._fire_due()
        if self._tick_timer is not None:
            self._cancel_timer(self._tick_timer)
            self._tick_timer = None
        if self.armed:
            self._local_stop("transport_closed", latched=True)
        else:
            self._cancel_lease()
        self._closed = True

    def reset(self):
        """Operator action on the device: clears the latch, back to DISARMED."""
        self._fire_due()
        if self._closed:
            return
        if self.armed:
            self._local_stop("operator_reset", latched=False)
        self.latched = False

    # -- board API ------------------------------------------------------------

    def receive(self, line):
        """Handle one host line; return the messages for the host, in order."""
        if self._closed or not isinstance(line, dict):
            return []
        self._fire_due()
        self._handle(line)
        return self._drain_out()

    def take_outbound(self):
        """Drain messages produced by board timers (ticks, lease stops) since last call."""
        self._fire_due()
        return self._drain_out()

    def corrupt_input(self, reason):
        """Transport-level violation (overlong line, undecodable bytes, bad JSON)."""
        if self._closed:
            return
        self._fire_due()
        if self.armed:
            self._local_stop(reason, latched=True)

    def held(self):
        """Currently held targets as \"key:<usage id>\" / \"button:<name>\" strings."""
        self._fire_due()
        return {f"{kind}:{value}" for kind, value in self._held}

    def history(self):
        return list(self._history)

    # -- timers: clock.call_later when available, lazy sweep otherwise ---------

    def _after(self, delay_ms, fn):
        entry = {"deadline": self._clock.now_ms() + delay_ms, "order": next(self._order),
                 "fn": fn, "fired": False, "cancelled": False, "clock_entry": None}
        self._timers.append(entry)
        if self._use_clock_timers:
            entry["clock_entry"] = self._clock.call_later(delay_ms, self._fire_due)
        return entry

    def _cancel_timer(self, entry):
        entry["cancelled"] = True
        if entry["clock_entry"] is not None:
            self._clock.cancel(entry["clock_entry"])

    def _fire_due(self):
        now = self._clock.now_ms()
        due = sorted((entry for entry in self._timers
                      if not entry["cancelled"] and not entry["fired"] and entry["deadline"] <= now),
                     key=lambda entry: (entry["deadline"], entry["order"]))
        for entry in due:
            if entry["cancelled"]:        # a handler cancelled it while we were firing
                continue
            entry["fired"] = True
            entry["fn"]()
        self._timers = [entry for entry in self._timers if not entry["fired"] and not entry["cancelled"]]

    # -- message handling -------------------------------------------------------

    def _handle(self, line):
        if not _is_int(line.get("v")) or line["v"] != PROTOCOL_V:
            # an ENABLED device performs a latching local stop on protocol violations
            if self.armed:
                self._local_stop("bad_version", latched=True)
            return
        kind = line.get("kind")
        if kind not in ("arm", "heartbeat", "cmd", "stop"):
            if self.armed:
                self._local_stop("unknown_kind", latched=True)
            return
        if line.get("session") != self.session:
            if self.armed:
                self._local_stop("foreign_session", latched=True)
            return
        if kind == "stop":
            # stop has top priority and is repeatable; the session is the only gate
            self._local_stop(line.get("reason") or "host_stop", latched=False, force_reply=True)
            return
        epoch = line.get("epoch")
        if self.armed:
            if epoch == self.epoch:
                self._dispatch(kind, line)
            elif _is_int(epoch) and epoch < self.epoch:
                pass  # old-epoch normal messages are refused; stale retransmits drop
            else:
                self._local_stop("epoch_mismatch", latched=True)
        elif kind == "arm":
            self._handle_arm(line)
        elif kind == "cmd":
            if _is_int(line.get("seq")):
                self._reject(line["seq"], "not_armed")
        # heartbeat while disarmed: nothing to renew

    def _dispatch(self, kind, line):
        if kind == "arm":
            self._handle_arm(line)
        elif kind == "heartbeat":
            self._handle_heartbeat(line)
        else:
            self._handle_cmd(line)

    def _handle_arm(self, line):
        # arm only with no local latch; a re-sent identical arm must not reset the seq
        if self.latched:
            return
        epoch = line.get("epoch")
        if not _is_int(epoch):
            return
        if self.armed and epoch == self.epoch:
            self._emit({"v": PROTOCOL_V, "kind": "armed", "session": self.session, "epoch": epoch})
            return
        if epoch < self._last_epoch:
            return  # stale arm
        if epoch == self._last_epoch and self._epoch_had_cmds:
            return  # an epoch that already executed commands cannot be resurrected
        # re-arming the last epoch is idempotent while it stayed unused (stop raced arm)
        self.epoch = epoch
        self._last_epoch = epoch
        self.armed = True
        self._next_seq = 1                 # the first command of every epoch is seq=1
        self._ack_cache.clear()
        self._last_renewed = 0
        self._epoch_had_cmds = False
        self._renew_lease()
        self._emit({"v": PROTOCOL_V, "kind": "armed", "session": self.session, "epoch": epoch})

    def _handle_heartbeat(self, line):
        # only a fresh, never-renewed, increasing ticket with age <= 250 ms renews
        ticket = line.get("ticket")
        if not _is_int(ticket) or ticket <= self._last_renewed:
            return
        issued = self._tickets.get(ticket)
        if issued is None or self._clock.now_ms() - issued > TICKET_AGE_LIMIT_MS:
            return
        self._last_renewed = ticket
        self._renew_lease()

    def _handle_cmd(self, line):
        seq = line.get("seq")
        if not _is_int(seq):
            return
        cached = self._ack_cache.get(seq)
        if cached is not None:
            if line.get("op") == cached["op"]:
                # same seq, same content: re-send the recorded ack, never re-output
                self._emit(cached["ack"])
            else:
                self._reject(seq, "seq_conflict")
            return
        if seq < self._next_seq:
            self._reject(seq, "seq_replay")     # old seq beyond the cache
            return
        if seq > self._next_seq:
            self._reject(seq, "seq_gap")
            return
        ticket = line.get("ticket")
        issued = self._tickets.get(ticket) if _is_int(ticket) else None
        if issued is None:
            self._reject(seq, "ticket_unknown")
            return
        age = self._clock.now_ms() - issued
        limit = line.get("ticket_age_limit_ms")
        # ticket age is computed on the board clock, against 250 ms and the limit
        if age > TICKET_AGE_LIMIT_MS or (_is_int(limit) and age > limit):
            self._reject(seq, "ticket_expired")
            return
        if self._validator is None or not self._validator.is_valid(line):
            self._reject(seq, "op_violates_schema")
            return
        self._ack(seq, "accepted")          # accepted: checks passed, board owns execution
        self._epoch_had_cmds = True
        self._ack_cache[seq] = {"op": line.get("op"), "ack": self._out[-1]}
        self._prune_cache()
        self._next_seq = seq + 1
        self._apply_op(seq, line["op"])

    # -- HID output ---------------------------------------------------------

    def _apply_op(self, seq, op):
        kind = op["type"]
        if kind == "key_tap":
            self._start_flow(seq, [("key", op["key"])], op["duration_ms"])
        elif kind == "combo":
            self._start_flow(seq, [("key", key) for key in op["keys"]], op["duration_ms"])
        elif kind == "mouse_click":
            self._start_flow(seq, [("button", op["button"])], op["duration_ms"])
        elif kind == "key_down":
            self._press(("key", op["key"]), op["max_hold_ms"], flow_seq=None)
            self._done(seq)              # a down's done means the press report went out
        elif kind == "mouse_down":
            self._press(("button", op["button"]), op["max_hold_ms"], flow_seq=None)
            self._done(seq)
        elif kind == "key_up":
            self._release(("key", op["key"]))
            self._done(seq)
        elif kind == "mouse_up":
            self._release(("button", op["button"]))
            self._done(seq)
        elif kind == "mouse_move":
            self._out_event({"type": "move", "dx": op["dx"], "dy": op["dy"]})
            self._done(seq)
        elif kind == "mouse_wheel":
            self._out_event({"type": "wheel", "steps": op["steps"]})
            self._done(seq)
        elif kind == "release_all":
            self._release_everything(end_flows=True)
            self._done(seq)

    def _start_flow(self, seq, members, duration_ms):
        # tap/combo/click release at duration_ms; done when the output flow ends
        for target in members:
            self._press(target, max_hold_ms=None, flow_seq=seq)
        timer = self._after(duration_ms, lambda: self._finish_flow(seq))
        self._flows[seq] = {"members": members, "pending": len(members), "timer": timer}

    def _press(self, target, max_hold_ms, flow_seq):
        kind, value = target
        self._out_event({"type": kind, kind: value, "down": True})
        self._held.add(target)
        if target in self._holds:
            return  # a repeated down must not extend the old deadline
        record = {"timer": None, "flow_seq": flow_seq}
        if max_hold_ms is not None:
            # downs are force-released by a board timer within max_hold_ms
            record["timer"] = self._after(max_hold_ms, lambda: self._force_release(target, record))
        self._holds[target] = record

    def _force_release(self, target, record):
        if self._holds.get(target) is record:
            self._release(target)

    def _release(self, target):
        if target not in self._held:
            return
        kind, value = target
        self._out_event({"type": kind, kind: value, "down": False})
        self._held.discard(target)
        record = self._holds.pop(target, None)
        if record is not None:
            if record["timer"] is not None:
                self._cancel_timer(record["timer"])
            if record["flow_seq"] is not None:
                self._flow_member_done(record["flow_seq"])

    def _flow_member_done(self, seq):
        flow = self._flows.get(seq)
        if flow is None:
            return
        flow["pending"] -= 1
        if flow["pending"] <= 0:
            self._cancel_timer(flow["timer"])
            del self._flows[seq]
            self._done(seq)              # flow ended: every member is released

    def _finish_flow(self, seq):
        flow = self._flows.get(seq)
        if flow is not None:
            for target in flow["members"]:
                self._release(target)
            # a member pre-held by another action never decremented this flow
            if self._flows.pop(seq, None) is not None:
                self._done(seq)

    def _release_everything(self, end_flows):
        # release_all drops keys and mouse buttons
        self._out_event({"type": "release_all"})
        for seq, flow in list(self._flows.items()):
            self._cancel_timer(flow["timer"])
            del self._flows[seq]
            if end_flows:
                self._done(seq)
        for record in self._holds.values():
            if record["timer"] is not None:
                self._cancel_timer(record["timer"])
        self._holds.clear()
        self._held.clear()

    # -- stops, lease, ticks ---------------------------------------------------

    def _local_stop(self, reason, latched, force_reply=False):
        self._cancel_lease()
        was_armed = self.armed
        if was_armed:
            self._disarm(end_flows=False)   # stop and latch take precedence over dedupe
        self.latched = self.latched or latched
        if was_armed or force_reply:
            self._emit({"v": PROTOCOL_V, "kind": "stopped", "session": self.session,
                        "epoch": self.epoch, "reason": reason})

    def _disarm(self, end_flows):
        self._release_everything(end_flows=end_flows)
        self.armed = False

    def _renew_lease(self):
        self._cancel_lease()
        self._lease_timer = self._after(LEASE_MS, lambda: self._local_stop("lease_lost", latched=True))

    def _cancel_lease(self):
        if self._lease_timer is not None:
            self._cancel_timer(self._lease_timer)
            self._lease_timer = None

    def _schedule_tick(self):
        # ticks carry the board's monotonic counter; the issue time is recorded
        self._ticket_no += 1
        self._tickets[self._ticket_no] = self._clock.now_ms()
        # shortcut: tickets older than 10 s are forgotten, so a replayed heartbeat that
        # old is refused as unknown instead of as a repeat — same observable outcome;
        # revisit if a session can outlive the 250 ms age check by minutes
        stale = self._clock.now_ms() - 10_000
        self._tickets = {ticket: at for ticket, at in self._tickets.items() if at >= stale}
        self._emit({"v": PROTOCOL_V, "kind": "tick", "session": self.session,
                    "epoch": self.epoch, "ticket": self._ticket_no})
        self._tick_timer = self._after(TICK_MS, self._schedule_tick)

    # -- acks and emission -------------------------------------------------------

    def _ack(self, seq, phase, reason=None):
        message = {"v": PROTOCOL_V, "kind": "ack", "session": self.session,
                   "epoch": self.epoch, "seq": seq, "phase": phase}
        if reason is not None:
            message["reason"] = reason
        self._emit(message)

    def _reject(self, seq, reason):
        self._ack(seq, "rejected", reason=reason)

    def _done(self, seq):
        self._ack(seq, "done")
        cached = self._ack_cache.get(seq)
        if cached is not None:
            cached["ack"] = self._out[-1]    # the latest recorded ack for this seq

    def _prune_cache(self):
        # only the current and previous result are kept
        while len(self._ack_cache) > 2:
            del self._ack_cache[min(self._ack_cache)]

    def _emit(self, message):
        self._out.append(message)

    def _drain_out(self):
        messages, self._out = self._out, []
        return messages

    def _out_event(self, event):
        self._history.append(event)
        if self._output is not None:
            self._output(event)
