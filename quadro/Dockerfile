ARG BUILD_FROM
FROM ${BUILD_FROM}
RUN apk add --no-cache python3 tzdata ca-certificates
ENV TZ=Europe/Rome PGE_ADDON=1 PGE_PORT=8765 PYTHONUNBUFFERED=1
COPY app /app
COPY run.sh /run.sh
RUN chmod a+x /run.sh
CMD [ "/run.sh" ]
