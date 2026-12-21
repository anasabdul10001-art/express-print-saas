#!/bin/bash
# Builds the macOS NettoDesk Agent for ONE architecture and packs it into
# a .dmg. There is no single file for every Mac: Pillow (and other native
# dependencies) ship single-architecture wheels only, so a universal2
# PyInstaller build fails. Instead we build twice - Apple Silicon and
# Intel - and the seller picks the file for their Mac on the Print-Agents
# page. Run from inside this folder on a Mac (or via the "Build print
# agent (macOS)" GitHub workflow, which builds both):
#
#   ./build_macos.sh            # architecture of this Mac
#   ./build_macos.sh arm64      # Apple Silicon -> dist/NettoDeskAgent-macOS-arm64.dmg
#   ./build_macos.sh x86_64     # Intel         -> dist/NettoDeskAgent-macOS-intel.dmg
# TARGET_ARCH=arm64 ./build_macos.sh   # same, via environment
#
# Build on a Mac of the same architecture (CI does): the native wheels
# pip installs must match the target.
#
# The app is ad-hoc signed only - there is no Apple Developer account yet,
# so Gatekeeper will warn on first open. That is expected and documented
# for the seller (right-click -> Open); do not "fix" it by telling anyone
# to switch Gatekeeper off.
set -euo pipefail
cd "$(dirname "$0")"

TARGET_ARCH="${1:-${TARGET_ARCH:-$(uname -m)}}"
case "$TARGET_ARCH" in
    arm64)  DMG_NAME="NettoDeskAgent-macOS-arm64.dmg" ;;
    x86_64) DMG_NAME="NettoDeskAgent-macOS-intel.dmg" ;;
    *)
        echo "Unknown architecture '$TARGET_ARCH' - use arm64 (Apple Silicon) or x86_64 (Intel)." >&2
        exit 1
        ;;
esac
echo "Building NettoDesk Agent for $TARGET_ARCH -> dist/$DMG_NAME"

python3 -m pip install -r requirements-macos.txt

# App icon: the orange dot of the menu-bar icon, as an .icns.
python3 - <<'PY'
import os
from PIL import Image, ImageDraw

os.makedirs("build/NettoDeskAgent.iconset", exist_ok=True)
for size in (16, 32, 64, 128, 256, 512, 1024):
    image = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(image)
    margin = size // 16
    draw.rounded_rectangle(
        (margin, margin, size - margin, size - margin),
        radius=size // 5,
        fill="#1C1413",
    )
    dot = size // 4
    draw.ellipse(
        (size // 2 - dot, size // 2 - dot, size // 2 + dot, size // 2 + dot),
        fill="#F48050",
    )
    image.save(f"build/NettoDeskAgent.iconset/icon_{size}x{size}.png")
    if size <= 512:
        image.resize((size * 2, size * 2)).save(
            f"build/NettoDeskAgent.iconset/icon_{size}x{size}@2x.png"
        )
PY
iconutil -c icns build/NettoDeskAgent.iconset -o build/NettoDeskAgent.icns

python3 -m PyInstaller --noconfirm --windowed \
    --name "NettoDesk Agent" \
    --osx-bundle-identifier com.nettodesk.agent \
    --target-arch "$TARGET_ARCH" \
    --icon build/NettoDeskAgent.icns \
    --collect-all pypdfium2 --collect-all pypdfium2_raw \
    main.py

APP="dist/NettoDesk Agent.app"
# Ad-hoc signature: required for the arm64 slice to run at all, and it
# keeps the bundle intact. It is not a Developer ID signature.
codesign --force --deep --sign - "$APP"
echo "Architectures: $(lipo -archs "$APP/Contents/MacOS/NettoDesk Agent")"

# Smoke test the built program itself (imports, version, printer list).
# Only possible when building natively; a cross-built binary cannot run here.
if [ "$(uname -m)" = "$TARGET_ARCH" ]; then
    "$APP/Contents/MacOS/NettoDesk Agent" --smoke-test
else
    echo "Skipping smoke test: built for $TARGET_ARCH on a $(uname -m) Mac."
fi

rm -rf build/dmg
mkdir -p build/dmg
cp -R "$APP" build/dmg/
ln -s /Applications build/dmg/Applications
hdiutil create -volname "NettoDesk Agent" -srcfolder build/dmg -ov -format UDZO \
    "dist/$DMG_NAME"

echo ""
echo "Done. The finished program is at dist/$DMG_NAME"
