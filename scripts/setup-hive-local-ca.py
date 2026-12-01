"""Build a local CA bundle from public roots already trusted by this Mac.

Run from repository root: .venv/bin/python scripts/setup-hive-local-ca.py
This reads a public certificate; it does not change OS trust or export private keys.
"""

import subprocess
import tempfile
from pathlib import Path

import certifi

root = Path(__file__).resolve().parents[1]
certificate = subprocess.run(
    [
        "security",
        "find-certificate",
        "-c",
        "Zscaler Root CA",
        "-p",
        "/Library/Keychains/System.keychain",
    ],
    capture_output=True,
    check=True,
).stdout
if not certificate.startswith(b"-----BEGIN CERTIFICATE-----"):
    raise SystemExit("No installed Zscaler root certificate was found.")
with tempfile.NamedTemporaryFile(suffix=".pem") as temp:
    temp.write(certificate)
    temp.flush()
    # Verify against the Mac's existing trust settings before copying it.
    subprocess.run(
        ["security", "verify-cert", "-c", temp.name, "-p", "basic"],
        capture_output=True,
        check=True,
    )
destination = root / ".local-certs" / "hive-ca-bundle.pem"
destination.parent.mkdir(exist_ok=True)
destination.write_bytes(Path(certifi.where()).read_bytes() + b"\n" + certificate)
print("Created .local-certs/hive-ca-bundle.pem from existing trusted public CAs.")
print("For direct local runs, set REQUESTS_CA_BUNDLE=.local-certs/hive-ca-bundle.pem.")
print(
    "Set HIVE_CDN_CA_BUNDLE to the same path in configs/default.yaml for Hive requests."
)
print("Local Compose points verified requests at this bundle automatically.")
