# 基底映像釘到摘要（V4.3 審查 E12）：標籤可以被改指向別的內容，摘要不行；要升級就換成新的摘要
FROM python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016
WORKDIR /app
# 一次性 SSH 鑰匙（ssh_cert_request）用 ssh-keygen 簽憑證；只要用戶端那一包，不裝 sshd
RUN apt-get update && apt-get install -y --no-install-recommends openssh-client && rm -rf /var/lib/apt/lists/*
COPY requirements.txt constraints.txt ./
RUN pip install --no-cache-dir -r requirements.txt -c constraints.txt && pip check
COPY server.py experience_store.py store.py monitor.py monitor_eval.py usage.py session_lookup.py diagnostics.py http_pool.py op_ledger.py skill_hub.py lessons.py curation.py ssh_keys.py ssh_certs.py pve_snap.py filebox.py local_llm.py machine_versions.py prices.json entrypoint.sh ./
COPY experience-notes.js ./
# 建置時的提交編號，帶權杖的 /health 會回（./install.sh 會自動帶；自己 docker compose build 沒帶就是 unknown）
ARG RT_COMMIT=unknown
COPY project_refs.py ./
ENV PYTHONUNBUFFERED=1 RT_COMMIT=$RT_COMMIT
COPY secret_rules.py write_log.py ./
EXPOSE 8890
CMD ["sh", "/app/entrypoint.sh"]
