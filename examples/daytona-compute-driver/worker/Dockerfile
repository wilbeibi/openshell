FROM debian:13-slim
RUN apt-get update && apt-get install -y --no-install-recommends ca-certificates curl iproute2 procps socat util-linux && apt-get clean && rm -rf /var/lib/apt/lists/*
WORKDIR /opt/daytona
RUN curl -fsSL https://github.com/ai-openshell/openshell/releases/download/v0.1.10/openshell-sandbox-x86_64-unknown-linux-musl.tar.gz -o /tmp/runtime.tgz && echo '4ee38fbf38a9d3f383f958f868f1eefabb31f1e095d4e08f44a1394ab0a0b95c  /tmp/runtime.tgz' | sha256sum -c - && tar -xzf /tmp/runtime.tgz openshell-sandbox && rm /tmp/runtime.tgz
RUN curl -fsSL https://github.com/erebe/wstunnel/releases/download/v11.0.0/wstunnel_11.0.0_linux_amd64.tar.gz -o /tmp/transport.tgz && echo '9708a99717b5a951453c2ff7c14c25d3418d02ca7fcb96fdb382a8f2083bab5e  /tmp/transport.tgz' | sha256sum -c - && tar -xzf /tmp/transport.tgz wstunnel && chmod 755 wstunnel && rm /tmp/transport.tgz
RUN groupadd -g 1500 sandbox && useradd -u 1500 -g sandbox -d /sandbox -M sandbox && install -d -o sandbox -g sandbox -m 700 /sandbox /.openshell/channel/sandbox
COPY --chmod=755 launch /opt/daytona/launch
