# Supply reviewed immutable base images. No image is pulled or enabled by the app.
ARG DOCKER_CLI_IMAGE
ARG LSP_GATEWAY_BASE_IMAGE
FROM ${DOCKER_CLI_IMAGE} AS docker_cli
FROM ${LSP_GATEWAY_BASE_IMAGE}
ARG DOCKER_CLI_IMAGE
ARG LSP_GATEWAY_BASE_IMAGE
RUN python -c 'import os,re; assert all(re.fullmatch(r"(?:sha256:[0-9a-f]{64}|[a-zA-Z0-9./:_-]+@sha256:[0-9a-f]{64})", os.environ[k]) for k in ("DOCKER_CLI_IMAGE","LSP_GATEWAY_BASE_IMAGE"))'
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 LSP_STATE_DIR=/data
WORKDIR /srv
COPY --from=docker_cli /usr/local/bin/docker /usr/bin/docker
COPY requirements-lsp.txt ./
RUN pip install --no-cache-dir -r requirements-lsp.txt \
    && groupadd --gid 10001 lsp \
    && useradd --uid 10001 --gid 10001 --no-create-home --home-dir /nonexistent lsp \
    && install -d -m 0700 -o 10001 -g 10001 /data
COPY --chmod=0755 zoj_lsp ./zoj_lsp
COPY --chmod=0755 zoj_lsp_auth ./zoj_lsp_auth
COPY --chmod=0755 zoj_judge_formats ./zoj_judge_formats
USER 10001:10001
EXPOSE 8190
CMD ["uvicorn", "zoj_lsp.main:app", "--host", "0.0.0.0", "--port", "8190", "--workers", "1", "--ws-max-size", "2097152", "--ws-max-queue", "4", "--no-access-log", "--log-level", "warning"]
