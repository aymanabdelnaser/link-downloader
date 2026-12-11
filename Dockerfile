FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PORT=8080

# ffmpeg + ffprobe من النظام (بيستخدموا في دمج الصوت مع الفيديو وتحويل الصوت)
RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt .
RUN pip install -r requirements.txt

COPY app.py .

EXPOSE 8080

# worker واحد وثريدات كتير: التحميلات بتشتغل في ثريدات جوه نفس العملية
CMD gunicorn --workers 1 --threads 8 --timeout 300 --bind 0.0.0.0:${PORT} app:app
