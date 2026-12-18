#!/bin/zsh
set -euo pipefail

SCRIPT_DIR="${0:A:h}"
PLUGIN_DIR="${SCRIPT_DIR:h}"
BUILD_DIR="${SCRIPT_DIR}/build"
# Sign outside File Provider folders: FinderInfo on a new .app breaks codesign.
STAGE="$(/usr/bin/mktemp -d "${TMPDIR:-/tmp}/usage-build.XXXXXXXX")"
trap '/bin/rm -rf "$STAGE"' EXIT
APP_PATH="$STAGE/QuotaWake.app"

export MACOSX_DEPLOYMENT_TARGET=13.0
mkdir -p "${APP_PATH}/Contents/MacOS" "${APP_PATH}/Contents/Resources"

/usr/bin/swiftc \
  -target arm64-apple-macos13.0 -swift-version 5 \
  -O \
  -framework AppKit \
  "${SCRIPT_DIR}/Sources/QuotaWake/main.swift" \
  -o "${APP_PATH}/Contents/MacOS/QuotaWake"

/usr/bin/swiftc \
  -target arm64-apple-macos13.0 -swift-version 5 \
  -O \
  -framework AppKit \
  "${SCRIPT_DIR}/Sources/QuotaWakeWatcher/main.swift" \
  -o "${APP_PATH}/Contents/MacOS/QuotaWakeWatcher"

/usr/bin/ditto --norsrc "${SCRIPT_DIR}/Info.plist" "${APP_PATH}/Contents/Info.plist"
for script in codex_usage.py recovery.py autoresume.py; do
  /usr/bin/ditto --norsrc "${PLUGIN_DIR}/skills/codex-usage/scripts/$script" "${APP_PATH}/Contents/Resources/$script"
done

/usr/bin/codesign --force --deep --sign - "${APP_PATH}"
/usr/bin/codesign --verify --deep --strict "${APP_PATH}"
/usr/bin/plutil -lint "${APP_PATH}/Contents/Info.plist"
"${APP_PATH}/Contents/MacOS/QuotaWake" --self-test
"${APP_PATH}/Contents/MacOS/QuotaWakeWatcher" --self-test

mkdir -p "$BUILD_DIR"
OUT="$BUILD_DIR/QuotaWake.app"
if [[ -e "$OUT" ]]; then
  [[ -d "$OUT" && ! -L "$OUT" && -f "$OUT/Contents/MacOS/QuotaWake" ]] || exit 1
  /bin/mv "$OUT" "$STAGE/previous-build"
fi
/usr/bin/ditto --norsrc "$APP_PATH" "$OUT"
# File Provider adds FinderInfo to folders in Documents. Only sign/strict-check
# the pristine build and its extracted ZIP. Still check the local content seal.
/usr/bin/codesign --verify --deep "$OUT"
VERSION="$(/usr/bin/plutil -extract CFBundleShortVersionString raw -o - "$APP_PATH/Contents/Info.plist")"
ARCHIVE="QuotaWake-$VERSION-arm64.zip"
/usr/bin/ditto -c -k --norsrc --keepParent "$APP_PATH" "$STAGE/$ARCHIVE"
/usr/bin/unzip -tq "$STAGE/$ARCHIVE"
/usr/bin/ditto -x -k --norsrc "$STAGE/$ARCHIVE" "$STAGE/verify"
/usr/bin/codesign --verify --deep --strict "$STAGE/verify/QuotaWake.app"
/bin/mv "$STAGE/$ARCHIVE" "$BUILD_DIR/$ARCHIVE"
print "Built: $OUT"
