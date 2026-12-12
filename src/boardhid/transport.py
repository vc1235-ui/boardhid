"""Transports for protocol v1: an in-process delay-line pair and JSON Lines over TCP/TLS.

Both sides speak the same wire format (UTF-8 JSON Lines, one line max 2048 bytes
including the newline). The host side feeds every board line into Gateway.receive
from the runner's thread via pump(); the board side is attached with serve_board.
TlsListenerTransport is the reverse direction for the real device: the board dials
the PC over mutual TLS (pairing store from wow-ai-assistant, see boardhid/pairing.py).
"""

import asyncio
import json
from collections import deque
from itertools import count
import queue
import socket
import ssl
import threading
import time

from boardhid.gateway import TRANSPORT_LOST
from boardhid.pairing import device_id_of, load_pairing, server_context

LINE_LIMIT = 2048   # max bytes per line INCLUDING the newline (docs/protocol.md)
FLUSH_S = 0.005     # board-side tick/release flush interval
WRITE_BUFFER_CAP = 64 * 1024   # above this, drop ticks: no fresh tickets -> sends stop, lease expires


def encode_line(message):
    return (json.dumps(message, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")


class InProcessTransport:
    """A pair of one-way delay lines connecting a Gateway with a VirtualBoard.

    bind_host(gateway), bind_board(board), then hand board.start()'s return lines
    to board_emit(). latency_ms applies to each direction; cut() simulates silent
    network loss (no close notification, so the board must rely on its lease).
    """

    def __init__(self, clock, latency_ms=0):
        if latency_ms < 0:
            raise ValueError("latency_ms must be >= 0")
        if latency_ms and not hasattr(clock, "call_later"):
            raise ValueError("latency_ms > 0 needs a clock with call_later (e.g. VirtualClock)")
        self._clock = clock
        self._latency_ms = latency_ms
        self._host = None
        self._board = None
        self._pending = []
        self._order = count()
        self._cut = False

    def bind_host(self, host):
        """host needs receive(line: dict)."""
        self._host = host

    def bind_board(self, board):
        """board needs receive(line) -> list[dict] and take_outbound() -> list[dict]."""
        self._board = board

    def start_board(self):
        """Run board.start() and put its hello line(s) on the wire."""
        for message in self._board.start():
            self.board_emit(message)

    def send(self, line):
        self._inject("down", line)          # host -> board

    def board_emit(self, line):
        self._inject("up", line)            # board -> host

    def pump(self):
        """Deliver board-timer messages (ticks, lease stops) to the host side."""
        if self._cut or self._board is None:
            return
        for message in self._board.take_outbound():
            self.board_emit(message)

    def cut(self):
        """Network loss from now on: queued traffic is lost, nothing is delivered."""
        self._cut = True
        for entry in self._pending:
            self._clock.cancel(entry)
        self._pending.clear()

    def _inject(self, direction, line):
        if self._cut or self._board is None or self._host is None:
            return
        if self._latency_ms == 0:
            self._deliver(direction, line)
        else:
            entry = self._clock.call_later(self._latency_ms, lambda: self._deliver(direction, line))
            self._pending.append(entry)

    def _deliver(self, direction, line):
        if self._cut or self._board is None or self._host is None:
            return
        if direction == "down":
            for message in self._board.receive(line):
                self.board_emit(message)
        else:
            self._host.receive(line)


async def serve_board(board, reader, writer):
    """Attach a VirtualBoard to one asyncio connection (board side of TCP)."""
    stop = asyncio.Event()

    async def flusher():
        # no drain() here: this loop is the only driver of the board timers in TCP
        # mode, and releases must never wait on the network ("板端仍须凭本地定时器释放")
        while not stop.is_set():
            await asyncio.sleep(FLUSH_S)
            outbound = board.take_outbound()
            if writer.transport.get_write_buffer_size() > WRITE_BUFFER_CAP:
                # the peer stopped reading: drop ticks so the buffer cannot grow unboundedly
                outbound = [message for message in outbound if message.get("kind") != "tick"]
            for message in outbound:
                writer.write(encode_line(message))

    flush_task = asyncio.create_task(flusher())
    try:
        for message in board.start():
            writer.write(encode_line(message))
        await writer.drain()
        while True:
            try:
                raw = await reader.readuntil(b"\n")
            except asyncio.IncompleteReadError:
                break
            except (asyncio.LimitOverrunError, ValueError):
                board.corrupt_input("line_too_long")
                break
            if len(raw) > LINE_LIMIT:
                # 每行上限 2048 字节（含换行）: readuntil hands a line back whole when it
                # arrives in one chunk, so the exact limit (newline included) is enforced here
                board.corrupt_input("line_too_long")
                break
            try:
                text = raw.decode("utf-8")
            except UnicodeDecodeError:
                board.corrupt_input("bad_encoding")
                break
            try:
                line = json.loads(text)
            except (ValueError, RecursionError):
                # deep nesting raises RecursionError, not a ValueError; from the wire
                # it is still just bad_json for the board (see TlsListenerTransport._decode)
                board.corrupt_input("bad_json")
                break
            if not isinstance(line, dict):
                board.corrupt_input("bad_json")
                break
            for message in board.receive(line):
                writer.write(encode_line(message))
            await writer.drain()
    except (ConnectionError, OSError):
        pass                             # peer aborted mid-session; the finally stops the board
    finally:
        stop.set()
        flush_task.cancel()
        try:
            await flush_task
        except (asyncio.CancelledError, ConnectionError, OSError):
            pass
        board.close()                    # TCP gone: the board must stop locally
        for message in board.take_outbound():
            writer.write(encode_line(message))
        try:
            await asyncio.wait_for(writer.drain(), 0.05)   # best effort, never a hang
        except (asyncio.TimeoutError, ConnectionError, RuntimeError, OSError):
            pass
        writer.close()


def ssl_server_context(certfile, keyfile, cafile=None):
    """TLS server side; cafile turns on mutual authentication (client cert required)."""
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(certfile, keyfile)
    if cafile:
        context.load_verify_locations(cafile)
        context.verify_mode = ssl.CERT_REQUIRED
    return context


def ssl_client_context(cafile, certfile=None, keyfile=None):
    """TLS client side; cert/key present the host's own certificate for mutual auth."""
    context = ssl.create_default_context(ssl.Purpose.SERVER_AUTH, cafile=cafile)
    if certfile and keyfile:
        context.load_cert_chain(certfile, keyfile)
    return context


class TcpTransport:
    """Host-side JSON Lines over TCP (optional mutual TLS) against localhost:<port>.

    Runs an asyncio loop in a daemon thread; connect() blocks until the session is
    up, send() is thread-safe, and pump() hands received board lines to the host
    sink registered with bind_host() on the caller's (runner) thread.
    """

    def __init__(self, host, port, tls=None, connect_timeout_s=5.0):
        # tls: {"ca": server CA file, "cert"/"key": this side's certificate for mutual auth}
        self._host = host
        self._port = port
        self._tls = tls
        self._timeout = connect_timeout_s
        self._sink = None
        self._lines = queue.Queue()
        self._loop = None
        self._thread = None
        self._writer = None
        self._outbound = None
        self._ready = threading.Event()
        self._first_line = threading.Event()   # a real board line arrived: the link works
        self._dead = threading.Event()         # the reader loop ended: the link is gone
        self._error = None
        self._closed = False

    def bind_host(self, sink):
        """sink needs receive(line: dict); called from pump() on the runner thread."""
        self._sink = sink

    def connect(self):
        self._thread = threading.Thread(target=self._run_loop, daemon=True, name="gateway-tcp")
        self._thread.start()
        if not self._ready.wait(self._timeout + 1.0):
            raise ConnectionError(f"connect to {self._host}:{self._port} timed out")
        if self._writer is None:
            raise ConnectionError(f"connect to {self._host}:{self._port} failed: {self._error}")
        # TLS 1.3 client handshakes can complete before the server rejects them; wait for
        # proof of a working link (first board line) or an early death before succeeding
        deadline = time.monotonic() + 2.0
        while not self._first_line.is_set():
            if self._dead.is_set():
                if self._thread is not None:
                    self._thread.join(0.2)       # let the reader thread record the reason
                raise ConnectionError(
                    f"link to {self._host}:{self._port} closed before hello "
                    f"({self._error}; check certificates)")
            if time.monotonic() > deadline:
                raise ConnectionError(f"no board line from {self._host}:{self._port} within 2 s")
            time.sleep(0.01)

    def send(self, line):
        if self._closed or self._loop is None:
            raise ConnectionError("transport is closed")
        try:
            self._loop.call_soon_threadsafe(self._enqueue_outbound, line)
        except RuntimeError:
            raise ConnectionError("transport is closed") from None

    def pump(self):
        while True:
            try:
                line = self._lines.get_nowait()
            except queue.Empty:
                return
            if self._sink is not None:
                self._sink.receive(line)

    def close(self):
        self._closed = True
        if (self._loop is not None and self._writer is not None
                and not self._loop.is_closed()):
            self._loop.call_soon_threadsafe(self._close_writer)
        if self._thread is not None:
            self._thread.join(timeout=2.0)

    # -- internals (run on the transport thread) ----------------------------

    def _run_loop(self):
        loop = asyncio.new_event_loop()
        self._loop = loop
        asyncio.set_event_loop(loop)
        try:
            loop.run_until_complete(self._session())
        except (OSError, ConnectionError, asyncio.IncompleteReadError, ssl.SSLError) as error:
            self._error = error
        finally:
            self._ready.set()
            loop.close()

    async def _session(self):
        tls_context = None
        if self._tls:
            tls_context = ssl_client_context(self._tls["ca"],
                                             self._tls.get("cert"), self._tls.get("key"))
        reader, writer = await asyncio.wait_for(
            asyncio.open_connection(self._host, self._port, ssl=tls_context, limit=LINE_LIMIT),
            self._timeout)
        self._writer = writer
        self._outbound = asyncio.Queue()
        writer_task = asyncio.get_running_loop().create_task(self._write_lines(writer))
        try:
            self._ready.set()
            while True:
                try:
                    raw = await reader.readuntil(b"\n")
                except asyncio.IncompleteReadError:
                    raise
                except (asyncio.LimitOverrunError, ValueError) as error:
                    raise ConnectionError("board sent a line beyond the 2048-byte limit") from error
                try:
                    line = json.loads(raw.decode("utf-8"))
                except (ValueError, RecursionError):
                    # deep nesting from the wire raises RecursionError, not ValueError;
                    # keep the same undecodable-line placeholder as bad JSON
                    line = f"undecodable line from board ({len(raw)} bytes)"
                self._lines.put(line)
                if line != TRANSPORT_LOST:
                    self._first_line.set()
        except asyncio.IncompleteReadError:
            pass
        finally:
            writer_task.cancel()
            writer.close()
            self._dead.set()                 # the reader is gone: nothing can be delivered anymore
            self._lines.put(TRANSPORT_LOST)  # the host must learn the link is gone, exactly once

    async def _write_lines(self, writer):
        while True:
            message = await self._outbound.get()
            writer.write(encode_line(message))
            await writer.drain()

    def _enqueue_outbound(self, line):
        if self._outbound is not None:
            self._outbound.put_nowait(line)

    def _close_writer(self):
        if self._writer is not None:
            self._writer.close()


def _close_socket(sock):
    """shutdown then close; a peer that already aborted makes shutdown raise."""
    try:
        sock.shutdown(socket.SHUT_RDWR)
    except OSError:
        pass
    sock.close()


class TlsListenerTransport:
    """Host-side TLS endpoint the real board dials: the PC listens, the board connects,
    proves a paired certificate, says hello and speaks protocol v1 (adapted from
    wow-ai-assistant TlsBoardServer to this package's transport interface).

    bind_host(sink), start(), wait_hello(timeout_s), pump(), send(line), close() —
    the shape the Gateway already drives. pump() hands board lines to the sink on the
    caller's thread; a lost link is delivered as the TRANSPORT_LOST sentinel exactly
    once, and never for a connection a newer one replaced (generation counter).
    Admission is by paired certificate fingerprint (CA-signed alone is not enough);
    refusals are recorded in .refusals and the listener keeps running.
    """

    def __init__(self, pairing_dir, host=None, port=None, device_id=None):
        self._pairing = load_pairing(pairing_dir)
        self._context = server_context(pairing_dir, self._pairing)
        self._expected_device = device_id    # None accepts any paired board
        self._bind_host = host or self._pairing.get("host")
        self._bind_port = self._pairing.get("port") if port is None else port
        if not self._bind_host or not isinstance(self._bind_port, int):
            raise ValueError("TlsListenerTransport needs host and port "
                             "(from pairing.json or arguments)")
        self.pairing = self._pairing         # for callers that need host/log_port
        self.port = self._bind_port          # the real port after start()
        self.refusals = []                   # "addr: reason", newest last
        self._sink = None
        self._lock = threading.Lock()
        self._lines = deque()                # (generation, dict | TRANSPORT_LOST)
        self._listener = None
        self._connection = None              # the current SSL socket
        self._session = None                 # hello session of the current connection
        self._generation = 0
        self._last_error = None
        self._closed = False

    # -- runner API ---------------------------------------------------------

    def bind_host(self, sink):
        """sink needs receive(line: dict); call it before wait_hello/pump."""
        self._sink = sink

    def start(self):
        """Bind and listen. A bind failure raises with the reason (e.g. port taken)."""
        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        # no SO_REUSEADDR: on Windows it would let a second listener silently take a
        # live port; restarting right after a run may need a moment (TIME_WAIT) instead
        try:
            listener.bind((self._bind_host, self._bind_port))
            listener.listen(2)
            listener.settimeout(0.5)
        except OSError as error:
            listener.close()
            raise ConnectionError(
                f"cannot listen on {self._bind_host}:{self._bind_port}: {error}") from error
        with self._lock:
            self._closed = False
            self._listener = listener
        self.port = listener.getsockname()[1]    # the real port when 0 asked for any
        threading.Thread(target=self._accept_loop, args=(listener,), daemon=True,
                         name="board-listener").start()

    def wait_hello(self, timeout_s):
        """Block until the board's hello and return that line; raise ConnectionError
        with a concrete reason otherwise."""
        deadline = time.monotonic() + timeout_s
        while True:
            item = self._take()
            if item is TRANSPORT_LOST:
                raise ConnectionError(
                    f"板子连上了但没有完成 hello：{self._last_error or '链路已关闭'}")
            if isinstance(item, dict) and item.get("kind") == "hello":
                return item
            if time.monotonic() >= deadline:
                refused = "；".join(self.refusals[-3:])
                detail = f"；最近被拒的连接：{refused}" if refused else ""
                raise ConnectionError(
                    f"板子没有连上来（tcp {self._bind_host}:{self.port}，等了 {timeout_s:.0f} 秒）"
                    f"{detail}：检查板子是否通电、WiFi 是否已连上、IP 是否仍是配置里的"
                    "（pairing.json 的 host）")
            time.sleep(0.005)

    def pump(self):
        """Deliver board lines (or TRANSPORT_LOST) to the sink, on the caller's thread."""
        while True:
            item = self._take()
            if item is None:
                return
            if self._sink is not None:
                self._sink.receive(item)

    def send(self, line):
        """One line to the board; no connection or a session mismatch raises, so the
        gateway treats it as a link failure."""
        with self._lock:
            connection, session = self._connection, self._session
            if connection is None or not isinstance(session, str) or line.get("session") != session:
                raise ConnectionError("board link is not up for this session")
        try:
            # shortcut: one concurrent reader + writer on the SSLSocket mirrors the
            # reference TlsBoardServer; revisit if a TLS layer ever objects
            connection.sendall(encode_line(line))
        except OSError as error:
            connection.close()               # the reader thread reports the loss exactly once
            raise ConnectionError(f"send to board failed: {error}") from error

    def close(self):
        with self._lock:
            self._closed = True
            listener, self._listener = self._listener, None
            connection, self._connection = self._connection, None
            self._session = None
            self._lines.clear()
        if listener is not None:
            listener.close()
        if connection is not None:
            _close_socket(connection)

    # -- internals (accept/handshake/read run on transport threads) ----------

    def _accept_loop(self, listener):
        while self._listener is listener:
            try:
                client, address = listener.accept()
            except TimeoutError:             # the 0.5 s listen poll
                continue
            except ConnectionResetError:
                continue                     # Windows: the pending peer reset before accept
            except OSError:
                break                        # the listener is gone
            threading.Thread(target=self._handshake, daemon=True, name="board-handshake",
                             args=(listener, client, address[0])).start()

    def _handshake(self, listener, client, address):
        """One board knocking. Only a paired certificate opens a connection; a new
        connection replaces an old one."""
        connection = client
        device_id = None
        error = None
        try:
            client.settimeout(5.0)
            connection = self._context.wrap_socket(client, server_side=True)
            device_id = device_id_of(connection.getpeercert(binary_form=True), self._pairing)
        except OSError as exc:               # includes ssl.SSLError
            error = exc
        if error is not None or device_id is None:
            if error is not None:
                reason = str(error) or type(error).__name__
            else:
                reason = "certificate is not a paired board"
            self._refuse(listener, address, reason)
            _close_socket(connection)
            return
        if self._expected_device is not None and device_id != self._expected_device:
            self._refuse(listener, address,
                         f"certificate is {device_id}, this run expects {self._expected_device}")
            _close_socket(connection)
            return
        previous, generation = self._adopt(connection, device_id, listener)
        if generation is None:
            _close_socket(connection)        # shut down while adopting
            return
        if previous is not None:
            _close_socket(previous)
        threading.Thread(target=self._read_loop, daemon=True, name="board-reader",
                         args=(connection, generation)).start()

    def _refuse(self, listener, address, reason):
        with self._lock:
            if self._listener is listener:
                # shortcut: refusals are capped at 200 entries (enough to diagnose a
                # mispaired board); a hostile flood silently drops the rest
                if len(self.refusals) < 200:
                    self.refusals.append(f"{address}: {reason}")

    def _adopt(self, connection, device_id, listener):
        """Make this the current connection; returns (previous, generation) or (None, None)."""
        with self._lock:
            if self._listener is not listener:
                return None, None
            previous, self._connection = self._connection, connection
            self._session = None
            self._generation += 1
            return previous, self._generation

    def _read_loop(self, connection, generation):
        """The board's lines, held to the wire rules the firmware is held to: hello
        first and only once, 2048 bytes per line including the newline, UTF-8, one
        JSON object. A violation closes the connection and — if this connection is
        still the current one — is delivered as TRANSPORT_LOST."""
        data = bytearray()
        violation = None
        seen_hello = False
        try:
            while violation is None:
                chunk = connection.recv(4096)
                if not chunk:
                    break
                data += chunk
                while (end := data.find(b"\n")) >= 0:
                    line = bytes(data[:end])
                    del data[:end + 1]
                    if len(line) + 1 > LINE_LIMIT:
                        violation = "line_too_long"
                        break
                    frame, problem = self._decode(line)
                    if problem is None and frame.get("kind") == "hello":
                        if seen_hello or not isinstance(frame.get("session"), str):
                            problem = "bad_hello"
                        else:
                            seen_hello = True
                            with self._lock:     # a superseded reader must not set the new session
                                if self._connection is connection:
                                    self._session = frame["session"]
                    elif problem is None and not seen_hello:
                        problem = "first_line_not_hello"
                    if problem is not None:
                        violation = f"{problem}: {line[:120]!r}"
                        break
                    with self._lock:
                        self._lines.append((generation, frame))
                if len(data) >= LINE_LIMIT:      # over the limit and still no newline
                    violation = "line_too_long"
        except TimeoutError:
            self._last_error = "no data from the board for 5 s"
        except OSError as error:
            self._last_error = str(error) or type(error).__name__
        finally:
            with self._lock:
                current = self._connection is connection and not self._closed
                if self._connection is connection:
                    self._connection = None
                    self._session = None
            _close_socket(connection)
            if current:
                self._last_error = violation or self._last_error or "connection closed by the board"
                with self._lock:
                    self._lines.append((generation, TRANSPORT_LOST))

    @staticmethod
    def _decode(line):
        """UTF-8 JSON object per the wire rules, or (None, reason)."""
        try:
            text = line.decode("utf-8")
        except UnicodeDecodeError:
            return None, "bad_encoding"
        try:
            frame = json.loads(text)
        except (ValueError, RecursionError):
            # RecursionError is not a ValueError: deep nesting (e.g. b"[" * 1500, well
            # under the 2048-byte line cap enforced before _decode) must read as
            # bad_json instead of killing the reader thread with a traceback
            return None, "bad_json"
        if not isinstance(frame, dict):
            return None, "bad_json"
        return frame, None

    def _take(self):
        """Next line for the current generation, dropping stale ones (caller thread only)."""
        with self._lock:
            while self._lines:
                generation, item = self._lines.popleft()
                if generation == self._generation:
                    return item
        return None
