# The UMM Switch agent for an ESP32 board (ESP-IDF project).
#   idf.py set-target esp32s3      (once; or your board's chip)
#   idf.py menuconfig              (UMM Switch: Wi-Fi, router, pins)
#   idf.py build flash monitor
# See examples/esp32/README.md.
cmake_minimum_required(VERSION 3.16)
include($ENV{IDF_PATH}/tools/cmake/project.cmake)
project(umm_esp_switch)
