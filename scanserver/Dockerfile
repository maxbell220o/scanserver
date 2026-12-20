FROM rclone/rclone:1.76.0 AS rclone

FROM python:3.12-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    DATA_DIR=/data \
    SCAN_DIR=/media/scanserver \
    RCLONE_BINARY=/usr/local/bin/rclone

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY --from=rclone /usr/local/bin/rclone /usr/local/bin/rclone
COPY app.py .
COPY templates ./templates
COPY static ./static

EXPOSE 5000
CMD ["python", "app.py"]
