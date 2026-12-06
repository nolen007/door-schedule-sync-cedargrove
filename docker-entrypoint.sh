#!/bin/sh
set -e

if [ "$(id -u)" = "0" ]; then
    exec setpriv --reuid=dss --regid=dss --init-groups -- "$0" "$@"
fi

DATABASE="${DATABASE_PATH:-/data/app.db}"
DATA_DIR="$(dirname "$DATABASE")"

if ! [ -d "$DATA_DIR" ] || ! [ -w "$DATA_DIR" ] || ! [ -x "$DATA_DIR" ]; then
    echo "The app user needs write and search access to $DATA_DIR." >&2
    exit 1
fi

for file in "$DATABASE" "$DATABASE-wal" "$DATABASE-shm" "$DATA_DIR/secret_key" "$DATA_DIR/fernet.key"; do
    if [ -e "$file" ] && { ! [ -f "$file" ] || ! [ -r "$file" ] || ! [ -w "$file" ]; }; then
        echo "The app user needs read and write access to $file." >&2
        exit 1
    fi
done

exec "$@"
