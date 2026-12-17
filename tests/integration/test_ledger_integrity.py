"""The tamper-evident ledger: hash chains, chain head pointers and signed digests.

Each attack is made the way an insider with database admin rights would make it:
lift the append-only triggers and edit the tables directly. ledger_tools.py has
to name the account and the row that was touched.
"""
import hashlib
import random
import threading
from decimal import Decimal

import pymysql
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from integration_support import connect, ledger_tools


def busy_accounts(bank):
    """Two accounts with every kind of entry: transfers both ways, a deposit big enough
    to be flagged for review, a withdrawal, and narrations with non-ASCII characters
    and the '|' that separates fields in the hash input."""
    alice = bank.open_account(10_000)
    bob = bank.open_account(5_000)
    bank.transfer(alice.account_id, bob.account_id, "1500.00", "Rent – March")
    bank.deposit(alice.account_id, "60000.00", "Bonus")  # over 50,000: flagged by trg_flag_large_txn
    bank.withdraw(bob.account_id, "700.00", "ATM")
    bank.transfer(bob.account_id, alice.account_id, "250.00", "Café ₹ split | dinner")
    bank.deposit(alice.account_id, "99.99", "Refund")
    return alice, bob


def scope(*accounts):
    return [a.account_id for a in accounts]


def test_untouched_ledger_verifies_and_python_agrees_with_mysql(bank):
    alice, bob = busy_accounts(bank)
    rows = bank.rows(alice.account_id)
    assert [r["txn_type"] for r in rows] == ["DEPOSIT", "TRANSFER_OUT", "DEPOSIT", "TRANSFER_IN", "DEPOSIT"]
    assert rows[2]["flagged"] == 1

    prev = None
    for r in rows:  # the trigger's SHA2() in MySQL and row_hash() in Python agree byte for byte
        assert r["prev_hash"] == prev
        assert r["row_hash"] == ledger_tools.row_hash(prev, r)
        prev = r["row_hash"]

    problems, stats = ledger_tools.check_ledger(bank.conn, None, scope(alice, bob))
    assert problems == []
    assert stats["rows"] == 9


@pytest.mark.parametrize("change", [
    "amount = amount + 1",
    "narration = 'Bonus (approved)'",
    "flagged = 0",                                  # hide a large deposit from review
    "created_at = created_at - INTERVAL 30 DAY",    # backdate it
], ids=["amount", "narration", "fraud flag", "timestamp"])
def test_editing_any_field_of_a_row_is_detected(bank, attacker, change):
    alice, bob = busy_accounts(bank)
    target = bank.rows(alice.account_id)[2]["txn_id"]

    attacker.sql(f"UPDATE transactions SET {change} WHERE txn_id = %s", (target,))

    assert attacker.check(scope(alice, bob)) == [
        f"account {alice.account_id}: txn {target} was altered: its contents no longer match its hash"]


def test_deleting_a_row_from_the_middle_is_detected(bank, attacker):
    alice, bob = busy_accounts(bank)
    rows = bank.rows(alice.account_id)

    attacker.sql("DELETE FROM transactions WHERE txn_id = %s", (rows[2]["txn_id"],))

    assert attacker.check(scope(alice, bob)) == [
        f"account {alice.account_id}: txn {rows[3]['txn_id']} does not link to the row before it "
        f"(a row was changed, removed or inserted out of order)"]


def test_deleting_the_newest_row_is_detected(bank, attacker):
    alice, bob = busy_accounts(bank)
    rows = bank.rows(alice.account_id)

    attacker.sql("DELETE FROM transactions WHERE txn_id = %s", (rows[-1]["txn_id"],))

    assert attacker.check(scope(alice, bob)) == [
        f"account {alice.account_id}: ledger ends at {rows[-2]['balance_after']} (txn {rows[-2]['txn_id']}) "
        f"but the balance is {rows[-1]['balance_after']}: rows are missing from the end, or the balance was edited"]


def test_editing_a_balance_is_detected(bank, attacker):
    alice, bob = busy_accounts(bank)
    rows = bank.rows(alice.account_id)

    attacker.sql("UPDATE accounts SET balance = balance + 5000 WHERE account_id = %s", (alice.account_id,))

    assert attacker.check(scope(alice, bob)) == [
        f"account {alice.account_id}: ledger ends at {rows[-1]['balance_after']} (txn {rows[-1]['txn_id']}) "
        f"but the balance is {rows[-1]['balance_after'] + 5000}: rows are missing from the end, "
        f"or the balance was edited"]


def test_moving_the_chain_head_pointer_is_detected(bank, attacker):
    alice, bob = busy_accounts(bank)
    rows = bank.rows(alice.account_id)

    attacker.sql("UPDATE ledger_heads SET head = %s WHERE account_id = %s", (rows[2]["row_hash"], alice.account_id))

    assert attacker.check(scope(alice, bob)) == [
        f"account {alice.account_id}: ledger_heads points at {rows[2]['row_hash']} but the newest row hashes to "
        f"{rows[-1]['row_hash']}: the head pointer was edited, so the next transaction would branch off old history"]


def test_rehashing_the_chain_without_fixing_the_balances_is_detected(bank, attacker):
    alice, bob = busy_accounts(bank)
    rows = bank.rows(alice.account_id)

    attacker.rewrite(alice.account_id, rows[2]["txn_id"], fix_balances=False, amount=Decimal("45000.00"))

    assert attacker.check(scope(alice, bob)) == [
        f"account {alice.account_id}: txn {rows[2]['txn_id']}: balance_after {rows[2]['balance_after']} does not "
        f"follow from the previous balance {rows[1]['balance_after']} and this DEPOSIT of 45000.00 "
        f"(an amount or balance was edited, or an update was lost)"]


def test_a_consistent_rewrite_is_caught_only_by_the_signed_digest(bank, signer, attacker):
    alice, bob = busy_accounts(bank)
    digest = signer(scope(alice, bob))
    rows = bank.rows(alice.account_id)

    # shrink the flagged 60,000 deposit below the review threshold, clear the flag, and
    # recompute every later balance, every later hash, the balance and the head pointer
    attacker.rewrite(alice.account_id, rows[2]["txn_id"], amount=Decimal("45000.00"), flagged=0)

    # links, hashes, running balances, the final balance and the head pointer all check
    # out; only the signed chain head gives it away
    assert attacker.check(scope(alice, bob)) == [
        f"account {alice.account_id}: history up to txn {rows[-1]['txn_id']} no longer matches "
        f"signed digest {digest} (the chain was rewritten)"]


def test_editing_the_stored_digest_to_match_is_detected(bank, signer, attacker):
    alice, bob = busy_accounts(bank)
    digest = signer(scope(alice, bob))
    rows = bank.rows(alice.account_id)

    new_head = attacker.rewrite(alice.account_id, rows[2]["txn_id"], amount=Decimal("45000.00"), flagged=0)
    attacker.sql("UPDATE ledger_digest_heads SET head = %s WHERE digest_id = %s AND account_id = %s",
                 (new_head, digest, alice.account_id))

    assert attacker.check(scope(alice, bob)) == [f"digest {digest}: its chain heads were edited after signing"]


@pytest.mark.parametrize("claimed_key, expected", [
    ("theirs", "signed by a different key"),
    ("the bank's", "signature is not valid"),
])
def test_re_signing_the_digest_is_detected(bank, signer, attacker, ledger_key, claimed_key, expected):
    alice, bob = busy_accounts(bank)
    digest = signer(scope(alice, bob))
    rows = bank.rows(alice.account_id)

    new_head = attacker.rewrite(alice.account_id, rows[2]["txn_id"], amount=Decimal("45000.00"), flagged=0)
    heads = [(h["account_id"], h["last_txn_id"], new_head if h["account_id"] == alice.account_id else h["head"])
             for h in attacker.sql("SELECT account_id, last_txn_id, head FROM ledger_digest_heads "
                                   "WHERE digest_id = %s", (digest,))]
    message = ledger_tools.digest_message(heads)
    their_key = Ed25519PrivateKey.generate()  # they don't have the bank's private key
    fingerprint_of = their_key if claimed_key == "theirs" else ledger_key
    attacker.sql("UPDATE ledger_digest_heads SET head = %s WHERE digest_id = %s AND account_id = %s",
                 (new_head, digest, alice.account_id))
    attacker.sql("UPDATE ledger_digests SET message_sha256 = %s, signature = %s, public_key_sha256 = %s "
                 "WHERE digest_id = %s",
                 (hashlib.sha256(message).hexdigest(), their_key.sign(message).hex(),
                  hashlib.sha256(ledger_tools.raw_public(fingerprint_of.public_key())).hexdigest(), digest))

    assert attacker.check(scope(alice, bob)) == [f"digest {digest}: {expected}"]


def test_deleting_the_digests_is_caught_by_the_off_database_log(bank, signer, attacker, tmp_path):
    alice, bob = busy_accounts(bank)
    log = str(tmp_path / "ledger_digests.jsonl")
    digest = signer(scope(alice, bob), log_path=log)
    rows = bank.rows(alice.account_id)

    attacker.rewrite(alice.account_id, rows[2]["txn_id"], amount=Decimal("45000.00"), flagged=0)
    attacker.sql("DELETE FROM ledger_digest_heads WHERE digest_id = %s", (digest,))
    attacker.sql("DELETE FROM ledger_digests WHERE digest_id = %s", (digest,))

    assert attacker.check(scope(alice, bob)) == []  # with the digests gone, the database alone can't tell
    assert attacker.check(scope(alice, bob), logged=ledger_tools.load_digest_log(log)) == [
        f"logged digest {digest}: missing from the database (digests were deleted or edited)",
        f"account {alice.account_id}: history up to txn {rows[-1]['txn_id']} no longer matches "
        f"logged digest {digest} (the chain was rewritten)"]


def test_signing_refuses_a_ledger_that_does_not_verify(bank, attacker, ledger_key):
    alice, bob = busy_accounts(bank)
    target = bank.rows(alice.account_id)[2]["txn_id"]
    attacker.sql("UPDATE transactions SET amount = amount - 1 WHERE txn_id = %s", (target,))

    with pytest.raises(SystemExit, match="refusing to sign a ledger that does not verify"):
        ledger_tools.sign_digest(attacker.conn, ledger_key, scope(alice, bob))


def test_concurrent_transfers_keep_every_chain_intact(bank):
    accounts = [bank.open_account(100_000).account_id for _ in range(4)]
    errors = []

    def worker(seed):
        rnd = random.Random(seed)
        conn = connect()
        try:
            for _ in range(25):
                src, dst = rnd.sample(accounts, 2)
                for _attempt in range(5):
                    try:
                        with conn.cursor() as cur:
                            cur.execute("CALL transfer_funds(%s, %s, %s, 'concurrent')",
                                        (src, dst, f"{rnd.uniform(1, 500):.2f}"))
                        break
                    except pymysql.MySQLError as e:
                        if e.args[0] not in (1213, 1205):  # deadlock / lock wait timeout: retry
                            raise
                else:
                    raise AssertionError("a transfer failed five times in a row")
        except Exception as e:  # noqa: BLE001  (reported by the assertion below)
            errors.append(e)
        finally:
            conn.close()

    threads = [threading.Thread(target=worker, args=(seed,)) for seed in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert errors == []
    problems, stats = ledger_tools.check_ledger(bank.conn, None, accounts)
    assert problems == []
    assert stats["rows"] == 4 + 8 * 25 * 2


@pytest.fixture
def scratch_account(db, bank):
    """An account whose rows are removed after the test (the next test leaves it
    with junk balances on purpose)."""
    account = bank.open_account()
    yield account
    with db.cursor() as cur:
        cur.execute("SHOW CREATE TRIGGER trg_block_ledger_delete")
        restore = cur.fetchone()["SQL Original Statement"]
        cur.execute("DROP TRIGGER trg_block_ledger_delete")
        try:
            cur.execute("DELETE FROM transactions WHERE account_id = %s", (account.account_id,))
            cur.execute("UPDATE ledger_heads SET head = NULL WHERE account_id = %s", (account.account_id,))
        finally:
            cur.execute(restore)


@pytest.mark.parametrize("isolation", ["READ COMMITTED", "REPEATABLE READ"])
def test_writers_that_skip_the_procedures_still_cannot_fork_a_chain(bank, scratch_account, isolation):
    """Eight writers insert straight into one account's ledger with no account lock.
    The chain trigger's lock on the account's ledger_heads row makes them queue, so
    every row links to exactly the one before it."""
    def writer():
        conn = connect()
        with conn.cursor() as cur:
            cur.execute(f"SET SESSION TRANSACTION ISOLATION LEVEL {isolation}")
            for _ in range(30):
                cur.execute("INSERT INTO transactions (account_id, txn_type, amount, balance_after, narration) "
                            "VALUES (%s, 'DEPOSIT', 1, 1, 'writer without a lock')", (scratch_account.account_id,))
        conn.close()

    threads = [threading.Thread(target=writer) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    rows = bank.rows(scratch_account.account_id)
    assert len(rows) == 8 * 30
    prev = None
    for r in rows:
        assert r["prev_hash"] == prev, f"txn {r['txn_id']} forked the chain"
        prev = r["row_hash"]
