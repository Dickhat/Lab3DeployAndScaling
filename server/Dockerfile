FROM python:3.12-slim

ARG TASKS_RELEASE=dev
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    TASKS_DB_PATH=/data/tasks.sqlite3 \
    TASKS_RELEASE=${TASKS_RELEASE}

WORKDIR /app

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY app.py ./
COPY public ./public

RUN useradd --system --uid 10001 app \
    && mkdir -p /data \
    && chown app:app /data

USER app
EXPOSE 8000

CMD ["sh", "-c", "python -c 'import app; app.init_db()' && exec gunicorn --worker-class gthread --workers 2 --threads 8 --bind 0.0.0.0:8000 --graceful-timeout 8 app:app"]
