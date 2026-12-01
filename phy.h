#pragma once
#include <Arduino.h>
#include "config.h"

inline void phy_init() {
    Serial1.setRxBufferSize(2048);
    Serial1.setTxBufferSize(2048);
    Serial1.begin(OPTICAL_BAUD_RATE, SERIAL_8N1, OPTICAL_RX_PIN, OPTICAL_TX_PIN);
}

inline void phy_write(const uint8_t* data, size_t len) {
    Serial1.write(data, len);
}

inline bool phy_read_byte(uint8_t* out) {
    if (Serial1.available() > 0) {
        *out = Serial1.read();
        return true;
    }
    return false;
}