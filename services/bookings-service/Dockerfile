# syntax=docker/dockerfile:1
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PORT=8000

WORKDIR /app

COPY services/bookings-service/requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

RUN mkdir -p /app/data

COPY services/bookings-service/bookings_service/ ./bookings_service/
COPY services/bookings-service/alembic.ini ./alembic.ini
COPY services/bookings-service/migrations/ ./migrations/
COPY contracts/events/ ./contracts/events/

EXPOSE 8000

HEALTHCHECK --interval=10s --timeout=3s --start-period=5s --retries=3 \
  CMD python3 -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/health')" || exit 1

CMD ["sh", "-c", "alembic upgrade head && exec uvicorn bookings_service.main:app --host 0.0.0.0 --port 8000"]
