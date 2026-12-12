#!/usr/bin/env bash
set -euo pipefail

PLIST="ios/App/App/Info.plist"
if [ -f "$PLIST" ] && command -v /usr/libexec/PlistBuddy >/dev/null 2>&1; then
  for entry in \
    "NSCameraUsageDescription:string:Campus Circle uses the camera for profile and age verification." \
    "NSPhotoLibraryUsageDescription:string:Campus Circle uses photo access so you can add a profile photo."
  do
    key="${entry%%:*}"
    rest="${entry#*:}"
    value="${rest#*:}"
    if ! /usr/libexec/PlistBuddy -c "Print :$key" "$PLIST" >/dev/null 2>&1; then
      /usr/libexec/PlistBuddy -c "Add :$key string $value" "$PLIST"
    fi
  done
fi

if [ -d android/app/src/main ]; then
  MAIN="android/app/src/main/AndroidManifest.xml"
  if [ -f "$MAIN" ] && ! grep -q 'android.permission.CAMERA' "$MAIN"; then
    sed -i '/<uses-permission android:name="android.permission.INTERNET"\\/?>/a\
    <uses-permission android:name="android.permission.CAMERA" />' "$MAIN"
  fi
fi
