FROM python:3.12-slim

WORKDIR /app

# System deps
RUN apt-get update && apt-get install -y --no-install-recommends \
    gcc libpq-dev curl \
    && rm -rf /var/lib/apt/lists/*

# Python deps
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Mandarin voice for Learn Chinese (Piper chaowen, CC0)
RUN mkdir -p /opt/voices && cd /opt/voices \
    && for f in zh_CN-chaowen-medium.onnx zh_CN-chaowen-medium.onnx.json; do \
         curl -fsSL -o $f "https://huggingface.co/rhasspy/piper-voices/resolve/main/zh/zh_CN/chaowen/medium/$f?download=true"; done

# App code
COPY . .

EXPOSE 8000

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
