#pragma once
#include <stdint.h>
#include "esp_rom_crc.h"
#include "config.h"

enum PacketType : uint8_t {
    PKT_DATA  = 0xA5,
    PKT_DUMMY = 0x5A
};

struct __attribute__((packed)) Packet {
    uint8_t preamble[2];           // 0xAA, 0x55
    uint8_t type;                  // PacketType
    uint8_t seq;                   // Rolling sequence counter
    uint8_t payload[PAYLOAD_SIZE]; // Data chunk or DUMMY_BYTE
    uint16_t crc;                  // CRC-16 over type, seq, and payload
};

inline uint16_t calc_crc(const Packet& pkt) {
    return esp_rom_crc16_le(0, &pkt.type, 2 + PAYLOAD_SIZE);
}