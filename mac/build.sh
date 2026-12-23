#!/bin/bash
set -euo pipefail
cd "$(dirname "$0")/.."
mkdir -p dist
tmp=$(mktemp -d "$PWD/dist/pack.XXXXXX")
app="$tmp/鼓谱工坊.app"
root="$app/Contents"
res="$root/Resources/studio"
mkdir -p "$root/MacOS" "$res/static"
cp *.py *.js requirements.* Start.command LICENSE README.md "$res/"
cp static/{app.js,batch.js,index.html,style.css} "$res/static/"
cp mac/Score.icns "$root/Resources/"
cp LICENSE "$tmp/许可.txt"
cp example/Night-Ride.* "$tmp/"
ln -s /Applications "$tmp/Applications"
cat > "$root/Info.plist" <<'PLIST'
<?xml version="1.0" encoding="UTF-8"?>
<plist version="1.0"><dict>
<key>CFBundleIdentifier</key><string>com.github.xieguilong5-cpu.drumscore.nc</string>
<key>CFBundleIconFile</key><string>Score</string>
<key>CFBundleName</key><string>鼓谱工坊</string>
<key>CFBundleExecutable</key><string>DrumScore</string>
<key>CFBundlePackageType</key><string>APPL</string>
<key>CFBundleShortVersionString</key><string>2.0.0</string>
<key>CFBundleVersion</key><string>200</string>
<key>LSMinimumSystemVersion</key><string>13.0</string>
<key>NSHighResolutionCapable</key><true/>
</dict></plist>
PLIST
clang -Os -fobjc-arc -mmacosx-version-min=13.0 -arch arm64 -arch x86_64 -framework Cocoa mac/Launcher.m -o "$root/MacOS/DrumScore"
codesign --force --sign - "$app"
codesign --verify --deep --strict "$app"
hdiutil create -volname '鼓谱工坊 · 仅限非商用' -srcfolder "$tmp" -format UDZO "dist/DrumScore-Studio-macOS.dmg"
