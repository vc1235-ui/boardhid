"""PC-side gateway of protocol v1 (wow-ai-assistant docs/protocol.md): owns control.

The gateway validates every op against the bundled schemas/command.schema.json before it
leaves the host, keeps one command in flight, echoes board tickets as heartbeats
only while every health component is healthy, and stops on any timeout: ack
deadlines, an arm that stays unanswered (arm_timeout) and a silent session
(link_lost). It is transport-agnostic and single-threaded: the runner calls
poll() regularly and the transport hands incoming board lines to receive() on
the same thread.
"""

import json
from pathlib import Path

SCHEMA_PATH = Path(__file__).resolve().parent / "schemas" / "command.schema.json"
PROTOCOL_V = 1
TICKET_AGE_LIMIT_MS = 250          # board refuses tickets older than this; gateway pre-refuses
ACCEPTED_TIMEOUT_MS = 200          # accepted must arrive within 200 ms of send
DONE_SLACK_MS = 250                # done within budget_ms + 250 ms counted from accepted
ARM_TIMEOUT_MS = 500               # armed must follow arm within 500 ms (docs/protocol.md)
LINK_LOST_MS = 1000                # session silent for 1 s means the link is gone (docs/protocol.md)
HEALTH_COMPONENTS = ("capture", "focus", "takeover", "core", "gateway")
TRANSPORT_LOST = "transport_lost"  # transport sentinel: the link is gone, the host stops


def load_cmd_validator(schema_path=None, diagnostics=None):
    """Draft202012 validator for the shared cmd schema, or None when unavailable.

    None means fail closed: callers must refuse to send anything that was not
    validated. When diagnostics (a list) is passed, a human-readable reason for
    the unavailability is appended to it.
    """
    try:
        from jsonschema import Draft202012Validator
        from jsonschema.exceptions import SchemaError, ValidationError
    except ImportError:
        if diagnostics is not None:
            diagnostics.append("jsonschema>=4.18 is not installed")
        return None
    path = Path(schema_path) if schema_path else SCHEMA_PATH
    try:
        schema = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        if diagnostics is not None:
            diagnostics.append(f"cannot read {path.name}: {error}")
        return None
    try:
        Draft202012Validator.check_schema(schema)
        validator = Draft202012Validator(schema)
        validator.is_valid({})     # flush unresolvable $refs here, not at send time
    except (ValueError, SchemaError, ValidationError) as error:
        if diagnostics is not None:
            reason = getattr(error, "message", None) or str(error)
            diagnostics.append(f"{path.name} is not a usable cmd schema: {reason}")
        return None
    except Exception:
        # jsonschema raises private wrapper errors for unresolvable $refs, and their
        # names move between versions; any of them still means fail closed
        if diagnostics is not None:
            diagnostics.append(f"{path.name} has unresolvable references")
        return None
    return validator


class Gateway:
    """Host side of the protocol. Events for the runner are dicts with at_ms/kind."""

    def __init__(self, clock, transport, device_id=None, enabled=True):
        self._clock = clock
        self._transport = transport
        self._device_id = device_id      # expected board id from hello; None accepts any
        self._enabled = enabled          # operator explicitly enabled this run
        self._validator_diagnostics = []
        self._validator = load_cmd_validator(diagnostics=self._validator_diagnostics)
        self._events = []
        self.session = None              # session adopted from hello
        self.epoch = 0                   # last epoch confirmed by armed/stopped
        self.armed = False
        self.stopped = False
        self.stop_reason = None
        self.inflight = None             # {"seq","op","message","sent_ms","budget_ms","accepted_ms"}
        self._health = {name: True for name in HEALTH_COMPONENTS}
        self._next_seq = 1
        self._pending_arm_epoch = None
        self._arm_sent_ms = None         # when the unanswered arm went out
        self._session_ms = None          # when the current session was adopted
        self._last_echoed_ticket = 0
        self._last_ticket = None         # latest tick seen: (ticket, at_ms)

    # -- runner API ---------------------------------------------------------

    def poll(self):
        """Drain the transport, enforce ack deadlines, return and clear pending events."""
        pump = getattr(self._transport, "pump", None)
        if pump is not None:
            pump()
        self._check_deadlines()
        events, self._events = self._events, []
        return events

    def receive(self, line):
        """Entry point for every board line handed over by the transport."""
        if not isinstance(line, dict):
            if line == TRANSPORT_LOST and not self.stopped:
                # the transport reported the link gone: stop even with nothing in flight
                self._begin_stopped(TRANSPORT_LOST)
            return
        if line.get("v") != PROTOCOL_V:
            return
        kind = line.get("kind")
        if kind == "hello":
            self._receive_hello(line)
            return
        if self.session is None or line.get("session") != self.session:
            return  # not our session
        if kind == "armed":
            self._receive_armed(line)
        elif kind == "tick":
            self._receive_tick(line)
        elif kind == "ack":
            self._receive_ack(line)
        elif kind == "stopped":
            self._receive_stopped(line)
        # unknown board kinds are ignored

    def send(self, op, budget_ms):
        """Send one protocol op; returns its seq, or None when refused. Never re-sends
        an executed-but-unconfirmed action under a new seq (only byte-identical retransmit)."""
        if not (self._enabled and self.armed and not self.stopped) or self._validator is None:
            return None
        if not all(self._health.values()):
            return None
        if self._last_ticket is None or self._clock.now_ms() - self._last_ticket[1] > TICKET_AGE_LIMIT_MS:
            return None  # no fresh ticket: never queue a stale action
        if self.inflight is not None:
            if op == self.inflight["op"]:
                # identical content under the same seq is the one safe retransmit:
                # the board dedupes it and re-sends its recorded ack
                seq = self.inflight["seq"]     # the ack may arrive during send()
                self._send_line(self.inflight["message"])
                return None if self.stopped else seq
            return None  # one command in flight
        ticket, _ = self._last_ticket
        message = {"v": PROTOCOL_V, "kind": "cmd", "session": self.session, "epoch": self.epoch,
                   "seq": self._next_seq, "ticket": ticket, "ticket_age_limit_ms": TICKET_AGE_LIMIT_MS,
                   "op": op}
        if not self._validator.is_valid(message):
            return None
        self.inflight = {"seq": self._next_seq, "op": op, "message": message,
                         "sent_ms": self._clock.now_ms(), "budget_ms": budget_ms, "accepted_ms": None}
        self._next_seq += 1
        self._send_line(message)
        return None if self.stopped else message["seq"]

    def stop(self, reason):
        """Highest priority: revoke control, refuse normal commands. Idempotent, repeatable."""
        first = not self.stopped
        self.stopped = True
        self.armed = False
        self.stop_reason = reason
        self.inflight = None  # result unknown from now on; never re-send
        self._pending_arm_epoch = None  # an armed still in flight must not re-arm us
        self._arm_sent_ms = None
        if self.session is not None:
            self._send_line({"v": PROTOCOL_V, "kind": "stop", "session": self.session,
                             "epoch": self.epoch, "reason": reason})
        if first:
            self._event("device", state="stopped", reason=reason)

    def arm(self):
        """Operator-enabled enable request. True when armed already or the arm went out."""
        if not self._enabled or self._validator is None:
            return False
        if self.armed:
            return True
        if self.session is None or not all(self._health.values()):
            return False
        self._pending_arm_epoch = self.epoch + 1
        self._arm_sent_ms = self._clock.now_ms()
        self._send_line({"v": PROTOCOL_V, "kind": "arm", "session": self.session,
                         "epoch": self._pending_arm_epoch})
        return True

    def set_health(self, component, healthy):
        """Record a component's own health flag; an unhealthy one revokes control."""
        if component not in self._health:
            raise ValueError(f"unknown health component: {component}")
        if self._health[component] == healthy:
            return
        self._health[component] = healthy
        if not healthy and self.armed and not self.stopped:
            # a frozen component must never be kept alive by continued renewals
            self.stop(f"{component}_stale")

    # -- board lines --------------------------------------------------------

    def _receive_hello(self, line):
        device_id = line.get("device_id")
        if self._device_id is not None and device_id != self._device_id:
            return  # not our paired board
        session = line.get("session")
        if not isinstance(session, str) or session == self.session:
            return
        if self.session is not None and not self.stopped:
            # reconnect: the old session's in-flight result is unknown, never re-send
            self._begin_stopped("reconnect")
        self.session = session
        self.epoch = 0
        self.armed = False
        self.stopped = False
        self.stop_reason = None
        self._next_seq = 1
        self._pending_arm_epoch = None
        self._arm_sent_ms = None
        self._session_ms = self._clock.now_ms()
        self._last_echoed_ticket = 0
        self._last_ticket = None
        self._event("device", state="disarmed")

    def _receive_armed(self, line):
        # a stop/arm-replacement clears _pending_arm_epoch, so a delayed or duplicated
        # armed for an earlier request can never match and re-arm us
        if line.get("epoch") != self._pending_arm_epoch:
            return
        self.epoch = line["epoch"]
        self.armed = True
        self.stopped = False
        self._pending_arm_epoch = None
        self._arm_sent_ms = None
        self._next_seq = 1
        self._last_echoed_ticket = 0
        self._event("device", state="armed")

    def _receive_tick(self, line):
        if line.get("epoch") != self.epoch or not isinstance(line.get("ticket"), int):
            return
        self._last_ticket = (line["ticket"], self._clock.now_ms())
        if (self.armed and not self.stopped and all(self._health.values())
                and line["ticket"] > self._last_echoed_ticket):
            self._last_echoed_ticket = line["ticket"]
            self._send_line({"v": PROTOCOL_V, "kind": "heartbeat", "session": self.session,
                             "epoch": self.epoch, "ticket": line["ticket"]})

    def _receive_ack(self, line):
        if line.get("epoch") != self.epoch or self.inflight is None:
            return
        if line.get("seq") != self.inflight["seq"]:
            return
        phase = line.get("phase")
        if phase == "accepted":
            self.inflight["accepted_ms"] = self._clock.now_ms()
        elif phase in ("done", "rejected"):
            self.inflight = None
        else:
            return
        event = {"seq": line["seq"], "phase": phase}
        if "reason" in line:
            event["reason"] = line["reason"]
        self._event("ack", **event)

    def _receive_stopped(self, line):
        if line.get("epoch") != self.epoch:
            return
        if not self.stopped:
            self._begin_stopped(line.get("reason", "board_stopped"))

    def _begin_stopped(self, reason):
        self.stopped = True
        self.armed = False
        self.stop_reason = reason
        self.inflight = None  # result unknown from now on; never re-send
        self._pending_arm_epoch = None  # an armed still in flight must not re-arm us
        self._arm_sent_ms = None
        self._event("device", state="stopped", reason=reason)

    # -- internals ----------------------------------------------------------

    def _send_line(self, message):
        """A send failure is a detected link failure: stop locally, never trust the link."""
        try:
            self._transport.send(message)
        except (ConnectionError, OSError, RuntimeError):
            if not self.stopped:
                self._begin_stopped("transport_lost")

    def _check_deadlines(self):
        if self.stopped:
            return
        now = self._clock.now_ms()
        if self.session is not None:
            # a live board ticks every 100 ms; 1 s of silence means the link is gone
            reference = self._last_ticket[1] if self._last_ticket else self._session_ms
            if now - reference > LINK_LOST_MS:
                self.stop("link_lost")
                return
        if self._arm_sent_ms is not None and now - self._arm_sent_ms > ARM_TIMEOUT_MS:
            self.stop("arm_timeout")
            return
        if self.inflight is None:
            return
        flight = self.inflight
        if flight["accepted_ms"] is None:
            if now - flight["sent_ms"] > ACCEPTED_TIMEOUT_MS:
                self.stop("accepted_timeout")
        elif now - flight["accepted_ms"] > flight["budget_ms"] + DONE_SLACK_MS:
            self.stop("done_timeout")

    def _event(self, kind, **fields):
        event = {"at_ms": self._clock.now_ms(), "kind": kind,
                 "session": self.session, "epoch": self.epoch}
        event.update(fields)
        self._events.append(event)
