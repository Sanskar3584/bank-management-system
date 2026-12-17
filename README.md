# Bank Management System

[![Tests](https://github.com/Sanskar3584/bank-management-system/actions/workflows/e2e.yml/badge.svg)](https://github.com/Sanskar3584/bank-management-system/actions/workflows/e2e.yml)

A transactional core-banking database in MySQL 8, built so that money can't move without a trace.

All the money logic lives in the database. Stored procedures move money, triggers enforce the rules, and a thin FastAPI layer only signs users in and calls the procedures. An optional security upgrade (`security.sql` and `ledger_tools.py`) makes the ledger tamper-evident, even against someone with database admin rights, and hardens sign-in.

## What the database guarantees

- **Every balance change is audited.** A trigger writes the old and new balance to `audit_log` whenever an account balance changes.
- **The ledger is append-only.** Triggers reject any `UPDATE` or `DELETE` on `transactions`, so history can't be edited or removed.
- **With `security.sql`, edits are detectable even by those who can lift the triggers.** Every ledger row is hash-chained to the one before it, and Ed25519-signed digests pin the history (see [Tamper-evident ledger](#tamper-evident-ledger-and-sign-in-security)).
- **No overdrafts.** Savings accounts can't go below zero, and current accounts can't go past their overdraft limit.
- **Transfers are double-entry.** `transfer_funds` writes a debit and a credit that share a `transfer_group` UUID, inside one transaction.
- **Large transactions are flagged.** Anything over ₹50,000 is marked `flagged` for review.
- **Loan repayments are automated.** `create_loan` works out the EMI with the standard amortisation formula and writes the full repayment schedule. `post_emi_batch` collects due EMIs one transaction at a time; an EMI the balance can't cover is marked `MISSED`, and three misses put the loan in `DEFAULT`.

## Schema

| | |
|---|---|
| **Tables (9)** | `branches`, `customers`, `accounts`, `account_holders`, `transactions`, `audit_log`, `loans`, `loan_schedule`, `daily_branch_summary` |
| **Procedures (6)** | `deposit`, `withdraw`, `transfer_funds`, `get_statement`, `create_loan`, `post_emi_batch` |
| **Triggers (6)** | `trg_prevent_overdraft`, `trg_audit_balance`, `trg_flag_large_txn`, `trg_block_ledger_update`, `trg_block_ledger_delete`, `trg_loan_default` |
| **Views (3)** | `v_account_statement`, `v_branch_summary`, `v_customer_portfolio` |

`security.sql` adds three tables (`ledger_heads`, `ledger_digests`, `ledger_digest_heads`), two triggers (`trg_chain_ledger`, `trg_ledger_head_for_new_account`) and the `prev_hash`/`row_hash` columns on `transactions`.

## Concurrency: the bug this project is about

A transfer written the obvious way reads both balances and then writes the new ones. Under load, two transfers read the same balance and the second write wipes out the first, so balances drift and money appears or disappears. `test_concurrency.py` shows the bug and the fix:

- **`--mode naive`** runs that read-then-write code with no row locks. Updates get lost and the checks fail. Races are random, so if one run happens to pass, run it again.
- **Safe mode (the default)** calls `transfer_funds`, which locks both accounts with `SELECT ... FOR UPDATE` in ascending account-ID order. Every transfer takes its locks in the same order, so two transfers can't each hold one account while waiting for the other.

Each run fires 1,000 transfers (100 threads × 10 transfers) across 10 fresh accounts holding ₹1,000,000 between them, then checks four invariants:

1. **Conservation:** the 10 accounts still hold ₹1,000,000 in total.
2. **Ledger invariant:** every balance equals the signed sum of that account's ledger entries.
3. **Double entry:** every `transfer_group` has exactly two legs of equal amount.
4. **Audit trail:** there are at least as many audit rows as ledger entries.

In my run, safe mode completed all 1,000 transfers at 613 TPS with all four checks passing. The script retries on deadlock or lock-wait errors and reports how many retries it needed.

## Tamper-evident ledger and sign-in security

The triggers stop the app from editing history, but a DBA, or anyone with an admin password, can drop a trigger, edit a row and put the trigger back. `security.sql` and `ledger_tools.py` make that kind of edit detectable, in the spirit of Oracle's blockchain tables and SQL Server's ledger tables.

**How it works**

- **Hash chain.** A `BEFORE INSERT` trigger stores, on every transaction, the SHA-256 of the account's previous transaction (`prev_hash`) and of the row itself (`row_hash`). The hash covers every column but `txn_id`, so changing, deleting or reordering a row breaks the chain from that row on.
- **Chain head per account.** `ledger_heads` holds the hash of each account's newest row. The trigger locks that row (`SELECT ... FOR UPDATE`), so two writers to the same account queue up and can never both link to the same predecessor, at any isolation level.
- **Signed digests.** `python ledger_tools.py sign` checks the ledger, then signs every account's chain head with an Ed25519 key that never enters the database. If `LEDGER_DIGEST_LOG` is set, each digest is also appended to a file kept off the database server, so deleting the stored digests doesn't help an attacker either.
- **Independent check.** `python ledger_tools.py verify` streams the whole ledger and recomputes every hash in Python. It checks the links, that every `balance_after` follows from the previous balance and the amount, that each ledger ends at the account's balance, the head pointers, and every digest's signature and chain heads. It names the first bad row per account and exits 1.

`security.sql` works on a new database or on one that already has data: existing transactions are hashed into chains as part of the upgrade.

**What each attack runs into.** Every row below is an integration test. The attacker lifts the append-only triggers and edits the tables directly:

| Attack | Caught by |
|---|---|
| Edit any field of a row: amount, narration, fraud flag or timestamp | the row's hash |
| Delete a row from the middle | the next row's link |
| Delete the newest row, or edit an account balance | the ledger no longer ends at the balance |
| Change an amount and rehash the chain, but leave the balances | the running balance |
| Point the chain head at an older row | the head-pointer check |
| Rewrite a row and recompute every later balance and hash, the balance and the head pointer | the signed digest (the only check that can) |
| ...and edit the stored digest to match | the digest's message hash |
| ...and re-sign it with their own key, or claim it is the bank's key | the key fingerprint, or the Ed25519 signature |
| ...and delete the stored digests | the off-database digest log |

**Sign-in.**

- **Argon2id passwords** (argon2-cffi: 64 MiB, 3 passes, 4 lanes, per-user salt). Old unsalted SHA-256 hashes still work and are replaced with Argon2id the first time each customer signs in.
- **The same answer, in the same time.** An unknown email, a wrong password and a legacy-hash miss all get the same 401 and all pay for one Argon2id check, so response times don't reveal which emails have accounts.
- **Ed25519-signed tokens.** Tokens are EdDSA JWTs with a key ID, and the public key is published as a JWKS at `/api/.well-known/jwks.json`, so another service can check tokens without the private key. The API accepts only EdDSA, so unsigned (`alg: none`) tokens and HS256 tokens keyed with the public key are refused.

**What I found and measured.** All on a 2-core cloud VM.

- My first trigger looked up the newest row in `transactions`. A read inside a trigger is a locking read, and MySQL chose to scan the primary key backwards, so every transfer held a shared lock at the end of the table. That caused 1,430 deadlock retries and 85 failed transfers in a 1,000-transfer run. Pinning the index stopped the deadlocks, but writers that skip the procedures could still fork a chain at `READ COMMITTED`. The `ledger_heads` row lock fixes both: 0 deadlocks, and 16 unlocked writers on one account never forked its chain at any of the four isolation levels.
- Five runs of `test_concurrency.py` each: a median of 633 TPS with the chain against 696 without, all checks passing.
- `verify` re-checked 1,000,000 rows across 1,000 accounts in about 8 s, using 37 MB of memory.
- A sign-in takes about 130 ms, whether it succeeds, fails or names an unknown email.

**Keys.** `python ledger_tools.py keygen` writes `keys/ledger_ed25519.pem` (private) and `.pub`. `--out keys/jwt_ed25519` makes the API's token key; point `JWT_PRIVATE_KEY_FILE` at it, or the API makes a throwaway key and tokens stop working when it restarts. `keys/` is in `.gitignore`. `verify` only needs the public key (`LEDGER_PUBLIC_KEY`); `sign` needs the private one (`LEDGER_SIGNING_KEY`).

## Index study: statements on a 5M-row ledger

`get_statement` filters one account's ledger by date and sorts it by time. The composite index `idx_txn_acct_time (account_id, created_at)` matches both the filter and the sort, so MySQL reads only that account's rows, already in order, instead of scanning the whole ledger.

On a 5M-row ledger (`python seed.py --ledger 5000000`), the statement query went from 9.76 s to 3.26 s in my run and examined about 50x fewer rows. The speed-up is smaller than the row reduction because each row found through the index still needs a lookup into the table, while a full scan reads pages in order.

To compare on your machine, run the same query with and without the index:

```sql
-- an account that received bulk rows
SET @acc = (SELECT account_id FROM transactions WHERE narration = 'bulk seed' LIMIT 1);

EXPLAIN ANALYZE
SELECT txn_id, txn_type, amount, balance_after, narration, created_at
  FROM transactions
 WHERE account_id = @acc AND created_at >= '2000-01-01' AND created_at < '2100-01-02'
 ORDER BY created_at, txn_id;

EXPLAIN ANALYZE
SELECT txn_id, txn_type, amount, balance_after, narration, created_at
  FROM transactions IGNORE INDEX (idx_txn_acct_time)
 WHERE account_id = @acc AND created_at >= '2000-01-01' AND created_at < '2100-01-02'
 ORDER BY created_at, txn_id;
```

The bulk rows are inserted directly, with a placeholder `balance_after`, purely to measure the index. They bypass the procedures, so the ledger invariant doesn't hold for the accounts that receive them, and with `security.sql` loaded `ledger_tools.py verify` names those accounts.

## Run it

You need MySQL 8 and Python 3.

```powershell
# 1. Create the database. schema.sql is a mysqldump of tables, triggers,
#    procedures and views (no data); import it as root, since the procedures
#    are defined with DEFINER=root@localhost.
mysql -u root -p -e "CREATE DATABASE bankdb"
mysql -u root -p bankdb -e "source schema.sql"

# 2. Give the scripts your MySQL password (they also read DB_HOST, DB_PORT and DB_USER).
$env:DB_PASS = "your-mysql-password"      # bash: export DB_PASS=your-mysql-password

# 3. Seed demo data, then run the concurrency test.
pip install pymysql
python seed.py                            # 5 branches, 50 customers with savings accounts (password demo123)
python test_concurrency.py                # safe mode: all four checks should pass
python test_concurrency.py --mode naive   # shows the lost-update bug

# 4. Optional: the security upgrade (works before or after seeding).
mysql -u root -p bankdb -e "source security.sql"
pip install cryptography
python ledger_tools.py keygen                          # ledger signing key
python ledger_tools.py keygen --out keys/jwt_ed25519   # the API's token key
python ledger_tools.py sign                            # sign every account's chain head
python ledger_tools.py verify                          # re-check the whole ledger
```

`seed.py` reuses the same IFSC codes and emails, so run it once on a fresh database. For the index study, run `python seed.py --ledger 5000000` instead: it seeds the same demo data, then the bulk rows.

### Demo web app (optional)

`api/` is a thin FastAPI layer with a single-page UI where a customer can sign in, see their accounts, send a transfer, read a statement and view the branch summary. It checks that the signed-in customer owns an account before calling a procedure on it.

```powershell
$env:JWT_PRIVATE_KEY_FILE = "$PWD\keys\jwt_ed25519.pem"   # from step 4; bash: export JWT_PRIVATE_KEY_FILE=$PWD/keys/jwt_ed25519.pem
cd api
pip install -r requirements.txt
uvicorn main:app --reload
```

The API needs `security.sql` loaded, since Argon2id hashes don't fit the old 64-character column.

Open http://localhost:8000 and sign in as `user0@example.com` with `demo123`; `seed.py` gives every seeded customer that password.

The dashboard's cards (total deposits, loan principal still owed and the next EMI date) come from the `v_customer_portfolio` view. A seeded customer has no loan, so to see the loan cards fill in, give one a loan:

```sql
SET @c = (SELECT customer_id FROM customers WHERE email = 'user0@example.com');
CALL create_loan(@c, 200000, 9.5, 24);   -- ₹2,00,000 at 9.5% a year over 24 months
```

## End-to-end tests (Selenium)

`tests/e2e/` drives the demo web app in Chrome with Selenium and pytest, and checks each action against MySQL itself, not just what the page shows. The 14 tests cover:

- **Signing in:** a wrong password is refused; the dashboard lists only the customer's own accounts, with the balances MySQL holds; signing out ends the session, even after a reload.
- **Transfers:** a transfer moves the money and writes both ledger rows under one transfer group. Insufficient funds, an unknown account, a frozen account and a transfer to the same account each show the procedure's error and change nothing.
- **Flagging:** a ₹50,000.00 transfer is not flagged and a ₹50,000.01 one is, on both ledger rows, and the Admin tab's branch summary matches `v_branch_summary`.
- **Statements and access control:** the statement matches the ledger row for row; a customer can't read another customer's statement or move money out of their account (403), and a tampered token is refused (401).

Each test creates its own branch, customers and accounts, so tests don't depend on each other or on seed data. The page objects are in `tests/e2e/pages.py`. A failing test saves a screenshot and the page source to `tests/e2e/artifacts/`.

To run them, load `schema.sql` and `security.sql`, start the API on port 8000 (see above) and, from the project root:

```powershell
pip install -r api/requirements.txt -r tests/e2e/requirements.txt
pytest tests/e2e -v
```

Set `E2E_HEADLESS=0` to watch the browser. The tests read the same `DB_*` variables as the API, and `E2E_BASE_URL` if the app isn't on port 8000.

In my runs the suite took about 45 s and passed 140 of 140 times over 10 back-to-back runs. To check that the tests catch real bugs, I planted 10 on purpose, one at a time: dropping each ownership check in the API, skipping JWT signature checks, flagging at ₹50,000 instead of above it, three changes to `transfer_funds` (no funds check, frozen accounts accepted, wrong `balance_after` on the credit row) and three UI changes. The suite failed on all 10, each time in the test written for that behaviour.

## Integration tests (ledger, passwords, tokens)

`tests/integration/` holds 31 pytest tests. The ledger tests drive `ledger_tools.py` against MySQL; the password and token tests call the running API over HTTP.

- **Ledger:** every attack in the table above, plus a check that MySQL's trigger and Python's `row_hash` agree byte for byte (non-ASCII text and a `|` in the narration included), that `sign` refuses a ledger that doesn't verify, that 8 threads making 200 transfers leave every chain intact, and that 8 writers skipping the procedures can't fork a chain at `READ COMMITTED` or `REPEATABLE READ`.
- **Passwords:** a legacy hash becomes Argon2id at first sign-in and isn't rehashed again; a wrong password leaves it alone; two customers with the same password end up with different hashes; unknown emails get the same answer as wrong passwords, in about the same time.
- **Tokens:** the JWKS key verifies a real token offline. Unsigned tokens, HS256 tokens keyed with the public key (three ways), tokens signed by another Ed25519 key, tokens with edited claims and expired tokens are all refused.

The attacker in the ledger tests works in one transaction on its own connection and the verifier runs inside it, so the tests roll back every edit and put the triggers back afterwards.

```powershell
pip install -r tests/integration/requirements.txt
pytest tests -v          # Selenium and integration tests together; the API must be running
```

The expired-token test needs `JWT_PRIVATE_KEY_FILE` set to the API's key and is skipped otherwise. To check the tests catch real bugs, I planted 12, one at a time: in the verifier (the hash skips the narration, signatures, running balances, head pointers or deleted digests go unchecked), in the trigger (the hash skips the fraud flag, the head row is read without a lock) and in the API (legacy hashes never upgraded, either Argon2id dummy check removed, token signatures or expiry not checked). The suite failed on all 12. All 45 tests, Selenium and integration together, passed in each of 10 back-to-back runs.

### CI

`.github/workflows/e2e.yml` runs on every push and pull request to `main`. It starts MySQL 8 as a service, loads `schema.sql` and `security.sql` and makes fresh Ed25519 keys. It runs `test_concurrency.py` (the job fails on any `[FAIL]`), then verifies and signs the ledger. It starts the API, runs the Selenium and integration suites in headless Chrome, and verifies the whole ledger again, so the digest signed before the tests must still match afterwards. If anything fails, it uploads the screenshots, logs and digest log.

## Project layout

```
schema.sql            tables, triggers, stored procedures and views (no data)
security.sql          hash-chained ledger, chain heads, digest tables, room for Argon2id hashes
ledger_tools.py       keygen, sign and verify for the hash-chained ledger
seed.py               demo branches and customers; --ledger N adds N bulk rows for the index study
test_concurrency.py   1,000 concurrent transfers checked against four invariants (safe or naive mode)
api/main.py           FastAPI layer: Argon2id sign-in, EdDSA JWTs and JWKS, ownership checks
api/static/           single-page demo UI
tests/e2e/            Selenium + pytest end-to-end tests (page objects in pages.py)
tests/integration/    ledger attack, password and token tests
.github/workflows/    CI: MySQL service, schema, keys, concurrency check, ledger verify, all tests
```

## Limitations

- The guarantees cover writes that go through the procedures. A direct `UPDATE` on `accounts` is still audited and overdraft-checked, but it skips the ledger.
- Every seeded customer shares one demo password, and any signed-in user can see the branch summary. A real system would use per-user passwords and role checks.
- The digest log only helps if it lives somewhere the database admins can't rewrite, such as append-only storage. Signed digests prove history up to the moment they were signed, so sign regularly.
