#!/bin/sh
set -eu

if [ "$(id -u)" != "10001" ] || [ "$(id -g)" != "10001" ]; then
    printf '%s\n' 'This image requires UID and GID 10001.' >&2
    exit 1
fi

exec "$@"
