# A clean Compose build, separate from the sealed production image build.
FROM python:3.12.16-slim-bookworm AS build
WORKDIR /build
COPY pyproject.toml .
COPY src src
RUN python -m pip wheel --wheel-dir /wheels . \
    && sha256sum /wheels/eva2_living_core-*.whl | cut -d ' ' -f 1 > /wheels/eva-release.sha256

FROM python:3.12.16-slim-bookworm
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
WORKDIR /opt/eva
COPY --from=build /wheels /wheels
RUN python -m pip install --no-index --find-links=/wheels /wheels/eva2_living_core-*.whl \
    && python -m pip check \
    && cp /wheels/eva-release.sha256 /opt/eva/eva-release.sha256 \
    && rm -rf /wheels
# Source-backed static assets include the on-disk wizard models and client files.
COPY src src
COPY deploy/alembic.ini deploy/alembic.ini
COPY deploy/migrations deploy/migrations
COPY deploy/schemas deploy/schemas
ENV PYTHONPATH=/opt/eva/src HOME=/var/lib/eva
USER 10001:10001
ENTRYPOINT ["python", "-m", "eva.bootstrap.compose_appliance"]
CMD ["wizard"]
