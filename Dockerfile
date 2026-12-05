FROM dhi.io/python:3.12-debian13-dev@sha256:696f343916948987f54df49ca17540090e455018d0f66a7d7f0d3fbcfeccf6c7 AS build
USER root
WORKDIR /app

COPY requirements.txt .
RUN python3 -m venv /opt/venv \
    && /opt/venv/bin/python -m pip install --no-cache-dir -r requirements.txt \
    && /opt/venv/bin/python -m pip uninstall -y pip \
    && mkdir -p /mounts/data /mounts/reply_examples
RUN apt-get update \
    && apt-get install -y --no-install-recommends dash \
    && rm -rf /var/lib/apt/lists/*

FROM dhi.io/python:3.12-debian13@sha256:f15f781e36b500ea418b45873c1b93327b3adbea5b3e38abbe3987c9fd75ec27
ENV PATH="/opt/venv/bin:$PATH" \
    HOME=/tmp \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1
WORKDIR /app

COPY --from=build /opt/venv /opt/venv
COPY --from=build --chown=1000:1000 /mounts/ /app/
COPY app/ ./app/

# Existing tenant Compose files use nice and shell-form worker health checks.
COPY --from=build /usr/bin/nice /usr/bin/nice
COPY --from=build /usr/bin/dash /bin/sh

# The service only runs gunicorn; it never installs packages. The base image
# ships pip, setuptools and wheel (Debian python3-* packages) that Docker Scout
# flags with 6 high CVEs (build 128). Delete the files and their dpkg status
# entries so the scanner no longer reports them. The runtime image has no
# coreutils, so do it with the interpreter.
USER 0:0
RUN ["python", "-c", "import glob, shutil, os; pats = ['/usr/lib/python3/dist-packages/pip*', '/usr/lib/python3/dist-packages/setuptools*', '/usr/lib/python3/dist-packages/wheel*', '/usr/lib/python3/dist-packages/pkg_resources*', '/usr/share/python-wheels/*', '/var/lib/dpkg/status.d/python3-pip*', '/var/lib/dpkg/status.d/python3-setuptools*', '/var/lib/dpkg/status.d/python3-wheel*']; [shutil.rmtree(p) if os.path.isdir(p) else os.remove(p) for pat in pats for p in glob.glob(pat)]"]
USER 1000:1000

EXPOSE 9001
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:9001/api/health', timeout=3)"]

ENTRYPOINT []
# One worker owns the SQLite webhook queue; do not scale workers or replicas.
CMD ["gunicorn", "--workers", "1", "--threads", "4", "--bind", "0.0.0.0:9001", "--access-logfile", "-", "--error-logfile", "-", "app.dashboard:create_serving_app()"]
