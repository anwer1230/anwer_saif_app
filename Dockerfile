FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    DEBIAN_FRONTEND=noninteractive \
    NODE_ENV=production \
    PUPPETEER_SKIP_CHROMIUM_DOWNLOAD=true \
    CHROME_PATH=/usr/bin/chromium \
    PRODUCER_HEADLESS_SHELL_PATH=/usr/bin/chromium

WORKDIR /app

# Install system dependencies: ffmpeg, Node.js, Chromium, Arabic/Unicode fonts
RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates \
    curl \
    ffmpeg \
    nodejs \
    npm \
    chromium \
    fonts-noto-core \
    fonts-dejavu-core \
    fonts-liberation \
    && rm -rf /var/lib/apt/lists/*

# Install Python dependencies
COPY requirements.txt ./
RUN pip install --no-cache-dir --upgrade pip \
    && pip install --no-cache-dir -r requirements.txt

# Copy project files
COPY . .

# Install Node dependencies for html-to-video-module at build time if package.json exists
RUN if [ -f html-to-video-module/package.json ]; then \
        npm install --prefix html-to-video-module --no-audit --no-fund; \
    fi

# Ensure output directories exist
RUN mkdir -p pptx_app/outputs uploads data

EXPOSE 10000

CMD ["python", "main.py"]
