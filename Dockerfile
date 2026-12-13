FROM ghcr.io/misakano7545/workbuddy2api-panel:latest

USER root
COPY entrypoint.sh /app/entrypoint.sh
RUN chmod 755 /app/entrypoint.sh

USER app
ENTRYPOINT ["/bin/sh", "/app/entrypoint.sh"]
