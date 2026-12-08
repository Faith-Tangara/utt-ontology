FROM python:3.13-slim

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY utt_server.py .
COPY static ./static
COPY bootstrap ./bootstrap
RUN mkdir -p /app/uploads /app/state
ENV UTT_UPLOAD_DIR=/app/uploads
ENV UTT_STATE_DIR=/app/state
EXPOSE 10000
CMD ["sh", "-c", "uvicorn utt_server:app --host 0.0.0.0 --port ${PORT:-10000}"]
