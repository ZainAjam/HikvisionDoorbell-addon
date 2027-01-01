ARG BUILD_FROM=ghcr.io/home-assistant/aarch64-base:latest
FROM ${BUILD_FROM}

RUN apk add --no-cache \
    ca-certificates \
    python3 \
    py3-aiohttp \
    py3-cryptography

ARG GO2RTC_VERSION=v1.9.14
ARG TARGETARCH
RUN set -eux; \
    case "${TARGETARCH:-$(uname -m)}" in \
      arm64|aarch64) GO2RTC_ARCH=arm64 ;; \
      amd64|x86_64)  GO2RTC_ARCH=amd64 ;; \
      *) echo "Unsupported arch: ${TARGETARCH:-$(uname -m)}" >&2; exit 1 ;; \
    esac; \
    wget -O /usr/local/bin/go2rtc \
      "https://github.com/AlexxIT/go2rtc/releases/download/${GO2RTC_VERSION}/go2rtc_linux_${GO2RTC_ARCH}"; \
    chmod a+x /usr/local/bin/go2rtc

WORKDIR /app

COPY doorbell_broker/ /app/doorbell_broker/
COPY run_addon.py /app/run_addon.py
COPY run.sh /app/run.sh

RUN sed -i 's/\r$//' /app/run.sh && chmod a+x /app/run.sh

ENTRYPOINT []
CMD [ "python3", "-u", "/app/run_addon.py" ]
