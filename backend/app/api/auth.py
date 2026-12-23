"""登入與二次驗證。

- 所有 API 都要帶 Authorization: Bearer <DASHBOARD_TOKEN>（WebSocket 用 ?token=）。
- 修改風控參數、重新啟用策略、解除只出不進，還要帶 X-TOTP（Google Authenticator 之類的 6 位數驗證碼）。
"""
from __future__ import annotations

import hmac
import secrets as _secrets
from typing import Optional

from fastapi import Header, HTTPException, Request


class Auth:
    def __init__(self, token: str, totp_secret: str = ""):
        self.generated = not token
        self.token = token or _secrets.token_urlsafe(24)
        self.totp_secret = totp_secret

    def check_token(self, value: Optional[str]) -> bool:
        return bool(value) and hmac.compare_digest(value, self.token)

    def require(self, request: Request, authorization: Optional[str] = Header(None)) -> None:
        value = authorization[7:] if authorization and authorization.lower().startswith("bearer ") else None
        if not self.check_token(value):
            raise HTTPException(status_code=401, detail="請先登入")

    def require_totp(self, x_totp: Optional[str]) -> None:
        if not self.totp_secret:
            raise HTTPException(status_code=403, detail="尚未設定二次驗證（DASHBOARD_TOTP_SECRET），這個操作已停用")
        try:
            import pyotp
        except ImportError as exc:  # pragma: no cover
            raise HTTPException(status_code=500, detail="缺少 pyotp 套件") from exc
        if not x_totp or not pyotp.TOTP(self.totp_secret).verify(x_totp.strip(), valid_window=1):
            raise HTTPException(status_code=403, detail="二次驗證碼錯誤")
