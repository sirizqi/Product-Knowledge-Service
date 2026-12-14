FROM alpine:3.22 AS release-arm64
ADD --checksum=sha256:befa94dd732dbb13cfc10c01bb5c84cba25885ee82b4fa8edf656d6958ff96d7 \
    https://github.com/anomalyco/opencode/releases/download/v2.5.1/opencode-linux-arm64-musl.tar.gz /tmp/opencode.tar.gz
RUN tar -xzf /tmp/opencode.tar.gz -C /tmp opencode

FROM alpine:3.22 AS release-amd64
ADD --checksum=sha256:f63eb18f629813fa5a79585c054964bbb85d28423a70ca2602d1949b43c16ed2 \
    https://github.com/anomalyco/opencode/releases/download/v2.5.1/opencode-linux-x64-baseline-musl.tar.gz /tmp/opencode.tar.gz
RUN tar -xzf /tmp/opencode.tar.gz -C /tmp opencode

FROM release-${TARGETARCH} AS release

FROM alpine:3.22 AS connector-tools
RUN apk add --no-cache ca-certificates libgcc libstdc++ nodejs npm \
    && npm install --global --omit=dev --no-audit --no-fund @azure-devops/mcp@2.11.1 \
    && npm install --prefix /opt/knowledge-mcp --save-exact --omit=dev --no-audit --no-fund \
        @modelcontextprotocol/sdk@1.32.2 zod@3.25.76 \
    && npm cache clean --force
COPY knowledge/ /opt/knowledge-mcp/
COPY --chmod=755 azure-devops-mcp.sh /usr/local/bin/knowledge-azure-devops-mcp

FROM connector-tools AS connector-verifier
ENTRYPOINT ["node", "/opt/knowledge-mcp/verify.mjs"]

FROM connector-tools AS opencode-runtime
ENV BUN_RUNTIME_TRANSPILER_CACHE_PATH=0
COPY --from=release /tmp/opencode /usr/local/bin/opencode
WORKDIR /workspace
COPY opencode.jsonc ./
ENTRYPOINT ["opencode"]
