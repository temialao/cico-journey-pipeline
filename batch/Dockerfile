FROM python:3.13-slim

WORKDIR /app

RUN pip install --no-cache-dir boto3

COPY src/ /app/src/

ENV PYTHONPATH=/app/src
ENV PYTHONUNBUFFERED=1

ENTRYPOINT ["python", "-m", "fares.job"]
