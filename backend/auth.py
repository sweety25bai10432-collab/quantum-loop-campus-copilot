"""Password verification and Bearer token authentication."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import sqlite3
import time

from fastapi import Depends, HTTPException
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from database import get_db

AUTH_SECRET = os.getenv("AUTH_SECRET")
if not AUTH_SECRET:
    raise RuntimeError("AUTH_SECRET environment variable must be set")

bearer = HTTPBearer(auto_error=False)


def verify_password(password: str, stored: str) -> bool:
    try:
        salt_b64, dk_b64 = stored.split("$", 1)
        actual = hashlib.scrypt(
            password.encode(), salt=base64.b64decode(salt_b64), n=16384, r=8, p=1
        )
        return hmac.compare_digest(actual, base64.b64decode(dk_b64))
    except Exception:
        return False


def create_token(student_id: int) -> str:
    body = (
        base64.urlsafe_b64encode(
            json.dumps({"sub": student_id, "exp": int(time.time()) + 86400}).encode()
        )
        .decode()
        .rstrip("=")
    )
    sig = (
        base64.urlsafe_b64encode(
            hmac.new(AUTH_SECRET.encode(), body.encode(), hashlib.sha256).digest()
        )
        .decode()
        .rstrip("=")
    )
    return f"{body}.{sig}"


def current_student(
    creds: HTTPAuthorizationCredentials | None = Depends(bearer),
    db: sqlite3.Connection = Depends(get_db),
) -> sqlite3.Row:
    if not creds or "." not in creds.credentials:
        raise HTTPException(status_code=401, detail="Login required.")
    body, sig = creds.credentials.split(".", 1)
    expected = (
        base64.urlsafe_b64encode(
            hmac.new(AUTH_SECRET.encode(), body.encode(), hashlib.sha256).digest()
        )
        .decode()
        .rstrip("=")
    )
    if not hmac.compare_digest(sig, expected):
        raise HTTPException(status_code=401, detail="Invalid token.")
    payload = json.loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))
    if payload.get("exp", 0) < time.time():
        raise HTTPException(status_code=401, detail="Token expired.")
    row = db.execute("SELECT * FROM students WHERE id = ?", (payload["sub"],)).fetchone()
    if not row:
        raise HTTPException(status_code=401, detail="Student not found.")
    return row