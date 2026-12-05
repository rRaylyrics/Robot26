#!/usr/bin/env python3
"""Initialize the mounted EX001 data directory before starting any services."""

import fcntl
import ipaddress
import os
from pathlib import Path
import ssl
import subprocess
import tempfile


def certificate_san():
    """EX001 uses host networking, so hostname -I exposes its LAN addresses."""
    entries = ["DNS:localhost", "IP:127.0.0.1", "IP:::1"]
    result = subprocess.run(
        ["hostname", "-I"], capture_output=True, text=True, check=True
    )
    for address in result.stdout.split():
        try:
            entry = "IP:" + str(ipaddress.ip_address(address))
        except ValueError:
            continue
        if entry not in entries:
            entries.append(entry)
    return ",".join(entries)


def validate_pair(cert, key):
    if not cert.is_file() or not key.is_file():
        raise RuntimeError(
            "TLS certificate/key pair is incomplete; existing files were preserved. "
            "Restore the missing file or explicitly replace the pair."
        )
    ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER).load_cert_chain(str(cert), str(key))


def ensure_tls(cert, key, san):
    """Create a device-specific pair only if neither target exists."""
    cert = Path(cert)
    key = Path(key)
    if cert.resolve() == key.resolve():
        raise RuntimeError("TLS certificate and key must use different paths.")
    if cert.is_file() and key.is_file():
        # Externally managed certificate directories may be mounted read-only.
        validate_pair(cert, key)
        return False
    if cert.parent.resolve() != key.parent.resolve():
        # Separately managed certificates are supported, but never auto-generated.
        validate_pair(cert, key)
        return False
    cert.parent.mkdir(mode=0o750, parents=True, exist_ok=True)
    with (cert.parent / ".cerebellum-tls-init.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if any(path.exists() or path.is_symlink() for path in (cert, key)):
            validate_pair(cert, key)
            return False
        with tempfile.TemporaryDirectory(prefix=".tls-init-", dir=cert.parent) as tmp:
            staged_cert = Path(tmp) / "cert.pem"
            staged_key = Path(tmp) / "key.pem"
            subprocess.run(
                [
                    "openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes",
                    "-days", "365", "-subj", "/CN=xr-cerebellum",
                    "-addext", "subjectAltName=" + san,
                    "-keyout", str(staged_key), "-out", str(staged_cert),
                ],
                check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
            )
            staged_key.chmod(0o600)
            staged_cert.chmod(0o644)
            validate_pair(staged_cert, staged_key)
            # Hard links publish complete files without replacing an existing path.
            os.link(staged_key, key)
            os.link(staged_cert, cert)
        return True


def initialize():
    os.umask(0o027)
    data = Path("/data/cerebellum")
    runs = Path(os.environ.get("CEREBELLUM_RUNS_ROOT", str(data / "cerebellum_runs")))
    dispatches = Path(os.environ.get("CEREBELLUM_CARD_DISPATCH_ROOT", str(runs.parent / "card_dispatches")))
    for directory in (data, runs, dispatches):
        directory.mkdir(mode=0o750, parents=True, exist_ok=True)
    print("[cerebellum-init] Persistent data directories ready.", flush=True)
    mode = os.environ.get("CEREBELLUM_TLS_AUTOGENERATE", "1")
    if mode not in ("0", "1"):
        raise RuntimeError("CEREBELLUM_TLS_AUTOGENERATE must be 0 or 1.")
    if mode == "0":
        print("[cerebellum-init] Automatic TLS generation disabled.", flush=True)
        return
    cert = Path(os.environ.get("CEREBELLUM_TLS_CERT", "").strip() or data / "tls/cert.pem")
    key = Path(os.environ.get("CEREBELLUM_TLS_KEY", "").strip() or data / "tls/key.pem")
    san = os.environ.get("CEREBELLUM_TLS_SAN", "").strip() or certificate_san()
    created = ensure_tls(cert, key, san)
    state = "Created device TLS certificate" if created else "Reusing existing TLS certificate"
    print("[cerebellum-init] " + state + ".", flush=True)


if __name__ == "__main__":
    try:
        initialize()
    except Exception as error:
        raise SystemExit("[cerebellum-init] Failed: " + str(error)) from error
