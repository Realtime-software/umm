#!/bin/sh
# Builds UMM Manager for Mac.app's executable from macos_launcher.c (for Apple
# silicon and Intel) and signs the app ad hoc.  Run it on a Mac after
# changing the launcher, the script or Info.plist, before a release:
#     sh umm_manager/build_macos_app.sh
set -e
cd "$(dirname "$0")/.."
APP="UMM Manager for Mac.app"
mkdir -p "$APP/Contents/MacOS"
clang -O2 -arch arm64 -arch x86_64 -mmacosx-version-min=10.13 \
      -o "$APP/Contents/MacOS/UMM Manager" umm_manager/macos_launcher.c
codesign --force --sign - "$APP"
codesign --verify --verbose "$APP"
