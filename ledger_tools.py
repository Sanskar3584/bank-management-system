#!/usr/bin/env python3
"""Ledger integrity tools for the hash-chained ledger added by security.sql.

  python ledger_tools.py keygen [--out keys/ledger_ed25519]   # new Ed25519 key pair (.pem private, .pub public)
  python ledger_tools.py sign                                 # verify, then sign the current chain heads
  python ledger_tools.py verify                               # re-check every chain and every signed digest

verify recomputes every row's SHA-256 in Python (independently of MySQL), checks
each row links to the one before it, checks every balance_after follows from the
previous one and the amount, checks each account's ledger ends at its balance,
and checks every signed digest: the Ed25519 signature, and that each signed chain
head is still in the ledger. It exits 1 and names the first bad row per account
if anything fails.

Keys: LEDGER_SIGNING_KEY (private, needed by sign) and LEDGER_PUBLIC_KEY (needed
by verify) default to keys/ledger_ed25519.pem and keys/ledger_ed25519.pub. The
private key never goes into the database. DB_HOST, DB_PORT, DB_USER and DB_PASS
are read as in the other scripts.

Off-database copy: anyone who can rewrite the ledger can also delete the digests
stored next to it. Set LEDGER_DIGEST_LOG to a file kept somewhere else (in
production, append-only storage the database admins can't change) and sign
appends every digest to it as a JSON line; verify then also checks every logged
digest, and reports any that are missing from the database.
"""
import argparse
import datetime
import hashlib
import json
import os
import sys
from decimal import Decimal

import pymysql
import pymysql.cursors
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

CFG = dict(
    host=os.getenv("DB_HOST", "127.0.0.1"),
    port=int(os.getenv("DB_PORT", "3306")),
    user=os.getenv("DB_USER", "root"),
    password=os.getenv("DB_PASS", "rootpass"),
    database="bankdb",
    autocommit=True,
)
PRIVATE_KEY = os.getenv("LEDGER_SIGNING_KEY", "keys/ledger_ed25519.pem")
PUBLIC_KEY = os.getenv("LEDGER_PUBLIC_KEY", "keys/ledger_ed25519.pub")
DIGEST_LOG = os.getenv("LEDGER_DIGEST_LOG")  # off-database copy of every digest; unset = none
DIGEST_HEADER = "bank-ledger-digest-v1"
DIRECTION = {"DEPOSIT": 1, "TRANSFER_IN": 1, "WITHDRAWAL": -1, "TRANSFER_OUT": -1, "EMI": -1, "FEE": -1}


def row_hash(prev_hash, r):
    """SHA-256 of one ledger row. Must match trg_chain_ledger in security.sql."""
    fields = [prev_hash or "GENESIS", str(r["account_id"]), r["txn_type"], str(r["amount"]),
              str(r["balance_after"]), r["transfer_group"] or "", str(r["flagged"]), str(r["ts"]),
              r["narration"] or ""]
    return hashlib.sha256("|".join(fields).encode("utf-8")).hexdigest()


def raw_public(key):
    return key.public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)


def digest_message(heads):
    """Canonical bytes that a digest signs: one 'account:last_txn:head' line per account."""
    lines = [DIGEST_HEADER] + [f"{a}:{t}:{h}" for a, t, h in sorted(heads)]
    return "\n".join(lines).encode("ascii")


def parse_message(message):
    """Inverse of digest_message: the (account, last_txn, head) lines of a signed message."""
    lines = message.split("\n")
    if not lines or lines[0] != DIGEST_HEADER:
        raise ValueError("not a ledger digest message")
    heads = []
    for line in lines[1:]:
        a, t, h = line.split(":")
        heads.append((int(a), int(t), h))
    return heads


def load_digest_log(path):
    """Digests from the off-database log, oldest first (empty if the file doesn't exist yet)."""
    if not path or not os.path.exists(path):
        return []
    entries = []
    with open(path, encoding="utf-8") as f:
        for n, line in enumerate(f, 1):
            if line.strip():
                try:
                    entries.append(json.loads(line))
                except json.JSONDecodeError:
                    raise SystemExit(f"{path} line {n} is not valid JSON; the log was damaged")
    return entries


def check_ledger(conn, public_key=None, accounts=None, logged=()):
    """Return (problems, stats). problems is a list of strings, empty if all is well.
    accounts limits the check to those account ids (the tests use this); logged is
    the list of digests from the off-database log (load_digest_log)."""
    problems, bad_accounts = [], set()

    def report(account_id, msg):
        if account_id not in bad_accounts:  # first problem per account is the useful one
            bad_accounts.add(account_id)
            problems.append(f"account {account_id}: {msg}")

    # digests first, so we know which (account, txn) heads to look for while streaming rows
    with conn.cursor(pymysql.cursors.DictCursor) as cur:
        cur.execute("SELECT * FROM ledger_digests ORDER BY digest_id")
        digests = cur.fetchall()
        cur.execute("SELECT digest_id, account_id, last_txn_id, head FROM ledger_digest_heads")
        head_rows = cur.fetchall()
        cur.execute("SELECT account_id, balance FROM accounts")
        balances = {r["account_id"]: r["balance"] for r in cur.fetchall()}
        cur.execute("SELECT account_id, head FROM ledger_heads")
        head_pointers = {r["account_id"]: r["head"] for r in cur.fetchall()}
    heads_by_digest = {}
    for h in head_rows:
        heads_by_digest.setdefault(h["digest_id"], []).append((h["account_id"], h["last_txn_id"], h["head"]))
    scope = set(accounts) if accounts is not None else None
    in_scope = (lambda a: True) if scope is None else (lambda a: a in scope)
    logged_heads = []
    for e in logged:
        try:
            logged_heads.append(parse_message(e["message"]))
        except (KeyError, ValueError):
            logged_heads.append(None)
    wanted = {(a, t) for hs in list(heads_by_digest.values()) + [h for h in logged_heads if h]
              for a, t, _ in hs if in_scope(a)}
    found, last, newest_hash = {}, {}, {}

    rows = 0
    with conn.cursor(pymysql.cursors.SSDictCursor) as cur:
        where = "" if scope is None else " WHERE account_id IN (%s)" % ",".join(str(int(a)) for a in scope)
        cur.execute("SELECT txn_id, account_id, txn_type, amount, balance_after, transfer_group, flagged, "
                    "UNIX_TIMESTAMP(created_at) AS ts, narration, prev_hash, row_hash "
                    "FROM transactions" + where + " ORDER BY account_id, txn_id")
        account, prev, running = None, None, Decimal("0")
        for r in cur:
            rows += 1
            if r["account_id"] != account:
                account, prev, running = r["account_id"], None, Decimal("0")
            if r["prev_hash"] != prev:
                report(account, f"txn {r['txn_id']} does not link to the row before it "
                                f"(a row was changed, removed or inserted out of order)")
            if r["row_hash"] != row_hash(r["prev_hash"], r):
                report(account, f"txn {r['txn_id']} was altered: its contents no longer match its hash")
            if r["balance_after"] != running + DIRECTION[r["txn_type"]] * r["amount"]:
                report(account, f"txn {r['txn_id']}: balance_after {r['balance_after']} does not follow from "
                                f"the previous balance {running} and this {r['txn_type']} of {r['amount']} "
                                f"(an amount or balance was edited, or an update was lost)")
            prev, running = r["row_hash"], r["balance_after"]
            last[account] = (r["txn_id"], r["balance_after"])
            newest_hash[account] = r["row_hash"]
            if (account, r["txn_id"]) in wanted:
                found[(account, r["txn_id"])] = r["row_hash"]

    for account, (txn_id, balance_after) in last.items():
        if balances.get(account) != balance_after:
            report(account, f"ledger ends at {balance_after} (txn {txn_id}) but the balance is "
                            f"{balances.get(account)}: rows are missing from the end, or the balance was edited")
    # the head pointer the trigger links the next transaction to must be the newest row
    for account in sorted(set(last) | set(head_pointers)):
        if not in_scope(account):
            continue
        newest = newest_hash.get(account)
        if account not in head_pointers:
            report(account, "has no row in ledger_heads, so new transactions are refused")
        elif head_pointers[account] != newest:
            report(account, f"ledger_heads points at {head_pointers[account] or 'nothing'} but the newest "
                            f"row hashes to {newest or 'nothing'}: the head pointer was edited, so the "
                            f"next transaction would branch off old history")

    pub_fingerprint = hashlib.sha256(raw_public(public_key)).hexdigest() if public_key else None
    for d in digests:
        heads = heads_by_digest.get(d["digest_id"], [])
        if scope is not None and not any(a in scope for a, _, _ in heads):
            continue
        message = digest_message(heads)
        if hashlib.sha256(message).hexdigest() != d["message_sha256"] or len(heads) != d["account_count"]:
            problems.append(f"digest {d['digest_id']}: its chain heads were edited after signing")
            continue
        if public_key is not None:
            if d["public_key_sha256"] != pub_fingerprint:
                problems.append(f"digest {d['digest_id']}: signed by a different key")
                continue
            try:
                public_key.verify(bytes.fromhex(d["signature"]), message)
            except (InvalidSignature, ValueError):
                problems.append(f"digest {d['digest_id']}: signature is not valid")
                continue
        for a, t, h in heads:
            if in_scope(a) and found.get((a, t)) != h:
                report(a, f"history up to txn {t} no longer matches signed digest {d['digest_id']} "
                          f"(the chain was rewritten)")

    # digests from the off-database log: they must verify on their own, still match the
    # ledger, and still be in the database (an attacker who rewrote history and then
    # deleted the stored digests is caught here)
    in_db = {d["message_sha256"] for d in digests}
    for e, heads in zip(logged, logged_heads):
        label = f"logged digest {e.get('digest_id', '?')}"
        if heads is None:
            problems.append(f"{label}: entry is malformed")
            continue
        if scope is not None and not any(a in scope for a, _, _ in heads):
            continue
        message = e["message"].encode("ascii")
        if public_key is not None:
            if e.get("public_key_sha256") != pub_fingerprint:
                problems.append(f"{label}: signed by a different key")
                continue
            try:
                public_key.verify(bytes.fromhex(e.get("signature", "")), message)
            except (InvalidSignature, ValueError):
                problems.append(f"{label}: signature is not valid")
                continue
        if hashlib.sha256(message).hexdigest() not in in_db:
            problems.append(f"{label}: missing from the database (digests were deleted or edited)")
        for a, t, h in heads:
            if in_scope(a) and found.get((a, t)) != h:
                report(a, f"history up to txn {t} no longer matches {label} (the chain was rewritten)")

    stats = {"rows": rows, "accounts": len(last), "digests": len(digests), "logged": len(logged),
             "signatures_checked": public_key is not None}
    return problems, stats


def load_private(path=PRIVATE_KEY):
    with open(path, "rb") as f:
        return serialization.load_pem_private_key(f.read(), password=None)


def load_public(path=PUBLIC_KEY):
    with open(path, "rb") as f:
        return serialization.load_pem_public_key(f.read())


def sign_digest(conn, private_key, accounts=None, log_path=None):
    """Sign the current chain head of every account (or of the given accounts), store
    the digest, and append it to the off-database log if there is one.
    Refuses if the ledger doesn't verify first."""
    problems, _ = check_ledger(conn, private_key.public_key(), accounts, load_digest_log(log_path))
    if problems:
        raise SystemExit("refusing to sign a ledger that does not verify:\n  " + "\n  ".join(problems))
    where = "" if accounts is None else " WHERE account_id IN (%s)" % ",".join(str(int(a)) for a in accounts)
    with conn.cursor(pymysql.cursors.Cursor) as cur:
        cur.execute("SELECT t.account_id, t.txn_id, t.row_hash FROM transactions t "
                    "JOIN (SELECT account_id, MAX(txn_id) AS m FROM transactions" + where + " GROUP BY account_id) x "
                    "  ON x.account_id = t.account_id AND x.m = t.txn_id")
        heads = [(a, t, h) for a, t, h in cur.fetchall()]
        message = digest_message(heads)
        signature = private_key.sign(message).hex()
        fingerprint = hashlib.sha256(raw_public(private_key.public_key())).hexdigest()
        conn.begin()
        cur.execute("INSERT INTO ledger_digests (account_count, message_sha256, signature, public_key_sha256) "
                    "VALUES (%s, %s, %s, %s)",
                    (len(heads), hashlib.sha256(message).hexdigest(), signature, fingerprint))
        digest_id = cur.lastrowid
        cur.executemany("INSERT INTO ledger_digest_heads (digest_id, account_id, last_txn_id, head) "
                        "VALUES (%s, %s, %s, %s)", [(digest_id, a, t, h) for a, t, h in heads])
        conn.commit()
    if log_path:
        entry = {"digest_id": digest_id,
                 "signed_at": datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds"),
                 "message": message.decode("ascii"), "signature": signature,
                 "public_key_sha256": fingerprint}
        with open(log_path, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry) + "\n")
    return digest_id, len(heads)


def keygen(out):
    priv_path, pub_path = out + ".pem", out + ".pub"
    if os.path.exists(priv_path):
        raise SystemExit(f"{priv_path} already exists; not overwriting it")
    os.makedirs(os.path.dirname(priv_path) or ".", exist_ok=True)
    key = Ed25519PrivateKey.generate()
    with open(priv_path, "wb") as f:
        f.write(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                  serialization.NoEncryption()))
    with open(pub_path, "wb") as f:
        f.write(key.public_key().public_bytes(serialization.Encoding.PEM,
                                              serialization.PublicFormat.SubjectPublicKeyInfo))
    return priv_path, pub_path


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    kg = sub.add_parser("keygen")
    kg.add_argument("--out", default="keys/ledger_ed25519", help="path prefix for .pem and .pub")
    sub.add_parser("sign")
    sub.add_parser("verify")
    args = ap.parse_args()

    if args.cmd == "keygen":
        priv, pub = keygen(args.out)
        print(f"wrote {priv} (private, keep it out of git) and {pub}")
        return
    conn = pymysql.connect(**CFG)
    try:
        if args.cmd == "sign":
            digest_id, n = sign_digest(conn, load_private(), log_path=DIGEST_LOG)
            print(f"signed digest {digest_id}: chain heads of {n} accounts"
                  + (f" (also appended to {DIGEST_LOG})" if DIGEST_LOG else ""))
        else:
            public = load_public() if os.path.exists(PUBLIC_KEY) else None
            problems, stats = check_ledger(conn, public, logged=load_digest_log(DIGEST_LOG))
            if public is None:
                print(f"note: {PUBLIC_KEY} not found, so digest signatures were not checked")
            if problems:
                print(f"LEDGER CHECK FAILED ({len(problems)} problem(s)):")
                for p in problems:
                    print("  " + p)
                sys.exit(1)
            print(f"OK: {stats['rows']:,} rows in {stats['accounts']:,} accounts verified; "
                  f"{stats['digests']} signed digest(s) checked"
                  + (f", {stats['logged']} from the off-database log" if DIGEST_LOG else ""))
    finally:
        conn.close()


if __name__ == "__main__":
    main()
