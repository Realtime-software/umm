#!/bin/sh
# Builds the executables of UMM Manager for Mac.app and UMM Surveillance for
# Mac.app from macos_launcher.c (for Apple silicon and Intel) and signs the
# apps ad hoc; and UMM Player for Mac.app from macos_player.m, with the player's
# page in it.  Run it on a Mac after changing the launcher, the player or its
# page (media/camera/open_recordings.html, unlock.js), a script or an
# Info.plist, before a release:
#     sh umm_manager/build_macos_app.sh
set -e
cd "$(dirname "$0")/.."
for NAME in Manager Surveillance; do
    APP="UMM $NAME for Mac.app"
    mkdir -p "$APP/Contents/MacOS"
    clang -O2 -arch arm64 -arch x86_64 -mmacosx-version-min=10.13 \
          -o "$APP/Contents/MacOS/UMM $NAME" umm_manager/macos_launcher.c
    codesign --force --sign - "$APP"
    codesign --verify --verbose "$APP"
done

APP="UMM Player for Mac.app"
mkdir -p "$APP/Contents/MacOS"
clang -fobjc-arc -O2 -Wall -Wno-unguarded-availability-new -arch arm64 -arch x86_64 -mmacosx-version-min=10.13 \
      -framework Cocoa -framework WebKit -o "$APP/Contents/MacOS/UMM Player" umm_manager/macos_player.m
PYTHONDONTWRITEBYTECODE=1 python3 -c "
import sys; from media.camera.locked import opener
open(sys.argv[1], 'w', encoding='utf-8').write(opener())" "$APP/Contents/Resources/player.html"
codesign --force --sign - "$APP"
codesign --verify --verbose "$APP"
