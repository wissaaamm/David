FROM ubuntu:24.04

ENV DEBIAN_FRONTEND=noninteractive

RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        build-essential \
        cmake \
        ninja-build \
        pkg-config \
    && rm -rf /var/lib/apt/lists/*

RUN groupadd --gid 10001 agent \
    && useradd --uid 10001 --gid 10001 --create-home --shell /usr/sbin/nologin agent \
    && mkdir -p /workspace /build \
    && chown -R 10001:10001 /workspace /build

ENV HOME=/home/agent

COPY --chmod=0555 require-agent-user.sh /usr/local/bin/require-agent-user

USER 10001:10001

WORKDIR /workspace

ENTRYPOINT ["/usr/local/bin/require-agent-user"]
CMD ["bash"]
