"""Keys and signatures on the gate, all through ssh-keygen (no third-party crypto).

The gate's own key (keys/gate_ed25519) signs receipts and audit entries; each enrolled worker gets a
commit-signing key (keys/workers/<name>_ed25519) that only the gate holds, so commits pushed through
the gate verify as that worker's. verify() needs only the public key, so receipts and the audit log
can be checked offline on any machine with OpenSSH.
"""
from __future__ import annotations

import os
import re
import subprocess
import tempfile

NAMESPACES = ("hive-receipt", "hive-audit")
IDENTITY = "hive-gate"
SSH_KEYGEN = "ssh-keygen"
NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")


def _keygen(path, comment):
    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    if not os.path.exists(path):
        subprocess.run([SSH_KEYGEN, "-q", "-t", "ed25519", "-N", "", "-C", comment, "-f", path],
                       check=True, capture_output=True, timeout=30)
    return path


def pubkey(path):
    with open(path + ".pub") as f:
        return " ".join(f.read().split()[:2])


class Signer:
    def __init__(self, keydir):
        self.keydir = keydir
        self.gate_key = os.path.join(keydir, "gate_ed25519")

    def ensure(self):
        _keygen(self.gate_key, IDENTITY)
        return pubkey(self.gate_key)

    def public(self):
        return pubkey(self.gate_key)

    def worker_key(self, name, create=True):
        if not NAME_RE.match(name):
            raise ValueError("bad worker name")
        path = os.path.join(self.keydir, "workers", f"{name}_ed25519")
        if create:
            _keygen(path, f"hive-worker:{name}")
        return path if os.path.exists(path) else None

    def sign(self, data: bytes, namespace: str) -> str:
        if namespace not in NAMESPACES:
            raise ValueError("unknown namespace")
        r = subprocess.run([SSH_KEYGEN, "-q", "-Y", "sign", "-f", self.gate_key, "-n", namespace], input=data,
                           capture_output=True, timeout=30)
        if r.returncode != 0:
            raise RuntimeError(r.stderr.decode(errors="replace").strip() or "ssh-keygen -Y sign failed")
        return r.stdout.decode()


def verify(public_key: str, namespace: str, data: bytes, signature: str, identity: str = IDENTITY) -> bool:
    """True when `signature` is the holder of `public_key` signing `data` in `namespace`."""
    with tempfile.TemporaryDirectory() as tmp:
        allowed = os.path.join(tmp, "allowed_signers")
        sig = os.path.join(tmp, "data.sig")
        with open(allowed, "w") as f:
            f.write(f'{identity} namespaces="{namespace}" {public_key}\n')
        with open(sig, "w") as f:
            f.write(signature)
        r = subprocess.run([SSH_KEYGEN, "-Y", "verify", "-f", allowed, "-I", identity, "-n", namespace, "-s", sig],
                           input=data, capture_output=True, timeout=30)
        return r.returncode == 0
