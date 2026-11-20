      *>****************************************************************
      *> currency-service.cob  —  a currency engine, written in COBOL.
      *>
      *> A UMM agent (mtype 1900) that does money arithmetic the way COBOL
      *> was built to: exact base-10 fixed point, native packed decimal,
      *> and selectable rounding.  Amounts travel as INTEGER MINOR UNITS
      *> (pence, cents, yen, fils) plus an ISO-4217 currency code, so no
      *> binary fraction ever touches the money.  The currency's scale
      *> (GBP/USD/EUR=2, JPY=0, KWD/BHD=3) is looked up from the code.
      *>
      *> (1900,101) Calc     -> (1900,102):  op(0=add 1=sub 2=mul),
      *>     A(minor), B(minor), rounding-mode, factor(Float, for mul);
      *>     replies result(minor), currency, formatted text, status,
      *>     and the packed COMP-3 (BCD) bytes of the scaled result.
      *> (1900,103) Allocate -> (1900,104):  amount(minor), N shares,
      *>     currency; replies N minor-unit shares that sum EXACTLY to the
      *>     amount (largest-remainder — no minor unit lost), + currency,
      *>     + status.
      *>
      *> All wire encoding lives in the C shim (umm_cbl.c); this program
      *> pulls decoded native values by position and builds replies field
      *> by field.
      *>
      *> (c) Philip Braham.  Business Source Licence 1.1 - see LICENSE.
      *>****************************************************************
       IDENTIFICATION DIVISION.
       PROGRAM-ID. CURRENCY-SERVICE.

       DATA DIVISION.
       WORKING-STORAGE SECTION.

       COPY UMM.

      *>--- protocol constants --------------------------------------
       78  CUR-MTYPE               VALUE 1900.
       78  CUR-ST-CALC-REQ         VALUE 101.
       78  CUR-ST-CALC-RESP        VALUE 102.
       78  CUR-ST-ALLOC-REQ        VALUE 103.
       78  CUR-ST-ALLOC-RESP       VALUE 104.
       78  OP-ADD                  VALUE 0.
       78  OP-SUB                  VALUE 1.
       78  OP-MUL                  VALUE 2.

      *>--- connection params (NUL-terminated for the C shim) -------
       01  WS-NAME.
           05  FILLER              PIC X(31) VALUE "CurrencyService".
           05  FILLER              PIC X     VALUE X"00".
       01  WS-HOST.
           05  FILLER              PIC X(19) VALUE "127.0.0.1".
           05  FILLER              PIC X     VALUE X"00".
       01  WS-PORT                 PIC 9(9) COMP-5 VALUE 5300.

      *>--- command-line overrides (--router/--port/--name) ---------
       01  WS-CMD                  PIC X(256).
       01  WS-CMD-LEN              PIC S9(9) COMP-5 VALUE 256.
       01  WS-HOST-CAP             PIC S9(9) COMP-5 VALUE 20.
       01  WS-NAME-CAP             PIC S9(9) COMP-5 VALUE 32.

      *>--- shim call scratch ---------------------------------------
       01  WS-RC                   PIC S9(9) COMP-5.
       01  WS-REG                  PIC S9(9) COMP-5.
       01  WS-OK                   PIC S9(9) COMP-5.
       01  WS-MTYPE                PIC S9(9) COMP-5 VALUE 1900.
       01  WS-ST-CALC-REQ          PIC S9(9) COMP-5 VALUE 101.
       01  WS-ST-CALC-RESP         PIC S9(9) COMP-5 VALUE 102.
       01  WS-ST-ALLOC-REQ         PIC S9(9) COMP-5 VALUE 103.
       01  WS-ST-ALLOC-RESP        PIC S9(9) COMP-5 VALUE 104.
       01  WS-SUBTYPE              PIC S9(9) COMP-5.

      *>--- fixed indices and meta words for shim calls -------------
       01  IDX0                    PIC S9(9) COMP-5 VALUE 0.
       01  IDX1                    PIC S9(9) COMP-5 VALUE 1.
       01  IDX2                    PIC S9(9) COMP-5 VALUE 2.
       01  IDX3                    PIC S9(9) COMP-5 VALUE 3.
       01  M0                      PIC S9(9) COMP-5 VALUE 0.
       01  M1                      PIC S9(9) COMP-5 VALUE 1.
       01  M2                      PIC S9(9) COMP-5 VALUE 2.
       01  M3                      PIC S9(9) COMP-5 VALUE 3.
       01  CCY-BUFLEN              PIC S9(9) COMP-5 VALUE 8.

      *>--- decoded request fields ----------------------------------
       01  WS-OP                   PIC S9(9)  COMP-5.
       01  WS-A                    PIC S9(15) COMP-5.
       01  WS-B                    PIC S9(15) COMP-5.
       01  WS-MODE                 PIC S9(9)  COMP-5.
       01  WS-FACTOR               USAGE COMP-2.
       01  WS-CCY                  PIC X(8).
       01  WS-CCY-LEN              PIC S9(9)  COMP-5 VALUE 3.
       01  WS-N                    PIC S9(9)  COMP-5.
       01  WS-AMOUNT               PIC S9(15) COMP-5.

      *>--- results -------------------------------------------------
       01  WS-SCALE                PIC 9      COMP-5.
       01  WS-RESULT               PIC S9(15) COMP-5.
       01  WS-STATUS               PIC S9(9)  COMP-5.

      *>--- allocation ----------------------------------------------
       01  WS-BASE                 PIC S9(15) COMP-5.
       01  WS-REM                  PIC S9(15) COMP-5.
       01  WS-SHARE                PIC S9(15) COMP-5.
       01  WS-I                    PIC S9(9)  COMP-5.

      *>--- display + packed BCD (one per supported scale) ----------
       01  SC0                     PIC S9(15).
       01  SC2                     PIC S9(13)V9(2).
       01  SC3                     PIC S9(12)V9(3).
       01  ED0                     PIC -(15)9.
       01  ED2                     PIC -(13)9.99.
       01  ED3                     PIC -(12)9.999.
       01  WS-DISPLAY              PIC X(24).
       01  WS-DISPLAY-LEN          PIC S9(9) COMP-5.
       01  PK2                     PIC S9(13)V9(2) COMP-3.
       01  PK2-BYTES  REDEFINES PK2 PIC X(8).
       01  PK3                     PIC S9(12)V9(3) COMP-3.
       01  PK3-BYTES  REDEFINES PK3 PIC X(8).
       01  PK0                     PIC S9(15)      COMP-3.
       01  PK0-BYTES  REDEFINES PK0 PIC X(8).
       01  WS-DISPLAY-PK           PIC X(8).
       01  WS-PACKED-LEN           PIC S9(9) COMP-5 VALUE 8.

       01  WS-DONE                 PIC X VALUE "N".

       PROCEDURE DIVISION.

       MAIN-PARA.
           ACCEPT WS-CMD FROM COMMAND-LINE
           CALL "umm_cbl_apply_cli"
               USING WS-CMD WS-CMD-LEN
                     WS-HOST WS-HOST-CAP
                     WS-PORT
                     WS-NAME WS-NAME-CAP

           CALL "umm_cbl_connect"
               USING WS-NAME WS-HOST WS-PORT GIVING WS-RC
           IF WS-RC NOT = 1
               DISPLAY "CurrencyService: cannot connect to router"
               STOP RUN
           END-IF
           DISPLAY "CurrencyService: connected, awaiting requests "
                   "on (1900,101) and (1900,103)"

           CALL "umm_cbl_register_request"
               USING WS-MTYPE WS-ST-CALC-REQ GIVING WS-REG
           IF WS-REG <= 0
               DISPLAY "CurrencyService: registration failed (101)"
               CALL "umm_cbl_disconnect"
               STOP RUN
           END-IF
           CALL "umm_cbl_register_request"
               USING WS-MTYPE WS-ST-ALLOC-REQ GIVING WS-REG
           IF WS-REG <= 0
               DISPLAY "CurrencyService: registration failed (103)"
               CALL "umm_cbl_disconnect"
               STOP RUN
           END-IF

           PERFORM UNTIL WS-DONE = "Y"
               CALL "umm_cbl_wait" USING WS-SUBTYPE GIVING WS-RC
               IF WS-RC < 0
                   MOVE "Y" TO WS-DONE
               ELSE
                   EVALUATE WS-SUBTYPE
                       WHEN CUR-ST-CALC-REQ   PERFORM HANDLE-CALC
                       WHEN CUR-ST-ALLOC-REQ  PERFORM HANDLE-ALLOC
                       WHEN OTHER             CONTINUE
                   END-EVALUATE
               END-IF
           END-PERFORM

           DISPLAY "CurrencyService: router closed, shutting down"
           CALL "umm_cbl_disconnect"
           STOP RUN.

      *>-------------------------------------------------------------
      *>  Look up the currency's minor-unit scale from its code.
       LOOKUP-SCALE.
           EVALUATE WS-CCY(1:3)
               WHEN "JPY" MOVE 0 TO WS-SCALE
               WHEN "KWD" MOVE 3 TO WS-SCALE
               WHEN "BHD" MOVE 3 TO WS-SCALE
               WHEN OTHER MOVE 2 TO WS-SCALE
           END-EVALUATE.

      *>-------------------------------------------------------------
       HANDLE-CALC.
           MOVE 0 TO WS-OP WS-A WS-B WS-MODE
           MOVE 1.0 TO WS-FACTOR
           MOVE SPACES TO WS-CCY
           MOVE 0 TO WS-STATUS

           CALL "umm_cbl_arg_int"    USING IDX0 WS-OP
           CALL "umm_cbl_arg_int"    USING IDX1 WS-A
           CALL "umm_cbl_arg_int"    USING IDX2 WS-B
           CALL "umm_cbl_arg_int"    USING IDX3 WS-MODE
           CALL "umm_cbl_arg_float"  USING IDX0 WS-FACTOR
           CALL "umm_cbl_arg_string" USING WS-CCY CCY-BUFLEN
           PERFORM LOOKUP-SCALE

           EVALUATE WS-OP
               WHEN OP-ADD  COMPUTE WS-RESULT = WS-A + WS-B
               WHEN OP-SUB  COMPUTE WS-RESULT = WS-A - WS-B
               WHEN OP-MUL  PERFORM DO-MULTIPLY
               WHEN OTHER   MOVE 3 TO WS-STATUS
           END-EVALUATE

           IF WS-STATUS = 0
               PERFORM BUILD-DISPLAY
           ELSE
               MOVE "ERROR: unknown op" TO WS-DISPLAY
               MOVE 0 TO WS-RESULT
               MOVE FUNCTION LENGTH(FUNCTION TRIM(WS-DISPLAY))
                   TO WS-DISPLAY-LEN
               MOVE 0 TO WS-PACKED-LEN
           END-IF
           PERFORM LOG-CALC
           PERFORM SEND-CALC-REPLY.

      *>-------------------------------------------------------------
      *>  result(minor) = round(A * factor) at the requested mode.
       DO-MULTIPLY.
           EVALUATE WS-MODE
               WHEN 1
                   COMPUTE WS-RESULT ROUNDED MODE IS NEAREST-EVEN
                       = WS-A * WS-FACTOR
                   END-COMPUTE
               WHEN 2
                   COMPUTE WS-RESULT ROUNDED MODE IS TRUNCATION
                       = WS-A * WS-FACTOR
                   END-COMPUTE
               WHEN OTHER
                   COMPUTE WS-RESULT ROUNDED
                           MODE IS NEAREST-AWAY-FROM-ZERO
                       = WS-A * WS-FACTOR
                   END-COMPUTE
           END-EVALUATE.

      *>-------------------------------------------------------------
      *>  Build the formatted string and packed BCD of the result at
      *>  the currency's scale.  minor / 10^scale is exact in base 10.
       BUILD-DISPLAY.
           EVALUATE WS-SCALE
               WHEN 0
                   MOVE WS-RESULT TO SC0
                   MOVE SC0 TO ED0
                   MOVE WS-RESULT TO PK0
                   MOVE PK0-BYTES TO WS-DISPLAY-PK
               WHEN 3
                   COMPUTE SC3 = WS-RESULT / 1000
                   MOVE SC3 TO ED3
                   MOVE SC3 TO PK3
                   MOVE PK3-BYTES TO WS-DISPLAY-PK
               WHEN OTHER
                   COMPUTE SC2 = WS-RESULT / 100
                   MOVE SC2 TO ED2
                   MOVE SC2 TO PK2
                   MOVE PK2-BYTES TO WS-DISPLAY-PK
           END-EVALUATE
           EVALUATE WS-SCALE
               WHEN 0 MOVE FUNCTION TRIM(ED0) TO WS-DISPLAY
               WHEN 3 MOVE FUNCTION TRIM(ED3) TO WS-DISPLAY
               WHEN OTHER MOVE FUNCTION TRIM(ED2) TO WS-DISPLAY
           END-EVALUATE
           MOVE FUNCTION LENGTH(FUNCTION TRIM(WS-DISPLAY))
               TO WS-DISPLAY-LEN
           MOVE 8 TO WS-PACKED-LEN.

      *>-------------------------------------------------------------
       SEND-CALC-REPLY.
           MOVE FUNCTION LENGTH(FUNCTION TRIM(WS-CCY)) TO WS-CCY-LEN
           CALL "umm_cbl_reply_start"  USING WS-ST-CALC-RESP
           CALL "umm_cbl_reply_int"    USING WS-RESULT M0
           CALL "umm_cbl_reply_string" USING WS-CCY WS-CCY-LEN M0
           CALL "umm_cbl_reply_string"
               USING WS-DISPLAY WS-DISPLAY-LEN M1
           CALL "umm_cbl_reply_int"    USING WS-STATUS M2
           IF WS-PACKED-LEN > 0
               CALL "umm_cbl_reply_raw"
                   USING WS-DISPLAY-PK WS-PACKED-LEN M3
           END-IF
           CALL "umm_cbl_reply_send" GIVING WS-RC.

      *>-------------------------------------------------------------
       HANDLE-ALLOC.
           MOVE 0 TO WS-AMOUNT WS-N WS-STATUS
           MOVE SPACES TO WS-CCY
           CALL "umm_cbl_arg_int"    USING IDX0 WS-AMOUNT
           CALL "umm_cbl_arg_int"    USING IDX1 WS-N
           CALL "umm_cbl_arg_string" USING WS-CCY CCY-BUFLEN
           MOVE FUNCTION LENGTH(FUNCTION TRIM(WS-CCY)) TO WS-CCY-LEN

           CALL "umm_cbl_reply_start" USING WS-ST-ALLOC-RESP
           IF WS-N <= 0
               MOVE 3 TO WS-STATUS
           ELSE
               DIVIDE WS-AMOUNT BY WS-N GIVING WS-BASE
                   REMAINDER WS-REM
               PERFORM VARYING WS-I FROM 1 BY 1 UNTIL WS-I > WS-N
                   IF WS-I <= WS-REM
                       COMPUTE WS-SHARE = WS-BASE + 1
                   ELSE
                       MOVE WS-BASE TO WS-SHARE
                   END-IF
                   CALL "umm_cbl_reply_int" USING WS-SHARE M0
               END-PERFORM
           END-IF
           CALL "umm_cbl_reply_string" USING WS-CCY WS-CCY-LEN M0
           CALL "umm_cbl_reply_int"    USING WS-STATUS M2
           CALL "umm_cbl_reply_send"   GIVING WS-RC
           PERFORM LOG-ALLOC.

      *>-------------------------------------------------------------
       LOG-CALC.
           DISPLAY "  calc: op=" WS-OP " A=" WS-A " B=" WS-B
                   " ccy=" FUNCTION TRIM(WS-CCY)
                   "  ->  " FUNCTION TRIM(WS-DISPLAY).

       LOG-ALLOC.
           DISPLAY "  alloc: " WS-AMOUNT " / " WS-N
                   " " FUNCTION TRIM(WS-CCY)
                   "  base=" WS-BASE " rem=" WS-REM.
