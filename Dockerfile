FROM python:3.11-slim
WORKDIR /srv
COPY backend/requirements.txt backend/requirements.txt
RUN pip install --no-cache-dir -r backend/requirements.txt
COPY . .
WORKDIR /srv/backend
RUN python -m app.seed
EXPOSE 8000
# Hosting platforms (Render, Railway, etc.) inject the port via $PORT; fall back to 8000 locally.
CMD ["sh","-c","uvicorn app.main:app --host 0.0.0.0 --port ${PORT:-8000}"]
