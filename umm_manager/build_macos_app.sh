#!/bin/sh
# Builds the executables of UMM Manager for Mac.app and UMM Surveillance for
# Mac.app from macos_launcher.c (for Apple silicon and Intel) and signs the
# apps ad hoc.  Run it on a Mac after changing the launcher, a script or an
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
