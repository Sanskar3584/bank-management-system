#!/usr/bin/env python3
"""
Core Banking Transaction System - demo API layer.

Deliberately THIN: all money logic lives in MySQL stored procedures.
This layer only authenticates, validates ownership, calls procedures,
and maps database errors to HTTP responses.

Run:
    pip install -r requirements.txt
    set DB_PASS=your_mysql_root_password     (Windows; export on Linux)
    uvicorn main:app --reload
Then open http://localhost:8000
"""
import base64
import datetime
import hashlib
import hmac
import os

import jwt
import pymysql
import pymysql.cursors
from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi import Depends, FastAPI, Header, HTTPException
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

TOKEN_HOURS = 8

# Passwords: Argon2id (argon2-cffi defaults: 64 MiB, 3 passes, 4 lanes, 16-byte salt).
PH = PasswordHasher()
DUMMY_HASH = PH.hash("no-such-user")


def spend_argon2_time():
    """Do one Argon2id check for nothing, so a sign-in that fails early (unknown email,
    legacy hash) takes as long as one that fails the real check: the response time
    doesn't reveal which emails have accounts."""
    try:
        PH.verify(DUMMY_HASH, "not-the-password")
    except VerifyMismatchError:
        pass


def _load_signing_key():
    """Ed25519 key for signing tokens. Set JWT_PRIVATE_KEY_FILE to a PEM file
    (python ledger_tools.py keygen --out keys/jwt_ed25519); without it the API makes
    a throwaway key, and tokens stop working when it restarts."""
    path = os.getenv("JWT_PRIVATE_KEY_FILE")
    if path:
        with open(path, "rb") as f:
            return serialization.load_pem_private_key(f.read(), password=None)
    return Ed25519PrivateKey.generate()


SIGNING_KEY = _load_signing_key()
PUBLIC_KEY = SIGNING_KEY.public_key()
_RAW_PUBLIC = PUBLIC_KEY.public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
KEY_ID = hashlib.sha256(_RAW_PUBLIC).hexdigest()[:16]
JWKS = {"keys": [{"kty": "OKP", "crv": "Ed25519", "alg": "EdDSA", "use": "sig", "kid": KEY_ID,
                  "x": base64.urlsafe_b64encode(_RAW_PUBLIC).rstrip(b"=").decode()}]}

CFG = dict(
    host=os.getenv("DB_HOST", "127.0.0.1"),
    port=int(os.getenv("DB_PORT", "3306")),
    user=os.getenv("DB_USER", "root"),
    password=os.getenv("DB_PASS", "rootpass"),
    database="bankdb",
    cursorclass=pymysql.cursors.DictCursor,
    autocommit=True,   # procedures manage their own transactions
)

app = FastAPI(title="Core Banking Demo API")


# ---------- helpers ----------
def db():
    return pymysql.connect(**CFG)


def db_error_to_http(e: pymysql.MySQLError) -> HTTPException:
    """Map MySQL errors to HTTP. 1644 = our SIGNAL 45000 business errors."""
    errno = e.args[0] if e.args else 0
    msg = e.args[1] if len(e.args) > 1 else str(e)
    if errno == 1644:
        return HTTPException(status_code=400, detail=msg)
    if errno in (1213, 1205):
        return HTTPException(status_code=409, detail="Busy, please retry")
    return HTTPException(status_code=500, detail=f"Database error {errno}")


def current_user(authorization: str = Header(None)) -> dict:
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Missing token")
    try:
        # Only EdDSA is accepted, so "alg": "none" and HS256 tokens forged with the
        # public key as an HMAC secret are both refused.
        return jwt.decode(authorization[7:], PUBLIC_KEY, algorithms=["EdDSA"])
    except jwt.PyJWTError:
        raise HTTPException(status_code=401, detail="Invalid or expired token")


def owns_account(cur, customer_id: int, account_id: int) -> bool:
    cur.execute(
        "SELECT 1 FROM account_holders WHERE account_id=%s AND customer_id=%s",
        (account_id, customer_id))
    return cur.fetchone() is not None


# ---------- schemas ----------
class LoginIn(BaseModel):
    email: str
    password: str


class TransferIn(BaseModel):
    from_acc: int
    to_acc: int
    amount: float = Field(gt=0)
    narration: str = ""


class CashIn(BaseModel):
    account_id: int
    amount: float = Field(gt=0)
    narration: str = ""


# ---------- auth ----------
def check_password(password: str, stored: str):
    """Return (ok, new_hash). new_hash is set when the stored hash should be replaced."""
    if stored and stored.startswith("$argon2"):
        try:
            PH.verify(stored, password)
        except (VerifyMismatchError, VerificationError, InvalidHashError):
            return False, None
        return True, (PH.hash(password) if PH.check_needs_rehash(stored) else None)
    # Legacy unsalted SHA-256 hash from before the upgrade: accept it once, constant-time,
    # then store an Argon2id hash in its place.
    legacy = hashlib.sha256(password.encode("utf-8")).hexdigest()
    if stored and hmac.compare_digest(legacy, stored.lower()):
        return True, PH.hash(password)
    spend_argon2_time()
    return False, None


@app.post("/api/login")
def login(body: LoginIn):
    conn = db()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT customer_id, full_name, password_hash FROM customers WHERE email=%s",
                (body.email,))
            row = cur.fetchone()
            if not row:
                spend_argon2_time()
                raise HTTPException(status_code=401, detail="Wrong email or password")
            ok, new_hash = check_password(body.password, row["password_hash"])
            if not ok:
                raise HTTPException(status_code=401, detail="Wrong email or password")
            if new_hash:
                cur.execute("UPDATE customers SET password_hash=%s WHERE customer_id=%s",
                            (new_hash, row["customer_id"]))
        exp = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(hours=TOKEN_HOURS)
        token = jwt.encode(
            {"sub": str(row["customer_id"]), "name": row["full_name"], "exp": exp},
            SIGNING_KEY, algorithm="EdDSA", headers={"kid": KEY_ID})
        return {"token": token, "name": row["full_name"]}
    finally:
        conn.close()


@app.get("/api/.well-known/jwks.json")
def jwks():
    """Public key for checking tokens, in JWK form (RFC 8037)."""
    return JWKS


# ---------- accounts / portfolio ----------
@app.get("/api/accounts")
def my_accounts(user=Depends(current_user)):
    conn = db()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT a.account_id, a.account_no, a.account_type, a.balance, "
                "       a.status, ah.role "
                "  FROM accounts a "
                "  JOIN account_holders ah ON ah.account_id = a.account_id "
                " WHERE ah.customer_id = %s ORDER BY a.account_id",
                (int(user["sub"]),))
            return cur.fetchall()
    finally:
        conn.close()


@app.get("/api/portfolio")
def portfolio(user=Depends(current_user)):
    conn = db()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT * FROM v_customer_portfolio WHERE customer_id = %s",
                (int(user["sub"]),))
            return cur.fetchone() or {}
    finally:
        conn.close()


@app.get("/api/accounts/{account_id}/statement")
def statement(account_id: int, date_from: str = "2000-01-01",
              date_to: str = "2100-01-01", user=Depends(current_user)):
    conn = db()
    try:
        with conn.cursor() as cur:
            if not owns_account(cur, int(user["sub"]), account_id):
                raise HTTPException(status_code=403, detail="Not your account")
            cur.execute("CALL get_statement(%s, %s, %s)",
                        (account_id, date_from, date_to))
            return cur.fetchall()
    finally:
        conn.close()


# ---------- money movement (procedures do the real work) ----------
@app.post("/api/transfer")
def transfer(body: TransferIn, user=Depends(current_user)):
    conn = db()
    try:
        with conn.cursor() as cur:
            if not owns_account(cur, int(user["sub"]), body.from_acc):
                raise HTTPException(status_code=403, detail="Not your account")
            try:
                cur.execute("CALL transfer_funds(%s, %s, %s, %s)",
                            (body.from_acc, body.to_acc, body.amount,
                             body.narration or None))
            except pymysql.MySQLError as e:
                raise db_error_to_http(e)
        return {"ok": True}
    finally:
        conn.close()


@app.post("/api/deposit")
def do_deposit(body: CashIn, user=Depends(current_user)):
    conn = db()
    try:
        with conn.cursor() as cur:
            if not owns_account(cur, int(user["sub"]), body.account_id):
                raise HTTPException(status_code=403, detail="Not your account")
            try:
                cur.execute("CALL deposit(%s, %s, %s)",
                            (body.account_id, body.amount, body.narration or None))
                row = cur.fetchone()
            except pymysql.MySQLError as e:
                raise db_error_to_http(e)
        return {"ok": True, "new_balance": row["new_balance"] if row else None}
    finally:
        conn.close()


@app.post("/api/withdraw")
def do_withdraw(body: CashIn, user=Depends(current_user)):
    conn = db()
    try:
        with conn.cursor() as cur:
            if not owns_account(cur, int(user["sub"]), body.account_id):
                raise HTTPException(status_code=403, detail="Not your account")
            try:
                cur.execute("CALL withdraw(%s, %s, %s, 'WITHDRAWAL')",
                            (body.account_id, body.amount, body.narration or None))
                row = cur.fetchone()
            except pymysql.MySQLError as e:
                raise db_error_to_http(e)
        return {"ok": True, "new_balance": row["new_balance"] if row else None}
    finally:
        conn.close()


# ---------- admin ----------
@app.get("/api/admin/summary")
def admin_summary(user=Depends(current_user)):
    # Demo scope: any logged-in user may view. Real system: role check here.
    conn = db()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT * FROM v_branch_summary ORDER BY branch_id")
            return cur.fetchall()
    finally:
        conn.close()


# ---------- static frontend (must be mounted LAST) ----------
app.mount("/", StaticFiles(directory=os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "static"), html=True), name="static")
