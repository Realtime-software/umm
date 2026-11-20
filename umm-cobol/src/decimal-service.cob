      *>****************************************************************
      *> decimal-service.cob  —  a UMM agent, written in COBOL.
      *>
      *> Subscribes to (mtype 1800, subtype 101) request messages that
      *> carry two Float operands, an Int operation code, and an Int
      *> "format" (decimal places).  It does the arithmetic in fixed
      *> decimal — escaping IEEE floating point immediately — rounds to
      *> the requested number of places, formats the result with COBOL
      *> PICTURE editing, and replies on (mtype 1800, subtype 102) with:
      *>     the formatted text, the scale, a status code, and the raw
      *>     packed-decimal (COMP-3 / BCD) bytes of the result.
      *>
      *> The point of the demo: this is exactly the work COBOL is good
      *> at — correct decimal rounding and native packed-decimal — done
      *> as a first-class citizen on a modern message bus alongside the
      *> Python, C and Swift agents.
      *>
      *> All wire encoding lives in the C shim (umm_cbl.c); this program
      *> only sees decoded native values and does business logic.
      *>
      *> (c) Philip Braham.  Business Source Licence 1.1 - see LICENSE.
      *>****************************************************************
       IDENTIFICATION DIVISION.
       PROGRAM-ID. DECIMAL-SERVICE.

       DATA DIVISION.
       WORKING-STORAGE SECTION.

       COPY UMM.

      *>--- demo protocol constants ---------------------------------
       78  DEC-MTYPE               VALUE 1800.
       78  DEC-ST-REQUEST          VALUE 101.
       78  DEC-ST-RESPONSE         VALUE 102.
       78  DEC-ST-CONV-REQ         VALUE 103.
       78  DEC-ST-CONV-RESP        VALUE 104.
       78  OP-ADD                  VALUE 0.
       78  OP-SUB                  VALUE 1.
       78  OP-MUL                  VALUE 2.
       78  OP-DIV                  VALUE 3.

      *>--- connection params (NUL-terminated for the C shim) -------
       01  WS-NAME.
           05  FILLER              PIC X(31) VALUE "DecimalService".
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

       01  WS-RC                   PIC S9(9) COMP-5.
       01  WS-REG                  PIC S9(9) COMP-5.
       01  WS-MTYPE                PIC S9(9) COMP-5 VALUE 1800.
       01  WS-ST-REQ               PIC S9(9) COMP-5 VALUE 101.
       01  WS-ST-RESP              PIC S9(9) COMP-5 VALUE 102.
       01  WS-ST-CONV-REQ          PIC S9(9) COMP-5 VALUE 103.
       01  WS-ST-CONV-RESP         PIC S9(9) COMP-5 VALUE 104.
       01  WS-SUBTYPE              PIC S9(9) COMP-5.

      *>--- request (filled by the shim, native representations) ----
       01  REQ-A                   USAGE COMP-2.
       01  REQ-B                   USAGE COMP-2.
       01  REQ-OP                  PIC S9(9) COMP-5.
       01  REQ-SCALE               PIC S9(9) COMP-5.
       01  REQ-VALID               PIC S9(9) COMP-5.

      *>--- convert request (single number + optional scale) --------
       01  CV-VAL                  USAGE COMP-2.
       01  CV-SCALE                PIC S9(9) COMP-5.
       01  CV-IS-FLOAT             PIC S9(9) COMP-5.
       01  CV-VALID                PIC S9(9) COMP-5.

      *>--- computation ---------------------------------------------
      *>  Full-precision decimal accumulator: leave floating point the
      *>  instant a value arrives, then everything is exact base-10.
       01  WS-FULL                 PIC S9(15)V9(6) COMP-3.

      *>  Result held at each supported scale.  Each is 15 digits + sign
      *>  = 8 packed bytes, so the returned BCD is always 8 bytes.
       01  R0                      PIC S9(15)      COMP-3.
       01  R0-BYTES  REDEFINES R0  PIC X(8).
       01  R2                      PIC S9(13)V9(2) COMP-3.
       01  R2-BYTES  REDEFINES R2  PIC X(8).
       01  R4                      PIC S9(11)V9(4) COMP-3.
       01  R4-BYTES  REDEFINES R4  PIC X(8).

      *>  Numeric-edited (PICTURE editing) — the COBOL formatting story.
       01  ED0                     PIC ----,---,--9.
       01  ED2                     PIC ----,---,--9.99.
       01  ED4                     PIC ----,---,--9.9999.

      *>--- response (handed to the shim) ---------------------------
       01  RESP-TEXT               PIC X(48).
       01  RESP-TEXT-LEN           PIC S9(9) COMP-5.
       01  RESP-PACKED             PIC X(16).
       01  RESP-PACKED-LEN         PIC S9(9) COMP-5.
       01  RESP-SCALE              PIC S9(9) COMP-5.
       01  RESP-STATUS             PIC S9(9) COMP-5.

      *>--- misc ----------------------------------------------------
       01  WS-DONE                 PIC X VALUE "N".
       01  WS-OP-TEXT              PIC X(3).
       01  WS-A-DISP               PIC -(10)9.9(6).
       01  WS-B-DISP               PIC -(10)9.9(6).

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
               DISPLAY "DecimalService: cannot connect to router"
               STOP RUN
           END-IF
           DISPLAY "DecimalService: connected, awaiting requests "
                   "on (1800,101) and (1800,103)"

           CALL "umm_cbl_register_request"
               USING WS-MTYPE WS-ST-REQ GIVING WS-REG
           IF WS-REG <= 0
               DISPLAY "DecimalService: registration failed (101)"
               CALL "umm_cbl_disconnect"
               STOP RUN
           END-IF

           CALL "umm_cbl_register_request"
               USING WS-MTYPE WS-ST-CONV-REQ GIVING WS-REG
           IF WS-REG <= 0
               DISPLAY "DecimalService: registration failed (103)"
               CALL "umm_cbl_disconnect"
               STOP RUN
           END-IF

           PERFORM UNTIL WS-DONE = "Y"
               CALL "umm_cbl_wait" USING WS-SUBTYPE GIVING WS-RC
               IF WS-RC < 0
                   MOVE "Y" TO WS-DONE
               ELSE
                   EVALUATE WS-SUBTYPE
                       WHEN DEC-ST-REQUEST
                           CALL "umm_cbl_get_arith"
                               USING REQ-A REQ-B REQ-OP REQ-SCALE
                                     REQ-VALID
                               GIVING WS-RC
                           PERFORM HANDLE-REQUEST
                       WHEN DEC-ST-CONV-REQ
                           CALL "umm_cbl_get_value"
                               USING CV-VAL CV-SCALE CV-IS-FLOAT
                                     CV-VALID
                               GIVING WS-RC
                           PERFORM HANDLE-CONVERT
                       WHEN OTHER
                           CONTINUE
                   END-EVALUATE
               END-IF
           END-PERFORM

           DISPLAY "DecimalService: router closed, shutting down"
           CALL "umm_cbl_disconnect"
           STOP RUN.

      *>-------------------------------------------------------------
       HANDLE-REQUEST.
           INITIALIZE RESP-TEXT RESP-PACKED
           MOVE 0 TO RESP-STATUS RESP-PACKED-LEN
           MOVE REQ-SCALE TO RESP-SCALE

           IF REQ-VALID = 0
               MOVE 3 TO RESP-STATUS
               MOVE "ERROR: need two operands" TO RESP-TEXT
               PERFORM SEND-REPLY
               GO TO HANDLE-REQUEST-EXIT
           END-IF

           PERFORM COMPUTE-RESULT
           IF RESP-STATUS = 0
               PERFORM FORMAT-RESULT
           END-IF
           PERFORM LOG-LINE
           PERFORM SEND-REPLY.
       HANDLE-REQUEST-EXIT.
           EXIT.

      *>-------------------------------------------------------------
       COMPUTE-RESULT.
           EVALUATE REQ-OP
               WHEN OP-ADD
                   COMPUTE WS-FULL = REQ-A + REQ-B
                       ON SIZE ERROR MOVE 2 TO RESP-STATUS
                   END-COMPUTE
               WHEN OP-SUB
                   COMPUTE WS-FULL = REQ-A - REQ-B
                       ON SIZE ERROR MOVE 2 TO RESP-STATUS
                   END-COMPUTE
               WHEN OP-MUL
                   COMPUTE WS-FULL = REQ-A * REQ-B
                       ON SIZE ERROR MOVE 2 TO RESP-STATUS
                   END-COMPUTE
               WHEN OP-DIV
                   IF REQ-B = 0
                       MOVE 1 TO RESP-STATUS
                   ELSE
                       COMPUTE WS-FULL ROUNDED = REQ-A / REQ-B
                           ON SIZE ERROR MOVE 2 TO RESP-STATUS
                       END-COMPUTE
                   END-IF
               WHEN OTHER
                   MOVE 3 TO RESP-STATUS
           END-EVALUATE

           EVALUATE RESP-STATUS
               WHEN 1 MOVE "ERROR: divide by zero"  TO RESP-TEXT
               WHEN 2 MOVE "ERROR: overflow"        TO RESP-TEXT
               WHEN 3 MOVE "ERROR: unknown op"      TO RESP-TEXT
           END-EVALUATE.

      *>-------------------------------------------------------------
      *>  Round to the requested scale and build both the human string
      *>  (via PICTURE editing) and the raw packed-decimal bytes.
       FORMAT-RESULT.
           EVALUATE REQ-SCALE
               WHEN 0
                   COMPUTE R0 ROUNDED = WS-FULL
                   MOVE R0 TO ED0
                   MOVE FUNCTION TRIM(ED0) TO RESP-TEXT
                   MOVE R0-BYTES TO RESP-PACKED(1:8)
                   MOVE 8 TO RESP-PACKED-LEN
               WHEN 4
                   COMPUTE R4 ROUNDED = WS-FULL
                   MOVE R4 TO ED4
                   MOVE FUNCTION TRIM(ED4) TO RESP-TEXT
                   MOVE R4-BYTES TO RESP-PACKED(1:8)
                   MOVE 8 TO RESP-PACKED-LEN
               WHEN OTHER
      *>           default / scale 2 (currency)
                   MOVE 2 TO RESP-SCALE
                   COMPUTE R2 ROUNDED = WS-FULL
                   MOVE R2 TO ED2
                   MOVE FUNCTION TRIM(ED2) TO RESP-TEXT
                   MOVE R2-BYTES TO RESP-PACKED(1:8)
                   MOVE 8 TO RESP-PACKED-LEN
           END-EVALUATE
           MOVE FUNCTION LENGTH(FUNCTION TRIM(RESP-TEXT))
               TO RESP-TEXT-LEN.

      *>-------------------------------------------------------------
       SEND-REPLY.
           IF RESP-STATUS NOT = 0
               MOVE FUNCTION LENGTH(FUNCTION TRIM(RESP-TEXT))
                   TO RESP-TEXT-LEN
           END-IF
           CALL "umm_cbl_reply"
               USING WS-ST-RESP
                     RESP-TEXT RESP-TEXT-LEN
                     RESP-PACKED RESP-PACKED-LEN
                     RESP-SCALE RESP-STATUS
               GIVING WS-RC.

      *>-------------------------------------------------------------
      *>  Convert one number to fixed decimal at the requested scale
      *>  and reply on (1800,104): the signed decimal string plus the
      *>  packed COMP-3 (BCD) bytes (the shim also renders them as hex).
      *>  A float carrying no scale packs at scale 0 (its fraction is
      *>  dropped) — send a scale TLV alongside floats.
       HANDLE-CONVERT.
           INITIALIZE RESP-TEXT RESP-PACKED
           MOVE 0 TO RESP-STATUS RESP-PACKED-LEN
           MOVE CV-SCALE TO RESP-SCALE

           IF CV-VALID = 0
               MOVE 3 TO RESP-STATUS
               MOVE "ERROR: need a number" TO RESP-TEXT
               PERFORM SEND-CONVERT-REPLY
               GO TO HANDLE-CONVERT-EXIT
           END-IF

      *>     Leave floating point at once: move into the decimal
      *>     accumulator, then reuse FORMAT-RESULT to round to scale
      *>     and build the edited text and packed COMP-3 bytes.
           MOVE CV-VAL   TO WS-FULL
           MOVE CV-SCALE TO REQ-SCALE
           PERFORM FORMAT-RESULT
           PERFORM LOG-CONVERT
           PERFORM SEND-CONVERT-REPLY.
       HANDLE-CONVERT-EXIT.
           EXIT.

      *>-------------------------------------------------------------
       SEND-CONVERT-REPLY.
           IF RESP-STATUS NOT = 0
               MOVE FUNCTION LENGTH(FUNCTION TRIM(RESP-TEXT))
                   TO RESP-TEXT-LEN
           END-IF
           CALL "umm_cbl_reply_bcd"
               USING WS-ST-CONV-RESP
                     RESP-TEXT RESP-TEXT-LEN
                     RESP-PACKED RESP-PACKED-LEN
                     RESP-STATUS
               GIVING WS-RC.

      *>-------------------------------------------------------------
       LOG-CONVERT.
           MOVE CV-VAL TO WS-A-DISP
           DISPLAY "  conv: " FUNCTION TRIM(WS-A-DISP)
                   "  scale=" CV-SCALE
                   "  ->  " FUNCTION TRIM(RESP-TEXT).

      *>-------------------------------------------------------------
       LOG-LINE.
           EVALUATE REQ-OP
               WHEN OP-ADD MOVE " + " TO WS-OP-TEXT
               WHEN OP-SUB MOVE " - " TO WS-OP-TEXT
               WHEN OP-MUL MOVE " * " TO WS-OP-TEXT
               WHEN OP-DIV MOVE " / " TO WS-OP-TEXT
               WHEN OTHER  MOVE " ? " TO WS-OP-TEXT
           END-EVALUATE
           MOVE REQ-A TO WS-A-DISP
           MOVE REQ-B TO WS-B-DISP
           DISPLAY "  req: " FUNCTION TRIM(WS-A-DISP)
                   WS-OP-TEXT FUNCTION TRIM(WS-B-DISP)
                   "  scale=" REQ-SCALE
                   "  ->  " FUNCTION TRIM(RESP-TEXT).
