FROM python:3.12-slim
ARG VERSION=dev
ENV APP_VERSION=$VERSION PYTHONUNBUFFERED=1
WORKDIR /app
# git backs the tiktok leg's shallow mirror of jedarden/tiktok-engine (the
# only source collected through a subprocess rather than an HTTP API).
RUN apt-get update \
    && apt-get install -y --no-install-recommends git \
    && rm -rf /var/lib/apt/lists/*
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY src/ src/
ENV PYTHONPATH=/app/src
RUN useradd -u 1000 -m appuser
USER 1000
CMD ["python", "-m", "estate_analytics.main"]
