"""Acceptance tests for the protocol stack (workstream D).

Written by the acceptance agent against docs/protocol.md and
docs/architecture.md (硬件执行与确认): one command in flight, no HID output
without an accepted command, releases never wait on the network, bounded
internal state, fail-closed validation. Runs offline on VirtualClock; the one
real-clock check is bounded and skips on a loaded machine. Moved verbatim from
the bazaar-ai-advisor acceptance file (its perception/core classes stay in
that repository).
"""

import json
import time
import unittest
from pathlib import Path

from boardhid import gateway as gateway_mod
from boardhid.clock import Clock, VirtualClock
from boardhid.gateway import Gateway
from boardhid.boards import LEASE_MS, TICK_MS, VirtualBoard
from boardhid.transport import InProcessTransport, LINE_LIMIT, serve_board

TAP = {"type": "key_tap", "key": 4, "duration_ms": 60}
HOLD = {"type": "key_down", "key": 4, "max_hold_ms": 1000}


class RecordingTransport(InProcessTransport):
    """Delay-line transport that records every line the gateway hands over."""

    def __init__(self, clock):
        super().__init__(clock)
        self.sent = []

    def send(self, line):
        self.sent.append(json.loads(json.dumps(line)))
        super().send(line)


class Harness:
    """Gateway + VirtualBoard joined by RecordingTransport on a VirtualClock."""

    def __init__(self):
        self.clock = VirtualClock()
        self.transport = RecordingTransport(self.clock)
        self.gateway = Gateway(self.clock, self.transport, device_id=None, enabled=True)
        self.transport.bind_host(self.gateway)
        self.board = VirtualBoard(self.clock)
        self.transport.bind_board(self.board)
        self.transport.start_board()
        self.gateway.poll()

    def arm(self):
        assert self.gateway.arm(), "gateway refused to arm"
        self.clock.advance(1)
        self.gateway.poll()
        assert self.gateway.armed

    def pump(self):
        self.transport.pump()
        return self.gateway.poll()

    def settle(self, ms):
        self.clock.advance(ms)
        return self.pump()

    def cmd_lines(self):
        return [line for line in self.transport.sent if line.get("kind") == "cmd"]


class BoardOnly:
    """A bare VirtualBoard with a fresh session armed on epoch 1."""

    def __init__(self):
        self.clock = VirtualClock()
        self.board = VirtualBoard(self.clock)
        self.board.start()
        self.board.take_outbound()
        self.board.receive({"v": 1, "kind": "arm", "session": self.board.session, "epoch": 1})
        self.board.take_outbound()

    def heartbeat(self, ticket):
        return self.board.receive({"v": 1, "kind": "heartbeat", "session": self.board.session,
                                   "epoch": 1, "ticket": ticket})

    def cmd(self, seq, ticket, op):
        return self.board.receive({"v": 1, "kind": "cmd", "session": self.board.session,
                                   "epoch": 1, "seq": seq, "ticket": ticket,
                                   "ticket_age_limit_ms": 250, "op": op})


class SchemaGateTest(unittest.TestCase):
    def test_schema_invalid_ops_never_reach_the_transport(self):
        bad_ops = [
            {"type": "key_tap", "key": 4, "duration_ms": 60, "extra": 1},
            {"type": "key_tap", "key": 116, "duration_ms": 60},      # usage gap 116..223
            {"type": "key_tap", "key": 160, "duration_ms": 60},
            {"type": "key_tap", "key": 223, "duration_ms": 60},
            {"type": "key_tap", "key": 4, "duration_ms": 1001},
            {"type": "key_tap", "key": 4, "duration_ms": 0},
            {"type": "key_up", "key": 3},
            {"type": "key_up", "key": 116},
            {"type": "key_down", "key": 4, "max_hold_ms": 1001},
            {"type": "key_down", "key": 4, "max_hold_ms": 0},
            {"type": "mouse_move", "dx": 128, "dy": 0},
            {"type": "mouse_move", "dx": -128, "dy": 0},
            {"type": "mouse_wheel", "steps": 9},
            {"type": "mouse_click", "button": "back", "duration_ms": 10},
            {"type": "combo", "keys": [4], "duration_ms": 10},
            {"type": "combo", "keys": [4, 4], "duration_ms": 10},
            {"type": "delay", "duration_ms": 10},                    # not a v1 op
            {"type": "release_all", "extra": True},
        ]
        h = Harness()
        h.arm()
        h.settle(0)
        before = len(h.cmd_lines())
        for op in bad_ops:
            self.assertIsNone(h.gateway.send(json.loads(json.dumps(op)), budget_ms=100),
                              f"gateway sent schema-invalid op {op}")
        self.assertEqual(len(h.cmd_lines()), before)
        self.assertEqual(h.board.history(), [])

    def test_load_cmd_validator_returns_none_on_an_invalid_schema_file(self):
        # a schema file that is valid JSON but not a usable draft-2020-12 schema
        # must fail closed (None + diagnostic), never raise out of Gateway.__init__
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "schema.json"
            path.write_text(json.dumps({"type": "banana"}), encoding="utf-8")
            diagnostics = []
            validator = gateway_mod.load_cmd_validator(path, diagnostics=diagnostics)
            self.assertIsNone(validator)
            self.assertTrue(diagnostics, "a human-readable reason must be reported")
        # the real schema still loads
        self.assertIsNotNone(gateway_mod.load_cmd_validator())

    def test_gateway_on_a_corrupt_schema_refuses_to_arm_or_send(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "schema.json"
            path.write_text(json.dumps({"type": "banana"}), encoding="utf-8")
            original = gateway_mod.SCHEMA_PATH
            gateway_mod.SCHEMA_PATH = path
            try:
                clock = VirtualClock()
                transport = InProcessTransport(clock)
                gateway = Gateway(clock, transport, device_id=None, enabled=True)
                transport.bind_host(gateway)
                board = VirtualBoard(clock)
                transport.bind_board(board)
                transport.start_board()
                gateway.poll()
                self.assertIsNone(gateway._validator)
                self.assertFalse(gateway.arm())
                self.assertIsNone(gateway.send(dict(TAP), budget_ms=100))
                self.assertEqual(gateway._validator_diagnostics,
                                 [d for d in gateway._validator_diagnostics if d])
            finally:
                gateway_mod.SCHEMA_PATH = original


class EpochAndStopTest(unittest.TestCase):
    def test_epoch_mismatch_latches_and_releases(self):
        b = BoardOnly()
        b.heartbeat(1)
        b.cmd(1, 1, dict(HOLD))
        self.assertEqual(b.board.held(), {"key:4"})
        b.clock.advance(5)
        b.board.take_outbound()
        outs_before = len(b.board.history())
        downs_before = len([e for e in b.board.history() if e.get("down")])
        replies = b.board.receive({"v": 1, "kind": "cmd", "session": b.board.session,
                                   "epoch": 5, "seq": 2, "ticket": 1,
                                   "ticket_age_limit_ms": 250, "op": dict(TAP)})
        self.assertEqual(replies[0].get("reason"), "epoch_mismatch")
        self.assertFalse(b.board.armed)
        self.assertTrue(b.board.latched)
        self.assertEqual(b.board.held(), set())
        self.assertEqual(len([e for e in b.board.history() if e.get("down")]), downs_before)
        self.assertLess(len(b.board.history()), outs_before + 2)   # only stop/ack traffic

    def test_release_all_command_releases_held_keys_and_dones(self):
        b = BoardOnly()
        b.heartbeat(1)
        self.assertEqual([m["phase"] for m in b.cmd(1, 1, dict(HOLD))], ["accepted", "done"])
        self.assertEqual(b.board.held(), {"key:4"})
        b.clock.advance(5)
        b.board.take_outbound()
        self.assertEqual([m["phase"] for m in b.cmd(2, 1, {"type": "release_all"})],
                         ["accepted", "done"])
        self.assertEqual(b.board.held(), set())
        self.assertEqual(b.board.history()[-1], {"type": "release_all"})

    def test_stop_releases_held_keys_even_when_max_hold_is_pending(self):
        b = BoardOnly()
        b.heartbeat(1)
        b.cmd(1, 1, dict(HOLD))
        self.assertEqual(b.board.held(), {"key:4"})
        b.board.receive({"v": 1, "kind": "stop", "session": b.board.session, "epoch": 1,
                         "reason": "operator"})
        self.assertEqual(b.board.held(), set())
        self.assertFalse(b.board.armed)
        b.clock.advance(LEASE_MS + TICK_MS)      # old max_hold timer must stay dead
        self.assertEqual(b.board.held(), set())
        self.assertEqual([m for m in b.board.take_outbound() if m.get("kind") == "stopped"],
                         [])


class ForeignLineTest(unittest.TestCase):
    def test_foreign_or_stale_lines_trigger_no_heartbeat_and_no_state_change(self):
        h = Harness()
        h.arm()
        h.settle(0)
        seq = h.gateway.send(dict(TAP), budget_ms=100)
        self.assertEqual(seq, 1)
        before_sent = len(h.transport.sent)
        h.gateway.receive({"v": 1, "kind": "tick", "session": "foreign", "epoch": 9,
                           "ticket": 10 ** 6})
        h.gateway.receive({"v": 1, "kind": "tick", "session": h.gateway.session,
                           "epoch": 99, "ticket": 10 ** 6})
        h.gateway.receive({"v": 1, "kind": "ack", "session": h.gateway.session, "epoch": 99,
                           "seq": 1, "phase": "done"})
        h.gateway.receive({"v": 1, "kind": "armed", "session": h.gateway.session, "epoch": 7})
        h.gateway.receive({"v": 1, "kind": "stopped", "session": "other", "epoch": 1,
                           "reason": "hostile"})
        self.assertIsNotNone(h.gateway.inflight)          # fake done must not clear it
        self.assertEqual(h.gateway.epoch, 1)
        self.assertEqual(h.gateway._next_seq, 2)
        self.assertFalse(h.gateway.stopped)
        new_lines = h.transport.sent[before_sent:]
        self.assertEqual([line for line in new_lines if line.get("kind") == "heartbeat"], [])
        h.settle(60)
        self.assertIsNone(h.gateway.inflight)             # the real done still lands
        self.assertEqual(len([e for e in h.board.history() if e.get("down")]), 1)


class StaleRetransmitTest(unittest.TestCase):
    def test_identical_retransmit_refused_once_tickets_go_stale(self):
        h = Harness()
        h.arm()
        h.settle(0)
        self.assertEqual(h.gateway.send(dict(TAP), budget_ms=100), 1)
        h.transport.cut()                                  # board acks never come back
        h.clock.advance(80)
        self.assertEqual(h.gateway.send(dict(TAP), budget_ms=100), 1)   # same-seq retransmit
        h.clock.advance(200)                               # no ticks for 280 ms now
        self.assertIsNone(h.gateway.send(dict(TAP), budget_ms=100))     # stale: refused
        self.assertEqual(len(h.cmd_lines()), 2)            # nothing new on the wire
        events = h.settle(200)                             # done deadline fires (accepted was seen)
        stopped = [e for e in events if e.get("state") == "stopped"]
        self.assertEqual(stopped[0]["reason"], "done_timeout")
        self.assertEqual([line["seq"] for line in h.cmd_lines()], [1, 1])
        downs = [e for e in h.board.history() if e.get("down")]
        ups = [e for e in h.board.history() if e.get("type") == "key" and not e.get("down")]
        self.assertEqual(len(downs), 1)                    # the tap ran exactly once
        self.assertEqual(len(ups), 1)


class LeaseReleaseTest(unittest.TestCase):
    def test_stale_heartbeat_does_not_renew_the_lease(self):
        b = BoardOnly()
        b.heartbeat(1)                                   # issued at t=0, renewed at t=0
        b.clock.advance(300)                             # ticket 1 is now 300 ms old
        b.board.take_outbound()
        b.heartbeat(1)                                   # replay: must be refused (repeat + stale)
        self.assertEqual(b.board._last_renewed, 1)
        b.clock.advance(100)
        b.board.take_outbound()
        b.heartbeat(2)                                   # ticket 2 issued at t=100... now 400 ms old
        self.assertEqual(b.board._last_renewed, 1)       # too old: lease must not extend
        stopped = None
        while b.clock.now_ms() < 1700:
            b.clock.advance(10)
            for m in b.board.take_outbound():
                if m.get("kind") == "stopped":
                    stopped = b.clock.now_ms()
        self.assertIsNotNone(stopped, "lease must expire without a fresh renewal")
        self.assertLessEqual(stopped, LEASE_MS + 20)     # from the only renewal at t=0

    def test_lease_releases_a_key_whose_hold_deadline_is_beyond_the_lease(self):
        b = BoardOnly()
        b.heartbeat(1)                                     # renewal at t=0
        b.clock.advance(1000)
        b.board.take_outbound()
        self.assertEqual([m["phase"] for m in b.cmd(1, b.board._ticket_no,
                                                    dict(HOLD, max_hold_ms=1000))],
                         ["accepted", "done"])
        self.assertEqual(b.board.held(), {"key:4"})
        released = None
        reason = None
        while b.clock.now_ms() < 2600:
            b.clock.advance(10)
            for m in b.board.take_outbound():
                if m.get("kind") == "stopped":
                    reason = m.get("reason")
            if released is None and not b.board.held():
                released = b.clock.now_ms()
                break
        self.assertEqual(reason, "lease_lost")
        self.assertEqual(released, LEASE_MS)               # exactly one lease window
        self.assertTrue(b.board.latched)


class BoundedStateTest(unittest.TestCase):
    def test_internals_stay_bounded_over_many_epochs(self):
        h = Harness()
        h.init = None
        board = h.board
        downs = 0
        for epoch in range(2, 62):
            h.gateway.set_health("capture", True)
            h.gateway.arm()
            h.settle(1)
            seq = h.gateway.send(dict(HOLD), budget_ms=100)
            if seq is not None:
                downs += 1
                h.settle(5)
            h.gateway.stop("cycle")
            h.settle(1)
            self.assertLessEqual(len(board._ack_cache), 2)
            self.assertLessEqual(len(board._tickets), 105)   # ~10 s of ticks
            self.assertLessEqual(len(board._timers), 8)
        self.assertEqual(downs, 60)
        self.assertEqual(board.held(), set())
        self.assertEqual(len(board.history()), 2 * downs)    # key down + stop's release_all
        self.assertEqual(len([e for e in board.history() if e.get("type") == "release_all"]), 60)


class RealClockSweepTest(unittest.TestCase):
    def test_force_release_fires_within_a_sweep_period_on_the_real_clock(self):
        # bounded live check (~0.5 s); skip when the timer resolution is too coarse
        start = time.monotonic()
        time.sleep(0.02)
        if time.monotonic() - start > 0.06:
            self.skipTest("machine timer too coarse for a bounded live check")
        board = VirtualBoard(Clock())
        board.start()
        board.take_outbound()
        board.receive({"v": 1, "kind": "arm", "session": board.session, "epoch": 1})
        board.take_outbound()
        board.receive({"v": 1, "kind": "heartbeat", "session": board.session,
                       "epoch": 1, "ticket": 1})
        board.take_outbound()
        board.receive({"v": 1, "kind": "cmd", "session": board.session, "epoch": 1,
                       "seq": 1, "ticket": board._ticket_no, "ticket_age_limit_ms": 250,
                       "op": dict(HOLD, max_hold_ms=150)})
        board.take_outbound()
        self.assertEqual(board.held(), {"key:4"})
        deadline = time.monotonic() + 0.150
        released = None
        while time.monotonic() < deadline + 0.25:
            time.sleep(0.02)
            held = board.held()                              # held() drives the lazy sweep
            board.take_outbound()
            if released is None and not held:
                released = time.monotonic()
                break
        self.assertIsNotNone(released)
        self.assertLessEqual(released - deadline, 0.06)      # within ~3 sweep periods


class ServerCloseTest(unittest.TestCase):
    def test_gateway_stops_when_the_board_side_closes_mid_session(self):
        # an armed but idle gateway (no in-flight command, ticks arriving) must learn
        # of a board-side close through the transport's lost-link sentinel within a
        # bounded time; a silent InProcessTransport cut stays the F03 deaf case
        import asyncio

        async def scenario():
            board = VirtualBoard(Clock())
            captured = {}

            async def handler(reader, writer):
                captured["writer"] = writer
                await serve_board(board, reader, writer)

            server = await asyncio.start_server(handler, "127.0.0.1", 0, limit=LINE_LIMIT)
            port = server.sockets[0].getsockname()[1]
            loop = asyncio.get_running_loop()
            from boardhid.transport import TcpTransport
            transport = TcpTransport("127.0.0.1", port)
            gateway = Gateway(Clock(), transport, device_id=board.device_id, enabled=True)
            transport.bind_host(gateway)
            await loop.run_in_executor(None, transport.connect)
            try:
                for _ in range(50):
                    await asyncio.sleep(0.02)
                    gateway.poll()
                    if gateway.session:
                        break
                gateway.arm()
                for _ in range(50):
                    await asyncio.sleep(0.02)
                    gateway.poll()
                    if gateway.armed:
                        break
                self.assertTrue(gateway.armed)
                captured["writer"].close()                 # the board side is gone
                reason = None
                for _ in range(150):                       # at most 3 s of idle polling
                    await asyncio.sleep(0.02)
                    events = gateway.poll()
                    if gateway.stopped:
                        stopped = [e for e in events if e.get("state") == "stopped"]
                        self.assertTrue(stopped, "the stop event must reach the runner")
                        self.assertEqual(stopped[0].get("reason"), "transport_lost")
                        reason = gateway.stop_reason
                        break
                self.assertEqual(reason, "transport_lost",
                                 "idle gateway never learned of the dead link")
                self.assertFalse(gateway.armed)
            finally:
                transport.close()
                server.close()
                await server.wait_closed()
        asyncio.run(scenario())



if __name__ == "__main__":
    unittest.main()
