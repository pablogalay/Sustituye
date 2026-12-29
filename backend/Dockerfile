FROM python:3.13-slim
WORKDIR /app
ENV PYTHONPATH=/app
COPY requirements.lock .
RUN pip install --no-cache-dir --require-hashes -r requirements.lock
COPY . .
EXPOSE 8000
# Phase 1C.0a: starting the container never migrates nor seeds. The API only checks the
# Alembic revision and its role at startup and refuses to start if they do not match.
# Migrations: `docker compose --profile ops run --rm migrate` (migrations role).
CMD ["python", "-m", "uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
