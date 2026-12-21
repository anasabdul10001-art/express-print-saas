#!/bin/bash
# Builds the macOS NettoDesk Agent: a universal2 .app (Apple Silicon and
# Intel in one file, so the seller never has to know which Mac they have)
# inside dist/NettoDeskAgent-macOS.dmg. Run from inside this folder on a
# Mac (or the "Build print agent (macOS)" GitHub workflow):
#
#   ./build_macos.sh
#
# The app is ad-hoc signed only - there is no Apple Developer account yet,
# so Gatekeeper will warn on first open. That is expected and documented
# for the seller (right-click -> Open); do not "fix" it by telling anyone
# to switch Gatekeeper off.
set -euo pipefail
cd "$(dirname "$0")"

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
    --target-arch universal2 \
    --icon build/NettoDeskAgent.icns \
    --collect-all pypdfium2 --collect-all pypdfium2_raw \
    main.py

APP="dist/NettoDesk Agent.app"
# Ad-hoc signature: required for the arm64 slice to run at all, and it
# keeps the bundle intact. It is not a Developer ID signature.
codesign --force --deep --sign - "$APP"
echo "Architectures: $(lipo -archs "$APP/Contents/MacOS/NettoDesk Agent")"

# Smoke test the built program itself (imports, version, printer list).
"$APP/Contents/MacOS/NettoDesk Agent" --smoke-test

rm -rf build/dmg
mkdir -p build/dmg
cp -R "$APP" build/dmg/
ln -s /Applications build/dmg/Applications
hdiutil create -volname "NettoDesk Agent" -srcfolder build/dmg -ov -format UDZO \
    dist/NettoDeskAgent-macOS.dmg

echo ""
echo "Done. The finished program is at dist/NettoDeskAgent-macOS.dmg"
