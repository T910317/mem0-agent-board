# 基底映像釘到摘要（V4.3 審查 E12）：標籤可以被改指向別的內容，摘要不行；要升級就換成新的摘要
FROM python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY server.py experience_store.py store.py monitor.py monitor_eval.py usage.py session_lookup.py diagnostics.py http_pool.py op_ledger.py entrypoint.sh ./
# 伺服器用這個沒有特權的帳號跑；不寫 USER，因為 entrypoint.sh 要先以 root 把掛進來的資料夾擁有者改對，再降成它
RUN groupadd --gid 10001 roundtable \
 && useradd --uid 10001 --gid 10001 --no-create-home --home-dir /tmp --shell /usr/sbin/nologin roundtable
# 建置時的提交編號，帶權杖的 /health 會回（./install.sh 會自動帶；自己 docker compose build 沒帶就是 unknown）
ARG RT_COMMIT=unknown
ENV PYTHONUNBUFFERED=1 RT_COMMIT=$RT_COMMIT
EXPOSE 8890
CMD ["sh", "/app/entrypoint.sh"]
