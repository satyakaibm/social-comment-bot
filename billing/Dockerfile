FROM dhi.io/python:3.12-debian13-dev@sha256:696f343916948987f54df49ca17540090e455018d0f66a7d7f0d3fbcfeccf6c7 AS build
USER root
WORKDIR /app

# docker CLI + compose plugin only (no daemon) -- this container talks to the
# host's Docker daemon over the bind-mounted socket to start/stop sibling
# tenant Compose projects. Same install source as terraform/startup-script.sh.
RUN apt-get update && apt-get install -y --no-install-recommends ca-certificates curl gnupg \
    && install -m 0755 -d /etc/apt/keyrings \
    && curl -fsSL https://download.docker.com/linux/debian/gpg | gpg --dearmor -o /etc/apt/keyrings/docker.gpg \
    && chmod a+r /etc/apt/keyrings/docker.gpg \
    && echo "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/docker.gpg] https://download.docker.com/linux/debian trixie stable" \
        > /etc/apt/sources.list.d/docker.list \
    && apt-get update && apt-get install -y --no-install-recommends docker-ce-cli docker-compose-plugin \
    && rm -rf /var/lib/apt/lists/*

COPY billing/requirements.txt ./billing-requirements.txt
RUN python3 -m venv /opt/venv \
    && /opt/venv/bin/python -m pip install --no-cache-dir -r billing-requirements.txt

FROM dhi.io/python:3.12-debian13@sha256:f15f781e36b500ea418b45873c1b93327b3adbea5b3e38abbe3987c9fd75ec27
ENV PATH="/opt/venv/bin:$PATH" \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1
WORKDIR /app

COPY --from=build /opt/venv /opt/venv
COPY --from=build /usr/bin/docker /usr/bin/docker
COPY --from=build /usr/libexec/docker/cli-plugins/docker-compose /usr/libexec/docker/cli-plugins/docker-compose

# Billing manages tenant containers through the host Docker socket.
USER 0:0
ENTRYPOINT []

# Reuse the bot’s password and security-header helpers.
COPY app/__init__.py app/password_policy.py app/security_headers.py ./app/
COPY billing/ ./billing/

EXPOSE 9000
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:9000/api/health', timeout=3)"]

CMD ["gunicorn", "--workers", "1", "--threads", "4", "--bind", "0.0.0.0:9000", "--access-logfile", "-", "--error-logfile", "-", "billing.app:create_serving_app()"]
