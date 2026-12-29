import argparse
import time
import wave

import serial

DEFAULT_BAUD_RATE = 4000
DEFAULT_BYTES_PER_SEC = 500.0
PACKET_SIZE = 64
RESET_DELAY_S = 1.5
DRAIN_DELAY_S = 20.0


def load_payload(file_path: str, audio_mode: bool) -> tuple[bytes, bytes]:
    """Load file bytes (or raw WAV samples when audio_mode is enabled) and silence pad byte."""
    if not audio_mode:
        with open(file_path, "rb") as f:
            return f.read(), b"\x00"

    with wave.open(file_path, "rb") as wf:
        params = wf.getparams()
        samples = wf.readframes(params.nframes)

    native_rate = params.framerate * params.sampwidth * params.nchannels
    print(
        f"Audio mode: {params.nchannels}ch, {params.sampwidth * 8}-bit, "
        f"{params.framerate} Hz ({params.nframes} frames, {len(samples)} sample bytes, "
        f"native rate {native_rate} B/s)"
    )
    # 8-bit PCM WAV samples are unsigned (silence = 0x80); 16/32-bit are signed (silence = 0x00)
    pad_byte = b"\x80" if params.sampwidth == 1 else b"\x00"
    return samples, pad_byte


def pad_to_packet(data: bytes, pad_byte: bytes, packet_size: int = PACKET_SIZE) -> bytes:
    """Pad data to a multiple of packet_size so the final packet flushes cleanly."""
    rem = len(data) % packet_size
    if rem:
        return data + pad_byte * (packet_size - rem)
    return data


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Transmit binary data (or raw WAV audio samples) over serial at a paced byte rate."
    )
    parser.add_argument("port", help="Serial COM port (e.g. COM3)")
    parser.add_argument("file_path", help="Path to file to transmit")
    parser.add_argument(
        "bytes_per_sec",
        nargs="?",
        type=float,
        default=DEFAULT_BYTES_PER_SEC,
        help=f"Transmit pacing rate in bytes/sec (default: {int(DEFAULT_BYTES_PER_SEC)})",
    )
    parser.add_argument(
        "-b",
        "--baud",
        type=int,
        default=DEFAULT_BAUD_RATE,
        help=f"Serial baud rate (default: {DEFAULT_BAUD_RATE})",
    )
    parser.add_argument(
        "-a",
        "--audio",
        action="store_true",
        help="Strip WAV header/metadata and transmit raw audio samples only",
    )
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    raw_data, pad_byte = load_payload(args.file_path, args.audio)
    data = pad_to_packet(raw_data, pad_byte)
    rate = args.bytes_per_sec
    total = len(data)

    print(f"Opening {args.port} at {args.baud} baud (waiting for ESP32 reset)...")
    ser = serial.Serial(args.port, args.baud)
    try:
        time.sleep(RESET_DELAY_S)  # Allow ESP32 auto-reset to finish

        print(f"Sending {total} bytes ({total // PACKET_SIZE} packets) at {rate:.0f} B/s...")
        t0 = time.perf_counter()
        last_log = t0

        for i in range(0, total, PACKET_SIZE):
            ser.write(data[i : i + PACKET_SIZE])
            now = time.perf_counter()
            if now - last_log >= 1.0:
                sent = i + PACKET_SIZE
                print(f"TX: {sent}/{total} bytes ({100 * sent / total:.0f}%)")
                last_log = now
                now = time.perf_counter()
            sleep_dt = ((i + PACKET_SIZE) / rate) - (now - t0)
            if sleep_dt > 0:
                time.sleep(sleep_dt)

        print(f"TX finished in {time.perf_counter() - t0:.3f}s. Flushing and draining...")
        ser.flush()
        time.sleep(DRAIN_DELAY_S)  # Wait for TX ESP32 Serial1 buffer to finish draining
    finally:
        ser.dtr = False  # Prevent DTR/RTS reset pulse when closing COM port
        ser.rts = False
        ser.close()

    print("Done.")


if __name__ == "__main__":
    main()
