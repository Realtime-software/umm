#!/bin/sh
# UMM Surveillance for Mac.app: runs umm_manager/umm-manager in the UMM folder the app is in.
# Its output goes to .pids/surveillance.log in that folder.  The app's own
# executable (built from umm_manager/macos_launcher.c) runs this script: a
# compiled program, so that macOS asks to let the app use the folder.

APP=$(cd "$(dirname "$0")/../.." && pwd)
DIR=$(dirname "$APP")

case "$APP" in
    */AppTranslocation/*)
        # macOS runs a downloaded app from a hidden copy until it has been
        # moved once in the Finder, and from there its UMM folder cannot be
        # found.  runumm setup clears this too.
        osascript -e 'display alert "UMM Surveillance" message "macOS is running UMM Surveillance from a temporary copy, so it cannot find its UMM folder.\n\nOnce only: in the Finder, drag UMM Surveillance for Mac out of the UMM folder (to the Desktop, say) and back again, then open it."' >/dev/null 2>&1
        exit 1 ;;
esac

if [ ! -x "$DIR/umm_manager/umm-manager" ]; then
    osascript -e "display alert \"UMM Surveillance\" message \"UMM Surveillance for Mac must stay in its UMM folder, beside runumm.\"" >/dev/null 2>&1
    exit 1
fi
if ! mkdir -p "$DIR/.pids" 2>/dev/null || ! : >>"$DIR/.pids/surveillance.log" 2>/dev/null; then
    # macOS's privacy protection: the folder is in Documents, Desktop,
    # Downloads or on an external drive, and the app was not allowed to use it
    osascript -e 'display alert "UMM Surveillance" message "macOS has not let UMM Surveillance use its UMM folder.\n\nIn System Settings, Privacy & Security, Files and Folders (or Full Disk Access), allow UMM Surveillance, then open it again. Or open it from Terminal: ./runumm surveillance open --terminal in the UMM folder."' >/dev/null 2>&1
    exit 1
fi
exec "$DIR/umm_manager/umm-manager" --surveillance >>"$DIR/.pids/surveillance.log" 2>&1
