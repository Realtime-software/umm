/*
 * switch_core.c - the Switch agent's logic (see switch_core.h).
 *
 * One loop does everything, so nothing needs a lock: it waits on the
 * router's socket until a message arrives or the next flash edge is due,
 * whichever comes first.  A flash edge is due a fixed time after the
 * previous one was *due*, so lateness never adds up.
 *
 * If the router goes away - it stops, or the Wi-Fi drops - the agent turns
 * every switch off (unless told not to) and keeps trying to connect again.
 * TCP keepalive notices a link that died silently.
 *
 * (c) Philip Braham.  Business Source Licence 1.1 - see LICENSE.
 */

#include "switch_core.h"

#include "umm_agent.h"
#include "umm_tlv.h"
#include "umm_types.h"

#include <arpa/inet.h>
#include <errno.h>
#include <netinet/in.h>
#include <netinet/tcp.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/select.h>
#include <sys/socket.h>
#include <sys/time.h>

typedef struct {
    bool    on;
    bool    flashing;
    bool    phase_on;          /* in the "on" part of a flash */
    int32_t on_ms, off_ms;
    int32_t count, done;       /* count 0 = until stopped */
    int64_t due;               /* when the next edge is due */
} Switch;

static const SwitchConfig *cfg;
static Switch sw[SWITCH_MAX_PINS];
static UMMAgent *agent;

/* -- pins and states ---------------------------------------------------------- */

static void send_state(int n) {
    uint8_t buf[128];
    size_t off = 0;
    uint8_t b[4] = {0, 0, 0, sw[n].on ? 1 : 0};
    tlv_encode_int(buf, sizeof buf, &off, n, 0, INT_META_INDEX);
    tlv_encode(buf, sizeof buf, &off, TLV_BOOL, 0, BOOL_META_ON, b, 4);
    if (agent)
        umm_agent_send(agent, cfg->mtype, ST_SWITCH_STATE, CHAN_APP, 0, buf, off);
}

/* Switch n on or off; true if that changed it. */
static bool set(int n, bool on) {
    if (sw[n].on == on)
        return false;
    sw[n].on = on;
    plat_pin_set(cfg->pins[n], on, cfg->active_low);
    printf("[SWITCH %d] GPIO%d %s%s\n", n, cfg->pins[n], on ? "ON" : "OFF", plat_pin_note());
    fflush(stdout);
    return true;
}

static void all_off(void) {
    for (int n = 0; n < cfg->npins; n++) {
        sw[n].flashing = false;
        if (sw[n].on) {
            sw[n].on = false;
            plat_pin_set(cfg->pins[n], false, cfg->active_low);
        }
    }
}

static bool known(int32_t n) {
    if (n >= 0 && n < cfg->npins)
        return true;
    printf("[SWITCH] No switch %d: there are %d (0-%d)\n", (int)n, cfg->npins, cfg->npins - 1);
    fflush(stdout);
    return false;
}

/* -- messages ----------------------------------------------------------------- */

#define MAX_FIELDS 16

/* The switch number, then the plain Ints (up to max in all), and the first
   Bool.  The switch number is the Int[index] when there is one: a relay
   that turns another message into a switch command keeps that message's
   fields in front (a chess move's Int[colour], say).  Without one, as in a
   hand-typed 'Switch,101 Int 2 Bool true', it is the first plain Int.
   Ints with another meta word belong to the caught message: skipped. */
static int fields(const UMMMsg *msg, int32_t *ints, int max, int *got_bool, bool *b) {
    UMMTLV t[MAX_FIELDS];
    int n = msg->tdata.value ? tlv_decode_all(msg->tdata.value, msg->tdata.length, t, MAX_FIELDS) : 0;
    int32_t plain[MAX_FIELDS], index = 0;
    int nplain = 0, have_index = 0, k = 0;
    *got_bool = 0;
    for (int i = 0; i < n; i++) {
        if (t[i].type_id == TLV_INT && t[i].meta == INT_META_INDEX && !have_index) {
            tlv_get_int(&t[i], &index);
            have_index = 1;
        } else if (t[i].type_id == TLV_INT && t[i].meta == 0) {
            tlv_get_int(&t[i], &plain[nplain++]);
        } else if (t[i].type_id == TLV_BOOL && !*got_bool) {
            tlv_get_bool(&t[i], b);
            *got_bool = 1;
        }
    }
    if (have_index && k < max)
        ints[k++] = index;
    for (int i = 0; i < nplain && k < max; i++)
        ints[k++] = plain[i];
    return k;
}

static void on_command(UMMAgent *ag, const UMMMsg *msg, void *ud) {
    (void)ag; (void)ud;
    int32_t ints[1];
    int got_bool;
    bool on = false;
    if (fields(msg, ints, 1, &got_bool, &on) < 1 || !got_bool) {
        printf("[SWITCH] Bad command: needs Int(switch) and Bool\n");
        fflush(stdout);
        return;
    }
    if (!known(ints[0]))
        return;
    sw[ints[0]].flashing = false;                  /* a command stops a flash */
    if (set(ints[0], on))
        send_state(ints[0]);
}

static void on_status(UMMAgent *ag, const UMMMsg *msg, void *ud) {
    (void)ag; (void)ud;
    int32_t ints[1];
    int got_bool;
    bool b;
    if (fields(msg, ints, 1, &got_bool, &b) >= 1) {
        if (ints[0] >= 0 && ints[0] < cfg->npins)
            send_state(ints[0]);
        return;
    }
    for (int n = 0; n < cfg->npins; n++)
        send_state(n);
}

static void on_flash(UMMAgent *ag, const UMMMsg *msg, void *ud) {
    (void)ag; (void)ud;
    int32_t v[4] = {0, 0, 0, 0};
    int got_bool;
    bool b;
    int k = fields(msg, v, 4, &got_bool, &b);
    if (k < 3) {
        printf("[SWITCH] Bad flash: needs Int(switch) Int(on-ms) Int(off-ms) [Int(count)]\n");
        fflush(stdout);
        return;
    }
    if (!known(v[0]))
        return;
    if (v[1] < SWITCH_MIN_FLASH || v[2] < SWITCH_MIN_FLASH || v[3] < 0) {
        printf("[SWITCH] Bad flash: times are at least %d ms, and the count is 0 or more\n",
               SWITCH_MIN_FLASH);
        fflush(stdout);
        return;
    }
    Switch *s = &sw[v[0]];
    s->flashing = true;
    s->phase_on = true;
    s->on_ms = v[1];
    s->off_ms = v[2];
    s->count = k > 3 ? v[3] : 0;
    s->done = 0;
    s->due = plat_now_ms() + s->on_ms;
    if (s->count)
        printf("[SWITCH %d] Flashing %d ms on, %d ms off, %d time(s)\n",
               (int)v[0], (int)s->on_ms, (int)s->off_ms, (int)s->count);
    else
        printf("[SWITCH %d] Flashing %d ms on, %d ms off, until stopped\n",
               (int)v[0], (int)s->on_ms, (int)s->off_ms);
    fflush(stdout);
    if (set(v[0], true))
        send_state(v[0]);
}

/* Every flash edge that is due; returns ms until the next one (or -1). */
static int64_t flash_edges(void) {
    int64_t now = plat_now_ms(), next = -1;
    for (int n = 0; n < cfg->npins; n++) {
        Switch *s = &sw[n];
        while (s->flashing && now >= s->due) {
            if (s->phase_on) {                        /* on -> off */
                s->phase_on = false;
                s->done++;
                if (set(n, false))
                    send_state(n);
                if (s->count && s->done >= s->count) {
                    s->flashing = false;              /* finished, and off */
                    break;
                }
                s->due += s->off_ms;
            } else {                                  /* off -> on */
                s->phase_on = true;
                if (set(n, true))
                    send_state(n);
                s->due += s->on_ms;
            }
            int32_t gap = s->phase_on ? s->on_ms : s->off_ms;
            if (now - s->due > gap)                   /* far behind: start afresh */
                s->due = now + gap;
        }
        if (s->flashing && (next < 0 || s->due - now < next))
            next = s->due - now < 0 ? 0 : s->due - now;
    }
    return next;
}

/* -- the connection ------------------------------------------------------------ */

static void keepalive(int fd) {
    int on = 1;
    setsockopt(fd, SOL_SOCKET, SO_KEEPALIVE, &on, sizeof on);
#if defined(TCP_KEEPIDLE)
    int idle = 10, intvl = 5, cnt = 3;            /* a dead link noticed in ~25 s */
    setsockopt(fd, IPPROTO_TCP, TCP_KEEPIDLE, &idle, sizeof idle);
    setsockopt(fd, IPPROTO_TCP, TCP_KEEPINTVL, &intvl, sizeof intvl);
    setsockopt(fd, IPPROTO_TCP, TCP_KEEPCNT, &cnt, sizeof cnt);
#elif defined(TCP_KEEPALIVE)                       /* macOS */
    int idle = 10;
    setsockopt(fd, IPPROTO_TCP, TCP_KEEPALIVE, &idle, sizeof idle);
#endif
}

static void linked(int fd) {
    struct sockaddr_in sa;
    socklen_t n = sizeof sa;
    char ip[INET_ADDRSTRLEN] = "";
    memset(&sa, 0, sizeof sa);
    if (getpeername(fd, (struct sockaddr *)&sa, &n) == 0 && sa.sin_family == AF_INET)
        inet_ntop(AF_INET, &sa.sin_addr, ip, sizeof ip);
    plat_link(true, ip);
}

/* Serve one connection until it ends; false if it could not be made. */
static bool serve(const char *host) {
    UMMTransport *xp = umm_transport_tcp_create(host, cfg->port);
    if (!xp)
        return false;
    agent = umm_agent_create(cfg->name, cfg->mtype);
    if (!agent) {
        umm_transport_destroy(xp);
        return false;
    }
    umm_agent_set_transport(agent, xp);           /* the agent owns it now */
    if (!umm_agent_connect(agent, ATTACH_NORMAL)) {
        umm_agent_destroy(agent);
        agent = NULL;
        return false;
    }
    keepalive(xp->fd(xp));
    umm_agent_register(agent, cfg->mtype, ST_SWITCH_COMMAND, CHAN_APP, on_command, NULL, NULL, 0);
    umm_agent_register(agent, cfg->mtype, ST_SWITCH_STATUS, CHAN_APP, on_status, NULL, NULL, 0);
    umm_agent_register(agent, cfg->mtype, ST_SWITCH_FLASH, CHAN_APP, on_flash, NULL, NULL, 0);
    umm_agent_answer_heartbeat(agent);            /* so a supervisor can watch it */
    linked(xp->fd(xp));
    printf("[SWITCH] Connected to the router at %s:%u as %s (mtype %d)\n",
           host, (unsigned)cfg->port, cfg->name, (int)cfg->mtype);
    fflush(stdout);

    bool lost = false;
    while (!plat_should_stop()) {
        int64_t wait = flash_edges();
        if (wait < 0 || wait > 500)
            wait = 500;                           /* look at plat_should_stop() now and then */
        int fd = xp->fd(xp);
        if (fd < 0) { lost = true; break; }
        fd_set rd;
        FD_ZERO(&rd);
        FD_SET(fd, &rd);
        struct timeval tv = {(time_t)(wait / 1000), (suseconds_t)((wait % 1000) * 1000)};
        int r = select(fd + 1, &rd, NULL, NULL, &tv);
        if (r < 0) {
            if (errno == EINTR)
                continue;
            lost = true;
            break;
        }
        if (r > 0 && !umm_agent_poll(agent)) {    /* the router closed, or the link died */
            lost = true;
            break;
        }
    }
    if (lost) {
        printf("[SWITCH] Lost the router%s\n", cfg->off_when_lost ? "; all off" : "");
        fflush(stdout);
        if (cfg->off_when_lost)
            all_off();
        else
            for (int n = 0; n < cfg->npins; n++)
                sw[n].flashing = false;
    } else {
        umm_agent_disconnect(agent);
    }
    umm_agent_destroy(agent);
    agent = NULL;
    plat_link(false, NULL);
    return true;
}

void switch_run(const SwitchConfig *config) {
    cfg = config;
    memset(sw, 0, sizeof sw);
    plat_pins_init(cfg->pins, cfg->npins, cfg->active_low);
    printf("[SWITCH] %s: %d switch(es) on GPIO", cfg->name, cfg->npins);
    for (int n = 0; n < cfg->npins; n++)
        printf("%s%d", n ? ", " : " ", cfg->pins[n]);
    printf("%s%s; all off\n", plat_pin_note(), cfg->active_low ? ", active low" : "");
    fflush(stdout);

    while (!plat_should_stop()) {
        bool other = cfg->fallback && cfg->fallback[0] && strcmp(cfg->fallback, cfg->host);
        if (!serve(cfg->host) && !(other && serve(cfg->fallback))) {
            printf("[SWITCH] Cannot reach the router at %s:%u; trying again in %d s\n",
                   cfg->host, (unsigned)cfg->port, cfg->retry_ms / 1000);
            fflush(stdout);
            for (int t = 0; t < cfg->retry_ms && !plat_should_stop(); t += 100)
                plat_sleep_ms(100);
        }
    }
    all_off();
}

bool switch_parse_pins(SwitchConfig *c, const char *text) {
    c->npins = 0;
    const char *p = text;
    while (*p) {
        while (*p == ' ' || *p == ',')
            p++;
        if (!*p)
            break;
        char *end;
        long v = strtol(p, &end, 10);
        if (end == p || v < 0 || v > 255 || c->npins >= SWITCH_MAX_PINS) {
            printf("[SWITCH] Pins: give up to %d GPIO numbers separated by commas, not \"%s\"\n",
                   SWITCH_MAX_PINS, text);
            return false;
        }
        for (int i = 0; i < c->npins; i++)
            if (c->pins[i] == (int)v) {
                printf("[SWITCH] Pins: give each GPIO number once\n");
                return false;
            }
        c->pins[c->npins++] = (int)v;
        p = end;
    }
    if (!c->npins) {
        printf("[SWITCH] Pins: give at least one GPIO number\n");
        return false;
    }
    return true;
}
