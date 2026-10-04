FROM python:3.11-slim

# Force Python output to be sent straight to terminal/Docker logs without buffering
ENV PYTHONUNBUFFERED=1

# Install system dependencies for OpenCV
RUN apt-get update && apt-get install -y --no-install-recommends \
    libgl1 \
    libglib2.0-0 \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

# Run the Home Assistant MQTT Bridge with unbuffered output (-u)
CMD ["python", "-u", "ha_mqtt.py"]
