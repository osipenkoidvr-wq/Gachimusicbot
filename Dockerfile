# Music Playlist Bot — Dockerfile
# Используется, если на Bothost включено «Использовать собственный Dockerfile»
# или при запуске через docker-compose (Synology NAS).

FROM python:3.11-slim

LABEL maintainer="Music Playlist Bot"
LABEL version="2.0"

ENV PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

COPY requirements.txt .
RUN pip install --upgrade pip && pip install -r requirements.txt

# Исходный код (все модули бота)
COPY *.py ./
COPY assets ./assets
COPY static ./static

# Папка для базы — на Bothost /app/data сохраняется между обновлениями
RUN mkdir -p /app/data && chmod 777 /app/data
VOLUME ["/app/data"]

CMD ["python", "-u", "bot.py"]
