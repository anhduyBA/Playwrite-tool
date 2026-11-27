"""
serverless_chromium.py — Chạy Chromium headless NGAY BÊN TRONG hàm serverless (Vercel / AWS Lambda).

Dùng bản Chromium đóng gói sẵn cho serverless của dự án @sparticuz/chromium
(https://github.com/Sparticuz/chromium). Bản "pack" gồm:
    chromium.br          -> /tmp/chromium            (binary chrome-headless-shell, nén brotli)
    fonts.tar.br         -> /tmp/fonts/              (font + fontconfig)
    swiftshader.tar.br   -> /tmp/                    (đồ hoạ phần mềm SwiftShader cho headless)
    al2023.tar.br        -> /tmp/al2023/lib          (thư viện hệ thống: libnss3, libgbm, ...)

Ở cold start, module tải file pack (~78MB) từ GitHub Releases, kiểm tra SHA-256, giải nén vào /tmp
rồi xoá file pack. Các request sau trên cùng instance dùng lại /tmp/chromium (không tải lại).

Biến môi trường:
    SERVERLESS_CHROMIUM_URL     URL file pack (.tar). Mặc định: bản v158.0.0 x64 trên GitHub.
    SERVERLESS_CHROMIUM_SHA256  SHA-256 của file pack (bắt buộc khớp nếu đặt URL tuỳ chỉnh).
                                Đặt "skip" để bỏ kiểm tra (không khuyến khích).
"""
from __future__ import annotations

import hashlib
import os
import shutil
import tarfile
import tempfile
import threading
import urllib.request
from pathlib import Path

DEFAULT_PACK_URL = (
    "https://github.com/Sparticuz/chromium/releases/download/v158.0.0/chromium-v158.0.0-pack.x64.tar"
)
# Digest công bố trên GitHub Releases cho file trên
DEFAULT_PACK_SHA256 = "aa92377c9395bb548b76188ad49dd9d841e90484671b9beb53f40c1b789ff8e9"

TMP = Path(tempfile.gettempdir())
CHROMIUM_BIN = TMP / "chromium"
FONTS_DIR = TMP / "fonts"
LIB_DIR = TMP / "al2023" / "lib"
_lock = threading.Lock()

# Cờ khuyến nghị cho môi trường serverless (rút từ @sparticuz/chromium, bỏ các cờ hạ bảo mật
# như --disable-web-security vì tool này không cần).
CHROMIUM_ARGS = [
    "--no-sandbox",
    "--no-zygote",
    "--disable-setuid-sandbox",
    "--disable-dev-shm-usage",
    "--in-process-gpu",
    "--ignore-gpu-blocklist",
    # Đồ hoạ phần mềm SwANGLE (ANGLE + SwiftShader) — thiếu là Chromium sập khi mở trang
    "--use-gl=angle",
    "--use-angle=swiftshader",
    "--enable-unsafe-swiftshader",
    "--disable-domain-reliability",
    "--disable-print-preview",
    "--disk-cache-size=33554432",
    "--no-default-browser-check",
    "--no-pings",
    "--font-render-hinting=none",
    "--disable-features=AudioServiceOutOfProcess,IsolateOrigins,site-per-process",
]


def is_serverless() -> bool:
    """Nhận diện đang chạy trên Vercel / AWS Lambda (Linux), hoặc ép bật bằng biến môi trường."""
    if os.getenv("PAPER_READER_SERVERLESS_CHROMIUM", "").lower() in ("1", "true", "yes"):
        return True
    return os.name == "posix" and bool(os.getenv("VERCEL") or os.getenv("AWS_LAMBDA_FUNCTION_NAME"))


BUNDLED_LIB_DIR = Path(__file__).resolve().parent / "lib"  # chứa libatomic.so.1 cho Node driver


def _prepend_ld_path(env: dict, *dirs: Path | str) -> None:
    parts = [str(d) for d in dirs] + [p for p in env.get("LD_LIBRARY_PATH", "").split(":") if p]
    env["LD_LIBRARY_PATH"] = ":".join(dict.fromkeys(parts))  # bỏ trùng, giữ thứ tự


def prepare_process_env() -> None:
    """Thêm thư viện kèm theo vào LD_LIBRARY_PATH của chính tiến trình Python, để tiến trình con
    (Node driver của Playwright) kế thừa được."""
    if BUNDLED_LIB_DIR.exists():
        _prepend_ld_path(os.environ, BUNDLED_LIB_DIR)
    os.environ.setdefault("HOME", str(TMP))


def _brotli_to_file(src: Path, dst: Path) -> None:
    """Giải nén brotli dạng stream (không nạp cả file vào RAM)."""
    import brotli  # import muộn: chỉ cần trên serverless

    d = brotli.Decompressor()
    with open(src, "rb") as fi, open(dst, "wb") as fo:
        while chunk := fi.read(1 << 20):
            fo.write(d.process(chunk))


def _extract_tar_br(src: Path, dest: Path) -> None:
    """Giải nén file .tar.br vào thư mục dest (qua file tạm để giữ RAM thấp)."""
    tmp_tar = src.with_suffix("")  # x.tar.br -> x.tar
    _brotli_to_file(src, tmp_tar)
    dest.mkdir(parents=True, exist_ok=True)
    with tarfile.open(tmp_tar) as tf:
        tf.extractall(dest, filter="data")  # filter="data" chặn path traversal / symlink độc
    tmp_tar.unlink(missing_ok=True)


def _download(url: str, dst: Path, expected_sha: str) -> None:
    h = hashlib.sha256()
    req = urllib.request.Request(url, headers={"User-Agent": "paper-reader/1.0"})
    with urllib.request.urlopen(req, timeout=120) as r, open(dst, "wb") as f:
        while chunk := r.read(1 << 20):
            h.update(chunk)
            f.write(chunk)
    if expected_sha.lower() != "skip" and h.hexdigest() != expected_sha.lower():
        dst.unlink(missing_ok=True)
        raise RuntimeError(f"SHA-256 của gói Chromium không khớp (nhận {h.hexdigest()}).")


def ensure_chromium() -> tuple[str, list[str], dict[str, str]]:
    """Đảm bảo Chromium đã có trong /tmp. Trả về (executable_path, args, env) cho Playwright launch."""
    with _lock:
        if not (CHROMIUM_BIN.exists() and LIB_DIR.exists() and (TMP / "libGLESv2.so").exists()):
            url = os.getenv("SERVERLESS_CHROMIUM_URL", DEFAULT_PACK_URL)
            sha = os.getenv("SERVERLESS_CHROMIUM_SHA256",
                            DEFAULT_PACK_SHA256 if url == DEFAULT_PACK_URL else "")
            if not sha:
                raise RuntimeError("Đặt SERVERLESS_CHROMIUM_SHA256 khi dùng SERVERLESS_CHROMIUM_URL tuỳ chỉnh.")

            work = TMP / "chromium-pack"
            shutil.rmtree(work, ignore_errors=True)
            work.mkdir(parents=True)
            pack = work / "pack.tar"
            try:
                _download(url, pack, sha)
                with tarfile.open(pack) as tf:
                    tf.extractall(work, filter="data")
                pack.unlink()  # giải phóng ~78MB trong /tmp

                def find(name: str) -> Path:
                    hit = next(work.rglob(name), None)
                    if hit is None:
                        raise RuntimeError(f"Gói Chromium thiếu file {name}")
                    return hit

                _brotli_to_file(find("chromium.br"), CHROMIUM_BIN)
                CHROMIUM_BIN.chmod(0o700)
                _extract_tar_br(find("fonts.tar.br"), FONTS_DIR)
                _extract_tar_br(find("swiftshader.tar.br"), TMP)  # libGLESv2.so, libEGL.so, ...
                _extract_tar_br(find("al2023.tar.br"), TMP / "al2023")
            except Exception:
                CHROMIUM_BIN.unlink(missing_ok=True)
                raise
            finally:
                shutil.rmtree(work, ignore_errors=True)

    # al2023.tar.br có thể giải nén ra al2023/lib hoặc lib/ — tìm thư mục chứa libnss3
    lib_dir = next((p.parent for p in (TMP / "al2023").rglob("libnss3.so*")), LIB_DIR)
    env = dict(os.environ)
    _prepend_ld_path(env, lib_dir, BUNDLED_LIB_DIR)
    env.setdefault("FONTCONFIG_PATH", str(FONTS_DIR))
    env.setdefault("HOME", str(TMP))
    return str(CHROMIUM_BIN), CHROMIUM_ARGS, env
