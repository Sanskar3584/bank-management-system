"""Signing in, what a signed-in customer sees, and signing out."""
from pages import LoginPage
from settings import BASE_URL


def test_wrong_password_is_rejected(driver, bank):
    branch_id, _ = bank.branch()
    alice = bank.customer(branch_id, "Alice", 10000)

    login = LoginPage(driver, BASE_URL).open()
    login.sign_in(alice.email, "not-the-password")

    assert login.error() == "Wrong email or password"
    assert login.is_shown()
    assert driver.execute_script("return sessionStorage.getItem('token')") is None


def test_dashboard_shows_only_the_customers_accounts_with_mysql_balances(bank, sign_in):
    branch_id, _ = bank.branch()
    alice = bank.customer(branch_id, "Alice", "25000.50")
    bank.customer(branch_id, "Bob", 5000)  # another customer's account must not appear

    dashboard = sign_in(alice).dashboard()

    rows = dashboard.accounts()
    assert [(r["id"], r["number"], r["type"], r["status"], r["balance"]) for r in rows] == [
        (alice.account_id, alice.account_no, "SAVINGS", "ACTIVE", bank.balance(alice.account_id))]
    assert dashboard.total_deposits() == bank.balance(alice.account_id)


def test_sign_out_ends_the_session(driver, bank, sign_in):
    branch_id, _ = bank.branch()
    alice = bank.customer(branch_id, "Alice", 10000)
    app = sign_in(alice)

    app.sign_out()

    login = LoginPage(driver, BASE_URL)
    login.visible(LoginPage.EMAIL)
    assert driver.execute_script("return sessionStorage.getItem('token')") is None
    driver.refresh()
    login.visible(LoginPage.EMAIL)  # still signed out after a reload
    assert login.api("GET", "/accounts") == {"status": 401, "body": {"detail": "Missing token"}}
