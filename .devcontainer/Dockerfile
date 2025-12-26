FROM python:3.10-slim

ARG USERNAME=vscode
ARG USER_UID=1000
ARG USER_GID=1000

# -----------------------------
# 1) System deps
# -----------------------------
RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates \
    curl \
    git \
    \
    # Toolchain for sdists (pygobject/pycairo, etc.)
    build-essential \
    python3-dev \
    pkg-config \
    cmake \
    meson \
    ninja-build \
    \
    # GStreamer runtime + plugin sets
    gstreamer1.0-tools \
    gstreamer1.0-plugins-base \
    gstreamer1.0-plugins-good \
    gstreamer1.0-plugins-bad \
    gstreamer1.0-plugins-ugly \
    gstreamer1.0-libav \
    libgstreamer1.0-0 \
    libgstreamer-plugins-base1.0-0 \
    \
    # GI runtime + headers (needed for pygobject build)
    python3-gi \
    gir1.2-gstreamer-1.0 \
    gir1.2-gst-plugins-base-1.0 \
    libcairo2-dev \
    libgirepository1.0-dev \
    gobject-introspection \
    libglib2.0-dev \
    \
    # Pillow "safe" build deps
    zlib1g-dev \
    libjpeg62-turbo-dev \
  && rm -rf /var/lib/apt/lists/*

# -----------------------------
# 2) Install uv globally
# -----------------------------
RUN curl -LsSf https://astral.sh/uv/install.sh | sh \
  && install -m 0755 /root/.local/bin/uv /usr/local/bin/uv

# -----------------------------
# 3) Create a real non-root user
#    (with fixed UID/GID for bind-mount sanity)
# -----------------------------
RUN groupadd --gid ${USER_GID} ${USERNAME} \
  && useradd --uid ${USER_UID} --gid ${USER_GID} -m --shell /bin/bash ${USERNAME}

# -----------------------------
# 4) Create venv location + caches and fix permissions
# -----------------------------
# We'll install deps into /opt/venv during build (fast open),
# but allow vscode to modify later via `uv sync`.
ENV VIRTUAL_ENV=/opt/venv
ENV UV_PROJECT_ENVIRONMENT=/opt/venv
ENV UV_LINK_MODE=copy
ENV PATH="/opt/venv/bin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
ENV PIP_DISABLE_PIP_VERSION_CHECK=1

# Create directories that will be written at runtime
RUN mkdir -p /opt/venv \
    /home/${USERNAME}/.cache/uv \
    /home/${USERNAME}/.cache/pip \
    /workspaces \
  && chown -R ${USERNAME}:${USERNAME} /opt/venv /home/${USERNAME}/.cache /workspaces

# -----------------------------
# 5) Pre-install deps (cache-friendly)
#    Only reruns when pyproject.toml or uv.lock changes.
# -----------------------------
WORKDIR /tmp/app
COPY pyproject.toml /tmp/app/pyproject.toml
COPY uv.lock /tmp/app/uv.lock

# Build env as root (fast), then hand ownership to vscode
RUN uv venv /opt/venv \
  && uv sync --frozen --no-install-project \
  && chown -R ${USERNAME}:${USERNAME} /opt/venv /home/${USERNAME}/.cache

# -----------------------------
# 6) Default workdir for devcontainers
# -----------------------------
WORKDIR /workspaces
USER ${USERNAME}
