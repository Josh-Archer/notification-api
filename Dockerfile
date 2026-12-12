# Build against the same Debian release as the runtime image.
FROM rust:1.89.0-slim-bookworm AS builder

# Create app directory
WORKDIR /usr/src/app

# Install system dependencies (for musl-based static builds, add musl-tools if needed)
RUN apt-get update && apt-get install -y pkg-config build-essential ca-certificates

# Copy manifests and dependencies
COPY Cargo.toml Cargo.lock ./
COPY src ./src

# Build release version
RUN cargo build --release

# ---- Runtime Image ----
FROM debian:bookworm-slim

# Create app directory
WORKDIR /app

# Install runtime dependencies (optional: remove if statically linked)
RUN apt-get update && apt-get install -y ca-certificates && rm -rf /var/lib/apt/lists/*

# Copy binary from builder
COPY --from=builder /usr/src/app/target/release/notification-api .

# Backend selection is injected at runtime (do not bake secrets into the image).
# Pushover is enabled only when both PUSHOVER_TOKEN and PUSHOVER_USER are non-empty.
# ntfy is enabled when NTFY_TOPIC is non-empty (optional NTFY_SERVER, NTFY_TOKEN).
# Blank Pushover values are ignored so an ntfy-only configuration can start.
ENV PUSHOVER_TOKEN=""
ENV PUSHOVER_USER=""

# Copy .env file for non-sensitive config
COPY .env .

# Expose port your app listens on
EXPOSE 3000

# Optional: Create config and logs dirs
RUN mkdir /config /logs /data

# Set default command
CMD ["./notification-api"]
