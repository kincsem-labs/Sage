"""login/logout: set or clear the password-gate cookie."""
from __future__ import annotations

import secrets

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel

from app.security import (
    COOKIE,
    clear_login_failures,
    login_is_throttled,
    record_login_failure,
    token_for,
)

router = APIRouter(prefix="/api", tags=["auth"])


class LoginBody(BaseModel):
    password: str


@router.post("/login")
def login(request: Request, body: LoginBody, response: Response):
    password = request.app.state.settings.sage_password
    client = request.client.host if request.client else "unknown"
    if password and login_is_throttled(client):
        raise HTTPException(status_code=429, detail="too many attempts, slow down")
    if password and not secrets.compare_digest(body.password, password):
        record_login_failure(client)
        raise HTTPException(status_code=401, detail="wrong password")
    clear_login_failures(client)
    response.set_cookie(COOKIE, token_for(password), httponly=True, samesite="lax", max_age=31536000, path="/")
    return {"ok": True}


@router.get("/logout")
def logout(response: Response):
    response.delete_cookie(COOKIE, path="/")
    return {"ok": True}