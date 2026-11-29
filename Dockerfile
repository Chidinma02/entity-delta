FROM python:3.12-slim

WORKDIR /app
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1

COPY pyproject.toml ./
COPY cli.py ./
COPY db ./db
COPY ingest ./ingest
COPY api ./api
COPY signatures ./signatures
COPY scripts ./scripts
COPY data/domains.txt data/fdroid_packages.txt ./data/
RUN pip install --no-cache-dir . && useradd --create-home app
USER app

EXPOSE 8000
CMD ["uvicorn", "api.main:app", "--host", "0.0.0.0", "--port", "8000"]
