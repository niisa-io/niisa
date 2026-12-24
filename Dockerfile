# SPDX-License-Identifier: AGPL-3.0-only
# niisa as a container: one long-running server for every model in the /data volume, reached by
# MCP clients through `docker exec -i niisa niisa connect` (see packaging/container/INSTALL.md).
# Base images pinned by digest, so a release can be rebuilt from the same parts.
FROM rust:1.99-bookworm@sha256:e6f2cff35d0f309acf8433b4f05878ed77092602c5065cc81801177da0bb3a9c AS build
ARG NIISA_COMMIT=
WORKDIR /src
# The binary carries the sample model (engine/src/setup.rs), so the build needs examples/hockey-stick.
COPY engine/ engine/
COPY examples/hockey-stick/ examples/hockey-stick/
RUN cd engine && NIISA_COMMIT="$NIISA_COMMIT" cargo build --release --locked

FROM debian:bookworm-slim@sha256:e67eeead736ff7bbe258ef088bff683635c561b1fcfefad0806c1df4ab49ce0e
ARG NIISA_COMMIT=
ARG NIISA_SOURCE_URL=https://github.com/niisa-io/niisa
LABEL org.opencontainers.image.title="niisa" \
      org.opencontainers.image.description="In-memory planning engine for AI agents, served over MCP" \
      org.opencontainers.image.licenses="AGPL-3.0-only" \
      org.opencontainers.image.source="$NIISA_SOURCE_URL" \
      org.opencontainers.image.revision="$NIISA_COMMIT" \
      org.opencontainers.image.url="https://niisa.io"
RUN useradd --create-home --uid 10001 niisa && mkdir /data && chown niisa /data
COPY --from=build /src/engine/target/release/niisa /usr/local/bin/niisa
COPY packaging/container/niisa-start /usr/local/bin/niisa-start
COPY LICENSE NOTICE THIRD-PARTY-NOTICES.txt /usr/share/doc/niisa/
USER niisa
VOLUME /data
# Niisa Explorer (map it to the host's 127.0.0.1 only: -p 127.0.0.1:8765:8765).
EXPOSE 8765
ENTRYPOINT ["niisa-start"]
