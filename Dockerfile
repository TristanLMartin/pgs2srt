FROM python:3.12-slim

RUN apt-get update \
 && apt-get install -y --no-install-recommends tesseract-ocr tesseract-ocr-eng ffmpeg \
 && rm -rf /var/lib/apt/lists/*
COPY requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r /app/requirements.txt

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 HOME=/tmp \
    PGS2SRT_ROOTS=/media/tv:/media/movies \
    PGS2SRT_STATE_DIR=/state \
    PGS2SRT_BACKUP_DIR=/backups
WORKDIR /app
COPY pgs2srt.py /app/pgs2srt.py
USER 1000:1000
ENTRYPOINT ["python", "/app/pgs2srt.py"]
