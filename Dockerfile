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
USER 10001:10001
# Each service selects its role using a complete argv, including the executable.
CMD ["/usr/local/bin/python3", "-Bu", "/opt/cell/run.py", "camera"]
