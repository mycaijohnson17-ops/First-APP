#!/usr/bin/env bash
set -euo pipefail

if [ -f android/app/src/main/AndroidManifest.xml ]; then
  chmod +x android/gradlew 2>/dev/null || true
fi
