PREFIX ?= /usr/local
LIBDIR ?= $(PREFIX)/lib/uuyc-cosmic-bridge
CC ?= gcc
CFLAGS ?= -shared -fPIC -O2 -Wall -Wextra

BUILD_DIR := build
SHIMS := $(BUILD_DIR)/wayland_env_shim.so $(BUILD_DIR)/pw_format_shim.so

.PHONY: all clean install uninstall

all: $(SHIMS)

$(BUILD_DIR):
	mkdir -p $(BUILD_DIR)

$(BUILD_DIR)/wayland_env_shim.so: bridge/wayland_env_shim.c | $(BUILD_DIR)
	$(CC) $(CFLAGS) -DPW_SHIM_PATH='"$(LIBDIR)/pw_format_shim.so"' $< -o $@ -ldl

$(BUILD_DIR)/pw_format_shim.so: bridge/pw_format_shim.c | $(BUILD_DIR)
	$(CC) $(CFLAGS) $< -o $@ -ldl

install:
	./install.sh

uninstall:
	./uninstall.sh

clean:
	rm -rf $(BUILD_DIR)
