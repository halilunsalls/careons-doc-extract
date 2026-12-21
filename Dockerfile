# Optional standalone CPU service; vLLM must be accessible on a private network.
FROM python:3.12-slim
WORKDIR /app
RUN apt-get update -qq && apt-get install -y -qq --no-install-recommends libreoffice-writer fonts-liberation fonts-dejavu-core libpango-1.0-0 libpangoft2-1.0-0 && rm -rf /var/lib/apt/lists/*
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt && useradd -m -u 10001 extractor
COPY app.py pipeline.py normalization.py ./
USER extractor
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
# For private container networking only; do not publish directly to the internet.
CMD ["python","-m","uvicorn","app:app","--host","0.0.0.0","--port","8081","--workers","1","--no-access-log","--log-level","warning"]
