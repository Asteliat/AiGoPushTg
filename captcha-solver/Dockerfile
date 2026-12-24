# syntax=docker/dockerfile:1
# Build context is the repository root: see docker-compose.yml (captcha-solver service).
FROM rust:1-slim-bookworm AS build
WORKDIR /src
COPY captcha-solver/Cargo.toml captcha-solver/Cargo.lock ./
COPY captcha-solver/src ./src
COPY captcha-solver/assets ./assets
RUN cargo build --release --locked

# The OCR model is not committed: fetch it from the ddddocr wheel (MIT).
FROM python:3.12-slim AS model
COPY scripts/fetch_ocr_model.py /tmp/fetch_ocr_model.py
RUN python /tmp/fetch_ocr_model.py /opt/captcha-solver/models

FROM debian:bookworm-slim
RUN apt-get update \
 && apt-get install -y --no-install-recommends ca-certificates curl \
 && rm -rf /var/lib/apt/lists/*
COPY --from=build /src/target/release/captcha-solver /usr/local/bin/captcha-solver
COPY --from=model /opt/captcha-solver/models /opt/captcha-solver/models
ENV CAPTCHA_MODEL_PATH=/opt/captcha-solver/models/common_old.onnx \
    PORT=8081
WORKDIR /opt/captcha-solver
USER 65534:65534
EXPOSE 8081
HEALTHCHECK --interval=30s --timeout=5s --start-period=30s --retries=5 \
  CMD curl -fsS http://127.0.0.1:8081/health || exit 1
