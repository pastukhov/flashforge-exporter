FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY exporter.py .
RUN mkdir /discovery && chown 65532:65532 /discovery
USER 65532:65532
EXPOSE 9877/tcp
LABEL org.opencontainers.image.source="https://github.com/pastukhov/flashforge-exporter" \
      prometheus.io/scrape="true" \
      prometheus.io/port="9877" \
      prometheus.io/path="/metrics" \
      prometheus.io/scheme="http"
HEALTHCHECK --interval=30s --timeout=4s --start-period=5s CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:9877/healthz', timeout=2).read()"]
CMD ["python", "-Bu", "exporter.py"]
