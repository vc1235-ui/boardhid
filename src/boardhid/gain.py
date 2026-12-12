"""Pointer gain measurement for the real board.

The board emits relative mouse moves and Windows pointer ballistics scales them
(reference values only, this package has not measured a real board yet: upstream measured
~1.45x for +60 -> +87 and ~1.56x for -120 -> -187, and the multiplier drifts a few
percent with the step size), so the runner's cursor-jump takeover heuristic needs
move_gain to predict the post-move position. measure_gain is a plain function over
two seams: send_move(dx, dy) must send ONE mouse_move and block until the board's
done ack, cursor_pos() reads the screen cursor. It only ever asks for relative
moves along +x/-x and never for a button: the board is the only hand on the cursor
here.
"""

import statistics
import time

from boardhid.rawinput import is_foreign_input

_QUIET_PX = 1        # cursor movement at or under this counts as still
_POLL_MS = 20        # quiet-check poll interval
_EDGE_PX = 4        # an end reading this close to the right edge looks truncated


class OperatorTakeover(RuntimeError):
    """Operator or injected input moved the cursor during a measurement: abort, and
    leave the cursor where the operator left it (never fight the operator for it)."""


def wait_cursor_quiet(cursor_pos, settle_ms, guard=None, timeout_ms=5000):
    """Block until the cursor has stayed still for settle_ms; False on timeout.

    guard() runs between polls so the caller can abort on operator input (raise)
    and keep pumping the gateway's ticks; it is also called once when settle_ms
    is 0, which makes the wait a no-op for tests.
    """
    if settle_ms <= 0:
        if guard is not None:
            guard()
        return True
    last = cursor_pos()
    quiet_ms = 0
    started = time.monotonic()
    while quiet_ms < settle_ms:
        if guard is not None:
            guard()
        time.sleep(_POLL_MS / 1000)
        current = cursor_pos()
        if max(abs(current[0] - last[0]), abs(current[1] - last[1])) <= _QUIET_PX:
            quiet_ms += _POLL_MS
        else:
            quiet_ms = 0
        last = current
        if (time.monotonic() - started) * 1000 > timeout_ms:
            return False
    return True


def check_operator(monitor, silent_limit_ms=500):
    """The monitor side of the gain guard, shared by the quiet waits and the ack
    wait: OperatorTakeover on any foreign input (is_foreign_input: operator or
    injected events, and keyboard events from the board's own interfaces - a
    human typing on the board must abort the measurement; board mouse events are
    the measurement itself and pass), RuntimeError when the monitor thread is
    dead or unanswerably silent. The gateway/ticket side of the guard stays with
    the caller (it needs the gateway object)."""
    if monitor.error is not None:
        raise RuntimeError(f"raw input monitor died: {monitor.error}")
    silent = monitor.silent_for_ms(time.monotonic_ns() // 1_000_000)
    if silent > silent_limit_ms:
        raise RuntimeError(f"raw input monitor silent for {silent} ms (limit {silent_limit_ms})")
    for event in monitor.poll():
        if is_foreign_input(event):
            raise OperatorTakeover(f"operator input during measurement "
                                   f"({getattr(event, 'kind', '?')}); the cursor is the "
                                   "operator's now")


def should_restore_cursor(error):
    """True unless the abort was an operator takeover: a cursor the operator just
    grabbed must not be yanked back to the measurement start (host-side errors and
    clean completions still restore)."""
    return not isinstance(error, OperatorTakeover)


def wait_move_done(gateway, seq, monitor, timeout_s=2.0, sleep=time.sleep):
    """Wait for THIS command's done ack, draining the gateway exactly once per
    iteration: poll() returns and clears its events, so the same single batch must
    carry both the gateway-stop check and the ack scan - a second poll in the same
    iteration would silently swallow every ack that arrived between the two calls.

    Raises RuntimeError on a gateway stop or a rejected ack, OperatorTakeover (via
    check_operator) on operator input during the wait, and TimeoutError when the
    done never shows up."""
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        for event in gateway.poll():
            kind = event.get("kind")
            if kind == "device" and event.get("state") == "stopped":
                raise RuntimeError(f"gateway stopped: {event.get('reason')}")
            if kind == "ack" and event.get("seq") == seq:
                if event.get("phase") == "rejected":
                    raise RuntimeError("the board rejected the move")
                if event.get("phase") == "done":
                    return
        check_operator(monitor)
        sleep(0.005)
    raise TimeoutError(f"no done ack for seq {seq} within {timeout_s:g} s")


def measure_gain(send_move, cursor_pos, steps, samples, settle_ms, guard=None,
                 bounds=None, margin_px=40):
    """Per step s: wait quiet, record start, send (s, 0) (send_move blocks for the
    done ack), wait quiet again, record end. Repeats samples times per step and
    reports the median dx and gain = median dx / step as one dict per step.

    bounds is (width, height) of the screen (None disables the room check, tests).
    A sample only starts when start + step*2 + margin_px stays inside the screen;
    samples without room are skipped and counted (a clipped move would shrink the
    median and silently underestimate the gain). After every measured move the
    reverse move (-s, 0) goes out at once to undo the cumulative drift - it is
    still a relative move, never a button, and it is NOT counted.

    Raises whatever send_move or guard raises (OperatorTakeover, refused move,
    dead monitor), and RuntimeError when every sample of a step was skipped.
    """
    results = []
    for step in steps:
        dxs, dys = [], []
        skipped = truncated = 0
        for _ in range(samples):
            if not wait_cursor_quiet(cursor_pos, settle_ms, guard):
                raise RuntimeError(f"cursor never settled before the step {step} move")
            start = cursor_pos()
            if bounds is not None and start[0] + step * 2 + margin_px > bounds[0]:
                skipped += 1
                continue
            send_move(int(step), 0)
            if not wait_cursor_quiet(cursor_pos, settle_ms, guard):
                raise RuntimeError(f"cursor never settled after the step {step} move")
            end = cursor_pos()
            if bounds is not None and end[0] >= bounds[0] - _EDGE_PX:
                truncated += 1   # the move ran into the right edge: dx is a lower bound
            dxs.append(end[0] - start[0])
            dys.append(end[1] - start[1])
            send_move(-int(step), 0)   # undo the drift; not counted
            if not wait_cursor_quiet(cursor_pos, settle_ms, guard):
                raise RuntimeError(f"cursor never settled after the step {step} return move")
        if not dxs:
            raise RuntimeError(
                f"step {step}: all {samples} samples skipped - not enough room right of "
                f"the cursor (needs step*2 + {margin_px} px inside the screen); move the "
                "cursor toward the screen centre and rerun")
        median_dx = statistics.median(dxs)
        results.append({"step": int(step), "dx_samples": dxs, "dy_samples": dys,
                        "dx_median": median_dx, "gain": round(median_dx / step, 4),
                        "skipped_samples": skipped, "truncated_samples": truncated})
    return results
