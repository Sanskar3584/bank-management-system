"""Password storage: Argon2id, legacy SHA-256 hashes upgraded at sign-in, and no way
to tell from the answer, or from how long it takes, whether an email has an account."""
import re
import statistics
import time
import uuid

from argon2 import PasswordHasher

from integration_support import PASSWORD, sign_in

WRONG = {"detail": "Wrong email or password"}


def stored_hash(db, customer_id):
    with db.cursor() as cur:
        cur.execute("SELECT password_hash FROM customers WHERE customer_id = %s", (customer_id,))
        return cur.fetchone()["password_hash"]


def test_legacy_sha256_hash_is_replaced_by_argon2id_at_first_sign_in(db, bank):
    customer = bank.open_account()
    assert re.fullmatch(r"[0-9a-f]{64}", stored_hash(db, customer.customer_id))  # unsalted SHA-256

    assert sign_in(customer.email)[0] == 200

    upgraded = stored_hash(db, customer.customer_id)
    assert upgraded.startswith("$argon2id$v=19$m=65536,t=3,p=4$")
    assert PasswordHasher().verify(upgraded, PASSWORD)
    assert sign_in(customer.email)[0] == 200                     # signs in against the new hash
    assert stored_hash(db, customer.customer_id) == upgraded     # and isn't rehashed again


def test_wrong_password_is_refused_and_leaves_the_legacy_hash_alone(db, bank):
    customer = bank.open_account()
    legacy = stored_hash(db, customer.customer_id)

    assert sign_in(customer.email, "not-my-password") == (401, WRONG)
    assert stored_hash(db, customer.customer_id) == legacy


def test_the_same_password_no_longer_gives_the_same_hash(db, bank):
    first, second = bank.open_account(), bank.open_account()
    # the old scheme: identical passwords, identical hashes (one lookup cracks both)
    assert stored_hash(db, first.customer_id) == stored_hash(db, second.customer_id)

    assert sign_in(first.email)[0] == 200
    assert sign_in(second.email)[0] == 200

    assert stored_hash(db, first.customer_id) != stored_hash(db, second.customer_id)  # salted


def test_unknown_email_gets_the_same_answer_as_a_wrong_password(bank):
    customer = bank.open_account()

    assert sign_in(customer.email, "not-my-password") == (401, WRONG)
    assert sign_in(f"nobody.{uuid.uuid4().hex[:10]}@integration.test", "not-my-password") == (401, WRONG)


def test_failed_sign_ins_take_about_as_long_whether_or_not_the_email_exists(bank):
    upgraded = bank.open_account()
    assert sign_in(upgraded.email)[0] == 200  # now on Argon2id
    legacy = bank.open_account()               # still on SHA-256
    nobody = f"nobody.{uuid.uuid4().hex[:10]}@integration.test"

    def median_seconds(email):
        times = []
        for _ in range(7):
            start = time.perf_counter()
            assert sign_in(email, "not-my-password")[0] == 401
            times.append(time.perf_counter() - start)
        return statistics.median(times)

    argon2_miss, legacy_miss, unknown = (median_seconds(e) for e in (upgraded.email, legacy.email, nobody))

    # each failure pays for one Argon2id check; skipping it would make unknown emails
    # and legacy hashes answer many times faster than real Argon2id accounts
    for other in (legacy_miss, unknown):
        assert 0.5 < other / argon2_miss < 2, (argon2_miss, legacy_miss, unknown)
