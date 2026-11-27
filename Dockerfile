# Deploy lên Render / Railway / Fly.io / VPS — nơi chạy được trình duyệt thật.
FROM python:3.12-slim

WORKDIR /app
COPY requirements.txt .
# Cài thư viện Python + Chromium kèm toàn bộ thư viện hệ thống mà Chromium cần
RUN pip install --no-cache-dir -r requirements.txt \
 && python -m playwright install --with-deps chromium \
 && rm -rf /var/lib/apt/lists/*
COPY *.py ./

ENV HOST=0.0.0.0 \
    PORT=8765 \
    PYTHONUNBUFFERED=1
EXPOSE 8765
CMD ["python", "server.py"]
