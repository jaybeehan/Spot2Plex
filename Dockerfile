FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY spot2plex/ spot2plex/
CMD ["python", "-m", "spot2plex", "web", "--host", "0.0.0.0"]

