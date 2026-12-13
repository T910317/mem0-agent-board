# 圓桌轉送站（大腦）。docker compose --profile relay up -d --build 會建這個映像；單獨跑見 README.md。
# 基底映像釘到摘要（V4.3 審查 E12）：標籤可以被改指向別的內容，摘要不行；要升級就換成新的摘要
FROM python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016
WORKDIR /app
RUN pip install --no-cache-dir httpx==0.28.1
COPY relay.py entrypoint.sh ./
# 轉送站用這個沒有特權的帳號跑；不寫 USER，因為 entrypoint.sh 要先以 root 把掛進來的資料夾擁有者改對，再降成它
RUN groupadd --gid 10001 relay \
 && useradd --uid 10001 --gid 10001 --no-create-home --home-dir /tmp --shell /usr/sbin/nologin relay
ENV PYTHONUNBUFFERED=1 \
    RELAY_BIND=0.0.0.0 \
    RELAY_PORT=8891 \
    RELAY_DATA=/data/relay \
    ROUTES_FILE=/data/ui/session-routes.json \
    POLL_SECONDS=30
EXPOSE 8891
HEALTHCHECK --interval=30s --timeout=5s --retries=3 \
  CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8891/health', timeout=4)"]
CMD ["sh", "/app/entrypoint.sh"]
