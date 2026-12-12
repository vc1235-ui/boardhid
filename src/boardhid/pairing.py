"""The pairing store left by wow-ai-assistant tools/pair under local/, and the TLS
a board must come through (adapted from wow-ai-assistant host/gateway/pairing.py).

The store stays outside this repository: pairing.json only names certificate files
and hashes; the host key never leaves the store and is never copied or printed.
"""

import hashlib
import json
import ssl
from pathlib import Path

PAIRING_FILE = "pairing.json"
REQUIRED_FILES = ("ca", "host_cert", "host_key")


class PairingError(Exception):
    """The PC is not paired (yet): pairing.json is missing, unreadable, or inconsistent."""


def load_pairing(store):
    """pairing.json from the store, after checking that every file it names is there
    and every device hash still matches its certificate file."""
    path = Path(store) / PAIRING_FILE
    if not path.is_file():
        raise PairingError(
            f"{path} not found: run `python -m tools.pair --device-id adv-A --ssid <wifi>` "
            "in the wow-ai-assistant checkout first")
    try:
        pairing = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise PairingError(f"{path} is unreadable: {error}") from None
    if not isinstance(pairing, dict):
        raise PairingError(f"{path} must contain a JSON object")
    missing = [key for key in REQUIRED_FILES
               if not (Path(store) / str(pairing.get(key, ""))).is_file()]
    if missing:
        raise PairingError(f"{path} names files that are missing under {store}: "
                           f"{', '.join(missing)}; re-run `python -m tools.pair` in wow-ai-assistant")
    devices = pairing.get("devices")
    if not isinstance(devices, dict) or not devices:
        raise PairingError(f"{path} has no paired devices: run `python -m tools.pair` "
                           "in wow-ai-assistant first")
    for name, device in devices.items():
        if not isinstance(device, dict) or not device.get("cert"):
            raise PairingError(f"{path}: device {name} has no certificate entry; "
                               "re-run `python -m tools.pair` in wow-ai-assistant")
        cert_path = Path(store) / str(device["cert"])
        if not cert_path.is_file():
            raise PairingError(f"{path}: device {name}'s certificate {device['cert']} is "
                               f"missing under {store}; re-run `python -m tools.pair`")
        if device.get("cert_sha256") != certificate_fingerprint(cert_path):
            raise PairingError(f"{path}: cert_sha256 for {name} does not match "
                               f"{device['cert']}; re-run `python -m tools.pair` in wow-ai-assistant")
    return pairing


def certificate_fingerprint(cert_path):
    """SHA-256 over the certificate DER: what a peer presents on the wire, not the PEM bytes."""
    text = Path(cert_path).read_text(encoding="ascii")
    return hashlib.sha256(ssl.PEM_cert_to_DER_cert(text)).hexdigest()


def server_context(store, pairing):
    """The endpoint a board dials. It proves which PC it is, and a board that cannot
    prove itself is refused."""
    store = Path(store)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = ssl.TLSVersion.TLSv1_2  # the board's TLS knows 1.2
    context.verify_mode = ssl.CERT_REQUIRED  # mutual: the board shows a CA-signed certificate
    context.load_cert_chain(store / pairing["host_cert"], store / pairing["host_key"])
    context.load_verify_locations(store / pairing["ca"])
    return context


def device_id_of(peer_certificate_der, pairing):
    """The paired board holding this certificate, or None: signed by the CA alone is
    not enough, it has to be a paired fingerprint."""
    digest = hashlib.sha256(peer_certificate_der).hexdigest()
    devices = pairing.get("devices") or {}
    return next((name for name, device in devices.items()
                 if isinstance(device, dict) and device.get("cert_sha256") == digest), None)
