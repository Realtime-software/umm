/*
 * board_setup.c - a board's settings over USB (see board_setup.h).
 *
 * (c) Philip Braham.  Business Source Licence 1.1 - see LICENSE.
 */

#include "board_setup.h"

#include <ctype.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

static void refuse(const char *why) {
    printf("\n@UMM error {\"why\":\"%s\"}\n", why);
    fflush(stdout);
}

static int nibble(char c) {
    if (c >= '0' && c <= '9') return c - '0';
    if (c >= 'a' && c <= 'f') return c - 'a' + 10;
    if (c >= 'A' && c <= 'F') return c - 'A' + 10;
    return -1;
}

/* Hex into out (size bytes with the 0); false if it is not hex, holds a 0
 * byte or does not fit. */
static bool unhex(const char *v, char *out, size_t size) {
    size_t n = strlen(v);
    if (n % 2 || n / 2 >= size)
        return false;
    memset(out, 0, size);
    for (size_t i = 0; i < n / 2; i++) {
        int a = nibble(v[2 * i]), b = nibble(v[2 * i + 1]);
        if (a < 0 || b < 0 || (a == 0 && b == 0))
            return false;
        out[i] = (char)(a * 16 + b);
    }
    return true;
}

static void hex(const char *s) {
    for (; *s; s++)
        printf("%02x", (unsigned)(unsigned char)*s);
}

/* Letters, digits and a few others: safe in a name, an address and JSON. */
static bool plain(const char *s, const char *others) {
    for (; *s; s++)
        if (!isalnum((unsigned char)*s) && !strchr(others, *s))
            return false;
    return true;
}

static bool number(const char *v, long lo, long hi, int *out) {
    char *end;
    long n = strtol(v, &end, 10);
    if (end == v || *end || n < lo || n > hi)
        return false;
    *out = (int)n;
    return true;
}

static void info(const BoardSettings *s, const BoardStatus *st) {
    static const char *const words[] = {"new", "wifi", "router", "connected"};
    printf("\n@UMM info {\"board\":\"switch\",\"program\":%d,\"chip\":\"%s\",\"id\":\"%s\",\"wifi\":\"",
           BOARD_PROGRAM, st->chip, st->id);
    hex(s->wifi);
    printf("\",\"password\":%s,\"router\":\"%s\",\"address\":\"%s\",\"port\":%d,\"name\":\"%s\","
           "\"mtype\":%d,\"pins\":\"%s\",\"state\":\"%s\",\"reason\":%d,\"ip\":\"%s\"}\n",
           s->password[0] ? "true" : "false", s->router, s->address, s->port, s->name,
           s->mtype, st->pins, words[st->state], st->reason, st->ip);
    fflush(stdout);
}

/* One key=value; what is wrong with it, or NULL. */
static const char *change(BoardSettings *s, const char *key, const char *v) {
    if (!strcmp(key, "wifi"))
        return unhex(v, s->wifi, sizeof s->wifi) && s->wifi[0] ? NULL
            : "a Wi-Fi name is 1 to 32 characters";
    if (!strcmp(key, "password")) {
        if (!unhex(v, s->password, sizeof s->password))
            return "a Wi-Fi password is at most 64 characters";
        size_t n = strlen(s->password);
        return n == 0 || n >= 8 ? NULL : "a Wi-Fi password is at least 8 characters";
    }
    if (!strcmp(key, "router"))
        return unhex(v, s->router, sizeof s->router) && s->router[0] && plain(s->router, ".-_") ? NULL
            : "the router is a name like mac-mini.local, or an address";
    if (!strcmp(key, "address"))
        return unhex(v, s->address, sizeof s->address) && plain(s->address, ".") ? NULL
            : "the address is like 192.168.1.20";
    if (!strcmp(key, "name"))
        return unhex(v, s->name, sizeof s->name) && s->name[0] && plain(s->name, "-_") ? NULL
            : "the board's name is 1 to 31 letters, digits, - or _";
    if (!strcmp(key, "port"))
        return number(v, 1, 65535, &s->port) ? NULL : "the port is 1 to 65535";
    if (!strcmp(key, "mtype"))
        return number(v, 1, 2147483647L, &s->mtype) ? NULL : "the mtype is a number above 0";
    return "unknown setting";
}

bool board_line(BoardSettings *s, const BoardStatus *st, const char *line) {
    char buf[512];
    if (strncmp(line, "@UMM ", 5))
        return false;
    if (strlen(line) >= sizeof buf) {
        refuse("too long");
        return false;
    }
    strcpy(buf, line + 5);
    char *save = NULL, *word = strtok_r(buf, " \r\n", &save);
    if (!word) {
        refuse("nothing asked");
    } else if (!strcmp(word, "info")) {
        info(s, st);
    } else if (!strcmp(word, "forget")) {
        if (plat_settings_forget()) {
            printf("\n@UMM ok {}\n");
            fflush(stdout);
            return true;
        }
        refuse("it could not be saved");
    } else if (!strcmp(word, "set")) {
        BoardSettings now = *s;                       /* all of it, or none */
        int n = 0;
        while ((word = strtok_r(NULL, " \r\n", &save))) {
            char *eq = strchr(word, '=');
            const char *why = "a setting is name=value";
            if (eq) {
                *eq = 0;
                why = change(&now, word, eq + 1);
            }
            if (why) {
                refuse(why);
                return false;
            }
            n++;
        }
        if (!n) {
            refuse("nothing to set");
        } else if (!plat_settings_save(&now)) {
            refuse("it could not be saved");
        } else {
            *s = now;
            printf("\n@UMM ok {}\n");
            fflush(stdout);
            return true;
        }
    } else {
        refuse("unknown command");
    }
    return false;
}
