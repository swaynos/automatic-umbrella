#!/bin/sh
set -eu
ROOT=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
APP="$ROOT/.build/RecordFlow.app"
CONTENTS="$APP/Contents"
mkdir -p "$CONTENTS/MacOS"
swiftc -parse-as-library -O \
  -framework AppKit \
  -framework AVFoundation \
  -framework AudioToolbox \
  "$ROOT/native/RecordFlow/main.swift" \
  -o "$CONTENTS/MacOS/RecordFlow"
cat > "$CONTENTS/Info.plist" <<'PLIST'
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>CFBundleExecutable</key><string>RecordFlow</string>
  <key>CFBundleIdentifier</key><string>com.automaticumbrella.recordflow</string>
  <key>CFBundleName</key><string>Record Flow</string>
  <key>CFBundlePackageType</key><string>APPL</string>
  <key>CFBundleShortVersionString</key><string>0.1.0</string>
  <key>CFBundleVersion</key><string>1</string>
  <key>LSUIElement</key><true/>
  <key>NSMicrophoneUsageDescription</key>
  <string>Record Flow records your narration while you demonstrate a browser flow. Recording starts only when you press Start.</string>
</dict>
</plist>
PLIST
codesign --force --sign - --timestamp=none "$APP"
printf '%s\n' "Built $APP"
