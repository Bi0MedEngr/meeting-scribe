#!/bin/bash
# Build and install /Applications/Meeting Scribe.app (launcher bundle around the system Python 3,
# which needs PySide6 + numpy; whisper-cpp, ffmpeg, pandoc from Homebrew; Claude Code on PATH).
set -euo pipefail
SRC="$(cd "$(dirname "$0")" && pwd)"
NAME="Meeting Scribe"
WORK="$HOME/Library/Caches/MeetingScribe-build"
APP="$WORK/$NAME.app"
python3 -m py_compile "$SRC/meeting_scribe.py"
mkdir -p "$WORK" "$SRC/build"
swiftc -O -o "$SRC/build/meeting-capture" "$SRC/capture/main.swift" 2>&1 | grep -v "warning:\|^ *[0-9]* |\|^ *|" || true
swiftc -O -o "$SRC/build/meeting-hotkeys" "$SRC/capture/hotkeys.swift" 2>&1 | grep -v "warning:\|^ *[0-9]* |\|^ *|" || true
[ -x "$SRC/build/meeting-capture" ] && [ -x "$SRC/build/meeting-hotkeys" ]
[ -f "$SRC/AppIcon.png" ] || python3 "$SRC/make_icon.py" "$SRC/AppIcon.png"

rm -rf "$APP"
mkdir -p "$APP/Contents/MacOS" "$APP/Contents/Resources"
ICONSET="$WORK/AppIcon.iconset"; rm -rf "$ICONSET"; mkdir -p "$ICONSET"
for s in 16 32 64 128 256 512; do
  sips -z $s $s "$SRC/AppIcon.png" --out "$ICONSET/icon_${s}x${s}.png" >/dev/null
  sips -z $((s*2)) $((s*2)) "$SRC/AppIcon.png" --out "$ICONSET/icon_${s}x${s}@2x.png" >/dev/null
done
iconutil -c icns "$ICONSET" -o "$APP/Contents/Resources/AppIcon.icns"
cp "$SRC/AppIcon.png" "$SRC/meeting_scribe.py" "$SRC/build/meeting-capture" "$SRC/build/meeting-hotkeys" "$APP/Contents/Resources/"
VERSION=$(python3 -c "import re;print(re.search(r'VERSION = \"(.+?)\"', open('$SRC/meeting_scribe.py').read()).group(1))")

cat > "$APP/Contents/Info.plist" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>CFBundleName</key><string>$NAME</string>
  <key>CFBundleDisplayName</key><string>$NAME</string>
  <key>CFBundleExecutable</key><string>MeetingScribe</string>
  <key>CFBundleIconFile</key><string>AppIcon</string>
  <key>CFBundleIdentifier</key><string>com.krishoffman.meetingscribe</string>
  <key>CFBundlePackageType</key><string>APPL</string>
  <key>CFBundleShortVersionString</key><string>$VERSION</string>
  <key>CFBundleVersion</key><string>$VERSION</string>
  <key>LSMinimumSystemVersion</key><string>14.2</string>
  <key>LSArchitecturePriority</key><array><string>arm64</string></array>
  <key>LSRequiresNativeExecution</key><true/>
  <key>NSHighResolutionCapable</key><true/>
  <key>NSMicrophoneUsageDescription</key><string>Meeting Scribe records your side of the meeting from the microphone.</string>
  <key>NSAudioCaptureUsageDescription</key><string>Meeting Scribe records the meeting audio playing on this Mac so it can transcribe what others say.</string>
</dict></plist>
EOF

cat > "$APP/Contents/MacOS/MeetingScribe" <<'EOF'
#!/bin/bash
export PATH="$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:$PATH"
PYTHON=""
for c in /Library/Frameworks/Python.framework/Versions/Current/bin/python3 /opt/homebrew/bin/python3 /usr/local/bin/python3; do
  # the launcher is a script, so LaunchServices may start it under Rosetta; the wheels are arm64-only
  if [ -x "$c" ] && arch -arm64 "$c" -c "import PySide6, numpy" 2>/dev/null; then PYTHON="$c"; break; fi
done
if [ -z "$PYTHON" ]; then
  osascript -e 'display alert "Meeting Scribe" message "Python 3 with PySide6 and numpy was not found.  pip3 install PySide6 numpy" as critical'
  exit 1
fi
mkdir -p "$HOME/Library/Logs"
exec arch -arm64 "$PYTHON" "$(dirname "$0")/../Resources/meeting_scribe.py" "$@" 2>>"$HOME/Library/Logs/Meeting Scribe.log"
EOF
chmod +x "$APP/Contents/MacOS/MeetingScribe"
codesign --force --deep --sign - "$APP"
codesign --verify --deep --strict "$APP"

if pgrep -f "Meeting Scribe.app/Contents" >/dev/null; then
  echo "Meeting Scribe is running: quit it and re-run to install. Built at $APP"
  exit 0
fi
rm -rf "/Applications/$NAME.app"
ditto "$APP" "/Applications/$NAME.app"
echo "Installed /Applications/$NAME.app ($VERSION)"
