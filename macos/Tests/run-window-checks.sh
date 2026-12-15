#!/bin/bash
# Run in a logged-in session. Only the test app receives clicks and shortcuts.
set -euo pipefail
cd "$(dirname "$0")/.."
dir=$(mktemp -d)
trap 'rm -rf "$dir"' EXIT
app="$dir/WindowChecks.app"
mkdir -p "$app/Contents/MacOS"
swiftc -parse-as-library -target "$(uname -m)-apple-macosx13.0" \
    Sources/HarnessApp/WindowTitleBar.swift Tests/WindowTitleBarChecks.swift -o "$app/Contents/MacOS/WindowChecks"
cat > "$app/Contents/Info.plist" <<'PLIST'
<plist version="1.0"><dict>
<key>CFBundleExecutable</key><string>WindowChecks</string>
<key>CFBundleIdentifier</key><string>local.opensam.tests.window</string>
<key>CFBundlePackageType</key><string>APPL</string>
<key>NSPrincipalClass</key><string>NSApplication</string>
</dict></plist>
PLIST
codesign -fs - "$app"
open -n -W --stdout "$dir/check.log" --stderr "$dir/error.log" "$app"
cat "$dir/check.log"
grep -q '^Close passed' "$dir/check.log" || { cat "$dir/error.log" >&2; exit 1; }
