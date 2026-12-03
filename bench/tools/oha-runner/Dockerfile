FROM rust:latest AS builder
RUN cargo install oha --version 1.15.0 --locked

FROM debian:trixie-slim
RUN apt-get update && apt-get install -y ca-certificates && rm -rf /var/lib/apt/lists/*
COPY --from=builder /usr/local/cargo/bin/oha /usr/local/bin/oha
ENTRYPOINT ["oha"]
