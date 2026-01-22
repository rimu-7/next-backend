# -------------------------------------------------------------------------
# Stage 1: Builder (Compiling dependencies)
# -------------------------------------------------------------------------
FROM python:3.11-slim as builder

WORKDIR /app

# Prevent Python from writing pyc files and buffering stdout
ENV PYTHONDONTWRITEBYTECODE=1
ENV PYTHONUNBUFFERED=1

# Install build dependencies (needed for some python packages)
RUN apt-get update && \
    apt-get install -y --no-install-recommends gcc libffi-dev musl-dev && \
    rm -rf /var/lib/apt/lists/*

# Install python dependencies into a specific location
COPY requirements.txt .
RUN pip install --no-cache-dir --prefix=/install -r requirements.txt

# -------------------------------------------------------------------------
# Stage 2: Runtime (Final Image)
# -------------------------------------------------------------------------
FROM python:3.11-slim

WORKDIR /app

# Install runtime dependencies
# CRITICAL: We install 'ffmpeg' here because your youtube.py uses it
RUN apt-get update && \
    apt-get install -y --no-install-recommends ffmpeg curl && \
    rm -rf /var/lib/apt/lists/*

# Copy installed python packages from the builder stage
COPY --from=builder /install /usr/local

# Copy application code
COPY . .

# Create a non-root user for security (Railway best practice)
RUN addgroup --system appgroup && adduser --system --group appuser
USER appuser

# Expose the port (Railway ignores this in config, but good for documentation)
EXPOSE 8080

# Command to run the application
# We use shell variable expansion for PORT to handle Railway's dynamic port assignment
CMD ["sh", "-c", "uvicorn main:app --host 0.0.0.0 --port ${PORT:-8080} --proxy-headers"]