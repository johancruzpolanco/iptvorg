FROM python:3.12-slim

RUN apt-get update \
    && apt-get install -y --no-install-recommends curl ca-certificates \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY server.py .

ENV PORT=8787
EXPOSE 8787

CMD ["python", "-u", "server.py"]
