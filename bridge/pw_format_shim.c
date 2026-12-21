#define _GNU_SOURCE
#include <dlfcn.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

/* PipeWire SPA POD binary ABI constants */
#define SPA_TYPE_Fraction          11u
#define SPA_TYPE_Object            15u
#define SPA_TYPE_OBJECT_Format     262147u /* 0x40003 */
#define SPA_PARAM_EnumFormat       3u
#define SPA_FORMAT_VIDEO_framerate 131076u /* 0x20004 */

struct spa_pod {
    uint32_t size;
    uint32_t type;
};

struct spa_pod_object_body {
    uint32_t type;
    uint32_t id;
};

struct spa_pod_prop {
    uint32_t key;
    uint32_t flags;
    struct spa_pod value;
};

static inline size_t align8(size_t n) {
    return (n + 7u) & ~(size_t)7u;
}

/* Clone an EnumFormat POD omitting any fixed Fraction framerate prop (e.g. 0/1),
 * so PipeWire's spa_pod_filter can negotiate cleanly with COSMIC's fixed framerate (e.g. 60/1). */
static struct spa_pod *rewrite_format_pod(const struct spa_pod *in_pod, int *changed) {
    *changed = 0;
    if (!in_pod || in_pod->type != SPA_TYPE_Object || in_pod->size < sizeof(struct spa_pod_object_body)) {
        return NULL;
    }

    const uint8_t *base = (const uint8_t *)in_pod;
    const struct spa_pod_object_body *body =
        (const struct spa_pod_object_body *)(base + sizeof(struct spa_pod));
    if (body->type != SPA_TYPE_OBJECT_Format || body->id != SPA_PARAM_EnumFormat) {
        return NULL;
    }

    size_t total_end = sizeof(struct spa_pod) + (size_t)in_pod->size;
    size_t off = sizeof(struct spa_pod) + sizeof(struct spa_pod_object_body);

    int found = 0;
    size_t scan = off;
    while (scan + sizeof(struct spa_pod_prop) <= total_end) {
        const struct spa_pod_prop *prop = (const struct spa_pod_prop *)(base + scan);
        size_t prop_len = sizeof(struct spa_pod_prop) + align8((size_t)prop->value.size);
        if (prop_len < sizeof(struct spa_pod_prop) || scan + prop_len > total_end) {
            return NULL; /* malformed pod; leave untouched */
        }
        if (prop->key == SPA_FORMAT_VIDEO_framerate && prop->value.type == SPA_TYPE_Fraction) {
            found = 1;
        }
        scan += prop_len;
    }
    if (!found) {
        return NULL;
    }

    uint8_t *out = (uint8_t *)malloc(align8(total_end) + 16u);
    if (!out) {
        return NULL;
    }

    memcpy(out, base, off);
    size_t out_pos = off;

    scan = off;
    while (scan + sizeof(struct spa_pod_prop) <= total_end) {
        const struct spa_pod_prop *prop = (const struct spa_pod_prop *)(base + scan);
        size_t prop_len = sizeof(struct spa_pod_prop) + align8((size_t)prop->value.size);
        if (!(prop->key == SPA_FORMAT_VIDEO_framerate && prop->value.type == SPA_TYPE_Fraction)) {
            memcpy(out + out_pos, base + scan, prop_len);
            out_pos += prop_len;
        }
        scan += prop_len;
    }

    struct spa_pod *out_pod = (struct spa_pod *)out;
    out_pod->size = (uint32_t)(out_pos - sizeof(struct spa_pod));
    out_pod->type = in_pod->type;
    *changed = 1;
    return out_pod;
}

static const struct spa_pod **rewrite_params(
    const struct spa_pod **params,
    uint32_t n_params,
    struct spa_pod ***owned_out,
    int *rewrote_count
) {
    *owned_out = NULL;
    *rewrote_count = 0;
    if (!params || n_params == 0 || n_params > 64) {
        return params;
    }

    const struct spa_pod **new_arr =
        (const struct spa_pod **)calloc(n_params, sizeof(struct spa_pod *));
    struct spa_pod **owned = (struct spa_pod **)calloc(n_params, sizeof(struct spa_pod *));
    if (!new_arr || !owned) {
        free(new_arr);
        free(owned);
        return params;
    }

    int count = 0;
    for (uint32_t i = 0; i < n_params; i++) {
        int changed = 0;
        struct spa_pod *cloned = rewrite_format_pod(params[i], &changed);
        if (changed && cloned) {
            new_arr[i] = cloned;
            owned[i] = cloned;
            count++;
        } else {
            new_arr[i] = params[i];
        }
    }

    if (count == 0) {
        free(new_arr);
        free(owned);
        return params;
    }

    *owned_out = owned;
    *rewrote_count = count;
    return new_arr;
}

static void free_rewritten(
    const struct spa_pod **new_arr,
    struct spa_pod **owned,
    uint32_t n_params
) {
    if (owned) {
        for (uint32_t i = 0; i < n_params; i++) {
            free(owned[i]);
        }
        free(owned);
    }
    free((void *)new_arr);
}

typedef void *(*dlsym_fn)(void *, const char *);
typedef int (*pw_stream_connect_fn)(
    void *stream,
    int direction,
    uint32_t target_id,
    int flags,
    const struct spa_pod **params,
    uint32_t n_params
);
typedef int (*pw_stream_update_params_fn)(
    void *stream,
    const struct spa_pod **params,
    uint32_t n_params
);

static dlsym_fn real_dlsym = NULL;
static pw_stream_connect_fn real_pw_stream_connect = NULL;
static pw_stream_update_params_fn real_pw_stream_update_params = NULL;

static dlsym_fn get_real_dlsym(void) {
    dlsym_fn fn = __atomic_load_n(&real_dlsym, __ATOMIC_ACQUIRE);
    if (!fn) {
        fn = (dlsym_fn)dlvsym(RTLD_NEXT, "dlsym", "GLIBC_2.34");
        if (!fn) {
            fn = (dlsym_fn)dlvsym(RTLD_NEXT, "dlsym", "GLIBC_2.2.5");
        }
        if (fn) {
            __atomic_store_n(&real_dlsym, fn, __ATOMIC_RELEASE);
        }
    }
    return fn;
}

int pw_stream_connect(
    void *stream,
    int direction,
    uint32_t target_id,
    int flags,
    const struct spa_pod **params,
    uint32_t n_params
) {
    pw_stream_connect_fn fn = __atomic_load_n(&real_pw_stream_connect, __ATOMIC_ACQUIRE);
    if (!fn) {
        dlsym_fn ds = get_real_dlsym();
        if (ds) {
            fn = (pw_stream_connect_fn)ds(RTLD_NEXT, "pw_stream_connect");
            if (fn && fn != pw_stream_connect) {
                __atomic_store_n(&real_pw_stream_connect, fn, __ATOMIC_RELEASE);
            } else {
                fn = NULL;
            }
        }
    }
    if (!fn) return -1;

    struct spa_pod **owned = NULL;
    int rewrote = 0;
    const struct spa_pod **use_params = rewrite_params(params, n_params, &owned, &rewrote);
    if (getenv("UUYC_PW_SHIM_DEBUG")) {
        fprintf(stderr, "[uuyc-pw-shim] pw_stream_connect target=%u n_params=%u rewrote=%d\n",
                target_id, n_params, rewrote);
    }
    int rc = fn(stream, direction, target_id, flags, use_params, n_params);
    if (rewrote > 0) {
        free_rewritten(use_params, owned, n_params);
    }
    return rc;
}

int pw_stream_update_params(
    void *stream,
    const struct spa_pod **params,
    uint32_t n_params
) {
    pw_stream_update_params_fn fn = __atomic_load_n(&real_pw_stream_update_params, __ATOMIC_ACQUIRE);
    if (!fn) {
        dlsym_fn ds = get_real_dlsym();
        if (ds) {
            fn = (pw_stream_update_params_fn)ds(RTLD_NEXT, "pw_stream_update_params");
            if (fn && fn != pw_stream_update_params) {
                __atomic_store_n(&real_pw_stream_update_params, fn, __ATOMIC_RELEASE);
            } else {
                fn = NULL;
            }
        }
    }
    if (!fn) return -1;

    struct spa_pod **owned = NULL;
    int rewrote = 0;
    const struct spa_pod **use_params = rewrite_params(params, n_params, &owned, &rewrote);
    int rc = fn(stream, use_params, n_params);
    if (rewrote > 0) {
        free_rewritten(use_params, owned, n_params);
    }
    return rc;
}

void *dlsym(void *handle, const char *symbol) {
    dlsym_fn ds = get_real_dlsym();
    if (!ds) return NULL;

    void *res = ds(handle, symbol);
    const char *sym = symbol;
    if (sym && res) {
        if (strcmp(sym, "pw_stream_connect") == 0 && res != (void *)pw_stream_connect) {
            __atomic_store_n(&real_pw_stream_connect, (pw_stream_connect_fn)res, __ATOMIC_RELEASE);
            return (void *)pw_stream_connect;
        }
        if (strcmp(sym, "pw_stream_update_params") == 0 && res != (void *)pw_stream_update_params) {
            __atomic_store_n(&real_pw_stream_update_params, (pw_stream_update_params_fn)res, __ATOMIC_RELEASE);
            return (void *)pw_stream_update_params;
        }
    }
    return res;
}
