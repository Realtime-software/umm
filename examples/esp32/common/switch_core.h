/*
 * switch_core.h - the Switch agent's logic, in C, for an ESP32 (or any
 * small board) and for a host build with simulated pins.
 *
 * It speaks the same messages as examples/gpio/switch.py:
 *
 *   101 SwitchCommand  Int(switch) Bool             in   on (true) or off
 *   102 SwitchState    Int[index] Bool[on]          out  after each change,
 *                                                        and for SwitchStatus
 *   103 SwitchStatus   [Int(switch)]                in   one switch, or all
 *   104 SwitchFlash    Int(switch) Int(on-ms) Int(off-ms) [Int(count)]
 *                                                   in   flash, then off
 *
 * The platform supplies the pins, a clock and a way to stop (below).
 *
 * (c) Philip Braham.  Business Source Licence 1.1 - see LICENSE.
 */

#ifndef SWITCH_CORE_H
#define SWITCH_CORE_H

#include <stdbool.h>
#include <stdint.h>

#define SWITCH_MAX_PINS   16
#define SWITCH_MIN_FLASH  50          /* ms: relays are mechanical */

#define ST_SWITCH_COMMAND 101
#define ST_SWITCH_STATE   102
#define ST_SWITCH_STATUS  103
#define ST_SWITCH_FLASH   104
#define BOOL_META_ON      100         /* the built-in meta word "on" */
#define INT_META_INDEX    4

typedef struct {
    const char *host;                 /* the router: a name or an address */
    const char *fallback;             /* an address to try when host is not found, or NULL */
    uint16_t    port;
    const char *name;                 /* the agent's process name */
    int32_t     mtype;                /* 5101 by default: the Pi's switch is 5100 */
    int         pins[SWITCH_MAX_PINS];
    int         npins;
    bool        active_low;           /* the board switches on when its input is low */
    bool        off_when_lost;        /* every switch off while the router is unreachable */
    int         retry_ms;             /* wait between connection attempts */
} SwitchConfig;

/* Read "4,5,6,7" into cfg->pins.  False (and a message) if it is not a list of
 * distinct GPIO numbers. */
bool switch_parse_pins(SwitchConfig *cfg, const char *text);

/* Connect, serve and reconnect until plat_should_stop(); every switch is off
 * at the start and again at the end. */
void switch_run(const SwitchConfig *cfg);

/* -- supplied by the platform ------------------------------------------------ */

void    plat_pins_init(const int *pins, int npins, bool active_low);  /* all off */
void    plat_pin_set(int pin, bool on, bool active_low);
int64_t plat_now_ms(void);                                            /* monotonic */
void    plat_sleep_ms(int ms);
bool    plat_should_stop(void);
/* Connected, and the router's address; or not connected (address NULL). */
void    plat_link(bool connected, const char *address);
const char *plat_pin_note(void);      /* e.g. " (simulated)", or "" */

#endif
