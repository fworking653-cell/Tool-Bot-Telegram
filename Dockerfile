FROM python:3.11-slim

# Set working directory
WORKDIR /app

# Prevent Python from writing .pyc and buffer stdout/stderr for real-time logs
ENV PYTHONDONTWRITEBYTECODE=1
ENV PYTHONUNBUFFERED=1

# Install system dependencies
RUN apt-get update && apt-get install -y --no-install-recommends \
    gcc \
    libffi-dev \
    libssl-dev \
    && rm -rf /var/lib/apt/lists/*

# Install python dependencies
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Create volume mount directory for persistent storage
RUN mkdir -p /app/data && chmod 777 /app/data

# Default persistent directory to Railway volume mount path
ENV PERSISTENT_DATA_DIR=/app/data

# Copy project files
COPY . .

# Run the Telegram bot
CMD ["python", "bot.py"]
