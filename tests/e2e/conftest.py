"""Fixtures for the Selenium end-to-end suite.

The suite drives the real single-page UI in Chrome against the running API and
a MySQL database loaded from schema.sql, and checks every UI action against
MySQL itself.

Environment variables (all optional):
  E2E_BASE_URL      app URL (default http://127.0.0.1:8000)
  E2E_HEADLESS      0 to watch the browser (default 1)
  E2E_CHROMEDRIVER  path to a chromedriver; by default Selenium Manager finds one
  E2E_CHROME_ARGS   extra Chrome flags, shell-quoted (for example on a restricted network)
  DB_HOST, DB_PORT, DB_USER, DB_PASS   the same variables the API reads
"""
import os
import pathlib
import shlex
import uuid
from dataclasses import dataclass
from decimal import Decimal

import pymysql
import pytest
from selenium import webdriver
from selenium.webdriver.chrome.service import Service

from pages import AppShell, LoginPage
from settings import BASE_URL, DB_CFG, PASSWORD

ARTIFACTS = pathlib.Path(__file__).parent / "artifacts"


@dataclass
class Customer:
    customer_id: int
    full_name: str
    email: str
    account_id: int
    account_no: str
    branch_id: int


class Bank:
    """Creates fresh, uniquely named test data, so tests never share state.

    The ledger is append-only (triggers block UPDATE and DELETE on transactions),
    so tests only ever add data. Accounts are seeded the way seed.py does it:
    the balance plus a matching opening DEPOSIT, so the ledger adds up.
    """

    def __init__(self, conn):
        self.conn = conn
        self.tag = uuid.uuid4().hex[:8]

    def _one(self, sql, args=()):
        with self.conn.cursor() as cur:
            cur.execute(sql, args)
            return cur.fetchone()

    def _all(self, sql, args=()):
        with self.conn.cursor() as cur:
            cur.execute(sql, args)
            return cur.fetchall()

    def _insert(self, sql, args):
        with self.conn.cursor() as cur:
            cur.execute(sql, args)
            return cur.lastrowid

    def branch(self):
        name = f"E2E Branch {self.tag}"
        branch_id = self._insert(
            "INSERT INTO branches (ifsc_code, name, city) VALUES (%s, %s, 'Testville')",
            ("E2E" + self.tag.upper(), name))
        return branch_id, name

    def customer(self, branch_id, first_name, balance, status="ACTIVE"):
        uid = uuid.uuid4()
        email = f"{first_name.lower()}.{uid.hex[:10]}@e2e.test"
        phone = str(7_000_000_000 + uid.int % 999_999_999)
        full_name = f"{first_name} Tester"
        customer_id = self._insert(
            "INSERT INTO customers (branch_id, full_name, email, phone, dob, kyc_status, password_hash) "
            "VALUES (%s, %s, %s, %s, '1999-01-01', 'VERIFIED', SHA2(%s, 256))",
            (branch_id, full_name, email, phone, PASSWORD))
        account_no = str(uid.int)[-12:].rjust(12, "1")
        account_id = self._insert(
            "INSERT INTO accounts (account_no, branch_id, account_type, balance, status) "
            "VALUES (%s, %s, 'SAVINGS', %s, %s)",
            (account_no, branch_id, balance, status))
        self._insert("INSERT INTO account_holders (account_id, customer_id, role) "
                     "VALUES (%s, %s, 'PRIMARY')", (account_id, customer_id))
        if Decimal(str(balance)) > 0:
            self._insert(
                "INSERT INTO transactions (account_id, txn_type, amount, balance_after, narration) "
                "VALUES (%s, 'DEPOSIT', %s, %s, 'Opening balance')",
                (account_id, balance, balance))
        return Customer(customer_id, full_name, email, account_id, account_no, branch_id)

    def balance(self, account_id):
        return self._one("SELECT balance FROM accounts WHERE account_id = %s", (account_id,))["balance"]

    def ledger(self, account_id):
        return self._all(
            "SELECT txn_id, txn_type, amount, balance_after, transfer_group, narration, flagged "
            "FROM transactions WHERE account_id = %s ORDER BY txn_id", (account_id,))

    def branch_summary(self, branch_id):
        return self._one("SELECT * FROM v_branch_summary WHERE branch_id = %s", (branch_id,))


@pytest.fixture(scope="session")
def db():
    conn = pymysql.connect(**DB_CFG)
    yield conn
    conn.close()


@pytest.fixture
def bank(db):
    return Bank(db)


@pytest.fixture
def driver(request):
    opts = webdriver.ChromeOptions()
    if os.getenv("E2E_HEADLESS", "1") != "0":
        opts.add_argument("--headless=new")
    for arg in ("--no-sandbox", "--disable-dev-shm-usage", "--window-size=1280,900"):
        opts.add_argument(arg)
    for arg in shlex.split(os.getenv("E2E_CHROME_ARGS", "")):
        opts.add_argument(arg)
    path = os.getenv("E2E_CHROMEDRIVER")
    drv = webdriver.Chrome(service=Service(path) if path else Service(), options=opts)
    yield drv
    report = getattr(request.node, "rep_call", None)
    if report is not None and report.failed:
        ARTIFACTS.mkdir(exist_ok=True)
        drv.save_screenshot(str(ARTIFACTS / f"{request.node.name}.png"))
        (ARTIFACTS / f"{request.node.name}.html").write_text(drv.page_source, encoding="utf-8")
    drv.quit()


@pytest.fixture
def sign_in(driver):
    """Sign a customer in through the login form and return the app shell."""
    def _sign_in(customer):
        LoginPage(driver, BASE_URL).open().sign_in(customer.email, PASSWORD)
        app = AppShell(driver, BASE_URL)
        assert app.signed_in_as() == customer.full_name
        return app
    return _sign_in


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(item, call):
    outcome = yield
    rep = outcome.get_result()
    setattr(item, "rep_" + rep.when, rep)
