/*
 * host_main.c - the ESP32 Switch agent built for a Mac or Linux machine,
 * with simulated pins: the same switch_core.c the board runs, so it can be
 * tried, and tested, against a router without the board.
 *
 *   make -C examples/esp32/host
 *   examples/esp32/host/esp_switch --router 127.0.0.1 --port 5300 --pins 4,5,6,7
 *
 * Options: --router HOST  --port N  --name NAME  --type MTYPE (default 5101)
 *          --pins N,N,...  --active-low  --keep-when-lost  --retry SECONDS
 *
 * (c) Philip Braham.  Business Source Licence 1.1 - see LICENSE.
 */

#include "switch_core.h"

#include <signal.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>

static volatile sig_atomic_t stopping;

static void on_signal(int sig) { (void)sig; stopping = 1; }

void plat_pins_init(const int *pins, int npins, bool active_low) {
    (void)pins; (void)npins; (void)active_low;
}

void plat_pin_set(int pin, bool on, bool active_low) {
    (void)pin; (void)on; (void)active_low;        /* simulated: switch_core prints it */
}

int64_t plat_now_ms(void) {
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return (int64_t)ts.tv_sec * 1000 + ts.tv_nsec / 1000000;
}

void plat_sleep_ms(int ms) {
    struct timespec ts = {ms / 1000, (long)(ms % 1000) * 1000000L};
    nanosleep(&ts, NULL);
}

bool plat_should_stop(void) { return stopping; }

const char *plat_pin_note(void) { return " (simulated)"; }

static void usage(const char *me) {
    fprintf(stderr,
            "usage: %s [--router HOST] [--port N] [--name NAME] [--type MTYPE]\n"
            "          [--pins N,N,...] [--active-low] [--keep-when-lost] [--retry SECONDS]\n"
            "The ESP32 Switch agent, with simulated pins.\n", me);
}

int main(int argc, char **argv) {
    SwitchConfig cfg = {
        .host = "127.0.0.1", .port = 5300, .name = "EspSwitch", .mtype = 5101,
        .active_low = false, .off_when_lost = true, .retry_ms = 5000,
    };
    const char *pins = "4,5,6,7";
    for (int i = 1; i < argc; i++) {
        const char *a = argv[i], *v = i + 1 < argc ? argv[i + 1] : NULL;
        if (!strcmp(a, "--router") && v)       { cfg.host = v; i++; }
        else if (!strcmp(a, "--port") && v)    { cfg.port = (uint16_t)atoi(v); i++; }
        else if (!strcmp(a, "--name") && v)    { cfg.name = v; i++; }
        else if (!strcmp(a, "--type") && v)    { cfg.mtype = atoi(v); i++; }
        else if (!strcmp(a, "--pins") && v)    { pins = v; i++; }
        else if (!strcmp(a, "--retry") && v)   { cfg.retry_ms = (int)(atof(v) * 1000); i++; }
        else if (!strcmp(a, "--active-low"))   cfg.active_low = true;
        else if (!strcmp(a, "--keep-when-lost")) cfg.off_when_lost = false;
        else if (!strcmp(a, "-h") || !strcmp(a, "--help")) { usage(argv[0]); return 0; }
        else { usage(argv[0]); return 2; }
    }
    if (!switch_parse_pins(&cfg, pins))
        return 2;
    signal(SIGTERM, on_signal);
    signal(SIGINT, on_signal);
    signal(SIGPIPE, SIG_IGN);                     /* a closed socket is an error, not a crash */
    switch_run(&cfg);
    return 0;
}
