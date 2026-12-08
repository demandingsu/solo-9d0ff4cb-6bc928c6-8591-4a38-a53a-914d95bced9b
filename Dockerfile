FROM python:3.11-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    TZ=UTC

WORKDIR /app

# 先装依赖 (利用层缓存)
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

# 服务代码与随附样例 (完好 + 损坏)
COPY app ./app
COPY samples ./samples
COPY scripts ./scripts

# 运行期数据目录 (last-good 包与元数据), Compose 中挂载卷
RUN mkdir -p /data/merged

EXPOSE 8000

HEALTHCHECK --interval=10s --timeout=5s --start-period=5s --retries=5 \
    CMD python -c "import urllib.request; r=urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=3); raise SystemExit(0 if r.status==200 else 1)"

CMD ["sh", "-c", "uvicorn app.main:app --host ${HOST:-0.0.0.0} --port ${PORT:-8000}"]
