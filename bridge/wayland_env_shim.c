#define _GNU_SOURCE
#include <dlfcn.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>

#ifndef PW_SHIM_PATH
#define PW_SHIM_PATH "/usr/local/lib/uuyc-cosmic-bridge/pw_format_shim.so"
#endif

static int ends_with(const char *str, const char *suffix) {
    if (!str || !suffix) return 0;
    size_t slen = strlen(str), suflen = strlen(suffix);
    return slen >= suflen && strcmp(str + slen - suflen, suffix) == 0;
}

int execve(const char *pathname, char *const argv[], char *const envp[]) {
    static int (*real_execve)(const char *, char *const[], char *const[]) = NULL;
    if (!real_execve) real_execve = dlsym(RTLD_NEXT, "execve");

    if (ends_with(pathname, "/uuyc_server") && envp) {
        size_t count = 0;
        while (envp[count]) count++;
        char **new_env = malloc((count + 3) * sizeof(char *));
        if (new_env) {
            int replaced_wl = 0;
            int replaced_preload = 0;
            size_t j = 0;
            for (size_t i = 0; i < count; i++) {
                if (strncmp(envp[i], "WAYLAND_DISPLAY=", 16) == 0) {
                    new_env[j++] = "WAYLAND_DISPLAY=wayland-uuyc";
                    replaced_wl = 1;
                } else if (strncmp(envp[i], "LD_PRELOAD=", 11) == 0) {
                    new_env[j++] = "LD_PRELOAD=" PW_SHIM_PATH;
                    replaced_preload = 1;
                } else {
                    new_env[j++] = envp[i];
                }
            }
            if (!replaced_wl) {
                new_env[j++] = "WAYLAND_DISPLAY=wayland-uuyc";
            }
            if (!replaced_preload) {
                new_env[j++] = "LD_PRELOAD=" PW_SHIM_PATH;
            }
            new_env[j] = NULL;
            int rc = real_execve(pathname, argv, new_env);
            free(new_env);
            return rc;
        }
    }
    return real_execve(pathname, argv, envp);
}
