#include <Arduino.h>
#include "../config.h"
#include "../protocol.h"
#include "../phy.h"

Packet pkt = { {0xAA, 0x55}, PKT_DUMMY, 0, {0}, 0 };
uint8_t seq = 0;

void setup() {
    Serial.setRxBufferSize(4096);
    Serial.begin(PC_BAUD_RATE);
    phy_init();
}

void loop() {
    if (Serial.available() >= PAYLOAD_SIZE) {
        pkt.type = PKT_DATA;
        pkt.seq  = seq++;
        Serial.readBytes(pkt.payload, PAYLOAD_SIZE);
    } else {
        pkt.type = PKT_DUMMY;
        pkt.seq  = PKT_DUMMY;
        memset(pkt.payload, DUMMY_BYTE, PAYLOAD_SIZE);
    }

    pkt.crc = calc_crc(pkt);
    phy_write((uint8_t*)&pkt, sizeof(Packet));
}