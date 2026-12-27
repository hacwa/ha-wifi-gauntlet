FROM python:3.13-alpine

ARG BUILD_VERSION=dev
ARG BUILD_ARCH=amd64
LABEL io.hass.version="${BUILD_VERSION}" io.hass.type="app" io.hass.arch="${BUILD_ARCH}"

WORKDIR /app
COPY app.py ./
COPY web ./web

RUN python3 app.py --self-test

CMD ["python3", "-u", "/app/app.py"]
