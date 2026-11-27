"""
Entry point cho Vercel (Python runtime). Vercel tìm biến `app` (ASGI) trong file này.

Lưu ý: Vercel KHÔNG có sẵn Chromium. Để /read, /pdf và search nguồn "springer" hoạt động,
hãy đặt biến môi trường BROWSER_WS_ENDPOINT trỏ tới một trình duyệt từ xa (vd. Browserless).
Các nguồn search "openalex", "arxiv" dùng API nên chạy được mà không cần trình duyệt.
"""
import os
import sys

# Cho phép import paper_reader.py và server.py ở thư mục gốc dự án
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from server import app  # noqa: E402,F401
