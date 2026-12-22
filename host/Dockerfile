# syntax=docker/dockerfile:1
# 从本仓库根目录执行，主上下文为 Engine，daemon 指向本仓库。
# docker buildx build --load -f host/Dockerfile --build-context daemon=. \
#   --build-arg ENGINE_COMMIT="$(git -C ../ProofMesh rev-parse HEAD)" \
#   -t proofmesh-daemon:host-local ../ProofMesh

ARG RUST_VERSION=1.95
ARG PYTHON_VERSION=3.12

FROM rust:${RUST_VERSION}-slim-bookworm AS control-plane
WORKDIR /src/rust
# Cargo 需要完整的工作区成员。pm-data 编译时嵌入 schema_bundle.json。
COPY rust/Cargo.toml rust/Cargo.lock ./
COPY rust/crates ./crates
COPY rust/tools ./tools
ARG ENGINE_COMMIT=unknown
ARG CARGO_BUILD_JOBS=4
RUN --mount=type=cache,target=/usr/local/cargo/registry,sharing=locked \
    PROOFMESH_BUILD_COMMIT="$ENGINE_COMMIT" cargo build --locked --release -p pm-host

FROM python:${PYTHON_VERSION}-slim AS runtime
ARG ENGINE_COMMIT=unknown
ARG DAEMON_VERSION=dev
LABEL org.opencontainers.image.title="ProofMesh Host" \
      org.opencontainers.image.description="ProofMesh Rust control plane with native PostgreSQL migrations" \
      org.opencontainers.image.source="https://github.com/ProofMesh-org/ProofMesh" \
      org.opencontainers.image.revision="${ENGINE_COMMIT}" \
      org.proofmesh.daemon.version="${DAEMON_VERSION}"

RUN useradd --uid 1000 --create-home --shell /usr/sbin/nologin proofmesh && \
    install -d -m 0700 -o proofmesh -g proofmesh /state && \
    install -d -m 0755 /opt/proofmesh/host /artifacts
COPY --from=control-plane /src/rust/target/release/pm-host /usr/local/bin/pm-host
COPY --from=daemon --chmod=0755 host/entrypoint.sh /usr/local/bin/proofmesh-host-entrypoint
COPY --from=daemon --chmod=0644 host/bootstrap.py host/healthcheck.py /opt/proofmesh/host/

ENV PROOFMESH_STATE_DIR=/state RUST_LOG=info
USER 1000:1000
WORKDIR /opt/proofmesh
EXPOSE 8788
HEALTHCHECK --interval=10s --timeout=5s --start-period=60s --retries=5 \
    CMD ["python", "/opt/proofmesh/host/healthcheck.py"]
ENTRYPOINT ["/usr/local/bin/proofmesh-host-entrypoint"]
