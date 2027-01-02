#pragma once
#include <stdint.h>

// Baud rates
#define PC_BAUD_RATE        115200 // On ESP32S3 connected through USB, this parameter is ignored
#define OPTICAL_BAUD_RATE   8000

// 0 = output bytes immediately as packets arrive (use for low-baud / file tests)
// 8000 = pace output at 8 kHz (use later for real-time audio / DAC)
#define OUTPUT_SAMPLE_RATE  8000

#define PC_SEND_SEQ         true  // true = send [seq][64B payload] frames to rx.py --seq
#define USE_COMPRESSION     true

#define OPTICAL_TX_PIN      4
#define OPTICAL_RX_PIN      5
#define ENABLE_RX_INVERSION true

#define PAYLOAD_SIZE        64
#define DUMMY_BYTE          0x55  // 01010101 square wave (50% duty cycle)