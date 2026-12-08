FROM composer:2 AS composer
FROM php:8.4-cli-bookworm

RUN apt-get update \
    && apt-get install -y --no-install-recommends git libicu-dev libpq-dev libzip-dev unzip \
    && docker-php-ext-install -j2 bcmath intl pcntl pdo_pgsql pgsql zip \
    && rm -rf /var/lib/apt/lists/*

COPY --from=composer /usr/bin/composer /usr/local/bin/composer
COPY --chmod=0555 require-agent-user.sh /usr/local/bin/require-agent-user

RUN groupadd --gid 10001 agent \
    && useradd --uid 10001 --gid 10001 --create-home --shell /usr/sbin/nologin agent \
    && install -d -o 10001 -g 10001 /workspace /build

ENV HOME=/home/agent
USER 10001:10001
WORKDIR /workspace
ENTRYPOINT ["/usr/local/bin/require-agent-user", "docker-php-entrypoint"]
CMD ["bash"]
