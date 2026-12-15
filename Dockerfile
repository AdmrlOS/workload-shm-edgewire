# gpushare: the GPU handoff probe (gpu/gpushare.c). Cross-compiled on the
# build platform, so a multi-platform publish never runs a compiler under
# emulation. It links only glibc and dlopens the BSP's libcuda at run time.
FROM --platform=$BUILDPLATFORM debian:bookworm-slim@sha256:e67eeead736ff7bbe258ef088bff683635c561b1fcfefad0806c1df4ab49ce0e AS gpushare
ARG TARGETARCH
RUN apt-get update -qq \
 && case "$TARGETARCH" in arm64) t=aarch64-linux-gnu l=arm64 ;; amd64) t=x86-64-linux-gnu l=amd64 ;; *) exit 1 ;; esac \
 && apt-get install -y -qq --no-install-recommends "gcc-$t" "libc6-dev-$l-cross" >/dev/null \
 && rm -rf /var/lib/apt/lists/*
COPY gpu/gpushare.c /src/
RUN case "$TARGETARCH" in arm64) cc=aarch64-linux-gnu-gcc ;; amd64) cc=x86_64-linux-gnu-gcc ;; esac \
 && "$cc" -O2 -Wall -Wextra -Wno-unused-parameter -Wno-sign-compare -Wno-format-truncation \
      -o /gpushare /src/gpushare.c -ldl

# Pinned multi-architecture Python 3.13 slim image.
FROM python:3.13-slim-bookworm@sha256:f0fa218d5b06f9b9235024fa061cde2cb141f726de52134471053d2d9b5324a3
ARG IMAGE_REVISION=development
LABEL org.opencontainers.image.title="Admiral Vision Cell" \
      org.opencontainers.image.description="Four-container shared-memory vision and simulated pick-and-place example" \
      org.opencontainers.image.source="https://github.com/AdmrlOS/workload-shm-edgewire" \
      org.opencontainers.image.revision="${IMAGE_REVISION}" \
      org.opencontainers.image.licenses="Apache-2.0" \
      org.opencontainers.image.vendor="Admiral"
WORKDIR /opt/cell
COPY bus.py run.py vision.py console.py model.py motion.py physics.py LICENSE NOTICE ./
COPY licenses/ licenses/
COPY www/ www/
COPY --from=gpushare /gpushare /opt/cell/bin/gpushare
USER 10001:10001
# Each service selects its role using a complete argv, including the executable.
CMD ["/usr/local/bin/python3", "-Bu", "/opt/cell/run.py", "camera"]
