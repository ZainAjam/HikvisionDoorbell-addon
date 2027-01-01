ARG BUILD_FROM=ghcr.io/home-assistant/aarch64-base:latest
FROM ${BUILD_FROM}

RUN apk add --no-cache \
    python3 \
    py3-aiohttp \
    py3-cryptography

WORKDIR /app

COPY doorbell_broker/ /app/doorbell_broker/
COPY run_addon.py /app/run_addon.py
COPY run.sh /app/run.sh

RUN chmod a+x /app/run.sh

CMD [ "/app/run.sh" ]
