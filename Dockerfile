FROM python:3.11-slim

# ffmpeg برای تبدیل فایل‌های صوتی توسط spotdl لازم است
RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY SpotifyDownloader.py .

CMD ["python", "SpotifyDownloader.py"]
