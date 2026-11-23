FROM python:3.12-slim

WORKDIR /app

COPY backend/requirements.txt /app/backend/requirements.txt
RUN pip install --no-cache-dir -r /app/backend/requirements.txt

COPY research /app/research
COPY data /app/data
COPY backend /app/backend

ENV PYTHONUNBUFFERED=1
ENV GCP_PROJECT_ID=gen-lang-client-0353543048

CMD ["sh", "-c", "uvicorn backend.app:app --host 0.0.0.0 --port ${PORT:-8080}"]
