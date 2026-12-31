/*
 * main.c - the UMM Switch agent on an ESP32: joins Wi-Fi, then runs the
 * shared switch logic (../../common/switch_core.c) against the router,
 * driving relays on GPIO pins.
 *
 * The Wi-Fi, the router, the board's name and its mtype are kept on the board
 * and set over its USB cable, from the UMM Manager's Boards page or runumm
 * board (../../common/board_setup.h).  Until they have been, those given in
 * idf.py menuconfig ("UMM Switch") are used, if any.
 *
 * The board does one thing from power-on: every relay off, join Wi-Fi,
 * connect to the router, obey SwitchCommands and SwitchFlashes, and keep
 * trying if Wi-Fi or the router goes away.  What it is doing is printed on
 * the USB console (idf.py monitor).
 *
 * (c) Philip Braham.  Business Source Licence 1.1 - see LICENSE.
 */

#include "board_setup.h"
#include "switch_core.h"

#include <stdio.h>
#include <string.h>

#include "driver/gpio.h"
#include "esp_event.h"
#include "esp_mac.h"
#include "esp_netif.h"
#include "esp_timer.h"
#include "esp_wifi.h"
#include "freertos/FreeRTOS.h"
#include "freertos/event_groups.h"
#include "freertos/task.h"
#include "nvs.h"
#include "nvs_flash.h"
#if CONFIG_ESP_CONSOLE_USB_SERIAL_JTAG
#include "driver/usb_serial_jtag.h"
#include "driver/usb_serial_jtag_vfs.h"
#elif CONFIG_ESP_CONSOLE_UART
#include "driver/uart.h"
#include "driver/uart_vfs.h"
#endif

static volatile bool leaving;                         /* about to restart */
static BoardSettings settings;
static BoardStatus status = {.chip = CONFIG_IDF_TARGET, .id = "", .pins = CONFIG_UMM_PINS};

/* -- the platform, for switch_core ---------------------------------------------- */

void plat_pin_set(int pin, bool on, bool active_low) {
    gpio_set_level((gpio_num_t)pin, (on != active_low) ? 1 : 0);
}

void plat_pins_init(const int *pins, int npins, bool active_low) {
    for (int i = 0; i < npins; i++) {
        gpio_reset_pin((gpio_num_t)pins[i]);
        plat_pin_set(pins[i], false, active_low);         /* off before it drives */
        gpio_set_direction((gpio_num_t)pins[i], GPIO_MODE_OUTPUT);
        plat_pin_set(pins[i], false, active_low);
    }
}

int64_t plat_now_ms(void) { return esp_timer_get_time() / 1000; }

void plat_sleep_ms(int ms) {
    TickType_t t = pdMS_TO_TICKS(ms);
    vTaskDelay(t ? t : 1);
}

bool plat_should_stop(void) { return false; }         /* runs until the power goes */

const char *plat_pin_note(void) { return ""; }

/* -- the board's settings, in its own memory (NVS) ------------------------------- */

#define STORE "umm"

static void get_text(nvs_handle_t h, const char *key, char *out, size_t size) {
    size_t n = size;
    char was[80];
    snprintf(was, sizeof was, "%s", out);
    if (nvs_get_str(h, key, out, &n) != ESP_OK)
        snprintf(out, size, "%s", was);
}

static void settings_load(void) {
    esp_err_t err = nvs_flash_init();                 /* Wi-Fi keeps its calibration here too */
    if (err == ESP_ERR_NVS_NO_FREE_PAGES || err == ESP_ERR_NVS_NEW_VERSION_FOUND) {
        ESP_ERROR_CHECK(nvs_flash_erase());
        err = nvs_flash_init();
    }
    ESP_ERROR_CHECK(err);
    snprintf(settings.wifi, sizeof settings.wifi, "%s", CONFIG_UMM_WIFI_SSID);
    snprintf(settings.password, sizeof settings.password, "%s", CONFIG_UMM_WIFI_PASSWORD);
    snprintf(settings.router, sizeof settings.router, "%s", CONFIG_UMM_ROUTER_HOST);
    snprintf(settings.name, sizeof settings.name, "%s", CONFIG_UMM_AGENT_NAME);
    settings.port = CONFIG_UMM_ROUTER_PORT;
    settings.mtype = CONFIG_UMM_MTYPE;
    nvs_handle_t h;
    if (nvs_open(STORE, NVS_READONLY, &h) != ESP_OK)
        return;                                       /* none saved yet */
    int32_t v;
    get_text(h, "wifi", settings.wifi, sizeof settings.wifi);
    get_text(h, "password", settings.password, sizeof settings.password);
    get_text(h, "router", settings.router, sizeof settings.router);
    get_text(h, "address", settings.address, sizeof settings.address);
    get_text(h, "name", settings.name, sizeof settings.name);
    if (nvs_get_i32(h, "port", &v) == ESP_OK) settings.port = (int)v;
    if (nvs_get_i32(h, "mtype", &v) == ESP_OK) settings.mtype = (int)v;
    nvs_close(h);
}

bool plat_settings_save(const BoardSettings *s) {
    nvs_handle_t h;
    if (nvs_open(STORE, NVS_READWRITE, &h) != ESP_OK)
        return false;
    bool ok = nvs_set_str(h, "wifi", s->wifi) == ESP_OK
           && nvs_set_str(h, "password", s->password) == ESP_OK
           && nvs_set_str(h, "router", s->router) == ESP_OK
           && nvs_set_str(h, "address", s->address) == ESP_OK
           && nvs_set_str(h, "name", s->name) == ESP_OK
           && nvs_set_i32(h, "port", s->port) == ESP_OK
           && nvs_set_i32(h, "mtype", s->mtype) == ESP_OK
           && nvs_commit(h) == ESP_OK;
    nvs_close(h);
    return ok;
}

bool plat_settings_forget(void) {
    nvs_handle_t h;
    if (nvs_open(STORE, NVS_READWRITE, &h) != ESP_OK)
        return false;
    bool ok = nvs_erase_all(h) == ESP_OK && nvs_commit(h) == ESP_OK;
    nvs_close(h);
    return ok;
}

/* The lines the computer sends over USB, one byte at a time. */
static int usb_read(uint8_t *b) {
#if CONFIG_ESP_CONSOLE_USB_SERIAL_JTAG
    return usb_serial_jtag_read_bytes(b, 1, portMAX_DELAY);
#elif CONFIG_ESP_CONSOLE_UART
    return uart_read_bytes(CONFIG_ESP_CONSOLE_UART_NUM, b, 1, portMAX_DELAY);
#else
    vTaskDelay(portMAX_DELAY);
    return 0;
#endif
}

static void usb_task(void *arg) {
    (void)arg;
    static char line[600];
    size_t n = 0;
    for (;;) {
        uint8_t b;
        if (usb_read(&b) != 1)
            continue;
        if (b != '\n' && b != '\r') {
            if (n < sizeof line - 1)
                line[n++] = (char)b;
            continue;
        }
        line[n] = 0;
        n = 0;
        if (board_line(&settings, &status, line)) {
            vTaskDelay(pdMS_TO_TICKS(300));           /* let the answer go */
            /* sign off, or some Wi-Fi routers refuse it for a while after */
            leaving = true;
            esp_wifi_disconnect();
            vTaskDelay(pdMS_TO_TICKS(200));
            esp_restart();
        }
    }
}

static void usb_start(void) {
#if CONFIG_ESP_CONSOLE_USB_SERIAL_JTAG
    usb_serial_jtag_driver_config_t c = {.tx_buffer_size = 1024, .rx_buffer_size = 1024};
    if (usb_serial_jtag_driver_install(&c) != ESP_OK)
        return;
    usb_serial_jtag_vfs_use_driver();
#elif CONFIG_ESP_CONSOLE_UART
    if (uart_driver_install(CONFIG_ESP_CONSOLE_UART_NUM, 1024, 0, 0, NULL, 0) != ESP_OK)
        return;
    uart_vfs_dev_use_driver(CONFIG_ESP_CONSOLE_UART_NUM);
#endif
    xTaskCreate(usb_task, "usb", 4096, NULL, 4, NULL);
}

/* The router's address is kept when it changes, for when its name is not
 * answered. */
void plat_link(bool connected, const char *address) {
    status.state = connected ? BOARD_CONNECTED : BOARD_ROUTER;
    if (connected && address && address[0] && strcmp(address, settings.address)) {
        snprintf(settings.address, sizeof settings.address, "%s", address);
        plat_settings_save(&settings);
    }
}

/* -- Wi-Fi ----------------------------------------------------------------------- */

static EventGroupHandle_t wifi_events;
#define GOT_IP BIT0

static void on_wifi(void *arg, esp_event_base_t base, int32_t id, void *data) {
    (void)arg;
    if (base == WIFI_EVENT && id == WIFI_EVENT_STA_START) {
        esp_wifi_connect();
    } else if (base == WIFI_EVENT && id == WIFI_EVENT_STA_DISCONNECTED) {
        wifi_event_sta_disconnected_t *e = (wifi_event_sta_disconnected_t *)data;
        xEventGroupClearBits(wifi_events, GOT_IP);
        status.state = BOARD_WIFI;
        status.reason = e->reason;
        status.ip[0] = 0;
        /* the reason: 2xx not found or no answer, 15 or 204 wrong password */
        printf("[WIFI] Not connected to \"%s\" (reason %d%s); trying again\n",
               settings.wifi, e->reason,
               e->reason == WIFI_REASON_NO_AP_FOUND ? ": network not found" :
               (e->reason == WIFI_REASON_4WAY_HANDSHAKE_TIMEOUT ||
                e->reason == WIFI_REASON_HANDSHAKE_TIMEOUT) ? ": wrong password?" :
               e->reason == WIFI_REASON_AUTH_FAIL ? ": refused" : "");
        if (!leaving)
            esp_wifi_connect();                           /* keep trying, for ever */
    } else if (base == IP_EVENT && id == IP_EVENT_STA_GOT_IP) {
        ip_event_got_ip_t *e = (ip_event_got_ip_t *)data;
        printf("[WIFI] Connected to \"%s\" as " IPSTR "\n", settings.wifi,
               IP2STR(&e->ip_info.ip));
        snprintf(status.ip, sizeof status.ip, IPSTR, IP2STR(&e->ip_info.ip));
        status.reason = 0;
        status.state = BOARD_ROUTER;
        xEventGroupSetBits(wifi_events, GOT_IP);
    }
}

static void wifi_start(void) {
    wifi_events = xEventGroupCreate();
    ESP_ERROR_CHECK(esp_netif_init());
    ESP_ERROR_CHECK(esp_event_loop_create_default());
    esp_netif_create_default_wifi_sta();
    wifi_init_config_t init = WIFI_INIT_CONFIG_DEFAULT();
    ESP_ERROR_CHECK(esp_wifi_init(&init));
    ESP_ERROR_CHECK(esp_event_handler_register(WIFI_EVENT, ESP_EVENT_ANY_ID, on_wifi, NULL));
    ESP_ERROR_CHECK(esp_event_handler_register(IP_EVENT, IP_EVENT_STA_GOT_IP, on_wifi, NULL));

    wifi_config_t wc;
    memset(&wc, 0, sizeof wc);
    memcpy(wc.sta.ssid, settings.wifi, strnlen(settings.wifi, sizeof wc.sta.ssid));
    memcpy(wc.sta.password, settings.password, strnlen(settings.password, sizeof wc.sta.password));
    ESP_ERROR_CHECK(esp_wifi_set_mode(WIFI_MODE_STA));
    ESP_ERROR_CHECK(esp_wifi_set_config(WIFI_IF_STA, &wc));
    ESP_ERROR_CHECK(esp_wifi_start());
    esp_wifi_set_ps(WIFI_PS_NONE);                        /* answer at once, not after a doze */
}

/* -- start ----------------------------------------------------------------------- */

void app_main(void) {
    static SwitchConfig cfg;
#ifdef CONFIG_UMM_ACTIVE_LOW
    cfg.active_low = true;
#endif
#ifdef CONFIG_UMM_OFF_WHEN_LOST
    cfg.off_when_lost = true;
#endif
    cfg.retry_ms = CONFIG_UMM_RETRY_MS;

    printf("\n[UMM] Switch agent for ESP32\n");
    if (!switch_parse_pins(&cfg, CONFIG_UMM_PINS)) {
        printf("[UMM] Fix the pins with idf.py menuconfig (UMM Switch)\n");
        for (;;) vTaskDelay(pdMS_TO_TICKS(10000));
    }
    plat_pins_init(cfg.pins, cfg.npins, cfg.active_low);  /* relays off straight away */

    static char id[18];
    uint8_t m[8] = {0};
    esp_read_mac(m, ESP_MAC_WIFI_STA);
    snprintf(id, sizeof id, "%02x:%02x:%02x:%02x:%02x:%02x", m[0], m[1], m[2], m[3], m[4], m[5]);
    status.id = id;
    settings_load();
    cfg.host = settings.router;
    cfg.fallback = settings.address;
    cfg.port = (uint16_t)settings.port;
    cfg.name = settings.name;
    cfg.mtype = settings.mtype;
    status.state = settings.wifi[0] ? BOARD_WIFI : BOARD_NEW;
    usb_start();

    if (!settings.wifi[0]) {
        printf("[UMM] Not set up yet: plug it into a computer and use the UMM Manager's Boards page\n");
        for (;;) vTaskDelay(pdMS_TO_TICKS(10000));
    }
    wifi_start();
    xEventGroupWaitBits(wifi_events, GOT_IP, pdFALSE, pdTRUE, portMAX_DELAY);
    switch_run(&cfg);                                     /* never returns */
}
