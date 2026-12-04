FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    TZ=Asia/Shanghai

WORKDIR /app

RUN apt-get update \
    && apt-get install -y --no-install-recommends gosu tzdata git \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
# The pinned PyNCM setup script imports requests while building its wheel.
RUN python -m pip install --no-cache-dir 'requests>=2.32.0,<3.0.0' setuptools wheel \
    && python -m pip install --no-cache-dir --no-build-isolation -r requirements.txt

COPY app ./app
COPY entrypoint.sh /app/entrypoint.sh
RUN chmod +x /app/entrypoint.sh

EXPOSE 8000

ENTRYPOINT ["/app/entrypoint.sh"]
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--timeout-graceful-shutdown", "5"]
