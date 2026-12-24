FROM python:3.13-slim

# tzdata so TZ=Africa/Cairo gives correct local times in the audit log/backups
RUN apt-get update && apt-get install -y --no-install-recommends tzdata \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

ENV ATTENDANCE_DATA_DIR=/data \
    ATTENDANCE_BACKUP_DIR=/backups \
    PORT=5000 \
    PYTHONUNBUFFERED=1

# Stamped by build_for_server.bat so it can confirm the server is running this build.
ARG APP_VERSION=dev
ENV APP_VERSION=$APP_VERSION

EXPOSE 5000
CMD ["python", "serve.py"]
