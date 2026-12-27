FROM python:3.13-alpine

ARG BUILD_VERSION=dev
ARG BUILD_ARCH=amd64
LABEL io.hass.version="${BUILD_VERSION}" io.hass.type="app" io.hass.arch="${BUILD_ARCH}"

# Lets quiet hours and log times follow Home Assistant's time zone
RUN apk add --no-cache tzdata

WORKDIR /app
COPY app.py ./
COPY web ./web

RUN python3 app.py --self-test

CMD ["python3", "-u", "/app/app.py"]
