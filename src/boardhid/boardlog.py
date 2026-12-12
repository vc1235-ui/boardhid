"""The board's network log: the UDP datagrams it sends when it has no serial console
(one JSON object per datagram, from the firmware's log_line; adapted from
wow-ai-assistant host/gateway/boardlog.py). One callback per readable line.
"""

import json
import socket
import threading


class BoardLogListener:
    """Listens on udp host:port; calls on_line(entry) from its reader thread."""

    def __init__(self, host, port, on_line):
        self.host = host
        self.port = port          # the real port after start() when 0 asked for any
        self._on_line = on_line
        self._socket = None

    def start(self):
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            sock.bind((self.host, self.port))
            sock.settimeout(0.5)
        except OSError:
            sock.close()
            raise
        self.port = sock.getsockname()[1]
        self._socket = sock
        threading.Thread(target=self._read, name="board-log", daemon=True).start()

    def close(self):
        sock, self._socket = self._socket, None
        if sock is not None:
            sock.close()

    def _read(self):
        while self._socket is not None:
            try:
                data, _ = self._socket.recvfrom(2048)
            except socket.timeout:
                continue
            except OSError:
                return  # closed
            try:
                entry = json.loads(data.decode("utf-8"))
            except (UnicodeDecodeError, ValueError):
                continue
            if isinstance(entry, dict) and isinstance(entry.get("msg"), str):
                # shortcut: prints from the log thread interleave with the main thread's
                # prints at whole-call granularity; fine for an operator console
                self._on_line(entry)
