FROM 084690408984.dkr.ecr.us-east-1.amazonaws.com/python-3.13:2026.02.26-16.36.00-38e382b

USER root

RUN apt-get update && apt-get install -y --no-install-recommends \
    vim \
    curl \
    wget \
    less \
    procps \
    net-tools \
    iputils-ping \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY src/ src/
COPY tools/ tools/

# Set environment variables
ENV PYTHONUNBUFFERED=1
ENV PYTHONDONTWRITEBYTECODE=1

# Health check
HEALTHCHECK --interval=30s --timeout=10s --start-period=5s --retries=3 \
    CMD python -c "import requests; requests.get('http://localhost:8080/healthz', timeout=5)"

# Run application
CMD ["python", "-m", "src.app"]
