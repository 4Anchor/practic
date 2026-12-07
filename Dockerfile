FROM python:3.12-slim

WORKDIR /app
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
COPY orders.py .
RUN install -d -o 10001 -g 10001 /data
USER 10001:10001
ENTRYPOINT ["python", "/app/orders.py"]
