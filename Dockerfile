# Stage 1: Build Frontend Vite + React SPA
FROM node:22-slim AS frontend-builder
WORKDIR /app/frontend

COPY frontend/package*.json ./
RUN npm ci

COPY frontend/ ./
RUN npm run build

# Stage 2: Python Runtime for Computer Vision, MQTT Bridge, and FastAPI Server
FROM python:3.11-slim

ENV PYTHONUNBUFFERED=1 \
    CALIBRATION_FILE=/app/calibration.json

# Install system runtime dependencies for OpenCV
RUN apt-get update && apt-get install -y --no-install-recommends \
    libgl1 \
    libglib2.0-0 \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# Cache Python dependencies
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Copy application source code
COPY . .

# Copy compiled frontend static assets from builder stage
COPY --from=frontend-builder /app/frontend/dist /app/frontend/dist

# Expose web dashboard port
EXPOSE 8080

# Run the Home Assistant MQTT Bridge & FastAPI Web Server
CMD ["python", "-u", "-m", "backend"]
