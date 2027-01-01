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

RUN sed -i 's/\r$//' /app/run.sh && chmod a+x /app/run.sh

ENTRYPOINT []
CMD [ "python3", "-u", "/app/run_addon.py" ]
