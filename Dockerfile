FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PORT=8080 \
    TELEMETRY_DB_PATH=/data/telemetry.db

WORKDIR /app

COPY requirements-server.txt ./
RUN pip install --no-cache-dir -r requirements-server.txt

COPY server.py export_for_training.py ./

RUN groupadd --system friday && \
    useradd --system --gid friday --create-home friday && \
    mkdir -p /data && \
    chown -R friday:friday /app /data

VOLUME ["/data"]

USER friday

EXPOSE 8080

CMD ["sh", "-c", "uvicorn server:app --host 0.0.0.0 --port ${PORT:-8080}"]
