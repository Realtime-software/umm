/* UMM Manager for Mac.app's executable: runs Contents/Resources/launch.sh.  A
   compiled program, not the script itself, so that macOS asks for (and
   remembers) access to the folder the app is in. */
#include <mach-o/dyld.h>
#include <libgen.h>
#include <limits.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>

int main(int argc, char **argv) {
    char exe[PATH_MAX], real[PATH_MAX], script[PATH_MAX + 64];
    uint32_t size = sizeof exe;
    if (_NSGetExecutablePath(exe, &size) != 0 || !realpath(exe, real)) return 1;
    char *macos = dirname(real);                      /* .../Contents/MacOS */
    snprintf(script, sizeof script, "%s/../Resources/launch.sh", macos);
    char *args[] = {"/bin/sh", script, NULL};
    execv("/bin/sh", args);
    perror("UMM Manager: /bin/sh");
    return 1;
}
