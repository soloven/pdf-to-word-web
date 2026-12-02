# 使用 Python 3.11 輕量映像（PyMuPDF 與 OpenCV 皆有穩定預編譯 wheel，建置快速）
FROM python:3.11-slim

# 避免產生 .pyc 檔並即時輸出日誌
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PORT=8000

WORKDIR /app

# 安裝 OpenCV / PyMuPDF 在精簡 Linux 容器中所需的系統函式庫
RUN apt-get update && apt-get install -y --no-install-recommends \
    libglib2.0-0 \
    libgomp1 \
    && rm -rf /var/lib/apt/lists/*

# 先安裝 Python 套件以善用 Docker 快取
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# 複製應用程式原始碼
COPY main.py .
COPY templates ./templates

EXPOSE 8000

# 動態讀取雲端平台注入的 PORT 環境變數（Render / Railway / Fly.io 皆通用）
CMD ["sh", "-c", "uvicorn main:app --host 0.0.0.0 --port ${PORT:-8000}"]
