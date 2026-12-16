"""The statement view, and the server-side checks that stop one customer reaching another's money."""
from decimal import Decimal


def test_statement_shows_the_ledger_exactly_as_mysql_recorded_it(bank, sign_in):
    branch_id, _ = bank.branch()
    alice = bank.customer(branch_id, "Alice", 10000)
    bob = bank.customer(branch_id, "Bob", 5000)
    app = sign_in(alice)
    ok, message = app.transfer().send(bob.account_id, "2345.67", note="e2e statement check")
    assert ok, message

    shown = app.statement().rows(at_least=2)

    recorded = bank.ledger(alice.account_id)
    assert [(r["txn_id"], r["type"], r["amount"], r["balance_after"]) for r in shown] == [
        (t["txn_id"], t["txn_type"], t["amount"], t["balance_after"]) for t in recorded]
    assert shown[-1]["narration"] == "e2e statement check"
    assert shown[-1]["balance_after"] == Decimal("7654.33")


def test_cannot_read_another_customers_statement(bank, sign_in):
    branch_id, _ = bank.branch()
    alice = bank.customer(branch_id, "Alice", 10000)
    bob = bank.customer(branch_id, "Bob", 5000)
    app = sign_in(alice)

    response = app.api("GET", f"/accounts/{bob.account_id}/statement")

    assert response == {"status": 403, "body": {"detail": "Not your account"}}


def test_cannot_move_money_out_of_another_customers_account(bank, sign_in):
    branch_id, _ = bank.branch()
    alice = bank.customer(branch_id, "Alice", 10000)
    bob = bank.customer(branch_id, "Bob", 5000)
    app = sign_in(alice)
    before = (bank.balance(alice.account_id), bank.balance(bob.account_id), len(bank.ledger(bob.account_id)))

    response = app.api("POST", "/transfer", {"from_acc": bob.account_id, "to_acc": alice.account_id,
                                             "amount": 500, "narration": "not mine"})

    assert response == {"status": 403, "body": {"detail": "Not your account"}}
    assert (bank.balance(alice.account_id), bank.balance(bob.account_id),
            len(bank.ledger(bob.account_id))) == before


def test_tampered_token_is_rejected(driver, bank, sign_in):
    branch_id, _ = bank.branch()
    alice = bank.customer(branch_id, "Alice", 10000)
    app = sign_in(alice)

    driver.execute_script("sessionStorage.setItem('token', sessionStorage.getItem('token') + 'x')")

    assert app.api("GET", "/accounts") == {"status": 401, "body": {"detail": "Invalid or expired token"}}
