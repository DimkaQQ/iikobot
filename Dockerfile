FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    HF_HOME=/app/data/models

WORKDIR /app
COPY requirements.txt .
RUN pip install -r requirements.txt
COPY iikobot ./iikobot

# внутри контейнера слушаем все интерфейсы; наружу порт открыт только на 127.0.0.1 (см. docker-compose.yml)
ENV WEB_HOST=0.0.0.0 WEB_PORT=8080
EXPOSE 8080
CMD ["python", "-m", "iikobot.telegram_bot"]
