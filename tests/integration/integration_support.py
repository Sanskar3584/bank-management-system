"""Shared helpers for the integration tests (conftest.py turns them into fixtures).

Named so it can't clash with the E2E suite's modules when both run in one pytest call.
"""
import json
import os
import pathlib
import sys
import urllib.error
import urllib.request
import uuid
from dataclasses import dataclass
from decimal import Decimal

import pymysql
import pymysql.cursors

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2]))
import ledger_tools  # noqa: E402  (lives in the repository root)

BASE_URL = os.getenv("E2E_BASE_URL", "http://127.0.0.1:8000").rstrip("/")
PASSWORD = "it-Pass#1"  # every customer these tests create signs in with this

DB_CFG = dict(
    host=os.getenv("DB_HOST", "127.0.0.1"),
    port=int(os.getenv("DB_PORT", "3306")),
    user=os.getenv("DB_USER", "root"),
    password=os.getenv("DB_PASS", "rootpass"),
    database="bankdb",
    autocommit=True,
    cursorclass=pymysql.cursors.DictCursor,
)

CHAIN_COLUMNS = ("SELECT txn_id, account_id, txn_type, amount, balance_after, transfer_group, flagged, "
                 "UNIX_TIMESTAMP(created_at) AS ts, narration, prev_hash, row_hash FROM transactions ")


def connect(**overrides):
    return pymysql.connect(**{**DB_CFG, **overrides})


def call_api(method, path, token=None, body=None):
    """One API call; returns (status, parsed JSON body)."""
    request = urllib.request.Request(BASE_URL + "/api" + path, method=method,
                                     data=None if body is None else json.dumps(body).encode())
    request.add_header("Content-Type", "application/json")
    if token:
        request.add_header("Authorization", "Bearer " + token)
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return response.status, json.loads(response.read() or b"null")
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read() or b"null")


def sign_in(email, password=PASSWORD):
    return call_api("POST", "/login", body={"email": email, "password": password})


@dataclass
class Account:
    account_id: int
    customer_id: int
    email: str


class Bank:
    """Fresh, uniquely named customers and accounts for each test. Money only moves
    through the stored procedures, as it does in the app, and passwords are stored
    the way schema.sql stored them before the upgrade (unsalted SHA-256)."""

    def __init__(self, conn):
        self.conn = conn
        tag = uuid.uuid4().hex[:8]
        self.branch_id = self._insert(
            "INSERT INTO branches (ifsc_code, name, city) VALUES (%s, %s, 'Testville')",
            ("IT" + tag.upper(), f"Integration {tag}"))

    def _insert(self, sql, args):
        with self.conn.cursor() as cur:
            cur.execute(sql, args)
            return cur.lastrowid

    def _call(self, sql, args):
        with self.conn.cursor() as cur:
            cur.execute(sql, args)
            while cur.nextset():  # drain the result sets a procedure returns
                pass

    def all(self, sql, args=()):
        with self.conn.cursor() as cur:
            cur.execute(sql, args)
            return cur.fetchall()

    def open_account(self, opening_balance=0, password=PASSWORD):
        uid = uuid.uuid4()
        email = f"it.{uid.hex[:12]}@integration.test"
        customer_id = self._insert(
            "INSERT INTO customers (branch_id, full_name, email, phone, dob, kyc_status, password_hash) "
            "VALUES (%s, 'Integration Tester', %s, %s, '1999-01-01', 'VERIFIED', SHA2(%s, 256))",
            (self.branch_id, email, str(6_000_000_000 + uid.int % 999_999_999), password))
        account_id = self._insert(
            "INSERT INTO accounts (account_no, branch_id, account_type, balance, status) "
            "VALUES (%s, %s, 'SAVINGS', 0, 'ACTIVE')", (str(uid.int)[-12:].rjust(12, "1"), self.branch_id))
        self._insert("INSERT INTO account_holders (account_id, customer_id, role) VALUES (%s, %s, 'PRIMARY')",
                     (account_id, customer_id))
        if opening_balance:
            self.deposit(account_id, opening_balance, "Opening balance")
        return Account(account_id, customer_id, email)

    def deposit(self, account_id, amount, narration="deposit"):
        self._call("CALL deposit(%s, %s, %s)", (account_id, amount, narration))

    def withdraw(self, account_id, amount, narration="withdrawal"):
        self._call("CALL withdraw(%s, %s, %s, 'WITHDRAWAL')", (account_id, amount, narration))

    def transfer(self, src, dst, amount, narration="transfer"):
        self._call("CALL transfer_funds(%s, %s, %s, %s)", (src, dst, amount, narration))

    def rows(self, account_id):
        return self.all(CHAIN_COLUMNS + "WHERE account_id = %s ORDER BY txn_id", (account_id,))


class Attacker:
    """Someone with direct write access to MySQL: a DBA, or anyone holding an admin
    password. They can lift the append-only triggers and edit any table; the tests
    check that ledger_tools.py notices.

    Everything happens in one transaction on the attacker's own connection, and
    check() runs the verifier on that connection, so it sees the edits. The fixture
    rolls the transaction back and restores the triggers afterwards."""

    def __init__(self, conn, public_key):
        self.conn = conn
        self.public_key = public_key

    def sql(self, statement, args=()):
        with self.conn.cursor() as cur:
            cur.execute(statement, args)
            return cur.fetchall()

    def check(self, accounts, logged=()):
        problems, _ = ledger_tools.check_ledger(self.conn, self.public_key, accounts, logged)
        return problems

    def rewrite(self, account_id, txn_id, fix_balances=True, **changes):
        """Edit one row, then make everything after it consistent again the way a
        careful insider would: every later balance and hash, the account balance and
        the chain head pointer. Returns the new chain head. With fix_balances=False
        only the hashes are redone, as a less careful insider would."""
        prev, running = None, Decimal("0")
        for r in self.sql(CHAIN_COLUMNS + "WHERE account_id = %s ORDER BY txn_id", (account_id,)):
            if r["txn_id"] == txn_id:
                r.update(changes)
            running += ledger_tools.DIRECTION[r["txn_type"]] * r["amount"]
            if fix_balances:
                r["balance_after"] = running
            r["prev_hash"] = prev
            r["row_hash"] = ledger_tools.row_hash(prev, r)
            self.sql("UPDATE transactions SET amount = %s, balance_after = %s, flagged = %s, narration = %s, "
                     "prev_hash = %s, row_hash = %s WHERE txn_id = %s",
                     (r["amount"], r["balance_after"], r["flagged"], r["narration"],
                      r["prev_hash"], r["row_hash"], r["txn_id"]))
            prev = r["row_hash"]
        if fix_balances:
            self.sql("UPDATE accounts SET balance = %s WHERE account_id = %s", (running, account_id))
        self.sql("UPDATE ledger_heads SET head = %s WHERE account_id = %s", (prev, account_id))
        return prev
