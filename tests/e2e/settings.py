"""Settings shared by the fixtures and the tests (see conftest.py for the variables)."""
import os

import pymysql.cursors

BASE_URL = os.getenv("E2E_BASE_URL", "http://127.0.0.1:8000").rstrip("/")
PASSWORD = "e2e-Pass#1"  # every customer the tests create signs in with this

DB_CFG = dict(
    host=os.getenv("DB_HOST", "127.0.0.1"),
    port=int(os.getenv("DB_PORT", "3306")),
    user=os.getenv("DB_USER", "root"),
    password=os.getenv("DB_PASS", "rootpass"),
    database="bankdb",
    autocommit=True,
    cursorclass=pymysql.cursors.DictCursor,
)
