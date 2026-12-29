FROM python@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016
COPY node /usr/local/bin/node
RUN sed -i 's|http://deb.debian.org|https://deb.debian.org|g' /etc/apt/sources.list.d/debian.sources \
 && apt-get update && apt-get install -y --no-install-recommends git rustc cargo gcc libc6-dev \
 && rm -rf /var/lib/apt/lists/* \
 && pip install --no-cache-dir --disable-pip-version-check mcp==2.3.0 \
 && node --version && git --version && cargo --version && rustc --version
COPY tools.py snapshot.py /opt/programming/
ENV HOME=/tmp PYTHONDONTWRITEBYTECODE=1 \
    CARGO_NET_OFFLINE=true CARGO_TARGET_DIR=/tmp/eva-target CARGO_INCREMENTAL=0
USER 10001:10001
WORKDIR /workspace
ENTRYPOINT ["python", "-I", "-B", "/opt/programming/tools.py"]
