"""Fixtures for the integration tests.

The ledger tests run ledger_tools.py's checks straight against MySQL. The password
and token tests call the running API over HTTP, the same way the E2E suite does.

Environment variables (all optional):
  E2E_BASE_URL          app URL (default http://127.0.0.1:8000)
  JWT_PRIVATE_KEY_FILE  the API's token-signing key; only the expired-token test needs it
  DB_HOST, DB_PORT, DB_USER, DB_PASS   the same variables the API reads
"""
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from integration_support import Attacker, Bank, connect, ledger_tools

APPEND_ONLY_TRIGGERS = ("trg_block_ledger_update", "trg_block_ledger_delete")


@pytest.fixture(scope="session")
def db():
    conn = connect()
    yield conn
    conn.close()


@pytest.fixture
def bank(db):
    return Bank(db)


@pytest.fixture(scope="session")
def ledger_key():
    """A throwaway Ed25519 key for the digests these tests sign."""
    return Ed25519PrivateKey.generate()


@pytest.fixture
def signer(db, ledger_key):
    """Signs a digest of the given accounts' chain heads. The digests are deleted after
    the test, so the shared database only keeps digests signed with the real key."""
    made = []

    def sign(accounts, log_path=None):
        digest_id, _ = ledger_tools.sign_digest(db, ledger_key, accounts, log_path)
        made.append(digest_id)
        return digest_id

    yield sign
    with db.cursor() as cur:
        for digest_id in made:
            cur.execute("DELETE FROM ledger_digest_heads WHERE digest_id = %s", (digest_id,))
            cur.execute("DELETE FROM ledger_digests WHERE digest_id = %s", (digest_id,))


@pytest.fixture
def attacker(db, ledger_key, signer):  # needs signer so it is torn down first (it may lock digest rows)
    with db.cursor() as cur:
        saved = []
        for name in APPEND_ONLY_TRIGGERS:
            cur.execute(f"SHOW CREATE TRIGGER {name}")
            saved.append(cur.fetchone()["SQL Original Statement"])
        for name in APPEND_ONLY_TRIGGERS:
            cur.execute(f"DROP TRIGGER {name}")
    conn = connect(autocommit=False)
    try:
        yield Attacker(conn, ledger_key.public_key())
    finally:
        conn.rollback()
        conn.close()
        with db.cursor() as cur:
            for statement in saved:
                cur.execute(statement)
