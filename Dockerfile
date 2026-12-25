# Linux x86_64 worker. Build on the render host, outside Colab.
FROM ubuntu:24.04
ENV DEBIAN_FRONTEND=noninteractive
RUN apt-get update && apt-get install -y --no-install-recommends \
    python3 ffmpeg ca-certificates curl xz-utils libx11-6 libxxf86vm1 libxfixes3 \
    libxi6 libxkbcommon0 libxrender1 libsm6 libgl1 libegl1 libxext6 libgomp1 libdbus-1-3 \
    libfontconfig1 libwayland-client0 libxrandr2 libxinerama1 libxcursor1 \
    && rm -rf /var/lib/apt/lists/*
RUN curl -fsSL --retry 3 https://download.blender.org/release/Blender5.2/blender-5.2.4-linux-x64.tar.xz -o /tmp/blender.tar.xz \
    && echo "2fd14c50987426897ba60237ee996edf2b4151f4b1a72a460ca20be58c1d2d86  /tmp/blender.tar.xz" | sha256sum -c - \
    && mkdir /opt/blender && tar -xJf /tmp/blender.tar.xz -C /opt/blender --strip-components=1 \
    && ln -s /opt/blender/blender /usr/local/bin/blender && rm /tmp/blender.tar.xz \
    && blender --version && ffmpeg -hide_banner -encoders | grep h264_nvenc
COPY farm/render.py /opt/render.py
WORKDIR /tmp
USER 1000:1000
ENTRYPOINT ["python3", "-I", "/opt/render.py"]
