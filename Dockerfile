FROM python:3.12-slim

ENV PYTHONPATH=/app/src \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app
COPY src ./src

USER 65532:65532
ENTRYPOINT ["python", "-m", "spkeep_mcp"]
