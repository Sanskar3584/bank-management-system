"""Money movement through the Transfer form, checked against MySQL."""
from decimal import Decimal

import pytest


def test_transfer_moves_money_and_writes_both_ledger_rows(bank, sign_in):
    branch_id, _ = bank.branch()
    alice = bank.customer(branch_id, "Alice", 10000)
    bob = bank.customer(branch_id, "Bob", 5000)
    page = sign_in(alice).transfer()

    ok, message = page.send(bob.account_id, "1500", note="rent share")

    assert ok, message
    assert message.startswith("Transferred ₹1,500.00")
    assert bank.balance(alice.account_id) == Decimal("8500.00")
    assert bank.balance(bob.account_id) == Decimal("6500.00")
    out, into = bank.ledger(alice.account_id)[-1], bank.ledger(bob.account_id)[-1]
    assert (out["txn_type"], out["amount"], out["balance_after"], out["narration"]) == (
        "TRANSFER_OUT", Decimal("1500.00"), Decimal("8500.00"), "rent share")
    assert (into["txn_type"], into["amount"], into["balance_after"], into["narration"]) == (
        "TRANSFER_IN", Decimal("1500.00"), Decimal("6500.00"), "rent share")
    assert out["transfer_group"] == into["transfer_group"]  # one atomic transfer
    page.wait().until(lambda d: page.from_balance(alice.account_id) == Decimal("8500.00"))


# case -> (setup, error the UI must show)
REJECTED = {
    "insufficient funds": (dict(alice=1000, amount="5000"), "Insufficient funds"),
    "unknown account": (dict(to="unknown"), "Account not found"),
    "frozen account": (dict(bob_status="FROZEN"), "Both accounts must be ACTIVE"),
    "same account": (dict(to="self"), "Cannot transfer to the same account"),
}


@pytest.mark.parametrize("case", list(REJECTED))
def test_rejected_transfer_shows_the_reason_and_changes_nothing(bank, sign_in, case):
    setup, expected = REJECTED[case]
    branch_id, _ = bank.branch()
    alice = bank.customer(branch_id, "Alice", setup.get("alice", 10000))
    bob = bank.customer(branch_id, "Bob", 5000, status=setup.get("bob_status", "ACTIVE"))
    to = {"unknown": 987654321098, "self": alice.account_id}.get(setup.get("to"), bob.account_id)
    before = {a: (bank.balance(a), len(bank.ledger(a))) for a in (alice.account_id, bob.account_id)}

    ok, message = sign_in(alice).transfer().send(to, setup.get("amount", "100"))

    assert not ok
    assert message == expected
    assert {a: (bank.balance(a), len(bank.ledger(a))) for a in before} == before


@pytest.mark.parametrize("amount, flagged", [("50000", 0), ("50000.01", 1)],
                         ids=["50000.00 is not flagged", "50000.01 is flagged"])
def test_transfers_over_50000_are_flagged_and_branch_summary_matches_mysql(bank, sign_in, amount, flagged):
    branch_id, branch_name = bank.branch()
    alice = bank.customer(branch_id, "Alice", 120000)
    bob = bank.customer(branch_id, "Bob", 5000)
    app = sign_in(alice)
    flagged_before = bank.branch_summary(branch_id)["flagged_count"]

    ok, message = app.transfer().send(bob.account_id, amount)

    assert ok, message
    out, into = bank.ledger(alice.account_id)[-1], bank.ledger(bob.account_id)[-1]
    assert (out["flagged"], into["flagged"]) == (flagged, flagged)
    summary = bank.branch_summary(branch_id)
    assert summary["flagged_count"] == flagged_before + 2 * flagged
    assert app.admin().branch(branch_name) == {
        "total_in": summary["total_in"], "total_out": summary["total_out"],
        "flagged": int(summary["flagged_count"])}
