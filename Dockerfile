FROM python:3.11-slim

WORKDIR /app
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app/src

COPY src ./src
COPY configs ./configs
COPY sample_data ./sample_data
COPY tests ./tests
COPY README.md ./README.md

EXPOSE 8000
CMD ["python3", "-m", "cowork_meet_ab.http_server", "--host", "0.0.0.0", "--port", "8000"]
