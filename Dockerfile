# A clean Compose build, separate from the sealed production image build.
FROM rust:1-bookworm@sha256:ee8a3230f0354f37138a93947f3e75893448215e160623e125340aa2da114b1d AS native
WORKDIR /build
COPY native/eva-dialogue-rs native/eva-dialogue-rs
COPY native/eva-text-rs native/eva-text-rs
COPY native/eva-native-rs/src/inventory.rs native/eva-native-rs/src/schedule.rs native/eva-native-rs/src/wyoming.rs native/eva-native-rs/src/voiceprint.rs native/eva-native-rs/src/speaker.rs native/eva-native-rs/src/enroll.rs native/eva-native-rs/src/neural.rs native/eva-native-rs/src/speech_pcm.rs native/eva-native-rs/src/
ENV PYO3_NO_PYTHON=1 CARGO_TARGET_DIR=/build/target
RUN cargo build --locked --release --manifest-path native/eva-dialogue-rs/Cargo.toml && \
    cargo build --locked --release --manifest-path native/eva-text-rs/Cargo.toml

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
COPY --chown=0:10001 src src
COPY --chown=0:10001 deploy/alembic.ini deploy/alembic.ini
COPY --chown=0:10001 deploy/migrations deploy/migrations
COPY --chown=0:10001 deploy/schemas deploy/schemas
# A restricted checkout can contain 0600 files. Keep the sources root-owned
# and readable by the runtime group even with a private host umask.
RUN chmod -R g=rX,o-w src deploy
ENV PYTHONPATH=/opt/eva/src HOME=/var/lib/eva
COPY --from=native /build/target/release/libeva_dialogue_rs.so /usr/local/lib/python3.12/site-packages/eva_dialogue_rs.so
COPY --from=native /build/target/release/libeva_text_rs.so /usr/local/lib/python3.12/site-packages/eva_text_rs.so
USER 10001:10001
RUN python -c "from eva.application.task_runtime import require_runtime; require_runtime()"
ENTRYPOINT ["python", "-m", "eva.bootstrap.compose_appliance"]
CMD ["wizard"]
