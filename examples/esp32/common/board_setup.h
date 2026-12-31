/*
 * board_setup.h - a board's own settings (Wi-Fi, router, name, mtype), kept
 * on the board and changed over its USB cable: from the UMM Manager's Boards
 * page or runumm board, with no need to build the program again.
 *
 * The computer sends a line, the board answers with one.  Text values are in
 * hex, so a name or password may hold any character:
 *
 *   @UMM info                      ->  @UMM info {"board":"switch",...}
 *   @UMM set wifi=6d79 port=5300   ->  @UMM ok {}      saved; the board restarts
 *   @UMM forget                    ->  @UMM ok {}      back to the built-in ones
 *   anything else, or a bad value  ->  @UMM error {"why":"..."}
 *
 * set changes only what it names.  The password can be set but is never sent
 * back: info says only whether there is one.
 *
 * (c) Philip Braham.  Business Source Licence 1.1 - see LICENSE.
 */

#ifndef BOARD_SETUP_H
#define BOARD_SETUP_H

#include <stdbool.h>
#include <stddef.h>

#define BOARD_PROGRAM 2               /* 1 had no settings of its own */

typedef struct {
    char wifi[33];                    /* a Wi-Fi name is 32 bytes at most */
    char password[65];
    char router[65];                  /* a name (mac-mini.local) or an address */
    char address[46];                 /* where it was last found, if the name is not answered */
    int  port;
    char name[32];                    /* the agent's name */
    int  mtype;
} BoardSettings;

/* What the board is doing, for info. */
typedef enum { BOARD_NEW, BOARD_WIFI, BOARD_ROUTER, BOARD_CONNECTED } BoardState;

typedef struct {
    BoardState state;
    int        reason;                /* Wi-Fi: why it last failed (0 = no failure yet) */
    char       ip[46];                /* the board's own address */
    const char *chip;                 /* esp32c5 */
    const char *id;                   /* its Wi-Fi address, which tells two boards apart */
    const char *pins;                 /* "10,9,5,4" */
} BoardStatus;

/* Obey one line from the computer; lines that are not ours are ignored.
 * True if the settings were saved, so that the board should restart. */
bool board_line(BoardSettings *s, const BoardStatus *st, const char *line);

/* -- supplied by the platform ------------------------------------------------ */

bool plat_settings_save(const BoardSettings *s);
bool plat_settings_forget(void);

#endif
