# The program: main.c (Wi-Fi, pins, clock) around the shared switch logic and
# settings (../../common) and UMM's C agent library (umm-c, without Unix sockets).
set(UMMC   ${CMAKE_CURRENT_LIST_DIR}/../../../../umm-c)
set(COMMON ${CMAKE_CURRENT_LIST_DIR}/../../common)

idf_component_register(
    SRCS "main.c"
         "${COMMON}/switch_core.c"
         "${COMMON}/board_setup.c"
         "${UMMC}/src/umm_tlv.c"
         "${UMMC}/src/umm_msg.c"
         "${UMMC}/src/umm_agent.c"
         "${UMMC}/src/umm_ed25519.c"
    INCLUDE_DIRS "." "${COMMON}" "${UMMC}/include"
    PRIV_REQUIRES esp_wifi esp_netif esp_event esp_timer nvs_flash driver)

target_compile_definitions(${COMPONENT_LIB} PRIVATE UMM_NO_UNIX_SOCKETS)
# umm-c is written for Linux and macOS, where int32_t is an int; on the ESP32
# it is a long, so its printf formats draw warnings that are not errors here.
target_compile_options(${COMPONENT_LIB} PRIVATE -Wno-format -Wno-error)
