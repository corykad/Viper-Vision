ARG BUILD_FROM=docker.io/library/python:3.13-slim
FROM ${BUILD_FROM}

RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg \
    && rm -rf /var/lib/apt/lists/*
RUN python3 -m pip install --no-cache-dir google-genai==3.7.0 websockets==15.0.1 aiortc==1.18.0 av==19.1.0 Pillow==11.3.0
RUN python3 -m pip install --no-cache-dir --target /opt/viper-openai-webrtc aiortc==1.18.0 av==19.1.0
RUN python3 -m pip install --no-cache-dir --only-binary=:all: hatch-rest-api==1.37.0

WORKDIR /app
COPY viper_core /app/viper_core

CMD ["python3", "-m", "viper_core"]
