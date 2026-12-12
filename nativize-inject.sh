#!/usr/bin/env bash
set -euo pipefail

test -f package.json
test -f capacitor.config.ts

if [ -z "${CAPACITOR_SERVER_URL:-}" ]; then
  export CAPACITOR_SERVER_URL="${CAPACITOR_SERVER_URL:-https://campus-circle.onrender.com}"
fi

if [[ "$CAPACITOR_SERVER_URL" != https://* ]]; then
  echo "CAPACITOR_SERVER_URL must be an HTTPS URL." >&2
  exit 1
fi

npm run build
test -f dist/index.html

echo "Nativize web shell ready for ${CAPACITOR_SERVER_URL}"
