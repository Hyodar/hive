#!/usr/bin/python3 -I
"""ssh forced command for the ghclient user: relays one gh invocation to ghgated.

SSH_ORIGINAL_COMMAND = "ghgate <base64url json>" with keys type, argv, hints, stdin (bool), wait.
stdin (if requested) is read to EOF and forwarded. Output frames are written to fd 1/2.
The relay adds what only sshd knows: the caller's address and the fingerprint of the key it
authenticated with (ExposeAuthInfo), overwriting anything the caller put in those fields.
"""
import base64
import hashlib
import json
import os
import signal
import socket
import struct
import sys

SOCK = "/run/ghgate/client.sock"
MAX_STDIN = 16 * 1024 * 1024   # a bundle of files and stdin, base64 in JSON
STDIN_DEADLINE_S = 300   # a client that never closes stdin may not hold a relay process forever


def die(msg, code=70):
    sys.stderr.write(f"ghgate-client: {msg}\n")
    sys.exit(code)


def auth_key_fp(path: str) -> str | None:
    """SHA256 fingerprint (ssh-keygen format) of the one public key sshd accepted, from the ExposeAuthInfo file."""
    if not path:
        return None
    keys = []
    try:
        with open(path) as f:
            for line in f:
                parts = line.split()
                if len(parts) >= 3 and parts[0] == "publickey":
                    keys.append(parts[2])
    except OSError:
        return None
    if len(keys) != 1:
        return None
    try:
        blob = base64.b64decode(keys[0], validate=True)
    except ValueError:
        return None
    return "SHA256:" + base64.b64encode(hashlib.sha256(blob).digest()).decode().rstrip("=")


def main():
    orig = os.environ.get("SSH_ORIGINAL_COMMAND", "")
    parts = orig.split(None, 1)
    if len(parts) != 2 or parts[0] != "ghgate":
        die("this account only relays gh commands through ghgate", 64)
    try:
        req = json.loads(base64.urlsafe_b64decode(parts[1] + "=" * (-len(parts[1]) % 4)))
    except Exception as e:
        die(f"bad payload: {e}", 64)
    if not isinstance(req, dict) or not isinstance(req.get("argv"), list):
        die("bad payload", 64)
    conn_info = os.environ.get("SSH_CONNECTION", "").split()
    req["source"] = conn_info[0] if conn_info else "?"
    req["key_fp"] = auth_key_fp(os.environ.get("SSH_USER_AUTH", ""))
    if req.get("stdin"):
        signal.signal(signal.SIGALRM, lambda *_: die(f"stdin not closed within {STDIN_DEADLINE_S} s", 65))
        signal.alarm(STDIN_DEADLINE_S)
        data = sys.stdin.buffer.read(MAX_STDIN + 1)
        signal.alarm(0)
        if len(data) > MAX_STDIN:
            die("stdin larger than 16 MiB", 65)
        req["stdin"] = base64.b64encode(data).decode()
    else:
        req["stdin"] = None
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        s.connect(SOCK)
    except OSError as e:
        die(f"ghgated not reachable ({e})", 69)
    body = json.dumps(req).encode()
    s.sendall(struct.pack("!I", len(body)) + body)
    out, err = sys.stdout.buffer, sys.stderr.buffer
    buf = b""
    while True:
        while len(buf) < 5:
            chunk = s.recv(65536)
            if not chunk:
                die("connection to ghgated closed", 70)
            buf += chunk
        kind, n = struct.unpack("!BI", buf[:5])
        while len(buf) < 5 + n:
            chunk = s.recv(65536)
            if not chunk:
                die("connection to ghgated closed", 70)
            buf += chunk
        payload, buf = buf[5:5 + n], buf[5 + n:]
        if kind == 1:
            out.write(payload)
            out.flush()
        elif kind == 2:
            err.write(payload)
            err.flush()
        elif kind == 3:
            sys.exit(payload[0] if payload else 0)


if __name__ == "__main__":
    main()
