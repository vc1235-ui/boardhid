"""独立验收：用编码者没见过的用例去打破真实板卡链路与协议规则。

覆盖：TlsListenerTransport 的畸形输入/准入/顶替代次、Gateway 的 arm_timeout 与
link_lost 定时、配对存储规则、板卡 UDP 日志监听、Raw Input 纯函数与消息解析、
_decode 随机字节性质。全部离线：127.0.0.1 临时端口，绝不连真实板卡、
不碰 47311/47312、不注入键鼠、不开窗口。缺 openssl 时 TLS 用例整体跳过。
（原文件里测 bazaar 仓库 host/core.py 与 host/runner.py 的用例留在原仓库，
不随本包搬动。）
"""

import base64
import ctypes
import hashlib
import json
import pathlib
import random
import shutil
import socket
import ssl
import struct
import subprocess
import tempfile
import time
import unittest

from boardhid.boardlog import BoardLogListener
from boardhid.clock import VirtualClock
from boardhid.gateway import TRANSPORT_LOST, Gateway
from boardhid.pairing import PairingError, certificate_fingerprint, load_pairing
from boardhid.rawinput import (MOUSE_MOVE_ABSOLUTE, RIM_TYPEHID, RIM_TYPEKEYBOARD,
                               RIM_TYPEMOUSE, RI_KEY_BREAK, WM_INPUT, RawInputMonitor,
                               classify, usage_of)
from boardhid.transport import LINE_LIMIT, TlsListenerTransport, encode_line
from boardhid.transport import ssl_client_context

BOARD_MATCH = "VID_303A&PID_1001"
# classify 经由真实消息路径也该吃大小写混排、VID 不在开头的路径
BOARD_PATH_MIXED = r"\\?\hid#vid_303a&pid_1001&col02#8&2b4f9a1&0&0000#{884b96c3}"
OTHER_PATH = r"\\?\HID#VID_1532&PID_0098&MI_01&COL01#8&11b3f5d&0&0000#{884b96c3}"


# 形内合法的假 PEM：PEM_cert_to_DER_cert 只剥头尾并 base64 解码，指纹照算
FAKE_PEM = ("-----BEGIN CERTIFICATE-----\n"
            + base64.b64encode(b"acceptance-fake-cert").decode()
            + "\n-----END CERTIFICATE-----\n")


def _generate_store(tmp):
    """一次性证书：主 CA、主机证书（SAN=127.0.0.1）、已配对 adv-A、同 CA 未配对
    adv-R、另一套 CA 签的 adv-F。生成方式与既有测试同源但参数独立。"""
    openssl = shutil.which("openssl")
    if not openssl:
        raise unittest.SkipTest("openssl not available")

    def gen(*args):
        result = subprocess.run([openssl, *args], capture_output=True, text=True)
        if result.returncode != 0:
            raise unittest.SkipTest(f"openssl failed: {result.stderr.strip()[:120]}")

    devs = pathlib.Path(tmp) / "devices"
    devs.mkdir()
    gen("req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", f"{tmp}/ca.key",
        "-out", f"{tmp}/ca.crt", "-days", "2", "-subj", "/CN=acceptance-ca",
        "-addext", "basicConstraints=critical,CA:TRUE",
        "-addext", "keyUsage=critical,keyCertSign,cRLSign")
    gen("req", "-newkey", "rsa:2048", "-nodes", "-keyout", f"{tmp}/host.key",
        "-out", f"{tmp}/host.csr", "-subj", "/CN=127.0.0.1")
    with open(f"{tmp}/ext.cnf", "w", encoding="utf-8") as ext:
        ext.write("subjectAltName=IP:127.0.0.1\n")
    gen("x509", "-req", "-in", f"{tmp}/host.csr", "-CA", f"{tmp}/ca.crt",
        "-CAkey", f"{tmp}/ca.key", "-CAcreateserial", "-out", f"{tmp}/host.crt",
        "-days", "2", "-extfile", f"{tmp}/ext.cnf")
    for name in ("adv-A", "adv-R"):      # adv-R：同 CA 签发但从未配对
        gen("req", "-newkey", "rsa:2048", "-nodes", "-keyout", f"{devs}/{name}.key",
            "-out", f"{devs}/{name}.csr", "-subj", f"/CN={name}")
        gen("x509", "-req", "-in", f"{devs}/{name}.csr", "-CA", f"{tmp}/ca.crt",
            "-CAkey", f"{tmp}/ca.key", "-CAcreateserial", "-out", f"{devs}/{name}.pem",
            "-days", "2")
    # 另一套 CA 与它签的设备证书：准入必须拒之门外
    gen("req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", f"{devs}/foreign-ca.key",
        "-out", f"{devs}/foreign-ca.crt", "-days", "2", "-subj", "/CN=foreign-ca",
        "-addext", "basicConstraints=critical,CA:TRUE")
    gen("req", "-newkey", "rsa:2048", "-nodes", "-keyout", f"{devs}/adv-F.key",
        "-out", f"{devs}/adv-F.csr", "-subj", "/CN=adv-F")
    gen("x509", "-req", "-in", f"{devs}/adv-F.csr", "-CA", f"{devs}/foreign-ca.crt",
        "-CAkey", f"{devs}/foreign-ca.key", "-CAcreateserial", "-out", f"{devs}/adv-F.pem",
        "-days", "2")
    pairing = {
        "version": 1, "host": "127.0.0.1", "port": 0, "log_port": 0,
        "ca": "ca.crt", "host_cert": "host.crt", "host_key": "host.key",
        "devices": {"adv-A": {"cert": "devices/adv-A.pem",
                              "cert_sha256": certificate_fingerprint(devs / "adv-A.pem")}},
    }
    (pathlib.Path(tmp) / "pairing.json").write_text(json.dumps(pairing), encoding="utf-8")


class Sink:
    """记录每条交给 sink 的线；TRANSPORT_LOST 单独计数。"""

    def __init__(self):
        self.lines = []

    def receive(self, line):
        self.lines.append(line)

    def dicts(self):
        return [line for line in self.lines if line != TRANSPORT_LOST]

    def lost(self):
        return sum(1 for line in self.lines if line == TRANSPORT_LOST)


def _padded_line(message, total):
    """恰好 total 字节（含换行）的一条 JSON Lines 线。"""
    for pad in range(total + 1):
        encoded = encode_line(dict(message, pad="x" * pad))
        if len(encoded) == total:
            return encoded
    raise AssertionError(f"cannot pad to {total} bytes")


def _hello(session):
    return {"v": 1, "kind": "hello", "session": session, "device_id": "adv-A",
            "fw_version": "acc", "capabilities": []}


class _TlsStoreMixin:
    """共用夹具：一次性证书库 + 环回 TLS 监听端与原始客户端。"""

    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory()
        _generate_store(cls._tmp.name)
        cls.store = cls._tmp.name

    @classmethod
    def tearDownClass(cls):
        cls._tmp.cleanup()

    def setUp(self):
        self.transport = TlsListenerTransport(self.store)
        self.addCleanup(self.transport.close)
        self.transport.start()

    def _client(self, cert="devices/adv-A.pem", key="devices/adv-A.key"):
        store = pathlib.Path(self.store)
        context = ssl_client_context(str(store / "ca.crt"),
                                     str(store / cert), str(store / key))
        try:
            raw = socket.create_connection(("127.0.0.1", self.transport.port), timeout=5)
            sock = context.wrap_socket(raw, server_hostname="127.0.0.1")
        except (OSError, ssl.SSLError):
            return None
        self.addCleanup(sock.close)        # 不留悬空连接：5 s 静默回收会污染后续用例
        return sock

    def _consume_lost(self, tag, timeout_s=3.0):
        """主动关掉当前连接后，当场消费它的 TRANSPORT_LOST，防止串到下一位。"""
        sink = Sink()
        self.transport.bind_host(sink)
        self.assertTrue(self._pump_until(sink, lambda: sink.lost() >= 1, timeout_s), tag)
        self.assertEqual(sink.lost(), 1, tag)

    def _plain_client(self):
        return socket.create_connection(("127.0.0.1", self.transport.port), timeout=5)

    def _rst_close(self, sock):
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
        sock.close()

    def _pump_until(self, sink, predicate, timeout_s=3.0):
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            self.transport.pump()
            if predicate():
                return True
            time.sleep(0.005)
        self.transport.pump()
        return False

    def _settle(self, seconds=0.5):
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            self.transport.pump()
            time.sleep(0.01)

    def _wait_closed(self, sock, timeout_s=2.0):
        sock.settimeout(0.2)
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            try:
                if sock.recv(4096) == b"":
                    return True
            except TimeoutError:
                continue
            except OSError:
                return True
        return False

    def _wait_refusal(self, timeout_s=3.0):
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            self.transport.pump()
            if self.transport.refusals:
                return True
            time.sleep(0.01)
        return False

    def _listener_still_admits(self, tag):
        """监听仍在：一条合格连接能被接受、hello 能被消费；探针用完即关并消费其
        TRANSPORT_LOST，不给下一条用例留下悬空的当前连接。"""
        sink = Sink()
        self.transport.bind_host(sink)
        sock = self._client()
        self.assertIsNotNone(sock, tag)
        sock.sendall(encode_line(_hello(tag)))
        self.assertTrue(self._pump_until(sink, lambda: any(
            isinstance(line, dict) and line.get("session") == tag
            for line in sink.dicts())), tag)
        self.assertEqual(sink.lost(), 0, tag)
        sock.close()
        self._consume_lost(tag)


class TlsLinkAcceptanceTest(_TlsStoreMixin, unittest.TestCase):
    """真实 TlsListenerTransport 上的畸形输入、边界行长、握手中断与顶替代次。"""

    def test_malformed_first_lines_are_rejected_cleanly(self):
        hello = _hello("acc-1")
        cases = [
            ("empty_line", b"\n", []),
            ("not_json", b"not json at all\n", []),
            ("json_array", b"[1, 2, 3]\n", []),
            ("json_null", b"null\n", []),
            ("json_number", b"42\n", []),
            ("bad_utf8", b'{"kind": "hello", "session": "\xff\xfe\xfa"}\n', []),
            ("first_line_not_hello",
             encode_line({"v": 1, "kind": "tick", "session": "s", "epoch": 0, "ticket": 1}), []),
            ("hello_session_int",
             b'{"v": 1, "kind": "hello", "session": 42, "device_id": "adv-A"}\n', []),
            ("line_2049_total", _padded_line(hello, 2049), []),
            ("overlong_no_newline", b"x" * 2048, []),
            ("two_hellos", encode_line(hello) + encode_line(hello), [hello]),
        ]
        for name, payload, expected_hellos in cases:
            with self.subTest(name=name):
                sink = Sink()
                self.transport.bind_host(sink)
                sock = self._client()
                self.assertIsNotNone(sock, name)
                sock.sendall(payload)
                self.assertTrue(self._pump_until(sink, lambda: sink.lost() >= 1), name)
                self.assertEqual(sink.lost(), 1, name)       # 恰好一次
                delivered = [line for line in sink.dicts()
                             if isinstance(line, dict)
                             and line.get("kind") == "hello"
                             and line.get("session") == "acc-1"]
                self.assertEqual(len(delivered), len(expected_hellos), name)
                for line in sink.dicts():                    # 非法行本身绝不能交给 sink
                    self.assertIsInstance(line, dict, name)
                self.assertTrue(self._wait_closed(sock), name)   # 连接被关
                sock.close()
                self._listener_still_admits(f"after-{name}")     # 监听仍在

    def test_line_limit_boundary_2047_2048_2049(self):
        hello = _hello("acc-b")
        tick = {"v": 1, "kind": "tick", "session": "acc-b", "epoch": 0, "ticket": 7}
        for total, should_pass in ((2047, True), (2048, True), (2049, False)):
            with self.subTest(total=total):
                sink = Sink()
                self.transport.bind_host(sink)
                sock = self._client()
                sock.sendall(encode_line(hello))
                self.assertTrue(self._pump_until(sink, lambda: len(sink.dicts()) >= 1))
                sink.lines.clear()
                sock.sendall(_padded_line(tick, total))
                if should_pass:
                    # 2047/2048（含换行）都合法：tick 原样送达，连接保持
                    self.assertTrue(self._pump_until(sink, lambda: len(sink.dicts()) >= 1))
                    self.assertEqual(sink.dicts()[0]["ticket"], 7)
                    self.assertEqual(sink.lost(), 0)
                    sock.close()
                    self.assertTrue(self._pump_until(sink, lambda: sink.lost() >= 1))
                else:
                    self.assertTrue(self._pump_until(sink, lambda: sink.lost() >= 1))
                    self.assertEqual(sink.dicts(), [])
                self.assertEqual(sink.lost(), 1)
                sock.close()

    def test_line_split_into_single_byte_packets(self):
        # 一行拆成 1 字节一个包慢慢发：不得误判，攒齐后才交付
        sink = Sink()
        self.transport.bind_host(sink)
        sock = self._client()
        for byte in encode_line(_hello("acc-drip")):
            sock.sendall(bytes([byte]))
            time.sleep(0.002)
        self.assertTrue(self._pump_until(sink, lambda: len(sink.dicts()) >= 1))
        self.assertEqual(sink.dicts()[0]["session"], "acc-drip")
        self.assertEqual(sink.lost(), 0)
        sock.close()
        self.assertTrue(self._pump_until(sink, lambda: sink.lost() >= 1))
        self.assertEqual(sink.lost(), 1)

    def test_fifty_lines_in_one_write(self):
        sink = Sink()
        self.transport.bind_host(sink)
        sock = self._client()
        payload = encode_line(_hello("acc-50"))
        for ticket in range(49):
            payload += encode_line({"v": 1, "kind": "tick", "session": "acc-50",
                                    "epoch": 0, "ticket": ticket})
        self.assertGreater(len(payload), LINE_LIMIT)   # 一写超过行长上限也没关系：按行拆
        sock.sendall(payload)
        self.assertTrue(self._pump_until(sink, lambda: len(sink.dicts()) >= 50))
        kinds = [line.get("kind") for line in sink.dicts()]
        self.assertEqual(kinds[0], "hello")
        self.assertEqual(kinds[1:], ["tick"] * 49)
        self.assertEqual([line.get("ticket") for line in sink.dicts()[1:]], list(range(49)))
        self.assertEqual(sink.lost(), 0)
        sock.close()
        self.assertTrue(self._pump_until(sink, lambda: sink.lost() >= 1))
        self.assertEqual(sink.lost(), 1)

    def test_partial_line_stalls_then_completes(self):
        # 半行停住：不交付、不判违规、不断链；补齐后才交付
        sink = Sink()
        self.transport.bind_host(sink)
        sock = self._client()
        whole = encode_line(_hello("acc-halt"))
        sock.sendall(whole[:-9])
        time.sleep(0.7)                                # 远小于读线程的 5 s 超时
        self.transport.pump()
        self.assertEqual(sink.lines, [])
        sock.sendall(whole[-9:])
        self.assertTrue(self._pump_until(sink, lambda: len(sink.dicts()) >= 1))
        self.assertEqual(sink.dicts()[0]["session"], "acc-halt")
        self.assertEqual(sink.lost(), 0)
        self._rst_close(sock)
        self.assertTrue(self._pump_until(sink, lambda: sink.lost() >= 1))
        self.assertEqual(sink.lost(), 1)

    def test_abort_mid_send_reports_lost_exactly_once(self):
        sink = Sink()
        self.transport.bind_host(sink)
        sock = self._client()
        sock.sendall(encode_line(_hello("acc-abort")))
        self.assertTrue(self._pump_until(sink, lambda: len(sink.dicts()) >= 1))
        sink.lines.clear()
        sock.sendall(encode_line({"v": 1, "kind": "tick", "session": "acc-abort",
                                  "epoch": 0, "ticket": 1})[:20])
        self._rst_close(sock)                          # 发送途中 RST 掉
        self.assertTrue(self._pump_until(sink, lambda: sink.lost() >= 1))
        self.assertEqual(sink.lost(), 1)
        self.assertEqual(sink.dicts(), [])             # 半行不能当 tick 交付

    def test_half_tls_handshake_is_refused_and_listener_survives(self):
        sink = Sink()
        self.transport.bind_host(sink)
        for _ in range(3):
            raw = self._plain_client()
            raw.sendall(b"\x16\x03\x01\x00\x10" + bytes(range(16)))   # 握手到一半
            self._rst_close(raw)
        self.assertTrue(self._wait_refusal())
        self.assertEqual(sink.lines, [])               # 无 TRANSPORT_LOST、无任何交付
        self._listener_still_admits("after-half-handshake")

    def test_replacement_chain_abc_and_stale_lines(self):
        sink = Sink()
        self.transport.bind_host(sink)
        a = self._client()
        a.sendall(encode_line(_hello("gen-A")))
        self.assertEqual(self.transport.wait_hello(3.0)["session"], "gen-A")
        b = self._client()
        b.sendall(encode_line(_hello("gen-B")))
        self.assertEqual(self.transport.wait_hello(3.0)["session"], "gen-B")
        c = self._client()
        c.sendall(encode_line(_hello("gen-C")))
        self.assertEqual(self.transport.wait_hello(3.0)["session"], "gen-C")
        # A 被顶替（服务端已关其套接字）后仍发行：陈旧代次绝不能到 sink
        try:
            a.sendall(encode_line({"v": 1, "kind": "tick", "session": "gen-A",
                                   "epoch": 0, "ticket": 99}))
        except OSError:
            pass
        self._settle(0.5)
        self.assertFalse([line for line in sink.dicts()
                          if line.get("session") == "gen-A"])
        self.assertEqual(sink.lost(), 0)
        # 旧连接逐个断掉：都不产生 TRANSPORT_LOST
        self._rst_close(a)
        self._settle(0.5)
        self.assertEqual(sink.lost(), 0)
        self._rst_close(b)
        self._settle(0.5)
        self.assertEqual(sink.lost(), 0)
        # 旧会话的 send 必须被拒；当前会话的 send 能到 C 的套接字
        with self.assertRaises(ConnectionError):
            self.transport.send({"v": 1, "kind": "heartbeat", "session": "gen-A",
                                 "epoch": 0, "ticket": 1})
        c.settimeout(2.0)
        self.transport.send({"v": 1, "kind": "heartbeat", "session": "gen-C",
                             "epoch": 0, "ticket": 3})
        self.assertIn(b"gen-C", c.recv(4096))
        # 当前连接断开：恰好一次
        self._rst_close(c)
        self.assertTrue(self._pump_until(sink, lambda: sink.lost() >= 1))
        self.assertEqual(sink.lost(), 1)
        self._listener_still_admits("gen-D")           # 顶替之后监听仍健康

    def test_lost_only_for_current_connection_on_graceful_close(self):
        # 与 RST 不同：对端优雅 close（FIN），被顶替一方同样不得报 lost
        sink = Sink()
        self.transport.bind_host(sink)
        a = self._client()
        a.sendall(encode_line(_hello("fin-A")))
        self.assertEqual(self.transport.wait_hello(3.0)["session"], "fin-A")
        b = self._client()
        b.sendall(encode_line(_hello("fin-B")))
        self.assertEqual(self.transport.wait_hello(3.0)["session"], "fin-B")
        a.close()
        self._settle(0.5)
        self.assertEqual(sink.lost(), 0)
        b.close()
        self.assertTrue(self._pump_until(sink, lambda: sink.lost() >= 1))
        self.assertEqual(sink.lost(), 1)


class PairingAdmissionTest(_TlsStoreMixin, unittest.TestCase):
    """准入三态：另一套 CA、同 CA 未配对、正确证书——只有第三种能进。"""

    def test_foreign_ca_certificate_is_refused(self):
        sink = Sink()
        self.transport.bind_host(sink)
        sock = self._client(cert="devices/adv-F.pem", key="devices/adv-F.key")
        if sock is not None:
            sock.settimeout(0.3)
            try:
                sock.sendall(encode_line(_hello("rogue-F")))
            except OSError:
                pass
        self.assertTrue(self._wait_refusal())
        self.assertEqual(sink.lines, [])
        self._listener_still_admits("after-foreign")

    def test_unpaired_same_ca_certificate_is_refused(self):
        sink = Sink()
        self.transport.bind_host(sink)
        sock = self._client(cert="devices/adv-R.pem", key="devices/adv-R.key")
        self.assertIsNotNone(sock)                     # 同 CA：握手本身能过
        sock.settimeout(0.3)
        try:
            sock.sendall(encode_line(_hello("rogue-R")))
        except OSError:
            pass
        self.assertTrue(self._wait_refusal())
        self.assertIn("not a paired board", self.transport.refusals[-1])
        self.assertEqual(sink.lines, [])
        self._listener_still_admits("after-unpaired")

    def test_paired_certificate_is_admitted(self):
        self._listener_still_admits("paired-A")


class PairingStoreRulesTest(unittest.TestCase):
    """load_pairing 的每一条失败路径都必须抛 PairingError（不需要 openssl）。"""

    def _store(self, pairing):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        for name in ("ca.crt", "host.crt", "host.key", "device.crt"):
            (pathlib.Path(tmp.name) / name).write_text(FAKE_PEM, encoding="ascii")
        (pathlib.Path(tmp.name) / "pairing.json").write_text(json.dumps(pairing),
                                                             encoding="utf-8")
        return tmp.name

    def _good_pairing(self):
        digest = hashlib.sha256(ssl.PEM_cert_to_DER_cert(FAKE_PEM)).hexdigest()
        return {"version": 1, "host": "127.0.0.1", "port": 0, "log_port": 0,
                "ca": "ca.crt", "host_cert": "host.crt", "host_key": "host.key",
                "devices": {"adv-A": {"cert": "device.crt", "cert_sha256": digest}}}

    def test_missing_pairing_json(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        with self.assertRaises(PairingError):
            load_pairing(tmp.name)

    def test_each_missing_host_file(self):
        for name in ("ca.crt", "host.crt", "host.key"):
            with self.subTest(file=name):
                store = self._store(self._good_pairing())
                (pathlib.Path(store) / name).unlink()
                with self.assertRaises(PairingError):
                    load_pairing(store)

    def test_missing_device_certificate_file(self):
        pairing = self._good_pairing()
        pairing["devices"]["adv-A"]["cert"] = "gone.crt"
        with self.assertRaises(PairingError):
            load_pairing(self._store(pairing))

    def test_device_without_cert_entry(self):
        pairing = self._good_pairing()
        pairing["devices"]["adv-A"] = {"cert_sha256": "0" * 64}
        with self.assertRaises(PairingError):
            load_pairing(self._store(pairing))

    def test_cert_sha256_mismatch(self):
        pairing = self._good_pairing()
        pairing["devices"]["adv-A"]["cert_sha256"] = "0" * 64
        with self.assertRaises(PairingError):
            load_pairing(self._store(pairing))

    def test_empty_and_missing_devices(self):
        for devices in ({}, None):
            with self.subTest(devices=devices):
                pairing = self._good_pairing()
                if devices is None:
                    del pairing["devices"]
                else:
                    pairing["devices"] = devices
                with self.assertRaises(PairingError):
                    load_pairing(self._store(pairing))

    def test_consistent_store_loads(self):
        pairing = load_pairing(self._store(self._good_pairing()))
        self.assertEqual(pairing["host"], "127.0.0.1")


class BoardLogNoiseTest(unittest.TestCase):
    def test_garbage_datagrams_are_ignored(self):
        lines = []
        listener = BoardLogListener("127.0.0.1", 0, lines.append)
        listener.start()
        self.addCleanup(listener.close)
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.addCleanup(sock.close)
        for payload in (b"\xff\xfe not json", b"[1,2]", b'{"msg": 5}',
                        b'{"no_msg": true}', b""):
            sock.sendto(payload, ("127.0.0.1", listener.port))
        good = {"v": 1, "t_ms": 3, "device_id": "adv-A", "level": "error", "msg": "wifi down"}
        sock.sendto(json.dumps(good).encode("utf-8"), ("127.0.0.1", listener.port))
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline and len(lines) < 1:
            time.sleep(0.01)
        self.assertEqual(len(lines), 1)
        self.assertEqual(lines[0]["msg"], "wifi down")


# ---------------------------------------------------------------- 网关定时 ----

class ScriptedTransport:
    """只记录发出的线；收什么由测试手工喂。没有 pump 属性 → poll 不泵。"""

    def __init__(self):
        self.sent = []

    def send(self, line):
        self.sent.append(line)


class GatewayTimingTest(unittest.TestCase):
    def _gateway(self):
        clock = VirtualClock()
        gateway = Gateway(clock, ScriptedTransport(), device_id="adv-A", enabled=True)
        gateway.receive({"v": 1, "kind": "hello", "session": "acc-s1",
                         "device_id": "adv-A", "epoch": 0})
        events = gateway.poll()
        self.assertEqual(events[0]["state"], "disarmed")
        return clock, gateway

    def test_armed_at_499ms_is_in_time(self):
        clock, gateway = self._gateway()
        self.assertTrue(gateway.arm())
        clock.advance(499)
        gateway.receive({"v": 1, "kind": "armed", "session": "acc-s1", "epoch": 1})
        self.assertEqual([e.get("state") for e in gateway.poll()], ["armed"])
        self.assertFalse(gateway.stopped)
        clock.advance(1)
        gateway.poll()
        self.assertFalse(gateway.stopped)              # 500 ms 整也不停

    def test_no_armed_by_501ms_stops_with_arm_timeout(self):
        clock, gateway = self._gateway()
        self.assertTrue(gateway.arm())
        clock.advance(500)
        self.assertEqual(gateway.poll(), [])
        self.assertFalse(gateway.stopped)
        clock.advance(1)
        stopped = [e for e in gateway.poll() if e.get("state") == "stopped"]
        self.assertEqual(len(stopped), 1)
        self.assertEqual(stopped[0]["reason"], "arm_timeout")

    def test_late_armed_after_timeout_cannot_rearm(self):
        clock, gateway = self._gateway()
        self.assertTrue(gateway.arm())
        clock.advance(501)
        gateway.poll()                                 # arm_timeout
        gateway.receive({"v": 1, "kind": "armed", "session": "acc-s1", "epoch": 1})
        self.assertFalse(gateway.armed)
        self.assertTrue(gateway.stopped)
        self.assertEqual(gateway.stop_reason, "arm_timeout")
        self.assertIsNone(gateway.send({"type": "key_tap", "key": 4, "duration_ms": 60},
                                       budget_ms=100))

    def test_no_deadline_checks_after_stop(self):
        clock, gateway = self._gateway()
        gateway.stop("operator")
        self.assertEqual([e.get("state") for e in gateway.poll()], ["stopped"])
        clock.advance(60000)                           # 远超一切时限
        self.assertEqual(gateway.poll(), [])
        self.assertEqual(gateway.stop_reason, "operator")
        self.assertTrue(gateway.stopped)

    def test_silent_session_stops_with_link_lost_after_1001ms(self):
        clock, gateway = self._gateway()
        clock.advance(1000)
        self.assertEqual(gateway.poll(), [])           # 1000 整不算过
        clock.advance(1)
        stopped = [e for e in gateway.poll() if e.get("state") == "stopped"]
        self.assertEqual([e["reason"] for e in stopped], ["link_lost"])
        self.assertEqual(gateway.poll(), [])           # 恰好一次

    def test_three_seconds_of_ticks_keep_the_session_alive(self):
        clock, gateway = self._gateway()
        self.assertTrue(gateway.arm())
        gateway.receive({"v": 1, "kind": "armed", "session": "acc-s1", "epoch": 1})
        gateway.poll()
        for ticket in range(1, 31):                    # 100 ms 一拍，共 3 s
            clock.advance(100)
            gateway.receive({"v": 1, "kind": "tick", "session": "acc-s1",
                             "epoch": 1, "ticket": ticket})
            self.assertEqual(gateway.poll(), [])
            self.assertFalse(gateway.stopped)
        clock.advance(1001)                            # 停拍 1001 ms 后照旧 link_lost
        stopped = [e for e in gateway.poll() if e.get("state") == "stopped"]
        self.assertEqual(stopped[0]["reason"], "link_lost")


# ---------------------------------------------------------------- Raw Input ----

class RawInputPureTest(unittest.TestCase):
    def test_sdk_constants(self):
        self.assertEqual(RIM_TYPEMOUSE, 0)
        self.assertEqual(RIM_TYPEKEYBOARD, 1)
        self.assertEqual(RIM_TYPEHID, 2)

    def test_classify_case_insensitive_substring_anywhere(self):
        self.assertEqual(classify(BOARD_PATH_MIXED, BOARD_MATCH, "operator"), "board")
        self.assertEqual(classify(BOARD_PATH_MIXED.upper(), BOARD_MATCH.lower(), "op"), "board")
        self.assertEqual(classify(r"\\?\HID#XXX#" + BOARD_MATCH, BOARD_MATCH, "operator"),
                         "board")                      # 不在开头也算板卡

    def test_classify_empty_and_foreign(self):
        self.assertEqual(classify("", BOARD_MATCH, "bench-inject"), "bench-inject")
        self.assertEqual(classify("", BOARD_MATCH, "operator"), "operator")
        self.assertEqual(classify(OTHER_PATH, BOARD_MATCH, "bench-inject"), "operator")
        self.assertEqual(classify(BOARD_PATH_MIXED, "", "operator"), "operator")

    def test_usage_of_modifier_sides(self):
        # USB HID Keyboard/Keypad：224 LeftCtrl, 225 LeftShift, 226 LeftAlt,
        # 227 LeftGUI, 228 RightCtrl, 229 RightShift, 230 RightAlt, 231 RightGUI
        self.assertEqual(usage_of(0x10, False), 225)   # 左 Shift
        self.assertEqual(usage_of(0x10, True), 229)    # 右 Shift
        self.assertEqual(usage_of(0x11, False), 224)   # 左 Ctrl
        self.assertEqual(usage_of(0x11, True), 228)    # 右 Ctrl
        self.assertEqual(usage_of(0x12, False), 226)   # 左 Alt
        self.assertEqual(usage_of(0x12, True), 230)    # 右 Alt
        # GUI 键走普通表：VK_LWIN/VK_RWIN -> usage 101/102
        self.assertEqual(usage_of(0x5B, False), 101)
        self.assertEqual(usage_of(0x5C, False), 102)

    def test_usage_of_f13_to_f24_and_neighbours(self):
        for offset in range(12):
            self.assertEqual(usage_of(0x7C + offset, False), 104 + offset)
        self.assertEqual(usage_of(0x70, False), 58)    # F1
        self.assertEqual(usage_of(0x7B, False), 69)    # F12
        self.assertIsNone(usage_of(0x13, False))       # Pause 不映射
        self.assertIsNone(usage_of(0xFF, False))


@unittest.skipUnless(hasattr(ctypes, "WinDLL")
                     and ctypes.sizeof(ctypes.c_void_p) == 8,
                     "RAWINPUT structures only exist on 64-bit Windows")
class RawInputMessageTest(unittest.TestCase):
    """用桩 API 直接驱动 _on_message：绝对坐标强制 operator、鼠标/键盘包按 SDK
    常量分流。不需要真实窗口，也不注入任何输入。"""

    BOARD_DEV = r"\\?\hid#vid_303a&pid_1001&col02#8&2b4f9a1&0&0000#{884b96c3}"

    class FakeUser32:
        def __init__(self, payload):
            self.payload = payload

        def GetRawInputData(self, lparam, command, pData, pcbSize, header):
            if pData is None:
                pcbSize._obj.value = len(self.payload)
                return len(self.payload)
            ctypes.memmove(ctypes.cast(pData, ctypes.c_void_p).value,
                           self.payload, len(self.payload))
            return len(self.payload)

    def _monitor_with(self, payload, device_path):
        monitor = RawInputMonitor(BOARD_MATCH, injected="bench-inject")
        monitor._api = type("StubApi", (), {})()
        monitor._api.user32 = self.FakeUser32(payload)
        monitor._api.device_name = lambda handle: device_path
        return monitor

    def _raw_mouse(self, dx, dy, flags=0, buttons=0):
        from boardhid import rawinput as R
        raw = R.RAWINPUT()
        raw.header.dwType = RIM_TYPEMOUSE
        raw.header.dwSize = ctypes.sizeof(R.RAWINPUT)
        raw.header.hDevice = 4321
        raw.data.mouse.usFlags = flags
        raw.data.mouse.buttons.ulButtons = buttons
        raw.data.mouse.lLastX = dx
        raw.data.mouse.lLastY = dy
        return bytes(raw)

    def _raw_key(self, vkey, flags):
        from boardhid import rawinput as R
        raw = R.RAWINPUT()
        raw.header.dwType = RIM_TYPEKEYBOARD
        raw.header.dwSize = ctypes.sizeof(R.RAWINPUT)
        raw.header.hDevice = 4321
        raw.data.keyboard.VKey = vkey
        raw.data.keyboard.Flags = flags
        return bytes(raw)

    def test_relative_mouse_from_board_is_board(self):
        monitor = self._monitor_with(self._raw_mouse(4, -2), self.BOARD_DEV)
        monitor._on_message(None, WM_INPUT, 0, 0)
        events = monitor.poll()
        self.assertEqual(len(events), 1)
        self.assertEqual((events[0].kind, events[0].dx, events[0].dy, events[0].source),
                         ("mouse_move", 4, -2, "board"))

    def test_absolute_mouse_is_operator_even_from_board_device(self):
        monitor = self._monitor_with(self._raw_mouse(7, -3, flags=MOUSE_MOVE_ABSOLUTE),
                                     self.BOARD_DEV)
        monitor._on_message(None, WM_INPUT, 0, 0)
        events = monitor.poll()
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].source, "operator")  # 绝对包永不是板卡的相对流

    def test_keyboard_packet_becomes_key_event(self):
        monitor = self._monitor_with(self._raw_key(0x41, RI_KEY_BREAK), self.BOARD_DEV)
        monitor._on_message(None, WM_INPUT, 0, 0)
        events = monitor.poll()
        self.assertEqual([(e.kind, e.target, e.source) for e in events],
                         [("key_up", "key:4", "operator")])


# ---------------------------------------------------------------- 性质测试 ----

class DecodeFuzzTest(unittest.TestCase):
    """TlsListenerTransport._decode 吃任何字节都不该把异常抛到调用方之外。"""

    def _random_bytes(self, rng):
        mode = rng.randrange(5)
        if mode == 0:
            return bytes(rng.randrange(256) for _ in range(rng.randrange(0, 120)))
        if mode == 1:
            return json.dumps(_hello("fz"))[:rng.randrange(0, 40)].encode("utf-8")
        if mode == 2:
            return (json.dumps(_hello("fz")).encode("utf-8")
                    + bytes(rng.randrange(256) for _ in range(rng.randrange(0, 20))))
        if mode == 3:
            return rng.choice([b"[", b"{", b'"', b"\x00", b"\xff"])
        return b"[" * rng.randrange(1, 4000)           # 深嵌套：必须按 bad_json 落地

    def test_decode_never_raises_unexpectedly(self):
        # 任何字节流都不允许把异常抛到调用方之外（含深嵌套的 RecursionError：
        # 它不是 ValueError，曾穿透 _decode 直接打死读线程，现已按 bad_json 处理）
        rng = random.Random(20261212)
        saw_ok = saw_bad = 0
        for _ in range(500):
            data = self._random_bytes(rng)
            frame, problem = TlsListenerTransport._decode(data)
            if problem is None:
                saw_ok += 1
                self.assertIsInstance(frame, dict)
            else:
                saw_bad += 1
                self.assertIsNone(frame)
        self.assertGreater(saw_ok, 0)
        self.assertGreater(saw_bad, 0)

    def test_deep_nesting_is_a_clean_violation(self):
        # 本会话早期快照里 _decode 只接 ValueError：深嵌套 json.loads 抛
        # RecursionError（不是 ValueError），穿透读线程的 except (TimeoutError,
        # OSError) 留下未处理异常。现已修复为按 bad_json 拒绝——用例固定该行为。
        frame, problem = TlsListenerTransport._decode(b"[" * 3000)
        self.assertIsNone(frame)
        self.assertEqual(problem, "bad_json")
