import asyncio
from pathlib import Path
import shutil
import socket
import struct
import subprocess
import tempfile
import threading
import time
import unittest
from unittest import mock

from boardhid import gateway as gateway_module
from boardhid.clock import Clock, VirtualClock
from boardhid.gateway import Gateway, load_cmd_validator
from boardhid.boards import VirtualBoard
from boardhid.rawinput import AliveMonitor, is_foreign_input
from boardhid.transport import (InProcessTransport, LINE_LIMIT, TcpTransport, encode_line,
                            serve_board, ssl_client_context, ssl_server_context,
                            WRITE_BUFFER_CAP)

TAP = {"type": "key_tap", "key": 4, "duration_ms": 60}
HOLD = {"type": "key_down", "key": 4, "max_hold_ms": 1000}


class Harness:
    """Gateway + VirtualBoard joined by an in-process transport on a VirtualClock."""

    def __init__(self, latency_ms=0, enabled=True):
        self.clock = VirtualClock()
        self.transport = InProcessTransport(self.clock, latency_ms=latency_ms)
        self.gateway = Gateway(self.clock, self.transport, device_id="virtual-cardputer-adv",
                               enabled=enabled)
        self.transport.bind_host(self.gateway)
        self.board = VirtualBoard(self.clock)
        self.transport.bind_board(self.board)
        self.transport.start_board()

    def poll(self):
        return self.gateway.poll()

    def arm(self):
        assert self.gateway.arm(), "gateway refused to arm"
        self.transport.pump()
        return self.poll()

    def settle(self, ms):
        self.clock.advance(ms)
        self.transport.pump()
        return self.poll()

    def kinds(self, events):
        return [(event["kind"], event.get("state") or event.get("phase")) for event in events]


class RecordingBoard:
    """Duck-typed board wrapper that records every line handed to the board."""

    def __init__(self, inner):
        self.inner = inner
        self.received = []

    def start(self):
        return self.inner.start()

    def receive(self, line):
        self.received.append(line)
        return self.inner.receive(line)

    def take_outbound(self):
        return self.inner.take_outbound()


class _FakeTransport:
    """Writer.transport stand-in with a controllable write-buffer size."""

    def __init__(self, size=0):
        self.size = size

    def get_write_buffer_size(self):
        return self.size


class DropDoneOnce:
    """Sink wrapper that swallows the first done ack, simulating ack loss (F04)."""

    def __init__(self, inner):
        self.inner = inner
        self.dropped = False

    def receive(self, line):
        if (not self.dropped and isinstance(line, dict)
                and line.get("kind") == "ack" and line.get("phase") == "done"):
            self.dropped = True
            return
        self.inner.receive(line)


class FullSessionTest(unittest.TestCase):
    def test_full_normal_session(self):
        h = Harness()
        self.assertEqual(h.kinds(h.poll()), [("device", "disarmed")])
        self.assertEqual(h.kinds(h.arm()), [("device", "armed")])
        self.assertTrue(h.board.armed)
        self.assertEqual(h.board.epoch, 1)
        self.assertEqual(h.settle(100), [])          # tick 2 -> heartbeat, no runner events
        self.assertEqual(h.board._last_renewed, 2)   # heartbeat renewed the lease
        seq = h.gateway.send(TAP, budget_ms=100)
        self.assertEqual(seq, 1)
        self.assertEqual(h.kinds(h.settle(0)), [("ack", "accepted")])
        self.assertEqual(h.kinds(h.settle(60)), [("ack", "done")])
        self.assertEqual(h.board.held(), set())
        self.assertEqual(h.board.history(),
                         [{"type": "key", "key": 4, "down": True},
                          {"type": "key", "key": 4, "down": False}])
        h.gateway.stop("operator")
        self.assertEqual(h.kinds(h.poll()), [("device", "stopped")])
        self.assertFalse(h.board.armed)
        self.assertFalse(h.gateway.armed)
        self.assertEqual(h.gateway.stop_reason, "operator")

    def test_reconnect_hello_adopts_new_session(self):
        h = Harness()
        h.arm()
        h.settle(0)
        old_session = h.gateway.session
        h.board.close()                   # TCP-style drop while armed
        hello, = [m for m in h.board.start() if m["kind"] == "hello"]  # reconnect
        h.gateway.receive(hello)          # the transport hands the new hello over
        events = h.poll()
        self.assertEqual(h.kinds(events), [("device", "stopped"), ("device", "disarmed")])
        self.assertEqual(events[0]["reason"], "reconnect")
        self.assertNotEqual(h.gateway.session, old_session)
        self.assertFalse(h.gateway.armed)


class FailureCasesTest(unittest.TestCase):
    def test_f03_network_down_releases_held_key_by_lease(self):
        h = Harness()
        h.arm()
        h.settle(0)
        self.assertEqual(h.gateway.send(HOLD, budget_ms=100), 1)
        h.settle(0)                                   # accepted + done (press report), key held
        self.assertEqual(h.board.held(), {"key:4"})
        h.settle(50)
        h.transport.cut()                             # silent loss at t=51, no close signal
        released_at = None
        while h.clock.now_ms() < 2000:
            h.clock.advance(10)
            h.poll()
            if released_at is None and not h.board.held():
                released_at = h.clock.now_ms()
        # lease: last valid renewal at t=0, so the board releases on its own at 1500 ms,
        # well inside the 2 s disconnect budget. The host diagnoses the 1 s session
        # silence as link_lost, but its stop cannot reach the board either way.
        self.assertIsNotNone(released_at)
        self.assertLessEqual(released_at, 1550)
        self.assertFalse(h.board.armed)
        self.assertTrue(h.board.latched)
        self.assertTrue(h.gateway.stopped)
        self.assertEqual(h.gateway.stop_reason, "link_lost")

    def test_f04_lost_done_ack_duplicate_cmd_outputs_once(self):
        h = Harness()
        h.arm()
        h.transport.bind_host(DropDoneOnce(h.gateway))
        self.assertEqual(h.gateway.send(TAP, budget_ms=100), 1)
        h.settle(0)
        h.settle(61)                                  # tap released at 60, done dropped
        seq = h.gateway.send(dict(TAP), budget_ms=100)
        self.assertEqual(seq, 1)                      # identical content: same-seq retransmit
        events = h.settle(0)
        self.assertEqual(h.kinds(events), [("ack", "done")])
        downs = [e for e in h.board.history() if e["type"] == "key" and e["key"] == 4 and e["down"]]
        ups = [e for e in h.board.history() if e["type"] == "key" and e["key"] == 4 and not e["down"]]
        self.assertEqual(len(downs), 1)
        self.assertEqual(len(ups), 1)
        self.assertIsNone(h.gateway.inflight)

    def test_f05_capture_freeze_stops_with_capture_stale(self):
        h = Harness()
        h.arm()
        self.assertEqual(h.gateway.send(HOLD, budget_ms=100), 1)
        h.settle(0)
        self.assertEqual(h.board.held(), {"key:4"})
        renewed = h.board._last_renewed
        h.gateway.set_health("capture", False)
        events = h.poll()
        self.assertEqual(h.kinds(events), [("device", "stopped")])
        self.assertEqual(events[0]["reason"], "capture_stale")
        self.assertEqual(h.board.held(), set())
        self.assertFalse(h.board.armed)
        h.settle(200)
        self.assertEqual(h.board._last_renewed, renewed)  # no heartbeat while unhealthy

    def test_f06_late_command_from_old_session_after_stop(self):
        h = Harness()
        h.arm()
        h.settle(0)
        h.gateway.stop("operator")
        h.poll()
        history_before = list(h.board.history())
        foreign = {"v": 1, "kind": "cmd", "session": "A", "epoch": 1, "seq": 9, "ticket": 1,
                   "ticket_age_limit_ms": 250, "op": dict(TAP)}
        self.assertEqual(h.board.receive(dict(foreign)), [])     # other session: ignored
        stale = dict(foreign, session=h.board.session, epoch=h.board.epoch, seq=2)
        replies = h.board.receive(stale)
        self.assertEqual(replies[0]["phase"], "rejected")
        self.assertEqual(replies[0]["reason"], "not_armed")
        self.assertEqual(h.board.history(), history_before)      # zero new outputs
        self.assertFalse(h.board.armed)
        self.assertIsNone(h.gateway.send(dict(TAP), budget_ms=100))  # gateway refuses too

    def test_f07_operator_takeover_stops_and_drops_late_commands(self):
        h = Harness()
        h.arm()
        h.gateway.set_health("takeover", False)
        events = h.poll()
        self.assertEqual(events[0]["reason"], "takeover_stale")
        self.assertIsNone(h.gateway.send(dict(TAP), budget_ms=100))
        self.assertEqual(h.board.held(), set())
        self.assertFalse(h.board.armed)

    def test_f08_focus_change_stops_and_drops_late_commands(self):
        h = Harness()
        h.arm()
        self.assertEqual(h.gateway.send(HOLD, budget_ms=100), 1)
        h.settle(0)
        h.gateway.set_health("focus", False)
        events = h.poll()
        self.assertEqual(events[0]["reason"], "focus_stale")
        self.assertIsNone(h.gateway.send(dict(TAP), budget_ms=100))
        self.assertEqual(h.board.history()[-1], {"type": "release_all"})
        self.assertFalse(h.board.armed)

    def test_f09_late_ticket_rejected(self):
        h = Harness()
        h.arm()
        h.settle(0)
        h.clock.advance(280)
        self.assertIsNone(h.gateway.send(dict(TAP), budget_ms=100))  # gateway pre-refuses
        self.assertEqual(h.board.history(), [])
        h.transport.pump()
        cmd = {"v": 1, "kind": "cmd", "session": h.board.session, "epoch": h.board.epoch,
               "seq": 1, "ticket": 1, "ticket_age_limit_ms": 250, "op": dict(TAP)}
        replies = h.board.receive(cmd)                # same message injected at the board
        self.assertEqual(replies[0]["phase"], "rejected")
        self.assertEqual(replies[0]["reason"], "ticket_expired")
        self.assertEqual(h.board.history(), [])


class DropArmed:
    """Sink wrapper that swallows armed lines, simulating an arm reply that never
    arrives (lossy link); everything else passes through to the gateway."""

    def __init__(self, inner):
        self.inner = inner

    def receive(self, line):
        if isinstance(line, dict) and line.get("kind") == "armed":
            return
        self.inner.receive(line)


class ArmTimeoutTest(unittest.TestCase):
    def test_arm_without_armed_stops_after_500_ms(self):
        h = Harness()
        h.poll()                                      # hello: session adopted
        h.transport.bind_host(DropArmed(h.gateway))
        self.assertTrue(h.gateway.arm())
        h.clock.advance(10)
        h.transport.pump()                            # arm delivered; the reply is dropped
        self.assertTrue(h.board.armed)                # the board did arm; the host cannot see it
        events = h.settle(491)                        # t=501: past the 500 ms arm budget
        stopped = [e for e in events if e.get("kind") == "device" and e["state"] == "stopped"]
        self.assertEqual(stopped[0]["reason"], "arm_timeout")
        # the host's stop still reaches the board and disarms it
        self.assertFalse(h.board.armed)
        # a late armed cannot re-arm a stopped gateway
        h.gateway.receive({"v": 1, "kind": "armed", "session": h.gateway.session, "epoch": 1})
        self.assertFalse(h.gateway.armed)
        self.assertIsNone(h.gateway.send(dict(TAP), budget_ms=100))

    def test_armed_in_time_never_triggers_arm_timeout(self):
        h = Harness()
        h.poll()
        h.arm()                                       # armed comes back immediately
        events = h.settle(600)
        self.assertEqual([e for e in events if e.get("state") == "stopped"], [])
        self.assertTrue(h.gateway.armed)


class LinkLostTest(unittest.TestCase):
    def test_session_silence_over_1000_ms_stops_with_link_lost(self):
        h = Harness()
        h.poll()
        h.arm()
        h.settle(0)
        h.transport.cut()                             # ticks stop arriving; nothing says why
        events = h.settle(1000)
        self.assertEqual([e for e in events if e.get("state") == "stopped"], [])  # 1000 is not over
        events = h.settle(1)
        stopped = [e for e in events if e.get("kind") == "device" and e["state"] == "stopped"]
        self.assertEqual(stopped[0]["reason"], "link_lost")
        self.assertIsNone(h.gateway.send(dict(TAP), budget_ms=100))

    def test_fresh_ticks_keep_the_session_alive(self):
        h = Harness()
        h.poll()
        h.arm()
        for _ in range(15):                           # 1.5 s of ticks at the 100 ms cadence
            h.settle(100)
        self.assertFalse(h.gateway.stopped)
        self.assertTrue(h.gateway.armed)

    def test_no_session_no_link_check(self):
        # without an adopted session (hello refused) the watchdog must stay off
        clock = VirtualClock()
        transport = InProcessTransport(clock)
        gateway = Gateway(clock, transport, device_id="pair-42")
        transport.bind_host(gateway)
        board = VirtualBoard(clock)
        transport.bind_board(board)
        transport.start_board()
        gateway.poll()                                # hello from another device: ignored
        clock.advance(5000)
        self.assertEqual(gateway.poll(), [])
        self.assertIsNone(gateway.session)
        self.assertIsNone(gateway.stop_reason)


class BoardRulesTest(unittest.TestCase):
    def _armed_board(self):
        clock = VirtualClock()
        board = VirtualBoard(clock)
        board.start()
        board._drain_out()
        board.receive({"v": 1, "kind": "arm", "session": board.session, "epoch": 1})
        board._drain_out()
        return clock, board

    def _cmd(self, board, seq, ticket, op, limit=250):
        return {"v": 1, "kind": "cmd", "session": board.session, "epoch": board.epoch,
                "seq": seq, "ticket": ticket, "ticket_age_limit_ms": limit, "op": op}

    def test_repeated_heartbeat_does_not_extend_the_lease(self):
        clock, board = self._armed_board()
        self.assertEqual(board.receive({"v": 1, "kind": "heartbeat", "session": board.session,
                                        "epoch": 1, "ticket": 1}), [])
        clock.advance(100)                            # tick 2 issued at 100
        board._drain_out()
        self.assertEqual(board.receive({"v": 1, "kind": "heartbeat", "session": board.session,
                                        "epoch": 1, "ticket": 2}), [])
        clock.advance(100)                            # tick 3 at 200
        board._drain_out()
        board.receive({"v": 1, "kind": "heartbeat", "session": board.session,
                       "epoch": 1, "ticket": 1})      # replay of ticket 1: refused
        clock.advance(500)                            # t=700, ticks keep being issued
        board._drain_out()
        # hold a key whose own max_hold deadline (1700) lies beyond the lease deadline
        hold = self._cmd(board, 1, board._ticket_no,
                         {"type": "key_down", "key": 4, "max_hold_ms": 1000})
        self.assertEqual([m["phase"] for m in board.receive(hold)], ["accepted", "done"])
        self.assertEqual(board.held(), {"key:4"})
        clock.advance(900)                            # lease from renewal at t=100 ends at 1600
        stopped = [m for m in board.take_outbound() if m["kind"] == "stopped"]
        self.assertEqual(len(stopped), 1)
        self.assertEqual(stopped[0]["reason"], "lease_lost")
        self.assertFalse(board.armed)
        self.assertTrue(board.latched)
        self.assertEqual(board.held(), set())         # released by the lease, not by max_hold

    def test_seq_gap_conflict_and_replay(self):
        clock, board = self._armed_board()
        board.receive({"v": 1, "kind": "heartbeat", "session": board.session,
                       "epoch": 1, "ticket": 1})
        self.assertEqual(board.receive(self._cmd(board, 2, 1, dict(TAP)))[0]["reason"], "seq_gap")
        self.assertEqual([m["phase"] for m in board.receive(self._cmd(board, 1, 1, dict(TAP)))],
                         ["accepted"])             # done follows at release
        conflict = self._cmd(board, 1, 1, {"type": "key_tap", "key": 5, "duration_ms": 60})
        self.assertEqual(board.receive(conflict)[0]["reason"], "seq_conflict")
        clock.advance(70)                             # tap releases at 60; done queued
        self.assertEqual([m["phase"] for m in board.take_outbound()], ["done"])
        clock.advance(30)                             # tick 2 issued at t=100
        board.receive({"v": 1, "kind": "heartbeat", "session": board.session,
                       "epoch": 1, "ticket": 2})
        hold = self._cmd(board, 2, 2, {"type": "key_down", "key": 5, "max_hold_ms": 1000})
        self.assertEqual([m["phase"] for m in board.receive(hold)], ["accepted", "done"])
        move = self._cmd(board, 3, 2, {"type": "mouse_move", "dx": 1, "dy": 1})
        self.assertEqual([m["phase"] for m in board.receive(move)], ["accepted", "done"])
        # the cache keeps the current and previous result: seq 1 is now beyond it
        self.assertEqual(board.receive(self._cmd(board, 1, 2, dict(TAP)))[0]["reason"],
                         "seq_replay")
        self.assertEqual(len([e for e in board.history() if e.get("down")]), 2)

    def test_unknown_field_out_of_range_and_delay_ops_rejected(self):
        clock, board = self._armed_board()
        board.receive({"v": 1, "kind": "heartbeat", "session": board.session,
                       "epoch": 1, "ticket": 1})
        cases = [
            {"type": "key_tap", "key": 4, "duration_ms": 60, "extra": 1},
            {"type": "mouse_move", "dx": 128, "dy": 0},
            {"type": "delay", "duration_ms": 10},
        ]
        for op in cases:
            reply = board.receive(self._cmd(board, 1, 1, op))
            self.assertEqual(reply[0]["phase"], "rejected")
            self.assertEqual(reply[0]["reason"], "op_violates_schema")
            self.assertEqual(board.receive(self._cmd(board, 1, 1, op))[0]["reason"],
                             "op_violates_schema")   # rejections are not cached
        self.assertEqual(board.history(), [])

    def test_arm_is_refused_while_latched_until_reset(self):
        clock, board = self._armed_board()
        board.receive({"v": 1, "kind": "heartbeat", "session": board.session,
                       "epoch": 1, "ticket": 1})
        board.receive(self._cmd(board, 1, 1, {"type": "key_down", "key": 4, "max_hold_ms": 200}))
        self.assertEqual(board.held(), {"key:4"})
        clock.advance(1500)                           # lease lost -> latching local stop
        board._drain_out()
        self.assertTrue(board.latched)
        self.assertEqual(board.receive({"v": 1, "kind": "arm", "session": board.session,
                                        "epoch": 2}), [])
        self.assertFalse(board.armed)
        board.reset()
        self.assertFalse(board.latched)
        clock.advance(10)                             # fresh tick for the new epoch
        board._drain_out()
        board.receive({"v": 1, "kind": "arm", "session": board.session, "epoch": 2})
        self.assertTrue(board.armed)
        self.assertEqual(board.epoch, 2)
        board._drain_out()
        tap = self._cmd(board, 1, board._ticket_no, dict(TAP))
        self.assertEqual([m["phase"] for m in board.receive(tap)], ["accepted"])
        clock.advance(60)
        self.assertEqual([m["phase"] for m in board.take_outbound()], ["done"])

    def test_host_stop_allows_rearm_without_reset(self):
        clock, board = self._armed_board()
        stopped = board.receive({"v": 1, "kind": "stop", "session": board.session, "epoch": 1,
                                 "reason": "operator"})
        self.assertEqual(stopped[0]["reason"], "operator")
        self.assertFalse(board.latched)
        stopped = board.receive({"v": 1, "kind": "stop", "session": board.session, "epoch": 1,
                                 "reason": "operator"})         # repeatable
        self.assertEqual(stopped[0]["kind"], "stopped")
        board.receive({"v": 1, "kind": "arm", "session": board.session, "epoch": 2})
        self.assertTrue(board.armed)

    def test_reconnect_does_not_clear_the_operator_latch(self):
        clock, board = self._armed_board()
        board.receive({"v": 1, "kind": "heartbeat", "session": board.session,
                       "epoch": 1, "ticket": 1})
        board.receive(self._cmd(board, 1, 1, {"type": "key_down", "key": 4, "max_hold_ms": 500}))
        clock.advance(1500)                            # lease lost -> latched
        board._drain_out()
        self.assertTrue(board.latched)
        board.close()
        board.start()                                  # reconnect on a new session
        self.assertTrue(board.latched)                 # 无线重连不等于复位
        board.receive({"v": 1, "kind": "arm", "session": board.session, "epoch": 1})
        self.assertFalse(board.armed)                  # refused until the operator resets
        board.reset()
        board.receive({"v": 1, "kind": "arm", "session": board.session, "epoch": 1})
        self.assertTrue(board.armed)

    def test_stop_between_arm_and_armed_allows_unused_epoch_rearm(self):
        clock = VirtualClock()
        board = VirtualBoard(clock)
        board.start()
        board._drain_out()
        board.receive({"v": 1, "kind": "arm", "session": board.session, "epoch": 1})
        board._drain_out()
        board.receive({"v": 1, "kind": "stop", "session": board.session, "epoch": 0,
                       "reason": "health_stale"})   # stop lands before the gateway sees armed
        board._drain_out()
        self.assertFalse(board.armed)
        self.assertFalse(board.latched)
        board.receive({"v": 1, "kind": "arm", "session": board.session, "epoch": 1})
        self.assertTrue(board.armed)                 # epoch 1 stayed unused: idempotent re-arm
        board._drain_out()
        clock.advance(10)                            # fresh ticket for the resurrected epoch
        board._drain_out()
        tap = {"v": 1, "kind": "cmd", "session": board.session, "epoch": 1, "seq": 1,
               "ticket": board._ticket_no, "ticket_age_limit_ms": 250, "op": dict(TAP)}
        self.assertEqual([m["phase"] for m in board.receive(tap)], ["accepted"])
        clock.advance(70)                            # tap releases; epoch 1 has commands now
        board._drain_out()
        board.receive({"v": 1, "kind": "stop", "session": board.session, "epoch": 1,
                       "reason": "operator"})
        board._drain_out()
        board.receive({"v": 1, "kind": "arm", "session": board.session, "epoch": 1})
        self.assertFalse(board.armed)                # a used epoch cannot be resurrected

    def test_unknown_heartbeat_ticket_does_not_renew(self):
        clock, board = self._armed_board()
        clock.advance(100)                             # a mutant renewal here would target 1600
        board._drain_out()
        board.receive({"v": 1, "kind": "heartbeat", "session": board.session,
                       "epoch": 1, "ticket": 999})     # fabricated: never issued
        self.assertEqual(board._last_renewed, 0)
        clock.advance(1400)                            # lease from the arm at t=0 ends at 1500
        stopped = [m for m in board.take_outbound() if m["kind"] == "stopped"]
        self.assertEqual(stopped[0]["reason"], "lease_lost")   # the fake ticket renewed nothing
        self.assertFalse(board.armed)
        self.assertTrue(board.latched)

    def test_future_epoch_while_armed_latches(self):
        clock, board = self._armed_board()
        board.receive(self._cmd(board, 1, 1, {"type": "key_down", "key": 4, "max_hold_ms": 500}))
        self.assertEqual(board.held(), {"key:4"})
        reply = board.receive({"v": 1, "kind": "cmd", "session": board.session, "epoch": 2,
                               "seq": 1, "ticket": 1, "ticket_age_limit_ms": 250, "op": dict(TAP)})
        self.assertEqual(reply[0]["kind"], "stopped")
        self.assertEqual(reply[0]["reason"], "epoch_mismatch")
        self.assertFalse(board.armed)
        self.assertTrue(board.latched)
        self.assertEqual(board.held(), set())

    def test_close_while_armed_releases_and_latches(self):
        clock, board = self._armed_board()
        board.receive(self._cmd(board, 1, 1, {"type": "key_down", "key": 4, "max_hold_ms": 500}))
        self.assertEqual(board.held(), {"key:4"})
        board.close()                                  # transport gone
        self.assertEqual(board.held(), set())          # release must not wait for anything
        self.assertFalse(board.armed)
        self.assertTrue(board.latched)
        stopped = [m for m in board.take_outbound() if m["kind"] == "stopped"]
        self.assertEqual(stopped[0]["reason"], "transport_closed")

    def test_duplicate_of_previous_seq_replays_cached_ack_without_output(self):
        clock, board = self._armed_board()
        board.receive({"v": 1, "kind": "heartbeat", "session": board.session,
                       "epoch": 1, "ticket": 1})
        self.assertEqual([m["phase"] for m in board.receive(self._cmd(board, 1, 1, dict(TAP)))],
                         ["accepted"])
        clock.advance(70)                              # release at 60; done is the cached ack
        board._drain_out()
        history_len = len(board.history())
        self.assertEqual(board.receive(self._cmd(board, 1, board._ticket_no, dict(TAP))), [
            {"v": 1, "kind": "ack", "session": board.session, "epoch": 1, "seq": 1,
             "phase": "done"}])                        # cached ack replay
        self.assertEqual(len(board.history()), history_len)    # no re-output
        hold = self._cmd(board, 2, board._ticket_no,
                         {"type": "key_down", "key": 5, "max_hold_ms": 200})
        self.assertEqual([m["phase"] for m in board.receive(hold)], ["accepted", "done"])
        history_len = len(board.history())
        again = self._cmd(board, 2, board._ticket_no,
                          {"type": "key_down", "key": 5, "max_hold_ms": 200})
        self.assertEqual([m["phase"] for m in board.receive(again)], ["done"])
        self.assertEqual(len(board.history()), history_len)    # no re-output

    def test_protocol_violations_stop_an_armed_board(self):
        clock, board = self._armed_board()
        board.receive(self._cmd(board, 1, 1, {"type": "key_down", "key": 4, "max_hold_ms": 500}))
        epoch = 1
        for line, reason in [
            ({"v": 2, "kind": "cmd", "session": board.session, "epoch": 1}, "bad_version"),
            ({"v": 1, "kind": "mystery", "session": board.session, "epoch": 1}, "unknown_kind"),
            ({"v": 1, "kind": "cmd", "session": "other", "epoch": 1}, "foreign_session"),
        ]:
            reply = board.receive(line)
            self.assertEqual(reply[0]["reason"], reason)
            self.assertFalse(board.armed)
            self.assertTrue(board.latched)
            board.reset()
            epoch += 1
            board.receive({"v": 1, "kind": "arm", "session": board.session, "epoch": epoch})
            board._drain_out()
        self.assertTrue(board.armed)
        board.receive(self._cmd(board, 1, board._ticket_no,
                                {"type": "key_down", "key": 4, "max_hold_ms": 500}))
        clock.advance(5)
        board._drain_out()
        board.corrupt_input("line_too_long")
        stopped = board._drain_out()
        self.assertEqual(stopped[0]["reason"], "line_too_long")
        self.assertEqual(board.held(), set())

    def test_force_release_and_early_up(self):
        clock, board = self._armed_board()
        board.receive({"v": 1, "kind": "heartbeat", "session": board.session,
                       "epoch": 1, "ticket": 1})
        board.receive(self._cmd(board, 1, 1, {"type": "key_down", "key": 4, "max_hold_ms": 100}))
        self.assertEqual(board.held(), {"key:4"})
        # a second down on the held key must not extend the old deadline
        board.receive(self._cmd(board, 2, 1, {"type": "key_down", "key": 4, "max_hold_ms": 900}))
        clock.advance(100)
        board.take_outbound()
        self.assertEqual(board.held(), set())
        board.receive(self._cmd(board, 3, board._ticket_no,
                                {"type": "key_down", "key": 5, "max_hold_ms": 1000}))
        board.receive(self._cmd(board, 4, board._ticket_no, {"type": "key_up", "key": 5}))
        self.assertEqual(board.held(), set())
        self.assertEqual(board.history()[-1], {"type": "key", "key": 5, "down": False})

    def test_duplicate_arm_does_not_reset_sequence(self):
        clock, board = self._armed_board()
        board.receive({"v": 1, "kind": "heartbeat", "session": board.session,
                       "epoch": 1, "ticket": 1})
        board.receive(self._cmd(board, 1, 1, dict(TAP)))
        board._drain_out()
        clock.advance(70)
        board._drain_out()
        again = board.receive({"v": 1, "kind": "arm", "session": board.session, "epoch": 1})
        self.assertEqual(again[0]["kind"], "armed")   # re-confirmed, sequence untouched
        self.assertEqual(board.receive(self._cmd(board, 2, board._ticket_no, dict(TAP)))[0]["phase"],
                         "accepted")                  # seq 2 still follows seq 1


class GatewayRulesTest(unittest.TestCase):
    def test_one_command_in_flight_is_enforced(self):
        long_tap = {"type": "key_tap", "key": 4, "duration_ms": 500}
        h = Harness()
        h.arm()
        h.settle(0)
        self.assertEqual(h.gateway.send(dict(long_tap), 700), 1)
        self.assertIsNone(h.gateway.send(dict(TAP), budget_ms=100))     # different op: refused
        self.assertEqual(h.gateway.send(dict(long_tap), 700), 1)        # identical retransmit
        h.settle(500)
        h.settle(0)
        self.assertIsNone(h.gateway.inflight)
        self.assertEqual(h.gateway.send({"type": "key_tap", "key": 5, "duration_ms": 60}, 100), 2)

    def test_schema_invalid_ops_never_leave_the_gateway(self):
        clock = VirtualClock()
        transport = InProcessTransport(clock)
        inner = VirtualBoard(clock)
        recorder = RecordingBoard(inner)
        transport.bind_board(recorder)
        gateway = Gateway(clock, transport, device_id=inner.device_id)
        transport.bind_host(gateway)
        transport.start_board()
        gateway.poll()
        self.assertTrue(gateway.arm())
        transport.pump()
        bad_ops = [
            {"type": "key_tap", "key": 4, "duration_ms": 60, "extra": 1},
            {"type": "mouse_move", "dx": 128, "dy": 0},
            {"type": "delay", "duration_ms": 10},
            {"type": "release_all", "extra": True},
        ]
        for op in bad_ops:
            self.assertIsNone(gateway.send(op, budget_ms=100))
        self.assertFalse(any(line.get("kind") == "cmd" for line in recorder.received))
        self.assertEqual(inner.history(), [])

    def test_accepted_timeout_stops_and_never_re_sends(self):
        h = Harness(latency_ms=10)
        h.poll()
        h.clock.advance(10)
        h.poll()
        h.gateway.arm()
        h.clock.advance(20)
        h.poll()
        seq = h.gateway.send(dict(TAP), budget_ms=100)     # in flight, due t=40
        self.assertEqual(seq, 1)
        h.transport.cut()                                  # the cmd never reaches the board
        events = h.settle(201)
        stopped = [e for e in events if e["kind"] == "device" and e["state"] == "stopped"]
        self.assertEqual(stopped[0]["reason"], "accepted_timeout")
        self.assertEqual(h.board.history(), [])            # the action never executed
        self.assertIsNone(h.gateway.send(dict(TAP), budget_ms=100))   # never re-sent
        self.assertIsNone(h.gateway.send({"type": "key_up", "key": 4}, 100))
        self.assertFalse(h.gateway.armed)

    def test_done_timeout_stops_and_releases(self):
        h = Harness()
        h.arm()
        h.settle(0)
        self.assertEqual(h.gateway.send({"type": "key_tap", "key": 4, "duration_ms": 1000}, 50), 1)
        h.settle(0)                                   # accepted; done due at +300
        self.assertEqual(h.board.held(), {"key:4"})
        events = h.settle(301)
        stopped = [e for e in events if e["kind"] == "device" and e["state"] == "stopped"]
        self.assertEqual(stopped[0]["reason"], "done_timeout")
        self.assertEqual(h.board.held(), set())       # board received stop and released
        downs = [e for e in h.board.history() if e["type"] == "key" and e["key"] == 4 and e["down"]]
        self.assertEqual(len(downs), 1)               # the tap was never re-sent

    def test_heartbeat_halt_and_arm_rules(self):
        h = Harness(enabled=False)
        h.poll()                                      # hello: disarmed
        self.assertFalse(h.gateway.arm())
        self.assertEqual(h.poll(), [])
        h.gateway._enabled = True                     # operator enables the run now
        h.gateway.set_health("core", False)
        self.assertFalse(h.gateway.arm())             # refused while unhealthy
        h.gateway.set_health("core", True)
        self.assertTrue(h.gateway.arm())
        h.poll()
        h.settle(100)
        renewed = h.board._last_renewed
        h.gateway.set_health("gateway", False)
        events = h.poll()
        self.assertEqual(events[0]["reason"], "gateway_stale")
        h.settle(100)
        self.assertEqual(h.board._last_renewed, renewed)  # no heartbeat once unhealthy

    def test_gateway_rearm_after_stop_uses_a_new_epoch(self):
        h = Harness()
        h.arm()
        self.assertEqual(h.gateway.send(dict(TAP), budget_ms=100), 1)
        self.assertEqual(h.kinds(h.settle(0)), [("ack", "accepted")])
        self.assertEqual(h.kinds(h.settle(60)), [("ack", "done")])
        h.gateway.stop("operator")
        self.assertEqual(h.kinds(h.poll()), [("device", "stopped")])
        self.assertIsNone(h.gateway.send(dict(TAP), budget_ms=100))   # stopped: no commands
        self.assertTrue(h.gateway.arm())                              # operator re-enables
        events = h.poll()
        self.assertEqual(h.kinds(events), [("device", "armed")])
        self.assertEqual(events[0]["epoch"], 2)
        seq = h.gateway.send({"type": "key_tap", "key": 5, "duration_ms": 60}, budget_ms=100)
        self.assertEqual(seq, 1)                      # the sequence restarts in the new epoch
        self.assertEqual(h.kinds(h.settle(0)), [("ack", "accepted")])
        self.assertEqual(h.kinds(h.settle(60)), [("ack", "done")])

    def test_corrupt_schema_fails_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            bad = Path(tmp) / "bad.schema.json"
            bad.write_text('{"type": "banana"}', encoding="utf-8")
            diagnostics = []
            self.assertIsNone(load_cmd_validator(bad, diagnostics))
            self.assertEqual(len(diagnostics), 1)
            broken = Path(tmp) / "broken.json"
            broken.write_text("{oops", encoding="utf-8")
            self.assertIsNone(load_cmd_validator(broken))

            clock = VirtualClock()
            transport = InProcessTransport(clock)
            with mock.patch.object(gateway_module, "SCHEMA_PATH", bad):
                gateway = Gateway(clock, transport, device_id="virtual-cardputer-adv",
                                  enabled=True)
            transport.bind_host(gateway)
            board = VirtualBoard(clock)
            transport.bind_board(board)
            transport.start_board()
            gateway.poll()
            self.assertFalse(gateway.arm())              # fail closed: no enable
            self.assertIsNone(gateway.send(dict(TAP), budget_ms=100))
            self.assertEqual(board.history(), [])        # nothing reached the device
        self.assertIsNotNone(load_cmd_validator())       # the vendored schema still loads

    def test_stop_between_arm_and_armed_allows_later_rearm(self):
        h = Harness(latency_ms=10)
        h.clock.advance(10)                          # hello delivered
        h.poll()
        h.gateway.arm()                              # arm(1) in flight
        h.gateway.stop("health_stale")               # stop races in ahead of armed(1)
        h.clock.advance(20)                          # arm+stop land; armed(1)+stopped come back
        h.poll()
        self.assertTrue(h.gateway.stopped)
        self.assertFalse(h.gateway.armed)            # armed(1) dropped: its pending was revoked
        self.assertTrue(h.gateway.arm())             # operator re-enables: arm(1) again
        h.clock.advance(30)                          # board re-arms the unused epoch 1
        events = h.poll()
        self.assertEqual(h.kinds(events), [("device", "armed")])
        self.assertEqual(events[0]["epoch"], 1)
        self.assertEqual(h.gateway.send(dict(TAP), budget_ms=100), 1)
        h.clock.advance(20)                          # cmd lands, accepted comes back
        self.assertEqual(h.kinds(h.poll()), [("ack", "accepted")])

    def test_delayed_armed_cannot_rearm_a_stopped_gateway(self):
        h = Harness(latency_ms=10)
        h.clock.advance(10)                            # hello delivered
        h.poll()
        h.gateway.arm()                                # arm epoch 1 in flight
        self.assertEqual(h.gateway._pending_arm_epoch, 1)
        h.gateway.stop("health_stale")
        self.assertIsNone(h.gateway._pending_arm_epoch)   # stop revokes the pending arm
        # the delayed armed arrives after the stop: it must not re-arm or clear the stop
        h.gateway.receive({"v": 1, "kind": "armed", "session": h.gateway.session, "epoch": 1})
        self.assertTrue(h.gateway.stopped)
        self.assertFalse(h.gateway.armed)
        self.assertEqual(h.gateway.stop_reason, "health_stale")
        self.assertIsNone(h.gateway.send(dict(TAP), budget_ms=100))
        # the worst corner: with the old bug this returned True without sending anything
        self.assertTrue(h.gateway.arm())               # a later arm() really sends again
        self.assertEqual(h.gateway._pending_arm_epoch, h.gateway.epoch + 1)  # message on the wire

    def test_foreign_session_and_epoch_lines_are_ignored(self):
        h = Harness()
        h.arm()
        h.settle(0)
        seq = h.gateway.send(dict(TAP), budget_ms=100)
        self.assertEqual(seq, 1)
        h.gateway.receive({"v": 1, "kind": "tick", "session": "other", "epoch": 1, "ticket": 99})
        h.gateway.receive({"v": 1, "kind": "ack", "session": h.gateway.session, "epoch": 99,
                           "seq": 1, "phase": "done"})
        self.assertIsNotNone(h.gateway.inflight)      # wrong session/epoch changes nothing
        h.settle(60)
        self.assertIsNone(h.gateway.inflight)

    def test_gateway_device_id_must_match_hello(self):
        clock = VirtualClock()
        transport = InProcessTransport(clock)
        gateway = Gateway(clock, transport, device_id="pair-42")
        transport.bind_host(gateway)
        board = VirtualBoard(clock)
        transport.bind_board(board)
        transport.start_board()
        self.assertEqual(gateway.poll(), [])
        self.assertIsNone(gateway.session)            # hello from another device ignored
        self.assertFalse(gateway.arm())

    def test_line_over_2048_bytes_is_refused(self):
        h = Harness()
        h.arm()
        h.settle(0)
        h.board.corrupt_input("line_too_long")
        h.transport.pump()
        events = h.poll()
        self.assertEqual(events[0]["reason"], "line_too_long")
        self.assertFalse(h.board.armed)


class LatencyTest(unittest.TestCase):
    def test_inprocess_latency_preserves_order(self):
        h = Harness(latency_ms=10)
        self.assertEqual(h.poll(), [])                # hello+tick1 are still in flight
        h.clock.advance(10)                           # delivered at t=10
        self.assertEqual(h.kinds(h.poll()), [("device", "disarmed")])
        h.gateway.arm()                               # arm in flight, delivered at t=20
        h.clock.advance(20)                           # armed reply delivered at t=30
        self.assertEqual(h.kinds(h.poll()), [("device", "armed")])
        self.assertEqual(h.gateway.send(dict(TAP), budget_ms=100), 1)
        h.clock.advance(20)                           # board sees cmd at 50, accepted back at 50+10
        self.assertEqual(h.kinds(h.poll()), [("ack", "accepted")])
        h.clock.advance(60)                           # release at 100, done queued for the pump
        self.assertEqual(h.board.held(), set())
        self.assertEqual(h.poll(), [])                # pump moves done into the delay line
        h.clock.advance(10)
        self.assertEqual(h.kinds(h.poll()), [("ack", "done")])
        h.clock.advance(10)                           # tick 2 delivered -> heartbeat echoed
        self.assertEqual(h.poll(), [])
        h.clock.advance(10)                           # heartbeat delivered, renews
        self.assertEqual(h.poll(), [])
        self.assertEqual(h.board._last_renewed, 2)


class TcpLoopbackTest(unittest.TestCase):
    def _serve(self, board):
        async def handler(reader, writer):
            await serve_board(board, reader, writer)
        return handler

    def test_full_session_over_tcp_loopback(self):
        async def scenario():
            board = VirtualBoard(Clock())
            server = await asyncio.start_server(self._serve(board), "127.0.0.1", 0,
                                                limit=LINE_LIMIT)
            port = server.sockets[0].getsockname()[1]
            transport = TcpTransport("127.0.0.1", port)
            gateway = Gateway(Clock(), transport, device_id=board.device_id, enabled=True)
            transport.bind_host(gateway)
            # connect() blocks; keep it off the server's event loop thread
            await asyncio.get_running_loop().run_in_executor(None, transport.connect)
            events = []
            try:
                await asyncio.sleep(0.05)
                events += gateway.poll()
                self.assertIsNotNone(gateway.session)
                self.assertEqual(board.session, gateway.session)
                self.assertTrue(gateway.arm())
                await asyncio.sleep(0.05)
                events += gateway.poll()
                self.assertTrue(gateway.armed)
                await asyncio.sleep(0.12)             # board tick at ~100 ms -> heartbeat
                gateway.poll()
                seq = gateway.send(dict(TAP), budget_ms=100)
                self.assertEqual(seq, 1)
                await asyncio.sleep(0.05)
                events += gateway.poll()
                self.assertTrue(any(e["kind"] == "ack" and e["phase"] == "accepted"
                                    for e in events))
                await asyncio.sleep(0.1)
                events += gateway.poll()
                self.assertTrue(any(e["kind"] == "ack" and e["phase"] == "done" for e in events))
                self.assertEqual(board.held(), set())
                gateway.stop("operator")
                await asyncio.sleep(0.05)
                events += gateway.poll()
                stopped = [e for e in events if e["kind"] == "device" and e["state"] == "stopped"]
                self.assertEqual(stopped[0]["reason"], "operator")
                self.assertFalse(board.armed)
            finally:
                transport.close()
                server.close()
                await server.wait_closed()
            return events
        asyncio.run(scenario())

    def test_flusher_drops_ticks_when_the_write_buffer_is_over_cap(self):
        class IdleReader:
            def __init__(self):
                self._idle = asyncio.Event()

            async def readuntil(self, separator=b"\n"):
                await self._idle.wait()          # a peer that never sends anything

        class OverCapWriter:
            """Every drain() parks (the peer stopped reading); buffer starts over the cap."""

            def __init__(self, cap):
                self.lines = []
                self.transport = _FakeTransport(cap + 1)
                self._drains = 0

            def write(self, data):
                self.lines.append(data)
                self.transport.size += len(data)

            async def drain(self):
                self._drains += 1
                if self._drains >= 2:
                    await asyncio.sleep(3600)

            def close(self):
                pass

            def is_closing(self):
                return False

        async def scenario():
            board = VirtualBoard(Clock())
            writer = OverCapWriter(WRITE_BUFFER_CAP)
            task = asyncio.get_running_loop().create_task(
                serve_board(board, IdleReader(), writer))
            await asyncio.sleep(0.4)             # several sweeps with ticks due
            # hello went out unconditionally (~250 B); ticks over the cap were dropped
            size = writer.transport.get_write_buffer_size()
            self.assertLessEqual(size, WRITE_BUFFER_CAP + 400)
            self.assertGreater(size, 0)
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        asyncio.run(scenario())

    def test_board_closing_the_link_stops_an_idle_gateway(self):
        async def scenario():
            board = VirtualBoard(Clock())

            async def handler(reader, writer):
                serve_task = asyncio.get_running_loop().create_task(
                    serve_board(board, reader, writer))
                await asyncio.sleep(0.25)        # session up, gateway armed and idle
                writer.close()                   # the board drops the link
                serve_task.cancel()
                try:
                    await serve_task
                except (asyncio.CancelledError, ConnectionError, OSError):
                    pass

            server = await asyncio.start_server(handler, "127.0.0.1", 0, limit=LINE_LIMIT)
            port = server.sockets[0].getsockname()[1]
            transport = TcpTransport("127.0.0.1", port)
            gateway = Gateway(Clock(), transport, device_id=board.device_id, enabled=True)
            transport.bind_host(gateway)
            # connect() blocks; keep it off the server's event loop thread
            await asyncio.get_running_loop().run_in_executor(None, transport.connect)
            events = []
            try:
                await asyncio.sleep(0.05)
                events += gateway.poll()
                self.assertTrue(gateway.arm())
                await asyncio.sleep(0.05)
                events += gateway.poll()
                self.assertTrue(gateway.armed)
                deadline = time.monotonic() + 1.0
                while not gateway.stopped and time.monotonic() < deadline:
                    await asyncio.sleep(0.02)    # poll cadence: no sleeps longer than needed
                    events += gateway.poll()
                stopped = [e for e in events if e["kind"] == "device" and e["state"] == "stopped"]
                self.assertEqual(len(stopped), 1)                # emitted exactly once
                self.assertEqual(stopped[0]["reason"], "transport_lost")
                self.assertFalse(gateway.armed)
                self.assertFalse(board.armed)                    # the board stopped too
                self.assertIsNone(gateway.send(dict(TAP), budget_ms=100))  # nothing sent after
                extra = gateway.poll()
                self.assertEqual([e for e in extra if e.get("state") == "stopped"], [])
            finally:
                transport.close()
                server.close()
                await server.wait_closed()
        asyncio.run(scenario())

    def test_overlong_line_stops_the_board_over_tcp(self):
        async def scenario():
            board = VirtualBoard(Clock())
            server = await asyncio.start_server(self._serve(board), "127.0.0.1", 0,
                                                limit=LINE_LIMIT)
            port = server.sockets[0].getsockname()[1]
            transport = TcpTransport("127.0.0.1", port)
            gateway = Gateway(Clock(), transport, device_id=board.device_id, enabled=True)
            transport.bind_host(gateway)
            # connect() blocks; keep it off the server's event loop thread
            await asyncio.get_running_loop().run_in_executor(None, transport.connect)
            events = []
            try:
                await asyncio.sleep(0.05)
                gateway.poll()
                self.assertTrue(gateway.arm())
                await asyncio.sleep(0.05)
                gateway.poll()
                transport.send({"v": 1, "kind": "cmd", "session": gateway.session, "epoch": 1,
                                "seq": 1, "ticket": 1, "ticket_age_limit_ms": 250,
                                "op": dict(TAP), "pad": "x" * 3000})
                await asyncio.sleep(0.1)
                events += gateway.poll()
                # the board stops itself on the overlong line; the gateway sees the stop or,
                # if a buffered tick echoed after the link died, its own transport_lost
                stopped = [e for e in events if e["kind"] == "device" and e["state"] == "stopped"]
                self.assertTrue(stopped)
                self.assertFalse(board.armed)
                self.assertTrue(board.latched)
            finally:
                transport.close()
                server.close()
                await server.wait_closed()
        asyncio.run(scenario())

    def _padded_line(self, message, payload_len):
        """One wire line whose JSON payload is exactly payload_len bytes (newline extra)."""
        for pad in range(payload_len + 1):
            message["pad"] = "x" * pad
            encoded = encode_line(message)
            if len(encoded) == payload_len + 1:
                return encoded
        raise AssertionError("cannot pad to the requested length")

    def _padded_stop_line(self, board, payload_len):
        """A stop line whose payload is exactly payload_len bytes: the reason absorbs the pad."""
        message = {"v": 1, "kind": "stop", "session": board.session, "epoch": 1, "reason": ""}
        for pad in range(payload_len + 1):
            message["reason"] = "x" * pad
            encoded = encode_line(message)
            if len(encoded) == payload_len + 1:
                return encoded
        raise AssertionError("cannot size the stop line")

    def test_line_limit_2048_includes_the_newline_and_is_chunk_independent(self):
        # 每行上限 2048 字节（含换行）: 2047 payload + newline is accepted (the board
        # processes the stop), 2048 payload + newline is a latching line_too_long stop
        # no matter how the bytes are chunked
        async def run_shape(payload_len, split=None, late_newline=False):
            board = VirtualBoard(Clock())
            server = await asyncio.start_server(self._serve(board), "127.0.0.1", 0,
                                                limit=LINE_LIMIT)
            port = server.sockets[0].getsockname()[1]
            sock = socket.create_connection(("127.0.0.1", port))
            try:
                await asyncio.sleep(0.05)            # accept: board.start() ran
                arm = encode_line({"v": 1, "kind": "arm", "session": board.session,
                                   "epoch": 1})
                sock.sendall(arm)
                await asyncio.sleep(0.05)
                self.assertTrue(board.armed)
                line = self._padded_stop_line(board, payload_len)
                if late_newline:
                    sock.sendall(line[:-1])          # payload without the terminator
                    await asyncio.sleep(0.05)
                    sock.sendall(line[-1:])          # newline arrives late
                elif split is None:
                    sock.sendall(line)               # everything in one write
                else:
                    sock.sendall(line[:split])
                    await asyncio.sleep(0.02)
                    sock.sendall(line[split:])
                deadline = time.monotonic() + 0.5
                while board.armed and time.monotonic() < deadline:
                    await asyncio.sleep(0.01)
                return board
            finally:
                sock.close()
                server.close()

        async def scenario():
            board = await run_shape(2047)                    # exactly 2048 total: accepted
            self.assertFalse(board.armed)                    # the stop line was processed
            self.assertFalse(board.latched)                  # not a line_too_long stop
            for shape in (
                {"payload_len": 2048},                       # 2049 total, one write
                {"payload_len": 2048, "split": 1000},        # 2049 total, two writes
                {"payload_len": 2048, "late_newline": True},  # terminator arrives late
            ):
                board = await run_shape(**shape)
                self.assertFalse(board.armed, shape)
                self.assertTrue(board.latched, shape)        # latching line_too_long stop
                self.assertEqual(board.held(), set(), shape)
        asyncio.run(scenario())

    def test_overlong_board_line_ends_session_cleanly(self):
        caught = []
        old_hook = threading.excepthook
        threading.excepthook = lambda args: caught.append(args)
        async def scenario():
            async def handler(reader, writer):
                hello = {"v": 1, "kind": "hello", "session": "fake-A", "epoch": 0,
                         "device_id": "virtual-cardputer-adv", "fw_version": "fake",
                         "capabilities": []}
                writer.write(encode_line(hello))
                await writer.drain()
                await reader.readuntil(b"\n")               # the arm
                writer.write(encode_line({"v": 1, "kind": "armed", "session": "fake-A",
                                          "epoch": 1}))
                await asyncio.sleep(0.15)
                legal = {"v": 1, "kind": "tick", "session": "fake-A", "epoch": 1, "ticket": 2}
                writer.write(self._padded_line(legal, 2047))   # 2048 total: accepted
                big = self._padded_line({"v": 1, "kind": "tick", "session": "fake-A",
                                         "epoch": 1, "ticket": 3}, 4096)
                await writer.drain()
                await asyncio.sleep(0.15)
                writer.write(big[:2049])     # > limit with no newline yet: reader aborts
                await asyncio.sleep(0.1)
                writer.write(big[2049:])
                await asyncio.sleep(0.2)
                writer.close()
            server = await asyncio.start_server(handler, "127.0.0.1", 0, limit=LINE_LIMIT)
            port = server.sockets[0].getsockname()[1]
            transport = TcpTransport("127.0.0.1", port)
            gateway = Gateway(Clock(), transport, device_id="virtual-cardputer-adv", enabled=True)
            transport.bind_host(gateway)
            # connect() blocks; keep it off the server's event loop thread
            await asyncio.get_running_loop().run_in_executor(None, transport.connect)
            try:
                await asyncio.sleep(0.05)
                gateway.poll()
                self.assertTrue(gateway.arm())
                await asyncio.sleep(0.55)     # reader takes the legal tick, dies on the fragment
                events = gateway.poll()       # buffered tick echoes into the dead link
                self.assertEqual(gateway._last_ticket[0], 2)   # the 2048-byte line was accepted
                deadline = time.monotonic() + 1.5
                while not gateway.stopped and time.monotonic() < deadline:
                    await asyncio.sleep(0.05)
                    events += gateway.poll()
                stopped = [e for e in events if e["kind"] == "device" and e["state"] == "stopped"]
                self.assertEqual(stopped[0]["reason"], "transport_lost")
                self.assertFalse(gateway.armed)
            finally:
                transport.close()
                server.close()
        try:
            asyncio.run(scenario())
        finally:
            threading.excepthook = old_hook
        self.assertEqual(caught, [])          # no unhandled exception in the reader thread

    def test_peer_abort_mid_session_is_clean(self):
        exceptions = []

        async def scenario():
            board = VirtualBoard(Clock())
            server = await asyncio.start_server(self._serve(board), "127.0.0.1", 0,
                                                limit=LINE_LIMIT)
            port = server.sockets[0].getsockname()[1]
            sock = socket.create_connection(("127.0.0.1", port))
            sock.sendall(b'{"v": 1, "kind": "arm", "sess')   # partial line, no newline
            await asyncio.sleep(0.1)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
            sock.close()                                     # RST: peer aborts mid-session
            await asyncio.sleep(0.2)
            server.close()
            await server.wait_closed()
            self.assertFalse(board.armed)
            self.assertEqual(board.held(), set())

        loop = asyncio.new_event_loop()
        loop.set_exception_handler(lambda l, ctx: exceptions.append(ctx.get("exception")))
        try:
            loop.run_until_complete(scenario())
        finally:
            loop.close()
        self.assertEqual(exceptions, [])      # nothing unhandled in client_connected_cb

    def test_flusher_drives_timers_when_the_write_path_stalls(self):
        """A peer that stops accepting data parks every drain(); the flusher must not be
        one of the parked coroutines, or board timers (force release, lease) starve."""
        class StalledReader:
            def __init__(self, board):
                self._board = board
                self._n = 0
                self._idle = asyncio.Event()

            async def readuntil(self, separator=b"\n"):
                self._n += 1
                if self._n == 1:
                    return encode_line({"v": 1, "kind": "arm",
                                        "session": self._board.session, "epoch": 1})
                if self._n == 2:
                    return encode_line({"v": 1, "kind": "cmd",
                                        "session": self._board.session, "epoch": 1,
                                        "seq": 1, "ticket": self._board._ticket_no,
                                        "ticket_age_limit_ms": 250,
                                        "op": {"type": "key_down", "key": 4,
                                               "max_hold_ms": 200}})
                await self._idle.wait()          # connection open, no further input

        class StalledWriter:
            def __init__(self):
                self.lines = []
                self.transport = _FakeTransport(0)   # below the cap: ticks are never dropped
                self._drains = 0

            def write(self, data):
                self.lines.append(data)

            async def drain(self):
                self._drains += 1
                if self._drains >= 4:            # write path stalled for good
                    await asyncio.sleep(3600)

            def close(self):
                pass

            def is_closing(self):
                return False

        async def scenario():
            board = VirtualBoard(Clock())
            writer = StalledWriter()
            task = asyncio.get_running_loop().create_task(
                serve_board(board, StalledReader(board), writer))
            await asyncio.sleep(0.05)
            self.assertTrue(board.armed)
            self.assertEqual(board.held(), {"key:4"})
            started = time.monotonic()
            deadline = started + 0.5
            while board.held() and time.monotonic() < deadline:
                await asyncio.sleep(0.01)
            self.assertEqual(board.held(), set())        # force release at 200 ms needs a sweep
            self.assertLess(time.monotonic() - started, 0.5)
            deadline = started + 2.0
            while board.armed and time.monotonic() < deadline:
                await asyncio.sleep(0.01)
            self.assertFalse(board.armed)                # lease lost at 1500 ms despite the stall
            self.assertLess(time.monotonic() - started, 2.0)
            # the flusher delivered the stopped line to the (stalled) writer
            self.assertIn(b'"lease_lost"', b"".join(writer.lines))
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        asyncio.run(scenario())

    def _generate_tls_certs(self, tmp):
        openssl = shutil.which("openssl")
        if not openssl:
            self.skipTest("openssl not available")

        def gen(*args):
            result = subprocess.run([openssl, *args], capture_output=True, text=True)
            if result.returncode != 0:
                self.skipTest(f"openssl failed: {result.stderr.strip()[:120]}")

        gen("req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", f"{tmp}/ca.key",
            "-out", f"{tmp}/ca.crt", "-days", "2", "-subj", "/CN=test-ca",
            "-addext", "basicConstraints=critical,CA:TRUE",
            "-addext", "keyUsage=critical,keyCertSign,cRLSign")
        gen("req", "-newkey", "rsa:2048", "-nodes", "-keyout", f"{tmp}/srv.key",
            "-out", f"{tmp}/srv.csr", "-subj", "/CN=127.0.0.1")
        with open(f"{tmp}/ext.cnf", "w", encoding="utf-8") as ext:
            ext.write("subjectAltName=IP:127.0.0.1\n")
        gen("x509", "-req", "-in", f"{tmp}/srv.csr", "-CA", f"{tmp}/ca.crt",
            "-CAkey", f"{tmp}/ca.key", "-CAcreateserial", "-out", f"{tmp}/srv.crt",
            "-days", "2", "-extfile", f"{tmp}/ext.cnf")
        gen("req", "-newkey", "rsa:2048", "-nodes", "-keyout", f"{tmp}/cli.key",
            "-out", f"{tmp}/cli.csr", "-subj", "/CN=test-client")
        gen("x509", "-req", "-in", f"{tmp}/cli.csr", "-CA", f"{tmp}/ca.crt",
            "-CAkey", f"{tmp}/ca.key", "-CAcreateserial", "-out", f"{tmp}/cli.crt",
            "-days", "2")

    def test_mutual_tls_loopback_session(self):
        with tempfile.TemporaryDirectory() as tmp:
            self._generate_tls_certs(tmp)

            async def scenario():
                board = VirtualBoard(Clock())
                tls = ssl_server_context(f"{tmp}/srv.crt", f"{tmp}/srv.key", cafile=f"{tmp}/ca.crt")
                server = await asyncio.start_server(self._serve(board), "127.0.0.1", 0,
                                                    limit=LINE_LIMIT, ssl=tls)
                port = server.sockets[0].getsockname()[1]
                transport = TcpTransport("127.0.0.1", port,
                                         tls={"ca": f"{tmp}/ca.crt", "cert": f"{tmp}/cli.crt",
                                              "key": f"{tmp}/cli.key"})
                gateway = Gateway(Clock(), transport, device_id=board.device_id, enabled=True)
                transport.bind_host(gateway)
                # connect() blocks; keep it off the server's event loop thread
                await asyncio.get_running_loop().run_in_executor(None, transport.connect)
                try:
                    await asyncio.sleep(0.05)
                    gateway.poll()
                    self.assertTrue(gateway.arm())
                    await asyncio.sleep(0.05)
                    gateway.poll()
                    self.assertTrue(gateway.armed)
                finally:
                    transport.close()
                    server.close()
                    await server.wait_closed()
            asyncio.run(scenario())

    def test_tls_client_rejected_by_server_fails_connect(self):
        ran = []   # sentinel: the scenario must really run, or this test passes vacuously
        with tempfile.TemporaryDirectory() as tmp:
            self._generate_tls_certs(tmp)

            async def scenario():
                ran.append("entered")
                board = VirtualBoard(Clock())
                tls = ssl_server_context(f"{tmp}/srv.crt", f"{tmp}/srv.key",
                                         cafile=f"{tmp}/ca.crt")

                async def handler(reader, writer):
                    await serve_board(board, reader, writer)

                server = await asyncio.start_server(handler, "127.0.0.1", 0,
                                                    limit=LINE_LIMIT, ssl=tls)
                port = server.sockets[0].getsockname()[1]
                # no client certificate: the server aborts, late under TLS 1.3
                rejected = TcpTransport("127.0.0.1", port, tls={"ca": f"{tmp}/ca.crt"})
                with self.assertRaises(ConnectionError):
                    await asyncio.get_running_loop().run_in_executor(None, rejected.connect)
                ran.append("rejected")
                rejected.close()
                # the full certificate pair still connects and hello arrives
                good = TcpTransport("127.0.0.1", port,
                                    tls={"ca": f"{tmp}/ca.crt", "cert": f"{tmp}/cli.crt",
                                         "key": f"{tmp}/cli.key"})
                gateway = Gateway(Clock(), good, device_id=board.device_id, enabled=True)
                good.bind_host(gateway)
                await asyncio.get_running_loop().run_in_executor(None, good.connect)
                try:
                    await asyncio.sleep(0.05)
                    gateway.poll()
                    self.assertIsNotNone(gateway.session)   # hello arrived
                    ran.append("hello")
                finally:
                    good.close()
                server.close()
                await server.wait_closed()
            asyncio.run(scenario())
        self.assertTrue(ran, "scenario never ran: this test would pass vacuously")
        self.assertIn("hello", ran)


class ReadmeMinimalUsageTest(unittest.TestCase):
    """README《最小用法》的可执行对照版。同样的步骤序列（bind_host -> start -> 等
    hello -> 转交 -> arm -> 周期性 pump + poll -> send 一条 mouse_move -> 等 ack ->
    stop -> close），真板专用的两行换成进程内/假件等价物。
    README《最小用法》改了这里就要改。"""

    def test_readme_minimal_usage_sequence(self):
        clock = VirtualClock()
        board = VirtualBoard(clock)
        transport = InProcessTransport(clock)     # README: TlsListenerTransport(PAIRING_DIR)（真板专用）
        gateway = Gateway(clock, transport, device_id=board.device_id, enabled=True)

        class QuietMonitor:                       # README: raw_monitor = RawInputMonitor(BOARD_MATCH)（真板专用）
            error = None

            def silent_for_ms(self, now_ms):
                return 0

            def poll(self):
                return []

            def stop(self):
                pass

        monitor = AliveMonitor(QuietMonitor())    # README 同款：停机守卫包住监视器

        class Sink:
            def receive(self, line):
                gateway.receive(line)             # 板卡的每一行都交给 gateway

        transport.bind_host(Sink())
        transport.bind_board(board)
        transport.start_board()                   # README: transport.start()
        # README: hello = transport.wait_hello(15.0); gateway.receive(hello)
        # 进程内等价：hello 已由 Sink 转交，poll() 给出 disarmed
        self.assertEqual([e.get("state") for e in gateway.poll()], ["disarmed"])
        self.assertEqual(gateway.session, board.session)

        self.assertTrue(gateway.arm())            # README: gateway.arm()
        transport.pump()
        self.assertEqual([e.get("state") for e in gateway.poll()], ["armed"])

        seq = None
        phases = []
        for _ in range(10):                       # README: while gateway.armed and not gateway.stopped:
            if not gateway.armed or gateway.stopped:
                break
            transport.pump()                      # README: transport.pump()
            if any(is_foreign_input(event) for event in monitor.poll()):
                break
            for event in gateway.poll():          # README: for event in gateway.poll(): ...
                if event.get("kind") == "ack" and event.get("seq") == seq:
                    phases.append(event["phase"])
                if event.get("kind") == "device" and event.get("state") == "stopped":
                    self.fail(f"unexpected stop: {event.get('reason')}")
            if seq is None:
                seq = gateway.send({"type": "mouse_move", "dx": 10, "dy": 0},
                                   budget_ms=100)  # README: gateway.send(..., budget_ms=100)
                self.assertEqual(seq, 1)
            if "done" in phases:
                break
            clock.advance(20)
        self.assertEqual(phases, ["accepted", "done"])
        self.assertEqual(board.held(), set())

        gateway.stop("operator")                  # README: gateway.stop("operator")
        self.assertEqual([e.get("state") for e in gateway.poll()], ["stopped"])
        transport.pump()                          # stop 已到板卡：本地停机并释放
        self.assertFalse(board.armed)
        self.assertEqual(board.held(), set())
        monitor.monitor.stop()                    # README: raw_monitor.stop()
        # README: transport.close() —— InProcessTransport 没有 close()；进程内等价于不再驱动


if __name__ == "__main__":
    unittest.main()
