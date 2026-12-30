FROM python:3.12-slim
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg ca-certificates && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY engine/requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r requirements.txt
COPY engine/server.py /app/engine/server.py
COPY download.html /app/index.html
RUN useradd -m appuser && chown -R appuser:appuser /app
USER appuser
ENV PORT=10000 PYTHONUNBUFFERED=1
EXPOSE 10000
CMD ["sh","-c","gunicorn --chdir /app/engine --workers 1 --threads 2 --timeout 150 --bind 0.0.0.0:${PORT:-10000} server:app"]
