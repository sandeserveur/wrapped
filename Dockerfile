FROM python:3.12-slim
RUN apt-get update && apt-get install -y --no-install-recommends tzdata && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY app.py .
COPY static static
USER 1000:1000
CMD ["python", "-u", "app.py"]
