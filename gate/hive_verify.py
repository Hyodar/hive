#!/usr/bin/python3 -I
"""Offline checks of what the gate signed, on any machine with python3 and OpenSSH.

  hive_verify.py audit <export.jsonl> [--key "ssh-ed25519 AAAA..."]
  hive_verify.py receipt <receipt.json> [--key "ssh-ed25519 AAAA..."]

The audit export starts with a header line naming the gate's public key, then one entry per line.
Every entry's hash must be the sha256 of its canonical JSON (seq, ts, event, request_id, data, prev),
its prev must be the hash of the entry before, the sequence must have no gap, and its signature
must verify with the gate key. Pass --key (hive gate verify passes the key pinned by hive gate use)
so a gate that rewrote its log and key together is caught too.
"""
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import signing  # noqa: E402
from store import GENESIS, audit_hash, canonical  # noqa: E402


def check_audit(lines, key=None):
    """(ok, messages)."""
    msgs = []
    header = json.loads(lines[0]) if lines else {}
    if header.get("type") != "hive-audit":
        return False, ["not a hive audit export (missing header)"]
    gate_key = header.get("gate_key")
    if key and key.split()[:2] != (gate_key or "").split()[:2]:
        msgs.append("the export names a different gate key than the pinned one; checking against the pinned key")
    key = key or gate_key
    if not key:
        return False, ["no gate key to check signatures with"]
    prev, last_seq, bad = None, None, 0
    entries = [json.loads(x) for x in lines[1:] if x.strip()]
    for e in entries:
        where = f"entry {e.get('seq')}"
        if last_seq is None:
            if e["seq"] == 1 and e["prev"] != GENESIS:
                msgs.append(f"{where}: the first entry does not start the chain")
                bad += 1
            prev = e["prev"]
        elif e["seq"] != last_seq + 1:
            msgs.append(f"{where}: sequence gap after {last_seq}")
            bad += 1
        if e["prev"] != prev:
            msgs.append(f"{where}: prev does not match the hash of entry {last_seq}")
            bad += 1
        if audit_hash(e) != e["hash"]:
            msgs.append(f"{where}: content does not match its hash")
            bad += 1
        if not e.get("sig"):
            msgs.append(f"{where}: unsigned")
            bad += 1
        elif not signing.verify(key, "hive-audit", e["hash"].encode(), e["sig"]):
            msgs.append(f"{where}: signature does not verify")
            bad += 1
        prev, last_seq = e["hash"], e["seq"]
    first = entries[0]["seq"] if entries else None
    msgs.append(f"{len(entries)} entries" + (f" ({first}..{last_seq})" if entries else "") + f", {bad} problems"
                + ("" if not entries or first == 1 else "; the export starts after the beginning of the log"))
    return bad == 0, msgs


def check_receipt(doc, key=None):
    key = key or doc.get("gate_key")
    if not key or not doc.get("signature") or not isinstance(doc.get("receipt"), dict):
        return False, ["not a signed receipt"]
    ok = signing.verify(key, "hive-receipt", canonical(doc["receipt"]).encode(), doc["signature"])
    r = doc["receipt"]
    return ok, [f"receipt for request #{r.get('request')} ({r.get('op')} on {r.get('repo')} by {r.get('worker')}, "
                f"approved by {r.get('approved_by')}): signature {'valid' if ok else 'INVALID'}"]


def main(argv):
    if len(argv) < 2 or argv[0] not in ("audit", "receipt"):
        print(__doc__.strip())
        return 64
    key = argv[argv.index("--key") + 1] if "--key" in argv else None
    with open(argv[1]) as f:
        if argv[0] == "audit":
            ok, msgs = check_audit(f.read().splitlines(), key)
        else:
            ok, msgs = check_receipt(json.load(f), key)
    for m in msgs:
        print(m)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
