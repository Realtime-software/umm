/*
 * main.c - the UMM Switch agent on an ESP32: joins Wi-Fi, then runs the
 * shared switch logic (../../common/switch_core.c) against the router,
 * driving relays on GPIO pins.  Settings come from idf.py menuconfig
 * ("UMM Switch").
 *
 * The board does one thing from power-on: every relay off, join Wi-Fi,
 * connect to the router, obey SwitchCommands and SwitchFlashes, and keep
 * trying if Wi-Fi or the router goes away.  What it is doing is printed on
 * the USB console (idf.py monitor).
 *
 * (c) Philip Braham.  Business Source Licence 1.1 - see LICENSE.
 */

#include "switch_core.h"

#include <stdio.h>
#include <string.h>

#include "driver/gpio.h"
#include "esp_event.h"
#include "esp_netif.h"
#include "esp_timer.h"
#include "esp_wifi.h"
#include "freertos/FreeRTOS.h"
#include "freertos/event_groups.h"
#include "freertos/task.h"
#include "nvs_flash.h"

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
        /* the reason: 2xx not found or no answer, 15 or 204 wrong password */
        printf("[WIFI] Not connected to \"%s\" (reason %d%s); trying again\n",
               CONFIG_UMM_WIFI_SSID, e->reason,
               e->reason == WIFI_REASON_NO_AP_FOUND ? ": network not found" :
               (e->reason == WIFI_REASON_4WAY_HANDSHAKE_TIMEOUT ||
                e->reason == WIFI_REASON_HANDSHAKE_TIMEOUT) ? ": wrong password?" :
               e->reason == WIFI_REASON_AUTH_FAIL ? ": refused" : "");
        esp_wifi_connect();                               /* keep trying, for ever */
    } else if (base == IP_EVENT && id == IP_EVENT_STA_GOT_IP) {
        ip_event_got_ip_t *e = (ip_event_got_ip_t *)data;
        printf("[WIFI] Connected to \"%s\" as " IPSTR "\n", CONFIG_UMM_WIFI_SSID,
               IP2STR(&e->ip_info.ip));
        xEventGroupSetBits(wifi_events, GOT_IP);
    }
}

static void wifi_start(void) {
    esp_err_t err = nvs_flash_init();                     /* Wi-Fi keeps its calibration here */
    if (err == ESP_ERR_NVS_NO_FREE_PAGES || err == ESP_ERR_NVS_NEW_VERSION_FOUND) {
        ESP_ERROR_CHECK(nvs_flash_erase());
        err = nvs_flash_init();
    }
    ESP_ERROR_CHECK(err);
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
    strncpy((char *)wc.sta.ssid, CONFIG_UMM_WIFI_SSID, sizeof wc.sta.ssid - 1);
    strncpy((char *)wc.sta.password, CONFIG_UMM_WIFI_PASSWORD, sizeof wc.sta.password - 1);
    ESP_ERROR_CHECK(esp_wifi_set_mode(WIFI_MODE_STA));
    ESP_ERROR_CHECK(esp_wifi_set_config(WIFI_IF_STA, &wc));
    ESP_ERROR_CHECK(esp_wifi_start());
    esp_wifi_set_ps(WIFI_PS_NONE);                        /* answer at once, not after a doze */
}

/* -- start ----------------------------------------------------------------------- */

void app_main(void) {
    static SwitchConfig cfg;
    cfg.host = CONFIG_UMM_ROUTER_HOST;
    cfg.port = CONFIG_UMM_ROUTER_PORT;
    cfg.name = CONFIG_UMM_AGENT_NAME;
    cfg.mtype = CONFIG_UMM_MTYPE;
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

    if (strlen(CONFIG_UMM_WIFI_SSID) == 0) {
        printf("[UMM] No Wi-Fi network set: give it with idf.py menuconfig (UMM Switch)\n");
        for (;;) vTaskDelay(pdMS_TO_TICKS(10000));
    }
    wifi_start();
    xEventGroupWaitBits(wifi_events, GOT_IP, pdFALSE, pdTRUE, portMAX_DELAY);
    switch_run(&cfg);                                     /* never returns */
}
