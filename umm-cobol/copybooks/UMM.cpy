      *>****************************************************************
      *> UMM.cpy  —  UMM wire format as COBOL records + constants.
      *>
      *> This copybook is the COBOL counterpart of umm-c/include/
      *> umm_types.h.  The record layouts below are BYTE-FOR-BYTE the
      *> UMM wire format: a 56-byte fixed header followed by 16-byte
      *> TLV headers, everything in network byte order.
      *>
      *> Why this maps so cleanly: COBOL USAGE COMP / BINARY is defined
      *> big-endian by the standard, which is exactly UMM's network byte
      *> order, so PIC 9(9) COMP fields hold NBO uint32s with no swap.
      *> (Verified on GnuCOBOL 3.1: -fbinary-byteorder defaults to
      *> big-endian; 0x12345678 lands in memory as 12 34 56 78.)
      *>
      *> Signed fields (flags, reg-id, msg-id, mtype, subtype) are int32
      *> on the wire, hence PIC S9(9) COMP here.
      *>
      *> These records are for reading/writing the wire directly (the
      *> "teaching edition" path).  The umm_cbl shim hands the service
      *> already-decoded native values, so the DecimalService program
      *> does not have to parse the wire itself — but the layout is here
      *> so you can.
      *>
      *> (c) Philip Braham.  Business Source Licence 1.1 - see LICENSE.
      *>****************************************************************

      *>--- version -------------------------------------------------
       78  UMM-IDENT-CHAR          VALUE "U".
       78  UMM-MSG-VERSION-CHAR    VALUE "C".
       78  UMM-VERSION-MAJOR       VALUE 1.
       78  UMM-VERSION-MINOR       VALUE 4.

      *>--- sizes ---------------------------------------------------
       78  UMM-FIXED-HEADER-SIZE   VALUE 56.
       78  UMM-TLV-HEADER-SIZE     VALUE 16.
       78  UMM-DEFAULT-PORT        VALUE 5300.

      *>--- TLV type ids (umm_types.h) ------------------------------
       78  TLV-TERM                VALUE 0.
       78  TLV-RAW                 VALUE 1.
       78  TLV-INT                 VALUE 2.
       78  TLV-UINT                VALUE 3.
       78  TLV-SHORT               VALUE 4.
       78  TLV-USHORT              VALUE 5.
       78  TLV-FLOAT               VALUE 6.
       78  TLV-BOOL                VALUE 7.
       78  TLV-STRING              VALUE 8.
       78  TLV-UTIME               VALUE 9.
       78  TLV-ATTID               VALUE 12.
       78  TLV-MSG                 VALUE 11.
       78  TLV-JSON                VALUE 18.
       78  TLV-SUBSPEC             VALUE 19.
       78  TLV-LONG                VALUE 22.

      *>--- channels ------------------------------------------------
       78  CHAN-ALL                VALUE 0.
       78  CHAN-APP                VALUE 1.
       78  CHAN-CONFIRM            VALUE 2.
       78  CHAN-META               VALUE 4.

      *>--- system mtypes / subtypes (umm control) ------------------
       78  MTYPE-UMM               VALUE 1.
       78  ST-ATTACH               VALUE 1.
       78  ST-ATTACH-CONFIRM       VALUE 2.
       78  ST-REGISTER             VALUE 4.

      *>--- match operators (subscription M-word) -------------------
       78  MATCH-EQ                VALUE 0.
       78  MATCH-NE                VALUE 1.
       78  MATCH-GT                VALUE 2.
       78  MATCH-LT                VALUE 3.
       78  MATCH-GE                VALUE 4.
       78  MATCH-LE                VALUE 5.

      *>--- user mtype base -----------------------------------------
       78  MTYPE-USER-START        VALUE 1000.

      *>=============================================================
      *> Fixed message header  —  exactly 56 bytes.
      *> Field order and widths match struct UMMHeader in umm_types.h.
      *>=============================================================
       01  UMM-HEADER.
           05  UMMH-IDENT          PIC X.
           05  UMMH-MSG-VERSION    PIC X.
           05  UMMH-MAJOR          PIC X.
           05  UMMH-MINOR          PIC X.
           05  UMMH-ATTACH-ROUTER  PIC 9(9)  COMP.
           05  UMMH-ATTACH-ID      PIC 9(9)  COMP.
           05  UMMH-ORIGIN-ROUTER  PIC 9(9)  COMP.
           05  UMMH-ORIGIN-ID      PIC 9(9)  COMP.
           05  UMMH-TIME-SECS      PIC 9(9)  COMP.
           05  UMMH-TIME-MS        PIC 9(4)  COMP.
           05  UMMH-TIME-TZ        PIC S9(4) COMP.
           05  UMMH-TIME-DST       PIC S9(4) COMP.
           05  UMMH-TIME-PAD       PIC 9(4)  COMP.
           05  UMMH-FLAGS          PIC S9(9) COMP.
           05  UMMH-REG-ID         PIC S9(9) COMP.
           05  UMMH-MSG-ID         PIC S9(9) COMP.
           05  UMMH-MTYPE          PIC S9(9) COMP.
           05  UMMH-SUBTYPE        PIC S9(9) COMP.
           05  UMMH-CHANNEL        PIC X.
           05  UMMH-RESERVED       PIC X(3).

      *>=============================================================
      *> TLV header  —  exactly 16 bytes, value follows, padded to 4.
      *>=============================================================
       01  UMM-TLV.
           05  UMMT-TYPE           PIC 9(9) COMP.
           05  UMMT-MATCH          PIC 9(9) COMP.
           05  UMMT-META           PIC 9(9) COMP.
           05  UMMT-LENGTH         PIC 9(9) COMP.
      *>       value bytes follow immediately (UMMT-LENGTH of them),
      *>       then 0..3 bytes of zero padding to the next 4 boundary.
