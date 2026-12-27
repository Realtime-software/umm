# UMM C Router and Library
# © Philip Braham.  Business Source Licence 1.1 — see LICENSE.

CC      = gcc
CFLAGS  = -std=c11 -Wall -Wextra -Wpedantic -O2 -I include -D_POSIX_C_SOURCE=200112L -D_DEFAULT_SOURCE
LDFLAGS = -lm

# Optional: enable Bluetooth RFCOMM support (Linux BlueZ)
# Uncomment and ensure bluez development headers are installed:
# CFLAGS  += -DUMM_HAVE_BLUETOOTH
# LDFLAGS += -lbluetooth

SRC_DIR  = src
INC_DIR  = include
OBJS_DIR = build

SRCS     = $(SRC_DIR)/umm_tlv.c    \
           $(SRC_DIR)/umm_msg.c    \
           $(SRC_DIR)/umm_agent.c  \
           $(SRC_DIR)/umm_ed25519.c \
           $(SRC_DIR)/umm_seal.c   \
           $(SRC_DIR)/umm_router.c

OBJS     = $(patsubst $(SRC_DIR)/%.c, $(OBJS_DIR)/%.o, $(SRCS))

LIB      = $(OBJS_DIR)/libumm.a

.PHONY: all clean router examples bench

all: $(OBJS_DIR) $(LIB) router examples

$(OBJS_DIR):
	mkdir -p $(OBJS_DIR)

# ── static library ───────────────────────────────────────────────────────────

$(LIB): $(OBJS)
	ar rcs $@ $^

$(OBJS_DIR)/%.o: $(SRC_DIR)/%.c $(INC_DIR)/umm_types.h $(INC_DIR)/umm_tlv.h \
                                  $(INC_DIR)/umm_agent.h $(INC_DIR)/umm_router.h \
                                  $(INC_DIR)/umm_ed25519.h $(INC_DIR)/umm_seal.h | $(OBJS_DIR)
	$(CC) $(CFLAGS) -c $< -o $@

# ── router binary ─────────────────────────────────────────────────────────────

router: $(OBJS_DIR)/umm_router_bin

$(OBJS_DIR)/umm_router_bin: $(SRC_DIR)/router_main.c $(LIB)
	$(CC) $(CFLAGS) $< -o $@ -L$(OBJS_DIR) -lumm $(LDFLAGS)

# ── examples ──────────────────────────────────────────────────────────────────

examples: $(OBJS_DIR)/example_sensor

# ── benchmark load generator (see bench/run_bench.py) ────────────────────────

bench: $(OBJS_DIR) $(OBJS_DIR)/umm_bench

$(OBJS_DIR)/umm_bench: bench/umm_bench.c $(LIB)
	$(CC) $(CFLAGS) $< -o $@ -L$(OBJS_DIR) -lumm $(LDFLAGS)

$(OBJS_DIR)/example_sensor: examples/example_sensor.c $(LIB)
	$(CC) $(CFLAGS) $< -o $@ -L$(OBJS_DIR) -lumm $(LDFLAGS)

# ── self-test: Ed25519 against RFC 8032 ──────────────────────────────────────

test-ed25519: $(OBJS_DIR)/test_ed25519
	$(OBJS_DIR)/test_ed25519

$(OBJS_DIR)/test_ed25519: tests/test_ed25519.c $(LIB)
	$(CC) $(CFLAGS) $< -o $@ -L$(OBJS_DIR) -lumm $(LDFLAGS)

test-seal: $(OBJS_DIR)/test_seal
	$(OBJS_DIR)/test_seal

$(OBJS_DIR)/test_seal: tests/test_seal.c $(LIB)
	$(CC) $(CFLAGS) $< -o $@ -L$(OBJS_DIR) -lumm $(LDFLAGS)

# ── clean ─────────────────────────────────────────────────────────────────────

clean:
	rm -rf $(OBJS_DIR)

# ── install (optional) ────────────────────────────────────────────────────────
# make install PREFIX=/usr/local

PREFIX  ?= /usr/local

install: $(LIB) router
	install -d $(PREFIX)/lib $(PREFIX)/include $(PREFIX)/bin
	install -m 644 $(LIB) $(PREFIX)/lib/
	install -m 644 $(INC_DIR)/umm_types.h  $(PREFIX)/include/
	install -m 644 $(INC_DIR)/umm_tlv.h    $(PREFIX)/include/
	install -m 644 $(INC_DIR)/umm_agent.h  $(PREFIX)/include/
	install -m 644 $(INC_DIR)/umm_ed25519.h $(PREFIX)/include/
	install -m 644 $(INC_DIR)/umm_seal.h $(PREFIX)/include/
	install -m 644 $(INC_DIR)/umm_router.h $(PREFIX)/include/
	install -m 755 $(OBJS_DIR)/umm_router_bin $(PREFIX)/bin/umm_router
