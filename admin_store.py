"""
admin_store.py — Lưu trữ cho phần quản trị: API key của bên thứ 3, cấu hình rate limit, bộ đếm.

Hai backend:
  - Redis (Upstash REST)  : dùng khi có KV_REST_API_URL + KV_REST_API_TOKEN (hoặc UPSTASH_REDIS_REST_URL/TOKEN).
                            BẮT BUỘC khi chạy trên Vercel, vì hàm serverless không có ổ đĩa bền vững
                            và nhiều instance chạy song song cần chung bộ đếm rate limit.
  - File JSON             : dùng khi chạy local (data/store.json). Rate limit đếm trong bộ nhớ tiến trình.

API key chỉ lưu dạng SHA-256 — bản rõ chỉ hiện 1 lần lúc tạo.
"""
from __future__ import annotations

import hashlib
import json
import os
import secrets
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

import httpx

DEFAULT_SETTINGS = {
    "rate_limit_per_second": 5,  # số request tối đa / giây cho mỗi API key (hoặc mỗi IP nếu không dùng key)
    "require_api_key": True,     # bắt buộc X-API-Key khi gọi API
}
PREFIX = "pr:"


def _now() -> int:
    return int(time.time())


def hash_key(plain: str) -> str:
    return hashlib.sha256(plain.encode()).hexdigest()


def new_plain_key() -> str:
    return "pr_" + secrets.token_urlsafe(32)


# ---------------------------------------------------------------------------
# Backend Redis qua Upstash REST API (không cần thư viện redis, chỉ cần httpx)
# ---------------------------------------------------------------------------
class RedisStore:
    backend = "redis"

    def __init__(self, url: str, token: str):
        self.url = url.rstrip("/")
        self.headers = {"Authorization": f"Bearer {token}"}

    async def _pipe(self, *cmds: list) -> list:
        # Mỗi lần gọi tạo client mới: an toàn khi serverless đổi event loop giữa các request
        async with httpx.AsyncClient(timeout=10) as c:
            r = await c.post(f"{self.url}/pipeline", headers=self.headers, json=list(cmds))
            r.raise_for_status()
            out = r.json()
        for item in out:
            if "error" in item:
                raise RuntimeError(f"Redis error: {item['error']}")
        return [item.get("result") for item in out]

    async def get_json(self, key: str) -> Any:
        (v,) = await self._pipe(["GET", PREFIX + key])
        return json.loads(v) if v else None

    async def set_json(self, key: str, value: Any) -> None:
        await self._pipe(["SET", PREFIX + key, json.dumps(value, ensure_ascii=False)])

    async def hgetall(self, key: str) -> dict[str, Any]:
        (flat,) = await self._pipe(["HGETALL", PREFIX + key])
        flat = flat or []
        return {flat[i]: json.loads(flat[i + 1]) for i in range(0, len(flat), 2)}

    async def hset(self, key: str, field: str, value: Any) -> None:
        await self._pipe(["HSET", PREFIX + key, field, json.dumps(value, ensure_ascii=False)])

    async def hdel(self, key: str, field: str) -> None:
        await self._pipe(["HDEL", PREFIX + key, field])

    async def incr_window(self, key: str, window_s: int) -> int:
        """Bộ đếm cửa sổ cố định: INCR + EXPIRE trong 1 lần gọi."""
        count, _ = await self._pipe(["INCR", PREFIX + key], ["EXPIRE", PREFIX + key, window_s + 1])
        return int(count)

    async def incr(self, key: str) -> int:
        (v,) = await self._pipe(["INCR", PREFIX + key])
        return int(v)

    async def get_int(self, key: str) -> int:
        (v,) = await self._pipe(["GET", PREFIX + key])
        return int(v or 0)

    async def set_once(self, key: str, ttl_s: int) -> bool:
        """SET NX EX: True nếu đây là lần đầu (dùng chống dùng lại CAPTCHA)."""
        (v,) = await self._pipe(["SET", PREFIX + key, "1", "NX", "EX", ttl_s])
        return v == "OK"

    async def set_str(self, key: str, value: str, ttl_s: int | None = None) -> None:
        cmd = ["SET", PREFIX + key, value] + (["EX", ttl_s] if ttl_s else [])
        await self._pipe(cmd)

    async def get_str(self, key: str) -> str | None:
        (v,) = await self._pipe(["GET", PREFIX + key])
        return v

    async def delete(self, key: str) -> None:
        await self._pipe(["DEL", PREFIX + key])


# ---------------------------------------------------------------------------
# Backend file JSON (local dev)
# ---------------------------------------------------------------------------
class FileStore:
    backend = "file"

    def __init__(self, path: Path):
        self.path = path
        self._lock = threading.Lock()
        self._counters: dict[str, tuple[int, float]] = {}  # key -> (count, expire_at)

    def _load(self) -> dict:
        try:
            return json.loads(self.path.read_text(encoding="utf-8"))
        except (FileNotFoundError, json.JSONDecodeError):
            return {}

    def _save(self, data: dict) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(self.path)

    async def get_json(self, key: str) -> Any:
        with self._lock:
            return self._load().get(key)

    async def set_json(self, key: str, value: Any) -> None:
        with self._lock:
            d = self._load()
            d[key] = value
            self._save(d)

    async def hgetall(self, key: str) -> dict[str, Any]:
        with self._lock:
            return dict(self._load().get(key) or {})

    async def hset(self, key: str, field: str, value: Any) -> None:
        with self._lock:
            d = self._load()
            d.setdefault(key, {})[field] = value
            self._save(d)

    async def hdel(self, key: str, field: str) -> None:
        with self._lock:
            d = self._load()
            (d.get(key) or {}).pop(field, None)
            self._save(d)

    def _counter(self, key: str, ttl: float | None, inc: int) -> int:
        now = time.monotonic()
        with self._lock:
            # dọn bộ đếm hết hạn để không phình bộ nhớ
            if len(self._counters) > 10000:
                self._counters = {k: v for k, v in self._counters.items() if v[1] > now}
            count, exp = self._counters.get(key, (0, float("inf")))
            if exp <= now:
                count, exp = 0, float("inf")
            count += inc
            if ttl is not None and exp == float("inf"):
                exp = now + ttl
            self._counters[key] = (count, exp)
            return count

    async def incr_window(self, key: str, window_s: int) -> int:
        return self._counter(key, window_s + 1, 1)

    async def incr(self, key: str) -> int:
        with self._lock:
            d = self._load()
            d["counters"] = d.get("counters") or {}
            d["counters"][key] = int(d["counters"].get(key, 0)) + 1
            self._save(d)
            return d["counters"][key]

    async def get_int(self, key: str) -> int:
        with self._lock:
            return int((self._load().get("counters") or {}).get(key, 0))

    async def set_once(self, key: str, ttl_s: int) -> bool:
        return self._counter("once:" + key, ttl_s, 1) == 1

    async def set_str(self, key: str, value: str, ttl_s: int | None = None) -> None:
        await self.set_json("str:" + key, value)

    async def get_str(self, key: str) -> str | None:
        return await self.get_json("str:" + key)

    async def delete(self, key: str) -> None:
        with self._lock:
            d = self._load()
            d.pop("str:" + key, None)
            d.pop(key, None)
            self._save(d)


# ---------------------------------------------------------------------------
# Lớp nghiệp vụ dùng chung cho cả 2 backend
# ---------------------------------------------------------------------------
class AdminStore:
    def __init__(self, raw):
        self.raw = raw

    @property
    def backend(self) -> str:
        return self.raw.backend

    @property
    def persistent(self) -> bool:
        """File JSON trên Vercel nằm ở /tmp -> mất khi instance tắt, không dùng chung giữa instance."""
        return self.raw.backend == "redis" or not os.getenv("VERCEL")

    # ---- Cấu hình
    async def get_settings(self) -> dict:
        s = dict(DEFAULT_SETTINGS)
        s.update(await self.raw.get_json("settings") or {})
        return s

    async def update_settings(self, **changes) -> dict:
        s = await self.get_settings()
        s.update({k: v for k, v in changes.items() if k in DEFAULT_SETTINGS})
        await self.raw.set_json("settings", s)
        return s

    # ---- API key
    async def list_keys(self) -> list[dict]:
        keys = list((await self.raw.hgetall("keys")).values())
        for k in keys:
            k["usage"] = await self.raw.get_int(f"usage:{k['id']}")
        return sorted(keys, key=lambda k: k["created_at"], reverse=True)

    async def create_key(self, name: str, rps: int | None = None) -> tuple[str, dict]:
        plain = new_plain_key()
        rec = {
            "id": secrets.token_hex(6),
            "name": name.strip()[:80] or "không tên",
            "prefix": plain[:10] + "…",
            "hash": hash_key(plain),
            "rps": rps,              # None = dùng mức chung
            "active": True,
            "created_at": _now(),
        }
        await self.raw.hset("keys", rec["id"], rec)
        await self.raw.set_str(f"kh:{rec['hash']}", rec["id"])
        return plain, rec

    async def set_key_active(self, key_id: str, active: bool) -> None:
        keys = await self.raw.hgetall("keys")
        if key_id in keys:
            keys[key_id]["active"] = active
            await self.raw.hset("keys", key_id, keys[key_id])

    async def set_key_rps(self, key_id: str, rps: int | None) -> None:
        keys = await self.raw.hgetall("keys")
        if key_id in keys:
            keys[key_id]["rps"] = rps
            await self.raw.hset("keys", key_id, keys[key_id])

    async def delete_key(self, key_id: str) -> None:
        keys = await self.raw.hgetall("keys")
        if key_id in keys:
            await self.raw.delete(f"kh:{keys[key_id]['hash']}")
            await self.raw.hdel("keys", key_id)

    async def lookup_key(self, plain: str) -> dict | None:
        if not plain:
            return None
        key_id = await self.raw.get_str(f"kh:{hash_key(plain)}")
        if not key_id:
            return None
        rec = (await self.raw.hgetall("keys")).get(key_id)
        return rec if rec and rec.get("active") else None

    async def count_usage(self, key_id: str) -> None:
        await self.raw.incr(f"usage:{key_id}")

    # ---- Rate limit (cửa sổ cố định theo giây)
    async def hit(self, bucket: str, limit: int, window_s: int = 1) -> tuple[bool, int]:
        window = _now() // window_s
        count = await self.raw.incr_window(f"rl:{bucket}:{window}", window_s)
        return count <= limit, count

    async def use_once(self, token_id: str, ttl_s: int) -> bool:
        return await self.raw.set_once(f"once:{token_id}", ttl_s)


_store: AdminStore | None = None


def get_store() -> AdminStore:
    global _store
    if _store is None:
        url = os.getenv("KV_REST_API_URL") or os.getenv("UPSTASH_REDIS_REST_URL")
        token = os.getenv("KV_REST_API_TOKEN") or os.getenv("UPSTASH_REDIS_REST_TOKEN")
        if url and token:
            _store = AdminStore(RedisStore(url, token))
        else:
            default_dir = Path(tempfile.gettempdir()) / "paper-reader" if os.getenv("VERCEL") \
                else Path(__file__).resolve().parent / "data"
            path = Path(os.getenv("PAPER_READER_DATA_DIR", default_dir)) / "store.json"
            _store = AdminStore(FileStore(path))
    return _store
