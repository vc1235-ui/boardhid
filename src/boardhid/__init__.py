"""Host-side driver for the Cardputer Adv board (USB keyboard/mouse over the wire).

Re-exports only; the implementation lives in the sibling modules, extracted
verbatim from another project's host/ package - provenance in README.md.

Submodules are imported lazily (PEP 562 module __getattr__) so that plain
`import boardhid` stays cheap and `python -m boardhid.rawinput` does not hit
runpy's "found in sys.modules" double-import warning; `from boardhid import X`
resolves every name in __all__ exactly as with eager imports.
"""

_exported_from = {
    # boardhid.clock
    "Clock": "boardhid.clock",
    "VirtualClock": "boardhid.clock",
    # boardhid.gateway
    "Gateway": "boardhid.gateway",
    "PROTOCOL_V": "boardhid.gateway",
    "TRANSPORT_LOST": "boardhid.gateway",
    "load_cmd_validator": "boardhid.gateway",
    # boardhid.transport
    "InProcessTransport": "boardhid.transport",
    "TcpTransport": "boardhid.transport",
    "TlsListenerTransport": "boardhid.transport",
    "serve_board": "boardhid.transport",
    "encode_line": "boardhid.transport",
    # boardhid.pairing
    "load_pairing": "boardhid.pairing",
    "server_context": "boardhid.pairing",
    "device_id_of": "boardhid.pairing",
    "certificate_fingerprint": "boardhid.pairing",
    # boardhid.boardlog
    "BoardLogListener": "boardhid.boardlog",
    # boardhid.boards
    "VirtualBoard": "boardhid.boards",
    # boardhid.rawinput
    "RawInputMonitor": "boardhid.rawinput",
    "RawInputEvent": "boardhid.rawinput",
    "classify": "boardhid.rawinput",
    "is_foreign_input": "boardhid.rawinput",
    "AliveMonitor": "boardhid.rawinput",
    "BOARD_MATCH": "boardhid.rawinput",
    "SILENT_LIMIT_MS": "boardhid.rawinput",
    # boardhid.sendinput
    "SendInputBackend": "boardhid.sendinput",
    "SendInputRefused": "boardhid.sendinput",
    # boardhid.gain
    "OperatorTakeover": "boardhid.gain",
    "wait_cursor_quiet": "boardhid.gain",
    "check_operator": "boardhid.gain",
    "should_restore_cursor": "boardhid.gain",
    "wait_move_done": "boardhid.gain",
    "measure_gain": "boardhid.gain",
}

__all__ = [
    "Clock",
    "VirtualClock",
    "Gateway",
    "PROTOCOL_V",
    "TRANSPORT_LOST",
    "load_cmd_validator",
    "InProcessTransport",
    "TcpTransport",
    "TlsListenerTransport",
    "serve_board",
    "encode_line",
    "load_pairing",
    "server_context",
    "device_id_of",
    "certificate_fingerprint",
    "BoardLogListener",
    "VirtualBoard",
    "RawInputMonitor",
    "RawInputEvent",
    "classify",
    "is_foreign_input",
    "AliveMonitor",
    "BOARD_MATCH",
    "SILENT_LIMIT_MS",
    "SendInputBackend",
    "SendInputRefused",
    "OperatorTakeover",
    "wait_cursor_quiet",
    "check_operator",
    "should_restore_cursor",
    "wait_move_done",
    "measure_gain",
]


def __getattr__(name):
    module = _exported_from.get(name)
    if module is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    import importlib

    value = getattr(importlib.import_module(module), name)
    globals()[name] = value     # resolve once, then serve from the module dict
    return value


def __dir__():
    return sorted({*globals(), *_exported_from})
