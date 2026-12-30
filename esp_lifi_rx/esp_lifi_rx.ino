#include <Arduino.h>
#include "../config.h"
#include "../protocol.h"
#include "../phy.h"

struct RxItem {
    uint8_t seq;
    uint8_t payload[PAYLOAD_SIZE];
};

QueueHandle_t rx_queue;

// Core 0: Optical framing
void rx_task(void* arg) {
    Packet pkt;
    uint8_t* body = ((uint8_t*)&pkt) + 2;
    const size_t body_len = sizeof(Packet) - 2;

    uint8_t prev = 0, curr = 0;
    size_t idx = 0;
    bool synced = false;

    while (true) {
        if (!phy_read_byte(&curr)) {
            vTaskDelay(1);
            continue;
        }

        if (!synced) {
            if (prev == 0xAA && curr == 0x55) {
                synced = true;
                idx = 0;
            }
            prev = curr;
            continue;
        }

        body[idx++] = curr;
        if (idx < body_len) continue;

        synced = false;
        prev = 0;

        if (calc_crc(pkt) == pkt.crc && pkt.type == PKT_DATA) {
            RxItem item;
            item.seq = pkt.seq;
            memcpy(item.payload, pkt.payload, PAYLOAD_SIZE);
            xQueueSend(rx_queue, &item, 0);
        }
    }
}

// Core 1: PC / DAC output interface
void out_task(void* arg) {
    RxItem item;
#if OUTPUT_SAMPLE_RATE != 0
    const uint32_t us_per_sample = 1000000UL / OUTPUT_SAMPLE_RATE;
    uint32_t next_sample_time = 0;
#endif

    while (true) {
        if (xQueueReceive(rx_queue, &item, portMAX_DELAY) != pdTRUE) continue;

        #if PC_SEND_SEQ
            Serial.write(item.seq);
        #endif

        #if OUTPUT_SAMPLE_RATE == 0
            Serial.write(item.payload, PAYLOAD_SIZE);
        #else
            uint32_t now = micros();
            if (next_sample_time == 0 || (int32_t)(now - next_sample_time) > 10000) {
                next_sample_time = now;
            }
            for (size_t i = 0; i < PAYLOAD_SIZE; i++) {
                while ((int32_t)(micros() - next_sample_time) < 0) {}
                Serial.write(item.payload[i]); // Replace with dacWrite(DAC_PIN, item.payload[i]) later
                next_sample_time += us_per_sample;
            }
        #endif
    }
}

void setup() {
    Serial.setTxBufferSize(4096);
    Serial.begin(PC_BAUD_RATE);
    phy_init();

    rx_queue = xQueueCreate(32, sizeof(RxItem)); // 32 * 65B buffer

    xTaskCreatePinnedToCore(rx_task,  "opt_rx", 4096, NULL, 2, NULL, 0);
    xTaskCreatePinnedToCore(out_task, "pc_out", 4096, NULL, 1, NULL, 1);
}

void loop() {
    vTaskDelete(NULL);
}