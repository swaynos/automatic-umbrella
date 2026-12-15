#!/bin/sh
set -eu
ROOT=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
APP=${RECORD_FLOW_APP_PATH:-"$ROOT/.build/RecordFlow.app"}
CONTENTS="$APP/Contents"
RESOURCES="$CONTENTS/Resources"
ICON_SOURCE="$ROOT/native/RecordFlow/Resources/Glossy Ruby Record Glass Icon.png"
STOP_TEMPLATE_MASTER="$ROOT/native/RecordFlow/Resources/RecordFlowStopTemplateMaster.png"
STOP_TEMPLATE_1X="$ROOT/native/RecordFlow/Resources/RecordFlowStopTemplate.png"
STOP_TEMPLATE_2X="$ROOT/native/RecordFlow/Resources/RecordFlowStopTemplate@2x.png"
mkdir -p "$CONTENTS/MacOS" "$RESOURCES" "$ROOT/.build"

if [ ! -s "$ICON_SOURCE" ]; then
  printf '%s\n' "Missing Record Flow application artwork: $ICON_SOURCE" >&2
  exit 1
fi

for image in "$STOP_TEMPLATE_MASTER" "$STOP_TEMPLATE_1X" "$STOP_TEMPLATE_2X"; do
  if [ ! -s "$image" ]; then
    printf '%s\n' "Missing Record Flow menu bar artwork: $image" >&2
    exit 1
  fi
  if ! /usr/bin/sips -g hasAlpha "$image" | /usr/bin/grep -q 'hasAlpha: yes'; then
    printf '%s\n' "Record Flow menu bar artwork must have an alpha channel: $image" >&2
    exit 1
  fi
done

require_dimensions() {
  image=$1
  expected=$2
  dimensions=$(/usr/bin/sips -g pixelWidth -g pixelHeight "$image")
  if ! printf '%s\n' "$dimensions" | /usr/bin/grep -q "pixelWidth: $expected" ||
     ! printf '%s\n' "$dimensions" | /usr/bin/grep -q "pixelHeight: $expected"; then
    printf '%s\n' "Unexpected Record Flow menu bar artwork dimensions: $image (expected ${expected}x${expected})" >&2
    exit 1
  fi
}
require_dimensions "$STOP_TEMPLATE_MASTER" 780
require_dimensions "$STOP_TEMPLATE_1X" 18
require_dimensions "$STOP_TEMPLATE_2X" 36

ICONSET_ROOT=$(/usr/bin/mktemp -d "$ROOT/.build/recordflow-iconset.XXXXXX")
ICONSET="$ICONSET_ROOT/RecordFlow.iconset"
mkdir -p "$ICONSET"
cleanup_iconset() {
  /bin/rm -rf "$ICONSET_ROOT"
}
trap cleanup_iconset EXIT HUP INT TERM

make_icon() {
  size=$1
  name=$2
  /usr/bin/sips -s format png -z "$size" "$size" \
    "$ICON_SOURCE" --out "$ICONSET/$name" >/dev/null
}

make_icon 16 icon_16x16.png
make_icon 32 icon_16x16@2x.png
make_icon 32 icon_32x32.png
make_icon 64 icon_32x32@2x.png
make_icon 128 icon_128x128.png
make_icon 256 icon_128x128@2x.png
make_icon 256 icon_256x256.png
make_icon 512 icon_256x256@2x.png
make_icon 512 icon_512x512.png
make_icon 1024 icon_512x512@2x.png
/usr/bin/iconutil --convert icns --output "$RESOURCES/RecordFlow.icns" "$ICONSET"
/bin/cp "$ICON_SOURCE" "$RESOURCES/RecordFlowArtwork.png"
/bin/cp "$STOP_TEMPLATE_MASTER" "$RESOURCES/RecordFlowStopTemplateMaster.png"
/bin/cp "$STOP_TEMPLATE_1X" "$RESOURCES/RecordFlowStopTemplate.png"
/bin/cp "$STOP_TEMPLATE_2X" "$RESOURCES/RecordFlowStopTemplate@2x.png"

STATE_HOME=${XDG_STATE_HOME:-"$HOME/.local/state"}
STATE_HOME=$(/usr/bin/python3 -c \
  'import os,sys; print(os.path.realpath(os.path.expanduser(sys.argv[1])))' \
  "$STATE_HOME")
SOCKET_PATH="$STATE_HOME/automatic-umbrella/record-flow/control.sock"
LOCK_PATH="$SOCKET_PATH.controller-lock"
SOCKET_XML=$(/usr/bin/python3 -c \
  'import html,sys; print(html.escape(sys.argv[1], quote=True))' "$SOCKET_PATH")
LOCK_XML=$(/usr/bin/python3 -c \
  'import html,sys; print(html.escape(sys.argv[1], quote=True))' "$LOCK_PATH")
swiftc -parse-as-library -O \
  -framework AppKit \
  -framework AVFoundation \
  -framework AudioToolbox \
  -framework CoreAudio \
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
  <key>CFBundleDisplayName</key><string>Record Flow</string>
  <key>CFBundleIconFile</key><string>RecordFlow.icns</string>
  <key>CFBundlePackageType</key><string>APPL</string>
  <key>CFBundleShortVersionString</key><string>0.1.0</string>
  <key>CFBundleVersion</key><string>1</string>
  <key>LSUIElement</key><false/>
  <key>LSApplicationCategoryType</key><string>public.app-category.utilities</string>
  <key>RecordFlowSocketPath</key><string>SOCKET_PLACEHOLDER</string>
  <key>RecordFlowControllerLockPath</key><string>LOCK_PLACEHOLDER</string>
  <key>NSMicrophoneUsageDescription</key>
  <string>Record Flow captures audio only when you select a microphone. None — video only does not activate microphone input.</string>
</dict>
</plist>
PLIST
sed -i '' \
  -e "s|SOCKET_PLACEHOLDER|$SOCKET_XML|g" \
  -e "s|LOCK_PLACEHOLDER|$LOCK_XML|g" \
  "$CONTENTS/Info.plist"
codesign --force --sign - --timestamp=none "$APP"
printf '%s\n' "Built $APP"
