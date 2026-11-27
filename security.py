"""
security.py — Session admin (cookie ký HMAC), CAPTCHA cơ bản (ảnh SVG tự sinh), CSRF token.

Mọi thứ đều "stateless" (ký bằng SESSION_SECRET) để chạy được trên serverless nhiều instance.
Riêng CAPTCHA có đánh dấu đã dùng trong store để không dùng lại được.

Biến môi trường:
    ADMIN_USERNAME, ADMIN_PASSWORD   tài khoản đăng nhập trang quản trị (bắt buộc để bật /admin)
    SESSION_SECRET                   chuỗi bí mật ký cookie (bắt buộc khi deploy; >= 32 ký tự)
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import math
import os
import random
import secrets
import sys
import time

SESSION_COOKIE = "pr_admin"
SESSION_MAX_AGE = 8 * 3600       # phiên admin sống 8 giờ
CAPTCHA_TTL = 300                # CAPTCHA hết hạn sau 5 phút
CAPTCHA_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"  # bỏ ký tự dễ nhầm: 0/O, 1/I

_secret = os.getenv("SESSION_SECRET", "")
if len(_secret) < 32:
    # Không có secret -> sinh tạm theo tiến trình (phiên sẽ mất khi restart / khác instance)
    print("[security] CẢNH BÁO: SESSION_SECRET chưa đặt hoặc < 32 ký tự, dùng khoá tạm thời.", file=sys.stderr)
    _secret = secrets.token_hex(32)
SECRET = _secret.encode()
SECRET_IS_EPHEMERAL = len(os.getenv("SESSION_SECRET", "")) < 32


def _b64(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def _unb64(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def _mac(purpose: str, data: bytes) -> str:
    return _b64(hmac.new(SECRET, purpose.encode() + b"|" + data, hashlib.sha256).digest())


def sign(purpose: str, payload: dict) -> str:
    raw = json.dumps(payload, separators=(",", ":")).encode()
    return f"{_b64(raw)}.{_mac(purpose, raw)}"


def unsign(purpose: str, token: str | None) -> dict | None:
    """Trả payload nếu chữ ký đúng và chưa hết hạn (trường 'exp'), ngược lại None."""
    if not token or "." not in token:
        return None
    body, mac = token.rsplit(".", 1)
    try:
        raw = _unb64(body)
    except Exception:
        return None
    if not hmac.compare_digest(mac, _mac(purpose, raw)):
        return None
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError:
        return None
    if payload.get("exp", 0) < time.time():
        return None
    return payload


# ---------------------------------------------------------------------------
# Đăng nhập admin
# ---------------------------------------------------------------------------
def admin_configured() -> bool:
    return bool(os.getenv("ADMIN_USERNAME") and os.getenv("ADMIN_PASSWORD"))


def check_credentials(username: str, password: str) -> bool:
    exp_user = os.getenv("ADMIN_USERNAME", "")
    exp_pass = os.getenv("ADMIN_PASSWORD", "")
    if not (exp_user and exp_pass):
        return False
    # So sánh thời gian hằng để tránh dò theo thời gian phản hồi
    ok_user = hmac.compare_digest(username.encode(), exp_user.encode())
    ok_pass = hmac.compare_digest(password.encode(), exp_pass.encode())
    return ok_user and ok_pass


def new_session(username: str) -> str:
    return sign("session", {"u": username, "sid": secrets.token_hex(8), "exp": int(time.time()) + SESSION_MAX_AGE})


def read_session(cookie: str | None) -> dict | None:
    return unsign("session", cookie)


def csrf_token(session: dict) -> str:
    return _mac("csrf", session["sid"].encode())[:32]


def check_csrf(session: dict, token: str | None) -> bool:
    return bool(token) and hmac.compare_digest(token, csrf_token(session))


# ---------------------------------------------------------------------------
# CAPTCHA cơ bản: ảnh SVG chữ méo + nhiễu, đáp án ký HMAC trong token ẩn
# ---------------------------------------------------------------------------
def _captcha_svg(text: str) -> str:
    rnd = random.SystemRandom()
    w, h = 180, 60
    parts = [f'<svg xmlns="http://www.w3.org/2000/svg" width="{w}" height="{h}" viewBox="0 0 {w} {h}">',
             f'<rect width="{w}" height="{h}" fill="#f3f4f6"/>']
    for _ in range(6):  # đường nhiễu
        x1, y1, x2, y2 = rnd.randint(0, w), rnd.randint(0, h), rnd.randint(0, w), rnd.randint(0, h)
        parts.append(f'<line x1="{x1}" y1="{y1}" x2="{x2}" y2="{y2}" stroke="hsl({rnd.randint(0,360)},50%,55%)" '
                     f'stroke-width="{rnd.uniform(1, 2.2):.1f}" opacity="0.7"/>')
    for _ in range(40):  # chấm nhiễu
        parts.append(f'<circle cx="{rnd.randint(0,w)}" cy="{rnd.randint(0,h)}" r="{rnd.uniform(0.5,1.8):.1f}" '
                     f'fill="hsl({rnd.randint(0,360)},40%,50%)" opacity="0.6"/>')
    step = (w - 20) / len(text)
    for i, ch in enumerate(text):
        x = 14 + i * step + rnd.uniform(-3, 3)
        y = 40 + rnd.uniform(-6, 6)
        rot = rnd.uniform(-28, 28)
        size = rnd.randint(26, 32)
        parts.append(f'<text x="{x:.1f}" y="{y:.1f}" font-family="monospace" font-weight="700" font-size="{size}" '
                     f'fill="hsl({rnd.randint(0,360)},55%,30%)" transform="rotate({rot:.1f} {x:.1f} {y:.1f})">{ch}</text>')
    # đường cong cắt ngang chữ
    pts = " ".join(f"{x},{30 + 10 * math.sin(x / rnd.uniform(14, 22)):.1f}" for x in range(0, w + 1, 10))
    parts.append(f'<polyline points="{pts}" fill="none" stroke="#374151" stroke-width="1.5" opacity="0.55"/>')
    parts.append("</svg>")
    return "".join(parts)


def new_captcha() -> tuple[str, str]:
    """Trả (data_uri_ảnh_svg, token_ẩn)."""
    answer = "".join(secrets.choice(CAPTCHA_ALPHABET) for _ in range(5))
    nonce = secrets.token_hex(8)
    token = sign("captcha", {"n": nonce, "h": _mac("captcha-ans", (answer + nonce).encode()),
                             "exp": int(time.time()) + CAPTCHA_TTL})
    svg = _captcha_svg(answer)
    return "data:image/svg+xml;base64," + base64.b64encode(svg.encode()).decode(), token


async def verify_captcha(token: str | None, answer: str | None, store) -> bool:
    """Đúng đáp án (không phân biệt hoa thường), chưa hết hạn, và chưa từng được dùng."""
    payload = unsign("captcha", token)
    if not payload or not answer:
        return False
    guess = answer.strip().upper()
    if not hmac.compare_digest(payload["h"], _mac("captcha-ans", (guess + payload["n"]).encode())):
        # vẫn đánh dấu đã dùng để không thử lại nhiều lần với cùng 1 ảnh
        await store.use_once(payload["n"], CAPTCHA_TTL)
        return False
    return await store.use_once(payload["n"], CAPTCHA_TTL)
