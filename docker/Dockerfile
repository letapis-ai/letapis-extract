# letapis-extract — the reading service as a container. All eleven readers ship
# in this image. No model in it: the office readers (docling_office,
# legacy_office, legacy_word) and pdf_text read without one; the heavy readers (pictures, pdf) act only when
# the config names them in readers.routing, and call a
# vision model server over an OpenAI-compatible API at the service config's
# model.url (the served name in model.name) — without the address their tasks
# refuse with needs_runtime_unavailable, and the engine's retry round picks
# the file up once a server is configured.
#
# The image is built on the machine where it runs, no registry involved.
FROM python:3.12-slim-bookworm

# djvulibre-bin, libmobi-tools: djvutxt, djvused and mobitool, the djvu and mobi readers call them.
# antiword + catdoc: the legacy_word reader shells out to them for .doc on
# Linux (readers/legacy_office.py CONVERTERS_BY_PLATFORM). fontconfig +
# Liberation/DejaVu: without fonts pdfium draws .notdef squares and a reader
# faithfully transcribes what it sees. curl: for whoever looks into the container.
RUN apt-get update && apt-get install -y --no-install-recommends \
        antiword \
        catdoc \
        curl \
        djvulibre-bin \
        fontconfig \
        fonts-dejavu-core \
        fonts-liberation \
        libmobi-tools \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# Locked dependencies, installed by
# uv sync with exactly the extras the image needs. --frozen keeps the image
# honest to uv.lock; the lock is universal, so the same file builds on
# amd64 and on arm64.
COPY pyproject.toml uv.lock README.md LICENSE ./
COPY src ./src
# The builder is pinned like the dependencies: a floating uv can change what
# `--frozen` accepts or how extras resolve, breaking a rebuild from an unchanged
# lock months later. Bump deliberately, with the lock re-frozen under the new uv.
ARG UV_VERSION=0.14.0
RUN pip install --no-cache-dir "uv==${UV_VERSION}" \
    && uv sync --frozen \
        --extra pdf \
        --no-dev \
    && rm -rf /root/.cache

# Baked default config: a deployment bind-mounts the host's own config.yaml
# over /app/config.yaml, so the live file stays the operator's and a deploy
# never writes it.
COPY docker/config.docker.yaml /app/config.yaml

COPY docker/entrypoint.sh /usr/local/bin/letapis-entrypoint
COPY docker/health_gate.py /usr/local/bin/health-gate
COPY docker/preload_weights.py /usr/local/bin/preload-weights
RUN chmod 0755 /usr/local/bin/letapis-entrypoint /usr/local/bin/health-gate \
    /usr/local/bin/preload-weights

# The deployment shape, pinned by env because env wins over the config file
# (config.py merges env over yaml): the container's environment decides the listen
# address, the volume decides where the spool lives. A host config that
# left spool relative ("data/spool") would resolve under /app and lose every
# task on the next recreate — the spool must land exactly on the mounted volume.
# HF_HOME points the weight cache at /hf-cache, the volume mounted from
# the host: the standard PDF pipeline pulls its layout weights on first use, and
# a cache inside the container filesystem would be wiped by every --force-recreate.
ENV PATH="/app/.venv/bin:${PATH}" \
    LETAPIS_EXTRACT_SERVER__HOST=0.0.0.0 \
    LETAPIS_EXTRACT_SERVER__PORT=8100 \
    LETAPIS_EXTRACT_SPOOL__PATH=/data/spool \
    HF_HOME=/hf-cache
# glibc keeps freed torch buffers: a 613-page PDF peaked at 4.9 GB of worker rss, 2.0 GB with these.
ENV MALLOC_MMAP_THRESHOLD_=131072 \
    MALLOC_ARENA_MAX=2

EXPOSE 8100

ENTRYPOINT ["/usr/local/bin/letapis-entrypoint"]