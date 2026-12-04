"""Build a local CA bundle from public roots already trusted by this Mac.

Run from repository root: .venv/bin/python scripts/setup-hive-local-ca.py
This reads a public certificate; it does not change OS trust or export private keys.
"""

import subprocess
import tempfile
from pathlib import Path

import certifi

root = Path(__file__).resolve().parents[1]
certificates = []
for name in ("Zscaler Root CA", "caadmin.netskope.com"):
    found = subprocess.run(
        ["security", "find-certificate", "-c", name, "-p"], capture_output=True
    )
    if found.returncode == 44:  # errSecItemNotFound
        continue
    found.check_returncode()
    with tempfile.NamedTemporaryFile(suffix=".pem") as temp:
        temp.write(found.stdout)
        temp.flush()
        subprocess.run(
            ["security", "verify-cert", "-c", temp.name, "-p", "basic"],
            capture_output=True,
            check=True,
        )
    certificates.append(found.stdout)
if not certificates:
    raise SystemExit("No trusted corporate proxy CA was found in the Mac keychains.")
destination = root / ".local-certs" / "hive-ca-bundle.pem"
destination.parent.mkdir(exist_ok=True)
destination.write_bytes(
    Path(certifi.where()).read_bytes() + b"\n" + b"\n".join(certificates)
)
print("Created .local-certs/hive-ca-bundle.pem from existing trusted public CAs.")
print("For direct local runs, set REQUESTS_CA_BUNDLE=.local-certs/hive-ca-bundle.pem.")
print(
    "Set HIVE_CDN_CA_BUNDLE to the same path in configs/default.yaml for Hive requests."
)
print("Local Compose points verified requests at this bundle automatically.")
