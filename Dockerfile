FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    NEST_HOME=/data

WORKDIR /app
COPY pyproject.toml README.md ./
COPY nest ./nest
RUN pip install --no-cache-dir .

VOLUME ["/data"]
EXPOSE 8780

HEALTHCHECK --interval=30s --timeout=3s CMD python -c "import urllib.request;urllib.request.urlopen('http://127.0.0.1:8780/api/v1/health', timeout=2)" || exit 1

CMD ["nest", "serve", "--host", "0.0.0.0", "--port", "8780"]
