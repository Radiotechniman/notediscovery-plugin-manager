FROM python:3.12-slim

LABEL org.opencontainers.image.title="NoteDiscovery Plugin Manager" \
      org.opencontainers.image.description="Direct-from-GitHub plugin manager sidecar for NoteDiscovery" \
      org.opencontainers.image.source="https://github.com/Radiotechniman/notediscovery-plugin-manager" \
      org.opencontainers.image.url="https://github.com/Radiotechniman/notediscovery-plugin-manager" \
      org.opencontainers.image.authors="Radiotechniman (contributor: Gemini)" \
      org.opencontainers.image.licenses="MIT"

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    HOST=0.0.0.0 \
    PORT=8088 \
    DATA_DIR=/data \
    PLUGINS_DIR=/plugins

WORKDIR /app

COPY app/ /app/app/
COPY locales/ /app/locales/
COPY default_plugins.json /app/default_plugins.json

RUN mkdir -p /data /plugins

EXPOSE 8088

VOLUME ["/data", "/plugins"]

HEALTHCHECK --interval=30s --timeout=5s --start-period=5s --retries=3 \
  CMD python3 -c "import os, urllib.request; urllib.request.urlopen(f'http://127.0.0.1:{os.environ.get(\"PORT\", \"8088\")}/api/health', timeout=3)" || exit 1

CMD ["python3", "-m", "app.main"]
