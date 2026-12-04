#!/usr/bin/env bash
# Build Phial.app into ~/Applications (no Xcode needed: the Command Line Tools' swiftc).
#   mac/build.sh            # build and install
#   mac/build.sh --dock     # also pin it to the Dock
set -euo pipefail
here="$(cd "$(dirname "$0")" && pwd)"
project="$(dirname "$here")"
app="$HOME/Applications/Phial.app"
work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT

swiftc -O -o "$work/Phial" "$here/Phial.swift" -framework AppKit -framework WebKit
swiftc -O -o "$work/phial-calendar" "$here/calendar.swift" -framework EventKit
swiftc -o "$work/icon" "$here/icon.swift" -framework AppKit
"$work/icon" "$work/icon.png"
mkdir -p "$work/Phial.iconset"
for s in 16 32 128 256 512; do
  sips -z $s $s "$work/icon.png" --out "$work/Phial.iconset/icon_${s}x${s}.png" >/dev/null
  sips -z $((s*2)) $((s*2)) "$work/icon.png" --out "$work/Phial.iconset/icon_${s}x${s}@2x.png" >/dev/null
done
iconutil -c icns "$work/Phial.iconset" -o "$work/Phial.icns"

rm -rf "$app"
mkdir -p "$app/Contents/MacOS" "$app/Contents/Resources"
cp "$work/Phial" "$app/Contents/MacOS/Phial"
cp "$work/phial-calendar" "$app/Contents/MacOS/phial-calendar"
cp "$work/Phial.icns" "$app/Contents/Resources/Phial.icns"
cat > "$app/Contents/Info.plist" <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>CFBundleName</key><string>Phial</string>
  <key>CFBundleDisplayName</key><string>Phial</string>
  <key>CFBundleIdentifier</key><string>local.phial.app</string>
  <key>CFBundleExecutable</key><string>Phial</string>
  <key>CFBundleIconFile</key><string>Phial</string>
  <key>PhialProjectDir</key><string>$project</string>
  <key>NSCalendarsFullAccessUsageDescription</key><string>Phial reads your calendars to find free time, and moves missed study blocks into it.</string>
  <key>NSCalendarsUsageDescription</key><string>Phial reads your calendars to find free time, and moves missed study blocks into it.</string>
  <key>CFBundlePackageType</key><string>APPL</string>
  <key>CFBundleShortVersionString</key><string>1.0</string>
  <key>CFBundleVersion</key><string>1</string>
  <key>LSMinimumSystemVersion</key><string>13.0</string>
  <key>NSHighResolutionCapable</key><true/>
  <key>NSAppTransportSecurity</key><dict><key>NSAllowsLocalNetworking</key><true/></dict>
</dict></plist>
PLIST
codesign --force --sign - "$app" >/dev/null 2>&1 || true
touch "$app"
echo "Built $app"

if [ "${1:-}" = "--dock" ] && ! defaults read com.apple.dock persistent-apps | grep -q "Phial.app"; then
  defaults write com.apple.dock persistent-apps -array-add \
    "<dict><key>tile-data</key><dict><key>file-data</key><dict><key>_CFURLString</key><string>file://$app/</string><key>_CFURLStringType</key><integer>15</integer></dict></dict></dict>"
  killall Dock
  echo "Pinned to the Dock"
fi
