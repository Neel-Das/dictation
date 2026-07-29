/*
 * launcher.c — the executable inside Dictate.app.
 *
 * Why this exists instead of a shell script: macOS assigns TCC permissions
 * (Microphone, Automation) to the "responsible process". When an app bundle's
 * executable is an interpreted script, macOS disclaims responsibility to the
 * interpreter (/bin/zsh), so prompts never attach to the app and permissions
 * silently fail. A real compiled Mach-O binary makes Dictate.app itself the
 * responsible process, so the Microphone / "control System Events" prompts
 * appear as "Dictate" and the grants stick.
 *
 * It also gives the app a stable identity: the grant survives Python upgrades,
 * which would otherwise change the interpreter's path and void the permission.
 *
 * PYTHON_PATH, SCRIPT_PATH and LOG_PATH are baked in at compile time by
 * install.sh (-D flags), so the bundle works from any clone location.
 */

#include <stdio.h>
#include <unistd.h>

int main(void) {
    /* Send the child's stdout/stderr to the log file. */
    freopen(LOG_PATH, "a", stdout);
    freopen(LOG_PATH, "a", stderr);

    char *args[] = { PYTHON_PATH, SCRIPT_PATH, (char *)0 };
    execv(args[0], args);

    perror("dictate: execv failed");   /* only reached if exec fails */
    return 1;
}
