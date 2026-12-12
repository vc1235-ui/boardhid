"""Real TLS handshakes on the loopback for the board-dials-PC link: a thread plays the
Cardputer Adv (hello, ticks, arm/armed, stop/stopped) against TlsListenerTransport,
plus the pairing store rules and the board's UDP log listener. Nothing here touches
the real board or the real ports; everything runs on 127.0.0.1 with ephemeral ports.
"""

import asyncio
import hashlib
import json
from pathlib import Path
import shutil
import socket
import ssl
import subprocess
import tempfile
import threading
import time
import unittest
from unittest import mock

from boardhid import transport as transport_module
from boardhid.boardlog import BoardLogListener
from boardhid.clock import Clock
from boardhid.boards import VirtualBoard
from boardhid.gateway import TRANSPORT_LOST, Gateway
from boardhid.pairing import PairingError, certificate_fingerprint, device_id_of, load_pairing, server_context
from boardhid.transport import (LINE_LIMIT, TcpTransport, TlsListenerTransport, encode_line,
                            serve_board, ssl_client_context)


def _generate_store(tmp):
    """One-shot CA, host certificate (CN and SAN = 127.0.0.1), device certificates and
    a pairing.json in tmp, mirroring tests/test_gateway.py's openssl usage."""
    openssl = shutil.which("openssl")
    if not openssl:
        raise unittest.SkipTest("openssl not available")

    def gen(*args):
        result = subprocess.run([openssl, *args], capture_output=True, text=True)
        if result.returncode != 0:
            raise unittest.SkipTest(f"openssl failed: {result.stderr.strip()[:120]}")

    devices = Path(tmp) / "devices"
    devices.mkdir()
    gen("req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", f"{tmp}/ca.key",
        "-out", f"{tmp}/ca.crt", "-days", "2", "-subj", "/CN=test-ca",
        "-addext", "basicConstraints=critical,CA:TRUE",
        "-addext", "keyUsage=critical,keyCertSign,cRLSign")
    gen("req", "-newkey", "rsa:2048", "-nodes", "-keyout", f"{tmp}/host.key",
        "-out", f"{tmp}/host.csr", "-subj", "/CN=127.0.0.1")
    with open(f"{tmp}/ext.cnf", "w", encoding="utf-8") as ext:
        ext.write("subjectAltName=IP:127.0.0.1\n")
    gen("x509", "-req", "-in", f"{tmp}/host.csr", "-CA", f"{tmp}/ca.crt",
        "-CAkey", f"{tmp}/ca.key", "-CAcreateserial", "-out", f"{tmp}/host.crt",
        "-days", "2", "-extfile", f"{tmp}/ext.cnf")
    for name in ("adv-A", "adv-X"):      # adv-X is CA-signed but stays unpaired
        gen("req", "-newkey", "rsa:2048", "-nodes", "-keyout", f"{devices}/{name}.key",
            "-out", f"{devices}/{name}.csr", "-subj", f"/CN={name}")
        gen("x509", "-req", "-in", f"{devices}/{name}.csr", "-CA", f"{tmp}/ca.crt",
            "-CAkey", f"{tmp}/ca.key", "-CAcreateserial", "-out", f"{devices}/{name}.pem",
            "-days", "2")
    pairing = {
        "version": 1, "host": "127.0.0.1", "port": 0, "log_port": 0,
        "ca": "ca.crt", "host_cert": "host.crt", "host_key": "host.key",
        "devices": {"adv-A": {"cert": "devices/adv-A.pem",
                              "cert_sha256": certificate_fingerprint(devices / "adv-A.pem")}},
    }
    (Path(tmp) / "pairing.json").write_text(json.dumps(pairing), encoding="utf-8")


class RecordingSink:
    """Sink that records every delivered line; forwards dicts to an optional gateway
    and notes the board's own stopped line."""

    def __init__(self, gateway=None):
        self.gateway = gateway
        self.lines = []
        self.stopped_line = None

    def receive(self, line):
        self.lines.append(line)
        if isinstance(line, dict) and line.get("kind") == "stopped" and self.stopped_line is None:
            self.stopped_line = line
        if self.gateway is not None:
            self.gateway.receive(line)

    def lost(self):
        return sum(1 for line in self.lines if line == TRANSPORT_LOST)

    def ticks(self):
        return [line for line in self.lines
                if isinstance(line, dict) and line.get("kind") == "tick"]


class RecordingBoard:
    """Duck-typed board wrapper that records every host line handed to the board."""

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

    def close(self):
        return self.inner.close()


class FakeBoard:
    """A thread that dials the TLS listener like the real board: TLS client with the
    device certificate, hello from board.start() first, then it forwards host lines
    into the board and the board's timers (ticks) back out."""

    def __init__(self, store, port, board, cert="devices/adv-A.pem", key="devices/adv-A.key"):
        store = Path(store)
        self.board = board
        self.port = port
        self.ca = str(store / "ca.crt")
        self.cert = str(store / cert)
        self.key = str(store / key)
        self.sock = None
        self.error = None
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)

    def start(self):
        self._thread.start()
        deadline = time.monotonic() + 5.0
        while self.sock is None and self.error is None and time.monotonic() < deadline:
            time.sleep(0.01)
        if self.error is not None:
            raise self.error

    def stop(self):
        self._stop.set()
        self._thread.join(2.0)

    def _run(self):
        try:
            context = ssl_client_context(self.ca, self.cert, self.key)
            raw = socket.create_connection(("127.0.0.1", self.port), timeout=5)
            self.sock = context.wrap_socket(raw, server_hostname="127.0.0.1")
            self.sock.settimeout(0.05)
            buffer = bytearray()
            for message in self.board.start():
                self.sock.sendall(encode_line(message))
            while not self._stop.is_set():
                for message in self.board.take_outbound():
                    self.sock.sendall(encode_line(message))
                try:
                    chunk = self.sock.recv(4096)
                except TimeoutError:
                    continue
                if not chunk:
                    break                    # the host closed the link
                buffer += chunk
                while (end := buffer.find(b"\n")) >= 0:
                    line = bytes(buffer[:end])
                    del buffer[:end + 1]
                    for message in self.board.receive(json.loads(line.decode("utf-8"))):
                        self.sock.sendall(encode_line(message))
                time.sleep(0.01)
        except (OSError, ssl.SSLError) as error:
            if not self._stop.is_set():
                self.error = error
        finally:
            try:
                self.board.close()
            except Exception:
                pass
            sock, self.sock = self.sock, None
            if sock is not None:
                try:
                    sock.close()
                except OSError:
                    pass


class PairingTest(unittest.TestCase):
    def test_missing_store_names_the_pair_tool(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(PairingError) as caught:
                load_pairing(tmp)
            self.assertIn("tools.pair", str(caught.exception))

    def test_missing_referenced_file_is_reported(self):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "pairing.json").write_text(json.dumps(
                {"ca": "ca.crt", "host_cert": "host.crt", "host_key": "host.key",
                 "devices": {"adv-A": {"cert": "devices/adv-A.pem", "cert_sha256": "0" * 64}}}),
                encoding="utf-8")
            with self.assertRaises(PairingError) as caught:
                load_pairing(tmp)
            self.assertIn("missing", str(caught.exception))

    def test_device_id_of_matches_paired_fingerprints_only(self):
        der = bytes(range(48))
        pairing = {"devices": {"adv-A": {"cert_sha256": hashlib.sha256(der).hexdigest()}}}
        self.assertEqual(device_id_of(der, pairing), "adv-A")
        self.assertIsNone(device_id_of(der + b"x", pairing))
        self.assertIsNone(device_id_of(der, {"devices": {}}))

    def test_server_context_is_mutual_tls_from_1_2(self):
        with tempfile.TemporaryDirectory() as tmp:
            _generate_store(tmp)             # skipped when openssl is unavailable
            context = server_context(tmp, load_pairing(tmp))
            self.assertEqual(context.verify_mode, ssl.CERT_REQUIRED)
            self.assertEqual(context.minimum_version, ssl.TLSVersion.TLSv1_2)

    def test_stale_device_hash_is_reported(self):
        with tempfile.TemporaryDirectory() as tmp:
            _generate_store(tmp)
            pairing = json.loads((Path(tmp) / "pairing.json").read_text(encoding="utf-8"))
            pairing["devices"]["adv-A"]["cert_sha256"] = "0" * 64
            (Path(tmp) / "pairing.json").write_text(json.dumps(pairing), encoding="utf-8")
            with self.assertRaises(PairingError) as caught:
                load_pairing(tmp)
            self.assertIn("tools.pair", str(caught.exception))


class BoardLogListenerTest(unittest.TestCase):
    def test_one_callback_per_readable_line(self):
        lines = []
        listener = BoardLogListener("127.0.0.1", 0, lines.append)
        listener.start()
        self.addCleanup(listener.close)
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.addCleanup(sock.close)
        entry = {"v": 1, "t_ms": 5, "device_id": "adv-A", "level": "info", "msg": "wifi up"}
        sock.sendto(json.dumps(entry).encode("utf-8"), ("127.0.0.1", listener.port))
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline and not lines:
            time.sleep(0.01)
        self.assertEqual(len(lines), 1)
        self.assertEqual(lines[0]["msg"], "wifi up")


class DeepNestingTest(unittest.TestCase):
    """Deep nesting can make json.loads raise RecursionError, which is not a ValueError:
    every wire-line parser must fold it into bad_json instead of crashing its thread.

    This CPython's C recursion limit (between 2048 and 3000 opens here) sits ABOVE the
    2048-byte wire line cap, so a real wire line cannot reach RecursionError on this
    machine; the direct _decode test feeds a genuine 3000-open line past the cap, and
    the thread/coroutine cases force the RecursionError through json.loads to lock the
    same handling in every parser."""

    def test_decode_reports_deep_nesting_as_bad_json(self):
        for payload in (b"[" * 3000, b"[" * 200 + b"[" * 3000, b'{"a": ' + b"[" * 1500):
            with self.subTest(depth=len(payload)):
                self.assertEqual(TlsListenerTransport._decode(payload), (None, "bad_json"))
        # a nesting depth the line cap allows stays bad_json (JSONDecodeError here), so
        # the violation is the parse, never the length limit; neighbours unaffected
        self.assertEqual(TlsListenerTransport._decode(b"[" * (LINE_LIMIT - 1)),
                         (None, "bad_json"))
        hello = {"v": 1, "kind": "hello", "session": "s", "epoch": 0, "device_id": "adv-A",
                 "fw_version": "x", "capabilities": []}
        frame, problem = TlsListenerTransport._decode(encode_line(hello))
        self.assertIsNone(problem)
        self.assertEqual(frame, hello)
        self.assertEqual(TlsListenerTransport._decode(b"42"), (None, "bad_json"))

    def test_serve_board_reports_deep_nesting_as_bad_json(self):
        class Reader:
            def __init__(self, lines):
                self._lines = list(lines)

            async def readuntil(self, separator=b"\n"):
                if self._lines:
                    return self._lines.pop(0)
                raise asyncio.IncompleteReadError(b"", separator)

        class Writer:
            def __init__(self):
                self.chunks = []
                self.transport = self

            def get_write_buffer_size(self):
                return 0

            def write(self, data):
                self.chunks.append(bytes(data))

            async def drain(self):
                pass

            def close(self):
                pass

            def is_closing(self):
                return False

        class Board:
            def __init__(self):
                self.inner = VirtualBoard(Clock())
                self.corruptions = []

            def start(self):
                return self.inner.start()

            def receive(self, line):
                return self.inner.receive(line)

            def take_outbound(self):
                return self.inner.take_outbound()

            def close(self):
                return self.inner.close()

            def corrupt_input(self, reason):
                self.corruptions.append(reason)
                self.inner.corrupt_input(reason)

        board = Board()

        async def scenario():
            await serve_board(board, Reader([b"[" * 2000 + b"\n"]), Writer())

        with mock.patch.object(transport_module.json, "loads",
                               side_effect=RecursionError("deep nesting")):
            asyncio.run(scenario())              # nothing escapes the coroutine
        self.assertEqual(board.corruptions, ["bad_json"])
        self.assertFalse(board.inner.armed)

    def test_tcp_transport_treats_deep_nesting_as_an_undecodable_line(self):
        class Sink:
            def __init__(self):
                self.lines = []

            def receive(self, line):
                self.lines.append(line)

            def lost(self):
                return sum(1 for line in self.lines if line == TRANSPORT_LOST)

        caught = []
        old_hook = threading.excepthook
        threading.excepthook = lambda args: caught.append(args)

        async def scenario():
            async def handler(reader, writer):
                writer.write(b"[" * 2000 + b"\n")
                await writer.drain()
                await asyncio.sleep(0.05)
                writer.close()

            server = await asyncio.start_server(handler, "127.0.0.1", 0)
            port = server.sockets[0].getsockname()[1]
            transport = TcpTransport("127.0.0.1", port)
            sink = Sink()
            transport.bind_host(sink)
            try:
                with mock.patch.object(transport_module.json, "loads",
                                       side_effect=RecursionError("deep nesting")):
                    # connect() blocks; keep it off the server's event loop thread
                    await asyncio.get_running_loop().run_in_executor(None, transport.connect)
                    deadline = time.monotonic() + 3.0
                    while time.monotonic() < deadline and sink.lost() == 0:
                        transport.pump()
                        await asyncio.sleep(0.01)
            finally:
                transport.close()
                server.close()
                await server.wait_closed()
            return sink

        try:
            sink = asyncio.run(scenario())
        finally:
            threading.excepthook = old_hook
        self.assertEqual(caught, [])             # the reader thread stayed clean
        self.assertEqual(sink.lost(), 1)         # the link ends, reported exactly once
        placeholders = [line for line in sink.lines
                        if isinstance(line, str) and line != TRANSPORT_LOST]
        self.assertEqual(len(placeholders), 1)   # the line itself: undecodable placeholder


class BoardLinkTest(unittest.TestCase):
    """The board side runs on a thread over real loopback TLS; the store is generated
    once for the whole class."""

    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory()
        _generate_store(cls._tmp.name)
        cls.store = cls._tmp.name

    @classmethod
    def tearDownClass(cls):
        cls._tmp.cleanup()

    def _transport(self, **kwargs):
        transport = TlsListenerTransport(self.store, **kwargs)
        self.addCleanup(transport.close)
        transport.start()
        return transport

    def _board(self, wrapper=VirtualBoard):
        board = wrapper(Clock())
        board.device_id = "adv-A"
        return board

    def _dial(self, board, tolerate_refusal=False):
        fake = FakeBoard(self.store, self.transport.port, board)
        if tolerate_refusal:
            try:                 # the host may refuse right after the handshake
                fake.start()
            except (ConnectionError, OSError, ssl.SSLError):
                pass
        else:
            fake.start()
        self.addCleanup(fake.stop)
        return fake

    def _pump_until(self, sink, predicate, timeout_s=3.0):
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            self.transport.pump()
            if predicate():
                return True
            time.sleep(0.005)
        return False

    def _wait_until(self, predicate, timeout_s=3.0):
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline and not predicate():
            time.sleep(0.01)
        return predicate()

    def _raw_tls_client(self, cert="devices/adv-A.pem", key="devices/adv-A.key"):
        """A bare TLS client holding a device certificate (no board logic)."""
        store = Path(self.store)
        context = ssl_client_context(str(store / "ca.crt"), str(store / cert), str(store / key))
        raw = socket.create_connection(("127.0.0.1", self.transport.port), timeout=5)
        sock = context.wrap_socket(raw, server_hostname="127.0.0.1")
        self.addCleanup(sock.close)
        return sock

    def _queued_hello(self, after_generation, timeout_s=5.0):
        """Block until a hello of a generation STRICTLY NEWER than after_generation sits
        unconsumed in the queue and return its session. Callers snapshot the generation
        BEFORE dialing: _dial returns when the client-side TLS socket is up, but the
        server-side handshake thread may not have adopted it yet, so 'generation ==
        current' could still match the previous board's hello (white-box on
        _lines/generation). Seeing the newer hello also proves the adoption happened."""
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            with self.transport._lock:
                for generation, item in self.transport._lines:
                    if (generation > after_generation
                            and isinstance(item, dict) and item.get("kind") == "hello"):
                        return item["session"]
            time.sleep(0.005)
        raise AssertionError(f"no hello beyond generation {after_generation} "
                             "entered the queue")

    def setUp(self):
        self.transport = self._transport()

    def test_hello_arrives_and_ticks_flow(self):
        sink = RecordingSink()
        self.transport.bind_host(sink)
        self._dial(self._board())
        hello = self.transport.wait_hello(5.0)
        self.assertEqual(hello["kind"], "hello")
        self.assertEqual(hello["device_id"], "adv-A")
        self.assertIsInstance(hello["session"], str)
        self.assertTrue(self._pump_until(sink, lambda: len(sink.ticks()) >= 3))
        sessions = {tick["session"] for tick in sink.ticks()}
        self.assertEqual(sessions, {hello["session"]})

    def test_unpaired_certificate_is_refused_and_listener_survives(self):
        sink = RecordingSink()
        self.transport.bind_host(sink)
        sock = self._raw_tls_client(cert="devices/adv-X.pem", key="devices/adv-X.key")
        self.assertTrue(self._wait_until(lambda: self.transport.refusals, 3.0))
        self.assertIn("not a paired board", self.transport.refusals[-1])
        sock.close()
        # the listener keeps running and still admits the paired board
        self._dial(self._board())
        self.assertEqual(self.transport.wait_hello(5.0)["device_id"], "adv-A")

    def test_device_id_mismatch_is_refused(self):
        self.transport.close()
        self.transport = TlsListenerTransport(self.store, device_id="adv-B")
        self.addCleanup(self.transport.close)
        self.transport.start()
        sink = RecordingSink()
        self.transport.bind_host(sink)
        self._dial(self._board(), tolerate_refusal=True)   # a valid adv-A certificate knocks
        self.assertTrue(self._wait_until(lambda: self.transport.refusals, 3.0))
        self.assertIn("certificate is adv-A", self.transport.refusals[-1])
        self.assertIn("adv-B", self.transport.refusals[-1])
        # the same certificate is admitted when this run expects adv-A
        self.transport.close()
        self.transport = self._transport(device_id="adv-A")
        self.transport.bind_host(sink)
        self._dial(self._board())
        self.assertEqual(self.transport.wait_hello(5.0)["device_id"], "adv-A")

    def test_bad_first_line_closes_the_connection_and_reports_lost(self):
        cases = [
            ("overlong_line", b'{"pad": "' + b"y" * 3000 + b'"}\n'),
            ("overlong_without_newline", b"x" * 2048),
            ("not_json", b"not json at all\n"),
            ("first_line_not_hello",
             encode_line({"v": 1, "kind": "tick", "session": "s", "epoch": 0, "ticket": 1})),
        ]
        for name, payload in cases:
            with self.subTest(name):
                sink = RecordingSink()
                self.transport.bind_host(sink)
                sock = self._raw_tls_client()
                sock.sendall(payload)
                self.assertTrue(self._pump_until(sink, lambda: sink.lost() >= 1), name)
                self.assertEqual(sink.lost(), 1, name)      # exactly once
                deadline = time.monotonic() + 2.0           # the connection is closed
                closed = False
                sock.settimeout(0.2)
                while time.monotonic() < deadline and not closed:
                    try:
                        closed = sock.recv(4096) == b""
                    except TimeoutError:
                        continue
                    except OSError:
                        closed = True
                self.assertTrue(closed, name)
                sock.close()
                self.transport.close()
                self.transport = self._transport()

    def test_deep_nested_line_kills_the_link_like_bad_json(self):
        """A deeply nested line must end exactly like bad_json even when json.loads
        raises RecursionError instead of a ValueError: one TRANSPORT_LOST, the reader
        thread exits cleanly, no unhandled thread exception. The forced RecursionError
        stands in for real deep nesting — the 2048-byte line cap keeps genuine 3000-open
        nesting from reaching _decode on this CPython, so test_decode_reports_... is
        what drives the real exception through the parser."""
        sink = RecordingSink()
        self.transport.bind_host(sink)
        caught = []
        old_hook = threading.excepthook
        threading.excepthook = lambda args: caught.append(args)
        try:
            sock = self._raw_tls_client()
            with mock.patch.object(transport_module.json, "loads",
                                   side_effect=RecursionError("deep nesting")):
                sock.sendall(b"[" * 2000 + b"\n")   # 2001 bytes total: reaches _decode
                self.assertTrue(self._pump_until(sink, lambda: sink.lost() >= 1))
                self.assertEqual(sink.lost(), 1)     # exactly once
                self.assertTrue(self._wait_until(    # the reader thread joined on its own
                    lambda: not any(t.name == "board-reader" for t in threading.enumerate())))
            sock.close()
        finally:
            threading.excepthook = old_hook
        self.assertEqual(caught, [])
        self.assertEqual(sink.lines.count(TRANSPORT_LOST), 1)

    def test_second_connection_replaces_first_without_stale_lost(self):
        sink = RecordingSink()
        self.transport.bind_host(sink)
        self._dial(self._board())
        hello_a = self.transport.wait_hello(5.0)
        board_b = RecordingBoard(self._board())
        self._dial(board_b)
        hello_b = self.transport.wait_hello(5.0)             # the reconnect is admitted
        self.assertNotEqual(hello_a["session"], hello_b["session"])
        deadline = time.monotonic() + 0.6                    # the old reader wakes on the close
        while time.monotonic() < deadline:
            self.transport.pump()
            time.sleep(0.01)
        self.assertEqual(sink.lost(), 0)                     # no TRANSPORT_LOST from the old link
        self.transport.send({"v": 1, "kind": "heartbeat", "session": hello_b["session"],
                             "epoch": 0, "ticket": 1})
        self.assertTrue(self._wait_until(lambda: any(
            isinstance(line, dict) and line.get("kind") == "heartbeat"
            for line in board_b.received)))
        self.assertTrue(self._pump_until(sink, lambda: any(
            isinstance(line, dict) and line.get("kind") == "tick"
            and line.get("session") == hello_b["session"] for line in sink.lines)))

    def test_wait_hello_returns_the_newest_connection_after_replacement(self):
        """A's hello is already queued when B replaces A: wait_hello must hand back B's
        hello, never the stale one of the dead session (guards _take's generation filter)."""
        sink = RecordingSink()
        self.transport.bind_host(sink)
        board_a = self._board()
        gen_empty = self.transport._generation       # before A: no connection adopted yet
        self._dial(board_a)
        stale = self._queued_hello(after_generation=gen_empty)   # A's hello queued, unconsumed
        board_b = self._board()
        gen_a = self.transport._generation           # A's generation, before B dials
        self._dial(board_b)                          # B's client side is up (adopt may lag)
        self._queued_hello(after_generation=gen_a)   # B's hello queued: adoption happened
        hello = self.transport.wait_hello(5.0)
        self.assertEqual(hello["session"], board_b.session)
        self.assertNotEqual(hello["session"], stale)
        deadline = time.monotonic() + 0.6            # A's reader wakes, B keeps ticking
        while time.monotonic() < deadline:
            self.transport.pump()
            time.sleep(0.01)
        self.assertEqual(sink.lost(), 0)             # no TRANSPORT_LOST from the replaced link
        delivered = {line.get("session") for line in sink.lines if isinstance(line, dict)}
        self.assertEqual(delivered, {board_b.session})   # not a single stale-A line

    def test_pump_delivers_only_current_generation_and_one_lost_per_current_link(self):
        """A, B, C: only generation-C lines reach the sink; a replaced connection never
        yields TRANSPORT_LOST, the current one yields it exactly once."""
        sink = RecordingSink()
        self.transport.bind_host(sink)
        boards = [self._board() for _ in range(3)]   # A, B, C
        previous = self.transport._generation        # before A: nothing adopted yet
        fake_a = self._dial(boards[0])
        stale_a = self._queued_hello(after_generation=previous)
        previous = self.transport._generation        # A's generation, before B dials
        fake_b = self._dial(boards[1])               # B replaces A
        stale_b = self._queued_hello(after_generation=previous)   # B's, not a stale A line
        previous = self.transport._generation        # B's generation, before C dials
        fake_c = self._dial(boards[2])               # C replaces B
        stale_c = self._queued_hello(after_generation=previous)   # C's, not a stale A/B line
        self.assertEqual([stale_a, stale_b, stale_c],
                         [board.session for board in boards])
        hello = self.transport.wait_hello(5.0)
        self.assertEqual(hello["session"], boards[2].session)
        deadline = time.monotonic() + 0.8            # A/B readers wake on the close
        while time.monotonic() < deadline:
            self.transport.pump()
            time.sleep(0.01)
        delivered = {line.get("session") for line in sink.lines if isinstance(line, dict)}
        self.assertEqual(delivered, {boards[2].session})   # generation C only
        self.assertEqual(sink.lost(), 0)             # A and B were replaced: no lost, ever
        fake_a.stop()                                # already dead on the wire
        fake_b.stop()
        fake_c.stop()                                # the current link goes down
        self.assertTrue(self._pump_until(sink, lambda: sink.lost() >= 1))
        self.assertEqual(sink.lost(), 1)             # exactly once, for C only
        deadline = time.monotonic() + 0.4
        while time.monotonic() < deadline:
            self.transport.pump()
            time.sleep(0.01)
        self.assertEqual(sink.lost(), 1)

    def test_send_without_connection_raises(self):
        sink = RecordingSink()
        self.transport.bind_host(sink)
        line = {"v": 1, "kind": "stop", "session": "x", "epoch": 0, "reason": "t"}
        with self.assertRaises(ConnectionError):
            self.transport.send(line)
        fake = self._dial(self._board())
        hello = self.transport.wait_hello(5.0)
        self.transport.send(dict(line, session=hello["session"]))   # up: send works
        fake.stop()
        self.assertTrue(self._pump_until(sink, lambda: sink.lost() >= 1))
        with self.assertRaises(ConnectionError):
            self.transport.send(dict(line, session=hello["session"]))

    def test_wait_hello_times_out_with_guidance(self):
        with self.assertRaises(ConnectionError) as caught:
            self.transport.wait_hello(0.3)
        message = str(caught.exception)
        self.assertIn("板子没有连上来", message)
        self.assertIn("检查板子是否通电", message)
        self.assertIn("WiFi", message)
        self.assertIn("IP", message)

    def test_bind_conflict_reports_the_reason(self):
        other = TlsListenerTransport(self.store, port=self.transport.port)
        self.addCleanup(other.close)
        with self.assertRaises(ConnectionError) as caught:
            other.start()
        self.assertIn(str(self.transport.port), str(caught.exception))

    def test_end_to_end_hello_arm_heartbeat_stop(self):
        clock = Clock()
        gateway = Gateway(clock, self.transport, device_id="adv-A", enabled=True)
        sink = RecordingSink(gateway)
        self.transport.bind_host(sink)
        board = self._board()
        self._dial(board)
        hello = self.transport.wait_hello(5.0)
        gateway.receive(hello)               # wait_hello consumed it; hand it over
        self.assertIsNotNone(gateway.session)
        self.assertTrue(self._pump_until(sink, lambda: len(sink.ticks()) >= 1))
        sent_ms = clock.now_ms()
        self.assertTrue(gateway.arm())
        armed_ms = None
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline and armed_ms is None:
            for event in gateway.poll():
                if event.get("kind") == "device" and event.get("state") == "armed":
                    armed_ms = event["at_ms"] - sent_ms
            time.sleep(0.005)
        self.assertIsNotNone(armed_ms)
        self.assertLess(armed_ms, 2000)
        self.assertTrue(board.armed)         # the board side really armed over TLS
        ticks_before = len(sink.ticks())
        deadline = time.monotonic() + 0.5    # ticks come back as heartbeats
        while time.monotonic() < deadline:
            gateway.poll()
            time.sleep(0.01)
        self.assertGreaterEqual(len(sink.ticks()) - ticks_before, 3)
        self.assertGreaterEqual(board._last_renewed, 2)   # the lease was renewed
        stopped_sent_ms = clock.now_ms()
        gateway.stop("arm_check_done")
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline and sink.stopped_line is None:
            gateway.poll()
            time.sleep(0.005)
        self.assertIsNotNone(sink.stopped_line)
        self.assertEqual(sink.stopped_line.get("reason"), "arm_check_done")
        self.assertLess(clock.now_ms() - stopped_sent_ms, 2500)
        self.assertFalse(board.armed)
        self.assertEqual(board.held(), set())


if __name__ == "__main__":
    unittest.main()
