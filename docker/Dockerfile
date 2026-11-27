FROM python:3.12-slim
ENV PYTHONUNBUFFERED=1
WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app ./app

# ngrok é opcional: só é instalado se NGROK_ENABLED=true e NGROK_AUTH_TOKEN estiver definido no build
ARG NGROK_ENABLED=false
ARG NGROK_AUTH_TOKEN=
RUN if [ "$NGROK_ENABLED" = "true" ] && [ -n "$NGROK_AUTH_TOKEN" ]; then \
      apt-get update && apt-get install -y --no-install-recommends curl gnupg \
      && curl -sSL https://ngrok-agent.s3.amazonaws.com/ngrok.asc | tee /etc/apt/trusted.gpg.d/ngrok.asc >/dev/null \
      && echo "deb https://ngrok-agent.s3.amazonaws.com bookworm main" | tee /etc/apt/sources.list.d/ngrok.list >/dev/null \
      && apt-get update && apt-get install -y ngrok \
      && ngrok config add-authtoken "$NGROK_AUTH_TOKEN"; \
    fi

CMD ["uvicorn", "app.server:app", "--host", "0.0.0.0", "--port", "8080"]
