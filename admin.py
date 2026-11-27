"""
admin.py — Trang quản trị HTML: đăng nhập (username/password từ env + CAPTCHA),
quản lý API key cho bên thứ 3, chỉnh rate limit (số request / giây).

Đường dẫn:
    GET  /admin/login      form đăng nhập
    POST /admin/login
    GET  /admin            bảng điều khiển
    POST /admin/settings   đổi rate limit, bật/tắt bắt buộc API key
    POST /admin/keys       tạo key mới (key chỉ hiện 1 lần)
    POST /admin/keys/{id}/toggle | /rps | /delete
    POST /admin/logout
"""
from __future__ import annotations

import html
import time
from urllib.parse import parse_qs

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, RedirectResponse

import security as sec
from admin_store import get_store

router = APIRouter(prefix="/admin", include_in_schema=False)

LOGIN_LIMIT = 10          # số lần thử đăng nhập tối đa
LOGIN_WINDOW_S = 300      # ... trong 5 phút, theo IP

e = html.escape


# ---------------------------------------------------------------------------
# Tiện ích
# ---------------------------------------------------------------------------
def client_ip(request: Request) -> str:
    fwd = request.headers.get("x-forwarded-for", "")
    if fwd:
        return fwd.split(",")[0].strip()
    return request.headers.get("x-real-ip") or (request.client.host if request.client else "unknown")


def _is_https(request: Request) -> bool:
    return request.url.scheme == "https" or request.headers.get("x-forwarded-proto") == "https"


async def _form(request: Request) -> dict[str, str]:
    body = (await request.body()).decode("utf-8", "replace")
    return {k: v[0] for k, v in parse_qs(body, keep_blank_values=True).items()}


def _page(title: str, body: str, status: int = 200) -> HTMLResponse:
    doc = f"""<!doctype html><html lang="vi"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>{e(title)}</title>
<style>
:root{{--bg:#f6f7f9;--card:#fff;--fg:#111827;--muted:#6b7280;--line:#e5e7eb;--pri:#2563eb;--bad:#dc2626;--ok:#16a34a}}
*{{box-sizing:border-box}} body{{margin:0;font:15px/1.5 system-ui,-apple-system,Segoe UI,Roboto,sans-serif;background:var(--bg);color:var(--fg)}}
.wrap{{max-width:980px;margin:0 auto;padding:24px 16px}} .card{{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:20px;margin-bottom:16px}}
h1{{font-size:22px;margin:0 0 4px}} h2{{font-size:17px;margin:0 0 12px}} .muted{{color:var(--muted);font-size:13px}}
label{{display:block;font-weight:600;margin:10px 0 4px}} input[type=text],input[type=password],input[type=number]{{width:100%;padding:9px 11px;border:1px solid var(--line);border-radius:8px;font:inherit}}
button{{background:var(--pri);color:#fff;border:0;border-radius:8px;padding:9px 14px;font:inherit;font-weight:600;cursor:pointer}}
button.ghost{{background:#fff;color:var(--fg);border:1px solid var(--line)}} button.danger{{background:var(--bad)}}
.row{{display:flex;gap:10px;flex-wrap:wrap;align-items:end}} .row>div{{flex:1;min-width:160px}}
table{{width:100%;border-collapse:collapse;font-size:14px}} th,td{{text-align:left;padding:8px 6px;border-bottom:1px solid var(--line);vertical-align:middle}}
.alert{{padding:10px 12px;border-radius:8px;margin-bottom:12px}} .alert.bad{{background:#fef2f2;color:var(--bad)}} .alert.ok{{background:#f0fdf4;color:#166534}} .alert.warn{{background:#fffbeb;color:#92400e}}
code,.key{{font-family:ui-monospace,Consolas,monospace;background:#f3f4f6;padding:2px 6px;border-radius:6px}} .key{{display:block;padding:10px;word-break:break-all;font-size:14px}}
.pill{{font-size:12px;padding:2px 8px;border-radius:99px;background:#e5e7eb}} .pill.on{{background:#dcfce7;color:#166534}} .pill.off{{background:#fee2e2;color:#991b1b}}
.login{{max-width:380px;margin:8vh auto}} .cap{{display:flex;gap:10px;align-items:center}} .cap img{{border:1px solid var(--line);border-radius:8px}}
form.inline{{display:inline}} td form input[type=number]{{width:80px;padding:5px 8px}} .top{{display:flex;justify-content:space-between;align-items:center;margin-bottom:16px}}
</style></head><body><div class="wrap">{body}</div></body></html>"""
    resp = HTMLResponse(doc, status_code=status)
    resp.headers["Cache-Control"] = "no-store"
    resp.headers["X-Frame-Options"] = "DENY"
    resp.headers["Referrer-Policy"] = "no-referrer"
    resp.headers["Content-Security-Policy"] = "default-src 'none'; style-src 'unsafe-inline'; img-src data:; form-action 'self'"
    return resp


def _session(request: Request) -> dict | None:
    return sec.read_session(request.cookies.get(sec.SESSION_COOKIE))


def _login_page(error: str = "", status: int = 200) -> HTMLResponse:
    if not sec.admin_configured():
        return _page("Đăng nhập", """<div class="card login"><h1>Trang quản trị chưa bật</h1>
<p class="muted">Đặt biến môi trường <code>ADMIN_USERNAME</code>, <code>ADMIN_PASSWORD</code> và
<code>SESSION_SECRET</code> rồi khởi động lại server.</p></div>""", 503)
    img, token = sec.new_captcha()
    err = f'<div class="alert bad">{e(error)}</div>' if error else ""
    return _page("Đăng nhập quản trị", f"""<div class="card login">
<h1>Paper Reader</h1><p class="muted">Đăng nhập trang quản trị</p>{err}
<form method="post" action="/admin/login" autocomplete="off">
<label for="u">Tên đăng nhập</label><input id="u" name="username" type="text" required autofocus>
<label for="p">Mật khẩu</label><input id="p" name="password" type="password" required>
<label for="c">Mã xác nhận</label>
<div class="cap"><img src="{img}" width="180" height="60" alt="Mã xác nhận">
<a href="/admin/login" class="muted">Đổi mã</a></div>
<input id="c" name="captcha" type="text" required maxlength="8" placeholder="Nhập 5 ký tự trong ảnh" style="margin-top:8px">
<input type="hidden" name="captcha_token" value="{e(token)}">
<div style="margin-top:16px"><button type="submit" style="width:100%">Đăng nhập</button></div>
</form></div>""", status)


async def _dashboard(request: Request, sess: dict, flash: str = "", new_key: str = "",
                     error: str = "") -> HTMLResponse:
    store = get_store()
    st = await store.get_settings()
    keys = await store.list_keys()
    csrf = e(sec.csrf_token(sess))

    warns = []
    if not store.persistent:
        warns.append("Chưa cấu hình Redis (Upstash). Trên Vercel, API key và cấu hình sẽ <b>mất</b> khi instance "
                     "khởi động lại và không dùng chung giữa các instance. Hãy thêm Upstash Redis cho project.")
    if sec.SECRET_IS_EPHEMERAL:
        warns.append("Chưa đặt <code>SESSION_SECRET</code> (≥ 32 ký tự): phiên đăng nhập có thể bị đăng xuất ngẫu nhiên.")
    warn_html = "".join(f'<div class="alert warn">{w}</div>' for w in warns)
    msg = (f'<div class="alert ok">{e(flash)}</div>' if flash else "") + \
          (f'<div class="alert bad">{e(error)}</div>' if error else "")
    key_box = ""
    if new_key:
        key_box = f"""<div class="card" style="border-color:#16a34a"><h2>API key mới</h2>
<p class="muted">Sao chép ngay — key chỉ hiển thị <b>một lần</b> và không xem lại được.</p>
<span class="key">{e(new_key)}</span>
<p class="muted">Bên thứ 3 gửi kèm mỗi request: <code>X-API-Key: {e(new_key[:10])}…</code></p></div>"""

    rows = []
    for k in keys:
        state = '<span class="pill on">đang bật</span>' if k["active"] else '<span class="pill off">đã khoá</span>'
        created = time.strftime("%d/%m/%Y %H:%M", time.localtime(k["created_at"]))
        rows.append(f"""<tr><td><b>{e(k['name'])}</b><br><span class="muted"><code>{e(k['prefix'])}</code></span></td>
<td>{state}</td><td>{k.get('usage', 0)}</td>
<td><form class="inline" method="post" action="/admin/keys/{e(k['id'])}/rps"><input type="hidden" name="csrf" value="{csrf}">
<input type="number" name="rps" min="1" max="1000" placeholder="{st['rate_limit_per_second']}" value="{k['rps'] or ''}">
<button class="ghost" type="submit">Lưu</button></form></td>
<td class="muted">{created}</td>
<td><form class="inline" method="post" action="/admin/keys/{e(k['id'])}/toggle"><input type="hidden" name="csrf" value="{csrf}">
<button class="ghost" type="submit">{'Khoá' if k['active'] else 'Mở'}</button></form>
<form class="inline" method="post" action="/admin/keys/{e(k['id'])}/delete"><input type="hidden" name="csrf" value="{csrf}">
<button class="danger" type="submit">Xoá</button></form></td></tr>""")
    table = ("<table><tr><th>Tên</th><th>Trạng thái</th><th>Số request</th><th>Giới hạn riêng (req/s)</th>"
             "<th>Tạo lúc</th><th></th></tr>" + "".join(rows) + "</table>") if rows else \
        '<p class="muted">Chưa có API key nào.</p>'

    checked = "checked" if st["require_api_key"] else ""
    body = f"""<div class="top"><div><h1>Paper Reader — Quản trị</h1>
<span class="muted">Đăng nhập: {e(sess['u'])} · Lưu trữ: {e(store.backend)} · <a href="/docs">API docs</a></span></div>
<form method="post" action="/admin/logout"><input type="hidden" name="csrf" value="{csrf}"><button class="ghost">Đăng xuất</button></form></div>
{warn_html}{msg}{key_box}
<div class="card"><h2>Giới hạn request</h2>
<form method="post" action="/admin/settings"><input type="hidden" name="csrf" value="{csrf}">
<div class="row"><div><label for="rps">Số request tối đa mỗi giây (cho mỗi API key)</label>
<input id="rps" name="rate_limit_per_second" type="number" min="1" max="1000" value="{st['rate_limit_per_second']}" required></div>
<div><label><input type="checkbox" name="require_api_key" value="1" {checked}> Bắt buộc API key khi gọi API</label>
<span class="muted">Tắt: ai cũng gọi được, giới hạn tính theo IP.</span></div>
<div style="flex:0"><button type="submit">Lưu cấu hình</button></div></div></form>
<p class="muted">Vượt giới hạn, API trả <code>429 Too Many Requests</code> kèm header <code>Retry-After</code>.
Key có "giới hạn riêng" sẽ dùng mức đó thay cho mức chung.</p></div>
<div class="card"><h2>Tạo API key cho bên thứ 3</h2>
<form method="post" action="/admin/keys"><input type="hidden" name="csrf" value="{csrf}">
<div class="row"><div><label for="n">Tên / đơn vị sử dụng</label><input id="n" name="name" type="text" maxlength="80" required placeholder="vd. n8n công ty"></div>
<div><label for="kr">Giới hạn riêng (req/s, bỏ trống = mức chung)</label><input id="kr" name="rps" type="number" min="1" max="1000"></div>
<div style="flex:0"><button type="submit">Tạo key</button></div></div></form></div>
<div class="card"><h2>Danh sách API key</h2>{table}</div>"""
    return _page("Quản trị Paper Reader", body)


async def _require(request: Request) -> tuple[dict | None, dict]:
    """Trả (session, form) nếu đăng nhập hợp lệ + CSRF đúng."""
    sess = _session(request)
    form = await _form(request) if request.method == "POST" else {}
    if not sess or (request.method == "POST" and not sec.check_csrf(sess, form.get("csrf"))):
        return None, form
    return sess, form


def _to_login() -> RedirectResponse:
    return RedirectResponse("/admin/login", status_code=303)


def _int_or_none(v: str | None, lo: int = 1, hi: int = 1000) -> int | None:
    try:
        n = int(str(v).strip())
    except (TypeError, ValueError):
        return None
    return max(lo, min(hi, n))


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------
@router.get("/login")
async def login_form(request: Request):
    if _session(request):
        return RedirectResponse("/admin", status_code=303)
    return _login_page()


@router.post("/login")
async def login_submit(request: Request):
    if not sec.admin_configured():
        return _login_page()
    store = get_store()
    allowed, _ = await store.hit(f"login:{client_ip(request)}", LOGIN_LIMIT, LOGIN_WINDOW_S)
    if not allowed:
        return _login_page("Thử đăng nhập quá nhiều lần. Vui lòng đợi vài phút.", 429)
    form = await _form(request)
    if not await sec.verify_captcha(form.get("captcha_token"), form.get("captcha"), store):
        return _login_page("Mã xác nhận không đúng hoặc đã hết hạn.", 400)
    if not sec.check_credentials(form.get("username", ""), form.get("password", "")):
        return _login_page("Sai tên đăng nhập hoặc mật khẩu.", 401)
    resp = RedirectResponse("/admin", status_code=303)
    resp.set_cookie(sec.SESSION_COOKIE, sec.new_session(form["username"]), max_age=sec.SESSION_MAX_AGE,
                    httponly=True, secure=_is_https(request), samesite="strict", path="/admin")
    return resp


@router.post("/logout")
async def logout(request: Request):
    resp = _to_login()
    resp.delete_cookie(sec.SESSION_COOKIE, path="/admin")
    return resp


@router.get("")
@router.get("/")
async def dashboard(request: Request):
    sess = _session(request)
    if not sess:
        return _to_login()
    return await _dashboard(request, sess)


@router.post("/settings")
async def save_settings(request: Request):
    sess, form = await _require(request)
    if not sess:
        return _to_login()
    rps = _int_or_none(form.get("rate_limit_per_second"))
    if rps is None:
        return await _dashboard(request, sess, error="Giới hạn request phải là số nguyên từ 1 đến 1000.")
    await get_store().update_settings(rate_limit_per_second=rps, require_api_key=form.get("require_api_key") == "1")
    return await _dashboard(request, sess, flash=f"Đã lưu: tối đa {rps} request/giây.")


@router.post("/keys")
async def create_key(request: Request):
    sess, form = await _require(request)
    if not sess:
        return _to_login()
    name = (form.get("name") or "").strip()
    if not name:
        return await _dashboard(request, sess, error="Cần nhập tên cho API key.")
    plain, rec = await get_store().create_key(name, _int_or_none(form.get("rps")))
    return await _dashboard(request, sess, flash=f"Đã tạo key cho “{rec['name']}”.", new_key=plain)


@router.post("/keys/{key_id}/toggle")
async def toggle_key(key_id: str, request: Request):
    sess, _ = await _require(request)
    if not sess:
        return _to_login()
    store = get_store()
    keys = {k["id"]: k for k in await store.list_keys()}
    if key_id in keys:
        await store.set_key_active(key_id, not keys[key_id]["active"])
    return RedirectResponse("/admin", status_code=303)


@router.post("/keys/{key_id}/rps")
async def key_rps(key_id: str, request: Request):
    sess, form = await _require(request)
    if not sess:
        return _to_login()
    await get_store().set_key_rps(key_id, _int_or_none(form.get("rps")))
    return RedirectResponse("/admin", status_code=303)


@router.post("/keys/{key_id}/delete")
async def delete_key(key_id: str, request: Request):
    sess, _ = await _require(request)
    if not sess:
        return _to_login()
    await get_store().delete_key(key_id)
    return RedirectResponse("/admin", status_code=303)
