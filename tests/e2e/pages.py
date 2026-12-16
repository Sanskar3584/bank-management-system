"""Page objects for the single-page UI in api/static/index.html.

Locators use what the page already exposes (placeholders, button text, table
structure), so the UI needs no test-only attributes.
"""
from decimal import Decimal

from selenium.webdriver.common.by import By
from selenium.webdriver.support import expected_conditions as EC
from selenium.webdriver.support.ui import Select, WebDriverWait

TIMEOUT = 15

# Calls the API from the signed-in browser session, the way the page itself does.
JS_FETCH = """
const [method, path, body, done] = arguments;
const token = sessionStorage.getItem('token');
const headers = {'Content-Type': 'application/json'};
if (token) headers['Authorization'] = 'Bearer ' + token;
fetch('/api' + path, {method, headers, body: body == null ? undefined : JSON.stringify(body)})
  .then(async r => done({status: r.status, body: await r.json().catch(() => null)}))
  .catch(e => done({status: 0, body: String(e)}));
"""


def money(text):
    """'₹1,00,000.00' -> Decimal('100000.00')."""
    return Decimal(text.replace("₹", "").replace(",", "").strip())


class Page:
    def __init__(self, driver, base_url):
        self.d = driver
        self.base = base_url

    def wait(self, timeout=TIMEOUT):
        return WebDriverWait(self.d, timeout)

    def visible(self, locator):
        return self.wait().until(EC.visibility_of_element_located(locator))

    def api(self, method, path, body=None):
        return self.d.execute_async_script(JS_FETCH, method, path, body)


class LoginPage(Page):
    EMAIL = (By.CSS_SELECTOR, "input[placeholder='email']")
    PASSWORD = (By.CSS_SELECTOR, "input[type='password']")
    SUBMIT = (By.XPATH, "//button[normalize-space()='Sign in']")
    ERROR = (By.CSS_SELECTOR, ".msg.bad")

    def open(self):
        self.d.get(self.base + "/")
        self.visible(self.EMAIL)
        return self

    def sign_in(self, email, password):
        self.visible(self.EMAIL).send_keys(email)
        self.d.find_element(*self.PASSWORD).send_keys(password)
        self.d.find_element(*self.SUBMIT).click()

    def error(self):
        return self.visible(self.ERROR).text

    def is_shown(self):
        return len(self.d.find_elements(*self.EMAIL)) == 1


class AppShell(Page):
    SIGNED_IN = (By.XPATH, "//span[starts-with(normalize-space(), 'signed in as')]")
    SIGN_OUT = (By.XPATH, "//button[normalize-space()='Sign out']")

    def signed_in_as(self):
        return self.visible(self.SIGNED_IN).text.replace("signed in as", "", 1).strip()

    def open_tab(self, name):
        self.visible((By.XPATH, f"//nav/button[normalize-space()='{name}']")).click()
        self.wait().until(EC.presence_of_element_located(
            (By.XPATH, f"//nav/button[normalize-space()='{name}' and contains(@class, 'on')]")))

    def sign_out(self):
        self.visible(self.SIGN_OUT).click()

    def dashboard(self):
        self.open_tab("Dashboard")
        return DashboardPage(self.d, self.base)

    def transfer(self):
        self.open_tab("Transfer")
        return TransferPage(self.d, self.base)

    def statement(self):
        self.open_tab("Statement")
        return StatementPage(self.d, self.base)

    def admin(self):
        self.open_tab("Admin")
        return AdminPage(self.d, self.base)


class DashboardPage(Page):
    ROWS = (By.CSS_SELECTOR, "table tbody tr")
    TOTAL_DEPOSITS = (By.CSS_SELECTOR, ".big.ok")

    def accounts(self):
        self.wait().until(lambda d: d.find_elements(*self.ROWS))
        rows = []
        for tr in self.d.find_elements(*self.ROWS):
            c = [td.text for td in tr.find_elements(By.TAG_NAME, "td")]
            rows.append({"id": int(c[0]), "number": c[1], "type": c[2], "role": c[3],
                         "status": c[4], "balance": money(c[5])})
        return rows

    def total_deposits(self):
        self.wait().until(lambda d: d.find_element(*self.TOTAL_DEPOSITS).text not in ("", "…"))
        return money(self.d.find_element(*self.TOTAL_DEPOSITS).text)


class TransferPage(Page):
    FROM = (By.CSS_SELECTOR, "form select")
    FROM_OPTIONS = (By.CSS_SELECTOR, "form select option")
    TO = (By.CSS_SELECTOR, "input[placeholder='e.g. 2']")
    AMOUNT = (By.CSS_SELECTOR, "input[type='number']")
    NOTE = (By.CSS_SELECTOR, "input[placeholder='optional']")
    SEND = (By.XPATH, "//button[starts-with(normalize-space(), 'Send via')]")
    MESSAGE = (By.CSS_SELECTOR, "form .msg")

    def from_balance(self, account_id):
        """Balance shown for an account in the From list ('#7 · 1234… · ₹8,500.00')."""
        opt = self.wait().until(EC.presence_of_element_located(
            (By.CSS_SELECTOR, f"form select option[value='{account_id}']")))
        return money(opt.text.split("·")[-1])

    def send(self, to_account, amount, note="", from_account=None):
        """Fill the form and submit. Returns (succeeded, message text)."""
        self.wait().until(lambda d: d.find_elements(*self.FROM_OPTIONS))
        if from_account is not None:
            Select(self.d.find_element(*self.FROM)).select_by_value(str(from_account))
        self.d.find_element(*self.TO).send_keys(str(to_account))
        self.d.find_element(*self.AMOUNT).send_keys(str(amount))
        if note:
            self.d.find_element(*self.NOTE).send_keys(note)
        self.d.find_element(*self.SEND).click()
        msg = self.visible(self.MESSAGE)
        return "ok" in msg.get_attribute("class").split(), msg.text


class StatementPage(Page):
    ROWS = (By.CSS_SELECTOR, "table tbody tr")

    def rows(self, at_least=1):
        self.wait().until(lambda d: len(d.find_elements(*self.ROWS)) >= at_least)
        out = []
        for tr in self.d.find_elements(*self.ROWS):
            c = [td.text for td in tr.find_elements(By.TAG_NAME, "td")]
            out.append({"txn_id": int(c[0]), "type": c[1], "amount": money(c[2]),
                         "balance_after": money(c[3]), "narration": c[4]})
        return out


class AdminPage(Page):
    ROWS = (By.CSS_SELECTOR, "table tbody tr")

    def branch(self, name):
        """The Branch summary row for one branch, read from the page."""
        self.wait().until(lambda d: d.find_elements(*self.ROWS))
        for tr in self.d.find_elements(*self.ROWS):
            c = [td.text for td in tr.find_elements(By.TAG_NAME, "td")]
            if c[0] == name:
                return {"total_in": money(c[1]), "total_out": money(c[2]), "flagged": int(c[3])}
        raise AssertionError(f"branch {name!r} not in the summary")
