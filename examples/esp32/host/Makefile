# The ESP32 Switch agent built for this machine, with simulated pins.
#   make -C examples/esp32/host
# (c) Philip Braham.  Business Source Licence 1.1 - see LICENSE.

UMMC   = ../../../umm-c
CC    ?= cc
CFLAGS = -std=c11 -Wall -Wextra -Wpedantic -O2 -D_POSIX_C_SOURCE=200809L -D_DEFAULT_SOURCE \
         -DUMM_NO_UNIX_SOCKETS -I$(UMMC)/include -I../common
SRCS   = host_main.c ../common/switch_core.c ../common/board_setup.c \
         $(UMMC)/src/umm_tlv.c $(UMMC)/src/umm_msg.c $(UMMC)/src/umm_agent.c \
         $(UMMC)/src/umm_ed25519.c

esp_switch: $(SRCS) ../common/switch_core.h ../common/board_setup.h
	$(CC) $(CFLAGS) $(SRCS) -o $@ -lm -lpthread

clean:
	rm -f esp_switch

.PHONY: clean
