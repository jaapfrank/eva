ARG SOURCE_COMMIT
ARG SOURCE_DATE_EPOCH
FROM docker.io/library/python@sha256:935c3c5b12357a7e10caa9c1e6ca5692344d97cf229832ef584be2cec9fc03df AS build

ARG SOURCE_COMMIT
ARG SOURCE_DATE_EPOCH
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONPATH=/opt/eva/src:/opt/eva \
    PYTHONUNBUFFERED=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    SOURCE_DATE_EPOCH=${SOURCE_DATE_EPOCH}

WORKDIR /opt/eva

LABEL io.eva2.source-commit=${SOURCE_COMMIT} \
      io.eva2.source-date-epoch=${SOURCE_DATE_EPOCH} \
      io.eva2.source-refresh="git-archive-v1"

COPY deploy/requirements-4d.lock ./deploy/requirements-4d.lock
COPY deploy/requirements-optional-models.lock ./deploy/requirements-optional-models.lock
ARG INSTALL_OPTIONAL_MODELS=0
COPY wheelhouse ./wheelhouse
# Same verified binaries as the appliance, provided in the offline context.
COPY deploy/appliance/runtime-linux-x86_64.sha256 ./runtime-linux-x86_64.sha256
COPY rust-runtime/eva_dialogue_rs.so rust-runtime/eva_text_rs.so ./
RUN grep -E '^[0-9a-f]{64}  eva_(dialogue|text)_rs[.]so$' runtime-linux-x86_64.sha256 > modules.sha256 \
    && test "$(wc -l < modules.sha256)" = 2 && sha256sum --strict -c modules.sha256
COPY pyproject.toml ./pyproject.toml
COPY src ./src
RUN python -m pip install --no-cache-dir --no-index --only-binary=:all: --find-links=./wheelhouse --require-hashes -r deploy/requirements-4d.lock \
    && if [ "$INSTALL_OPTIONAL_MODELS" = "1" ]; then python -m pip install --no-cache-dir --no-index --only-binary=:all: --find-links=./wheelhouse --require-hashes -r deploy/requirements-optional-models.lock; fi \
    && python -m pip install --no-cache-dir --no-index --no-deps --no-build-isolation . \
    && python -c "from eva.application.task_runtime import require_runtime; require_runtime(); from eva.application.skill_packages import AgentSkillPackage; from eva.providers.bundled import bundled_provider_factories; factories=bundled_provider_factories(); assert any(factory.provider_id == 'mcp_gateway' for factory in factories)" \
    && python -m pip check \
    && python -m pip uninstall -y pip wheel \
    && python -c "import importlib.util; assert importlib.util.find_spec('pip') is None; assert importlib.util.find_spec('wheel') is None" \
    && rm -rf ./build ./wheelhouse ./*.egg-info ./src/*.egg-info

COPY deploy/alembic.ini ./deploy/alembic.ini
COPY deploy/migrations ./deploy/migrations
COPY deploy/schemas ./deploy/schemas

FROM docker.io/library/python@sha256:09f7da3bc104798d0afb40bc08d23ab2da20a76130cec1f2ef170848f5d85217 AS runtime_libs

FROM gcr.io/distroless/cc-debian13@sha256:9b615fff20e1a4fad29c2b30562580b212c7dd5e2225236735cca0070ed11c78

ARG SOURCE_COMMIT
ARG SOURCE_DATE_EPOCH
ENV PYTHONDONTWRITEBYTECODE=1 \
    LD_LIBRARY_PATH=/usr/local/lib \
    PYTHONPATH=/opt/eva/src:/opt/eva \
    PYTHONUNBUFFERED=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PATH=/usr/local/bin:/usr/bin \
    SOURCE_DATE_EPOCH=${SOURCE_DATE_EPOCH}

WORKDIR /opt/eva

LABEL io.eva2.source-commit=${SOURCE_COMMIT} \
      io.eva2.source-date-epoch=${SOURCE_DATE_EPOCH} \
      io.eva2.source-refresh="git-archive-v1"

# Keep build-only Debian packages out of the released runtime. /usr/local
# contains the complete pinned CPython 3.12 installation and its sealed wheels.
COPY --from=build /usr/local /usr/local
COPY --from=build /opt/eva /opt/eva
# Python's _ctypes and bundled libpq need these two runtime libraries. They
# come from the separately pinned Python 3.12 runtime-libraries stage.
COPY --from=runtime_libs /usr/lib/x86_64-linux-gnu/libffi.so.8* /usr/lib/x86_64-linux-gnu/
COPY --from=runtime_libs /usr/lib/x86_64-linux-gnu/libz.so.1* /usr/lib/x86_64-linux-gnu/

# Fresh named work volumes inherit this private optional-settings directory.
RUN ["/usr/local/bin/python", "-c", "from pathlib import Path; import os; p=Path('/var/lib/eva/work/model-providers'); p.mkdir(mode=0o700, parents=True, exist_ok=True); os.chown(p,65532,65532)"]

USER 65532:65532
EXPOSE 8080

HEALTHCHECK --interval=10s --timeout=3s --retries=6 \
  CMD ["/usr/local/bin/python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8080/healthz', timeout=2).read()"]

ENTRYPOINT ["/usr/local/bin/python"]
CMD ["-m", "uvicorn", "eva.bootstrap.runtime:create_runtime_app", "--factory", "--host", "0.0.0.0", "--port", "8080", "--no-access-log"]
