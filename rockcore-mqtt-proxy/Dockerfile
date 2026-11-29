# Add-on builds pass BUILD_FROM (Home Assistant base image, see build.yaml);
# the standalone docker-compose build uses the plain Python image.
ARG BUILD_FROM=python:3.13-alpine
FROM $BUILD_FROM

RUN apk add --no-cache bash

WORKDIR /app
COPY app ./app
COPY run.sh /run.sh
RUN chmod a+x /run.sh

ENV PYTHONUNBUFFERED=1 \
    LISTEN_PORT=1884

EXPOSE 1884

CMD [ "/run.sh" ]
