/*
 * umm_bench — load generator for measuring a UMM router.
 *
 *   umm_bench pub --port P [--host H] [--mtype M] [--count N] [--size B]
 *   umm_bench sub --port P [--host H] [--mtype M] [--match-gt V] [--id K]
 *
 * pub sends N data messages (M, 1) as fast as the router accepts them, then
 * one Done (M, 2).  Each data message carries Int seq, Float send-time
 * (seconds, CLOCK_REALTIME) and B bytes of padding.
 *
 * sub counts data messages until Done arrives, timing each one from its
 * send-time to its arrival — so pub and sub must run on the same machine.
 * With --match-gt V it subscribes with content criteria (Int seq > V), so
 * the router's matching is exercised too.
 *
 * Each prints one JSON line of results; umm-c/bench/run_bench.py drives
 * them and tabulates.  Written against the C agent library, so the load
 * generator itself is not the bottleneck.
 */

#include "umm_agent.h"
#include "umm_tlv.h"

#include <signal.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>
#include <unistd.h>

#define ST_DATA 1
#define ST_DONE 2

static double now(void) {
    struct timespec ts;
    clock_gettime(CLOCK_REALTIME, &ts);
    return (double)ts.tv_sec + ts.tv_nsec / 1e9;
}

static int cmp_double(const void *a, const void *b) {
    double x = *(const double *)a, y = *(const double *)b;
    return (x > y) - (x < y);
}

/* ── subscriber ────────────────────────────────────────────────────────────── */

typedef struct {
    double  *lat;
    size_t   n, cap;
    double   first, last;
    int      done;
} SubState;

static void on_data(UMMAgent *ag, const UMMMsg *msg, void *ud) {
    (void)ag;
    SubState *st = ud;
    double t = now();
    UMMTLV tlv;
    double sent = 0;
    if (tlv_find(msg->tdata.value, msg->tdata.length, TLV_FLOAT, &tlv))
        tlv_get_float(&tlv, &sent);
    if (st->n == st->cap) {
        st->cap = st->cap ? st->cap * 2 : 65536;
        st->lat = realloc(st->lat, st->cap * sizeof *st->lat);
        if (!st->lat) { perror("realloc"); exit(1); }
    }
    st->lat[st->n++] = t - sent;
    if (st->n == 1) st->first = t;
    st->last = t;
}

static void on_done(UMMAgent *ag, const UMMMsg *msg, void *ud) {
    (void)msg;
    ((SubState *)ud)->done = 1;
    umm_agent_stop(ag);
}

static void on_alarm(int sig) { (void)sig; fprintf(stderr, "umm_bench sub: timed out\n"); _exit(3); }

static int run_sub(const char *host, int port, int mtype, int id, int match_gt, int use_match) {
    UMMAgent *ag = umm_agent_create("BenchSub", 0);
    if (!umm_agent_connect_tcp(ag, host, (uint16_t)port)) { fprintf(stderr, "sub: connect failed\n"); return 1; }
    SubState st = {0};
    uint8_t m[64]; size_t ml = 0;
    if (use_match)
        tlv_encode_int(m, sizeof m, &ml, match_gt, MATCH_GT, META_NONE);
    umm_agent_register(ag, mtype, ST_DATA, CHAN_APP, on_data, &st, use_match ? m : NULL, ml);
    umm_agent_register(ag, mtype, ST_DONE, CHAN_APP, on_done, &st, NULL, 0);
    printf("{\"ready\": %d}\n", id);
    fflush(stdout);

    signal(SIGALRM, on_alarm);
    alarm(300);
    while (!st.done && umm_agent_poll(ag)) { }

    double p50 = 0, p99 = 0, mx = 0, rate = 0;
    if (st.n) {
        qsort(st.lat, st.n, sizeof *st.lat, cmp_double);
        p50 = st.lat[st.n / 2];
        p99 = st.lat[(size_t)(st.n * 0.99)];
        mx  = st.lat[st.n - 1];
        if (st.last > st.first) rate = (st.n - 1) / (st.last - st.first);
    }
    printf("{\"id\": %d, \"received\": %zu, \"rate\": %.1f, "
           "\"p50_ms\": %.3f, \"p99_ms\": %.3f, \"max_ms\": %.3f}\n",
           id, st.n, rate, p50 * 1e3, p99 * 1e3, mx * 1e3);
    umm_agent_disconnect(ag);
    umm_agent_destroy(ag);
    free(st.lat);
    return st.done ? 0 : 2;
}

/* ── publisher ─────────────────────────────────────────────────────────────── */

static int run_pub(const char *host, int port, int mtype, long count, int size) {
    UMMAgent *ag = umm_agent_create("BenchPub", 0);
    if (!umm_agent_connect_tcp(ag, host, (uint16_t)port)) { fprintf(stderr, "pub: connect failed\n"); return 1; }

    size_t cap = (size_t)size + 128;
    uint8_t *pay = malloc(cap), *pad = calloc(1, (size_t)size + 1);
    if (!pay || !pad) { perror("malloc"); return 1; }
    memset(pad, 'x', (size_t)size);

    double t0 = now();
    for (long i = 1; i <= count; i++) {
        size_t pl = 0;
        tlv_encode_int(pay, cap, &pl, (int32_t)i, MWORD_NONE, META_NONE);
        tlv_encode_float(pay, cap, &pl, now(), MWORD_NONE, META_NONE);
        if (size > 0)
            tlv_encode(pay, cap, &pl, TLV_RAW, MWORD_NONE, META_NONE, pad, (uint32_t)size);
        if (!umm_agent_send(ag, mtype, ST_DATA, CHAN_APP, 0, pay, pl)) {
            fprintf(stderr, "pub: send failed at %ld\n", i);
            return 1;
        }
    }
    double t1 = now();
    umm_agent_send(ag, mtype, ST_DONE, CHAN_APP, 0, NULL, 0);
    printf("{\"sent\": %ld, \"seconds\": %.3f, \"rate\": %.1f}\n",
           count, t1 - t0, count / (t1 - t0));
    usleep(200000);          /* let Done leave before detaching */
    umm_agent_disconnect(ag);
    umm_agent_destroy(ag);
    free(pay); free(pad);
    return 0;
}

int main(int argc, char **argv) {
    if (argc < 2 || (strcmp(argv[1], "pub") && strcmp(argv[1], "sub"))) {
        fprintf(stderr, "usage: umm_bench pub|sub --port P [--host H] [--mtype M] "
                        "[--count N] [--size B] [--match-gt V] [--id K]\n");
        return 2;
    }
    const char *host = "127.0.0.1";
    int port = 5300, mtype = 4400, size = 64, id = 0, match_gt = 0, use_match = 0;
    long count = 20000;
    for (int i = 2; i + 1 < argc; i += 2) {
        if      (!strcmp(argv[i], "--host"))     host = argv[i + 1];
        else if (!strcmp(argv[i], "--port"))     port = atoi(argv[i + 1]);
        else if (!strcmp(argv[i], "--mtype"))    mtype = atoi(argv[i + 1]);
        else if (!strcmp(argv[i], "--count"))    count = atol(argv[i + 1]);
        else if (!strcmp(argv[i], "--size"))     size = atoi(argv[i + 1]);
        else if (!strcmp(argv[i], "--id"))       id = atoi(argv[i + 1]);
        else if (!strcmp(argv[i], "--match-gt")) { match_gt = atoi(argv[i + 1]); use_match = 1; }
        else { fprintf(stderr, "unknown option %s\n", argv[i]); return 2; }
    }
    return strcmp(argv[1], "pub") == 0
        ? run_pub(host, port, mtype, count, size)
        : run_sub(host, port, mtype, id, match_gt, use_match);
}
