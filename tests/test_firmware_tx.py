"""Exercise the firmware's actual pending TLS line without a board or network."""
import os
from pathlib import Path
import shutil
import subprocess
import tempfile

import unittest

SRC = Path(__file__).resolve().parents[1] / "firmware" / "cardputer_adv" / "src"


class FirmwareTxTest(unittest.TestCase):
    def test_pending_tls_line_round_trips_or_fails_closed(self):
        cxx = shutil.which(os.environ.get("CXX", "g++"))
        if not cxx:
            self.skipTest("host C++ compiler unavailable")
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder)
            source = path / "tx.cpp"
            exe = path / "tx"
            source.write_text(r"""
    #include <cassert>
    #include <cstring>
    #include <string>
    #include "pending_line.h"

    int main() {
      adv::PendingLine<32> tx;
      using S = decltype(tx)::State;
      std::string emitted;
      auto no_write = [](const char*, size_t) -> int { assert(false); return -1; };
      assert(tx.step(0, 1000, no_write) == S::Idle);

      std::memcpy(tx.bytes, "ack\n", 4);
      tx.start(4, 10);
      const char* first = tx.bytes;
      auto blocked = [&](const char* p, size_t n) {
        assert(p == first && n == 4);
        return 0;
      };
      assert(tx.step(10, 1000, blocked) == S::Pending);
      assert(tx.step(100, 1000, blocked) == S::Pending);
      assert(tx.step(150, 1000, [&](const char* p, size_t n) {
        assert(p == first && n == 4); emitted.append(p, 2); return 2;
      }) == S::Pending);
      assert(tx.step(160, 1000, [&](const char* p, size_t n) {
        assert(p == first + 2 && n == 2); return 0;
      }) == S::Pending);
      assert(tx.step(170, 1000, [&](const char* p, size_t n) {
        assert(p == first + 2 && n == 2); emitted.append(p, n); return 2;
      }) == S::Sent);
      assert(emitted == "ack\n" && !tx.active());

      // The whole line has a finite budget, including across uint32 timer wrap.
      tx.start(4, UINT32_MAX - 100);
      assert(tx.step(400, 1000, blocked) == S::Pending);
      assert(tx.step(899, 1000, no_write) == S::TimedOut);
      assert(tx.active());  // caller must close the old TLS stream before clear()
      tx.clear();
      assert(tx.step(900, 1000, no_write) == S::Idle);

      tx.start(4, 1000);
      assert(tx.step(1001, 1000, [](const char*, size_t) { return -1; }) == S::Failed);
    }
    """, encoding="utf-8")
            subprocess.run([cxx, "-std=c++17", "-Wall", "-Wextra", "-Werror",
                            "-I", str(SRC), str(source), "-o", str(exe)], check=True)
            subprocess.run([str(exe)], check=True)
