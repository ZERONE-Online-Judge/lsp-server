# An operator supplies an already qualified, immutable catalogue toolchain image.
# It is reused as a read-only SDK layer; no judge container/queue is contacted.
ARG TOOLCHAIN_BASE
FROM ${TOOLCHAIN_BASE}
USER 0:0
ARG ENGINE
ARG TOOLCHAIN_IMAGE
LABEL kr.zoj.lsp.catalog-digest="f9b6de58b8caffa279232ab5c5f485f193a40a188fbd73a7c9112a072991d7af"
LABEL kr.zoj.lsp.pool-layout="v1"
LABEL kr.zoj.lsp.engine="${ENGINE}"
LABEL kr.zoj.lsp.toolchain-image="${TOOLCHAIN_IMAGE}"
COPY --chmod=0755 zoj_judge_formats /opt/zoj-lsp/python/zoj_judge_formats
COPY lsp_runtimes/install.py lsp_runtimes/servers.lock.json /opt/zoj-lsp/build/
ENV PYTHONPATH=/opt/zoj-lsp/python PYTHONNOUSERSITE=1 PYTHONDONTWRITEBYTECODE=1
RUN --mount=type=bind,source=lsp_runtimes/cache,target=/build-cache,readonly ZOJ_LSP_ARCHIVE_CACHE=/build-cache python /opt/zoj-lsp/build/install.py "${ENGINE}" \
    && python -c "import os; from zoj_judge_formats.catalog import TOOLS; assert os.path.isfile(TOOLS['node']); assert os.path.isfile(TOOLS['gcc11']); assert os.path.isfile(TOOLS['gpp14'])"
COPY --chmod=0755 zoj_lsp /opt/zoj-lsp/python/zoj_lsp
WORKDIR /opt/zoj-lsp
USER 10001:10001
ENTRYPOINT []
CMD ["python", "-m", "zoj_lsp.server_entrypoint"]
