FROM python:3.12-slim
LABEL org.opencontainers.image.source=https://github.com/jaybeehan/Spot2Plex
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg nodejs && \
    node --version && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY spot2plex/ spot2plex/
CMD ["python", "-m", "spot2plex", "web", "--host", "0.0.0.0"]

