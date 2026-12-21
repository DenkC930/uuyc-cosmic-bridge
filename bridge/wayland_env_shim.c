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

/* Rebuild LD_PRELOAD value keeping unrelated entries (e.g. libuuyc-deepin-xauth.so)
 * while swapping wayland_env_shim.so for PW_SHIM_PATH. */
static char *build_child_ld_preload(const char *old_val) {
    const char *prefix = "LD_PRELOAD=";
    size_t prefix_len = strlen(prefix);
    size_t pw_len = strlen(PW_SHIM_PATH);
    size_t old_len = old_val ? strlen(old_val) : 0;

    char *out = malloc(prefix_len + old_len + pw_len + 4);
    if (!out) return NULL;
    memcpy(out, prefix, prefix_len);
    size_t pos = prefix_len;
    int has_pw = 0;

    const char *p = old_val ? old_val : "";
    while (*p) {
        const char *sep = strpbrk(p, ": ");
        size_t tok_len = sep ? (size_t)(sep - p) : strlen(p);
        if (tok_len > 0) {
            const char *tok_end = p + tok_len;
            const char *target = "wayland_env_shim.so";
            size_t tlen = strlen(target);
            int is_self = (tok_len >= tlen && strncmp(tok_end - tlen, target, tlen) == 0);
            int is_pw = (tok_len == pw_len && strncmp(p, PW_SHIM_PATH, pw_len) == 0);

            if (is_self || is_pw) {
                if (!has_pw) {
                    if (pos > prefix_len) out[pos++] = ':';
                    memcpy(out + pos, PW_SHIM_PATH, pw_len);
                    pos += pw_len;
                    has_pw = 1;
                }
            } else {
                if (pos > prefix_len) out[pos++] = ':';
                memcpy(out + pos, p, tok_len);
                pos += tok_len;
            }
        }
        p = sep ? (sep + 1) : (p + tok_len);
    }

    if (!has_pw) {
        if (pos > prefix_len) out[pos++] = ':';
        memcpy(out + pos, PW_SHIM_PATH, pw_len);
        pos += pw_len;
    }
    out[pos] = '\0';
    return out;
}

int execve(const char *pathname, char *const argv[], char *const envp[]) {
    static int (*real_execve)(const char *, char *const[], char *const[]) = NULL;
    int (*fn)(const char *, char *const[], char *const[]) = __atomic_load_n(&real_execve, __ATOMIC_ACQUIRE);
    if (!fn) {
        fn = dlsym(RTLD_NEXT, "execve");
        __atomic_store_n(&real_execve, fn, __ATOMIC_RELEASE);
    }

    if (ends_with(pathname, "/uuyc_server") && envp) {
        size_t count = 0;
        while (envp[count]) count++;
        char **new_env = malloc((count + 3) * sizeof(char *));
        if (new_env) {
            int replaced_wl = 0;
            int replaced_preload = 0;
            char *preload_buf = NULL;
            size_t j = 0;
            for (size_t i = 0; i < count; i++) {
                if (strncmp(envp[i], "WAYLAND_DISPLAY=", 16) == 0) {
                    new_env[j++] = "WAYLAND_DISPLAY=wayland-uuyc";
                    replaced_wl = 1;
                } else if (strncmp(envp[i], "LD_PRELOAD=", 11) == 0) {
                    preload_buf = build_child_ld_preload(envp[i] + 11);
                    if (preload_buf) {
                        new_env[j++] = preload_buf;
                    } else {
                        new_env[j++] = "LD_PRELOAD=" PW_SHIM_PATH;
                    }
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
            int rc = fn(pathname, argv, new_env);
            free(preload_buf);
            free(new_env);
            return rc;
        }
    }
    return fn(pathname, argv, envp);
}
