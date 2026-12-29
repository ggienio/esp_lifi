import argparse
import os
import threading
import time
import wave

import serial

DEFAULT_BAUD_RATE = 4000
PACKET_SIZE = 64
SERIAL_TIMEOUT_S = 3
PREBUFFER_MS = 50

SAMPLE_FORMATS = {
    1: ("uint8", 0x80),
    2: ("int16", 0x00),
    4: ("int32", 0x00),
}


class AudioPlayer:
    """Non-blocking real-time PCM audio player backed by sounddevice.RawOutputStream."""

    def __init__(self, samplerate: int, channels: int, sampwidth: int, prebuffer_ms: int = PREBUFFER_MS):
        if sampwidth not in SAMPLE_FORMATS:
            raise ValueError(f"Unsupported sample width: {sampwidth} bytes (expected 1, 2, or 4)")

        self._dtype, silence_val = SAMPLE_FORMATS[sampwidth]
        self._silence_byte = bytes([silence_val])
        self._samplerate = samplerate
        self._channels = channels
        self._frame_size = channels * sampwidth
        self._bytes_per_sec = samplerate * self._frame_size
        self._prebuffer_bytes = int(self._bytes_per_sec * prebuffer_ms / 1000)

        self._buf = bytearray()
        self._lock = threading.Lock()
        self._started = False
        self._stream = None

    def start(self) -> None:
        import sounddevice as sd

        self._stream = sd.RawOutputStream(
            samplerate=self._samplerate,
            channels=self._channels,
            dtype=self._dtype,
            callback=self._callback,
        )
        self._stream.start()

    def write(self, data: bytes) -> None:
        with self._lock:
            self._buf.extend(data)

    def _callback(self, outdata, frames: int, time_info, status) -> None:
        nbytes = len(outdata)
        with self._lock:
            if not self._started:
                if len(self._buf) < self._prebuffer_bytes:
                    outdata[:] = self._silence_byte * nbytes
                    return
                self._started = True

            avail = (len(self._buf) // self._frame_size) * self._frame_size
            take = min(avail, nbytes)
            if take:
                outdata[:take] = self._buf[:take]
                del self._buf[:take]
            if take < nbytes:
                outdata[take:] = self._silence_byte * (nbytes - take)

    def drain(self) -> None:
        """Flush any buffered audio (including short clips below prebuffer threshold)."""
        if self._stream is None:
            return
        with self._lock:
            self._started = True
            remaining = len(self._buf)
        deadline = time.perf_counter() + (remaining / self._bytes_per_sec) + 1.0
        while time.perf_counter() < deadline:
            with self._lock:
                if len(self._buf) < self._frame_size:
                    break
            time.sleep(0.02)
        time.sleep(0.05)  # Allow final hardware buffer to finish playing

    def close(self) -> None:
        if self._stream is not None:
            self._stream.stop()
            self._stream.close()
            self._stream = None

    def __enter__(self) -> "AudioPlayer":
        self.start()
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()


def load_reference(ref_path: str, audio_mode: bool) -> tuple[bytes, bytes, wave._wave_params | None]:
    """Load reference bytes (or raw WAV samples when audio_mode is enabled) for BER and WAV saving."""
    if not audio_mode:
        with open(ref_path, "rb") as f:
            return f.read(), b"\x00", None

    with wave.open(ref_path, "rb") as wf:
        params = wf.getparams()
        samples = wf.readframes(params.nframes)

    pad_byte = b"\x80" if params.sampwidth == 1 else b"\x00"
    return samples, pad_byte, params


def pad_to_packet(data: bytes, pad_byte: bytes, packet_size: int = PACKET_SIZE) -> bytes:
    rem = len(data) % packet_size
    if rem:
        return data + pad_byte * (packet_size - rem)
    return data


def save_output(out_path: str, data: bytes, wav_params: wave._wave_params | None) -> None:
    if wav_params is not None:
        with wave.open(out_path, "wb") as wf:
            wf.setnchannels(wav_params.nchannels)
            wf.setsampwidth(wav_params.sampwidth)
            wf.setframerate(wav_params.framerate)
            wf.writeframes(data)
    else:
        with open(out_path, "wb") as f:
            f.write(data)


def print_benchmarks(
    rx_data: bytearray,
    padded_tx: bytes,
    elapsed: float,
    out_path: str | None = None,
) -> None:
    expected_len = len(padded_tx)
    rx_rate = (len(rx_data) / elapsed) if elapsed > 0 else 0.0

    n = min(expected_len, len(rx_data))
    bit_errors = sum((a ^ b).bit_count() for a, b in zip(padded_tx[:n], rx_data[:n]))
    total_bits = n * 8
    ber = bit_errors / total_bits if total_bits else 1.0

    dest = f" -> {out_path}" if out_path else ""
    print(f"Received {len(rx_data)} / {expected_len} bytes{dest}")
    print(f"Reception Time: {elapsed:.3f}s ({rx_rate:.1f} B/s | {rx_rate * 8:.1f} bps)")
    print(f"Bit Errors: {bit_errors} / {total_bits} | BER: {ber * 100:.6f}%")
    print(f"Excel copyable:\t{rx_rate:.1f}\t{elapsed:.3f}\t{len(rx_data)}\t{ber:.6f}")


def receive_stream(
    port: str,
    baud_rate: int,
    expected_len: int,
    player: AudioPlayer | None = None,
) -> tuple[bytearray, float]:
    ser = serial.Serial(port, baud_rate, timeout=SERIAL_TIMEOUT_S)
    ser.reset_input_buffer()
    print(f"Listening on {port} at {baud_rate} baud (waiting for data)...")

    rx_data = bytearray()
    t_start = None
    t_end = None
    last_log = 0.0

    try:
        while True:
            chunk = ser.read(ser.in_waiting or 1)
            if chunk:
                now = time.perf_counter()
                if t_start is None:
                    t_start = now
                    last_log = now
                    print("Receiving data...")
                t_end = now
                rx_data.extend(chunk)
                if player is not None:
                    player.write(chunk)
                if now - last_log >= 1.0:
                    print(f"RX: {len(rx_data)}/{expected_len} bytes ({now - t_start:.1f}s)")
                    last_log = now
            elif rx_data:
                print("Reception idle timeout reached; closing port.")
                break  # Stop after SERIAL_TIMEOUT_S of idle following data
    finally:
        ser.close()

    elapsed = (t_end - t_start) if (t_start is not None and t_end is not None) else 0.0
    return rx_data, elapsed


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Receive binary data (or raw WAV audio samples) over serial and compute BER."
    )
    parser.add_argument("port", help="Serial COM port (e.g. COM4)")
    parser.add_argument("ref_path", help="Path to original transmitted file for BER comparison")
    parser.add_argument(
        "-s",
        "--suffix",
        default="_rx",
        help="Suffix appended to input filename stem for output (default: _rx)",
    )
    parser.add_argument(
        "-b",
        "--baud",
        type=int,
        default=DEFAULT_BAUD_RATE,
        help=f"Serial baud rate (default: {DEFAULT_BAUD_RATE})",
    )
    parser.add_argument(
        "--save",
        action="store_true",
        help="Save received data to <stem><suffix><ext>",
    )
    parser.add_argument(
        "--play",
        action="store_true",
        help="Play received audio samples in real time (implies --audio)",
    )
    parser.add_argument(
        "-a",
        "--audio",
        action="store_true",
        help="Treat stream as raw headerless WAV audio samples (for BER and WAV saving)",
    )
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    audio_mode = args.audio or args.play

    tx_data, pad_byte, wav_params = load_reference(args.ref_path, audio_mode)
    orig_len = len(tx_data)
    padded_tx = pad_to_packet(tx_data, pad_byte)

    if audio_mode and wav_params is not None:
        print(
            f"Audio mode: {wav_params.nchannels}ch, {wav_params.sampwidth * 8}-bit, "
            f"{wav_params.framerate} Hz ({orig_len} sample bytes)"
        )

    out_path = None
    if args.save:
        stem, ext = os.path.splitext(args.ref_path)
        out_path = f"{stem}{args.suffix}{ext}"

    if args.play:
        with AudioPlayer(wav_params.framerate, wav_params.nchannels, wav_params.sampwidth) as player:
            rx_data, elapsed = receive_stream(args.port, args.baud, len(padded_tx), player=player)
            player.drain()
    else:
        rx_data, elapsed = receive_stream(args.port, args.baud, len(padded_tx))

    if out_path is not None:
        save_output(out_path, bytes(rx_data[:orig_len]), wav_params)

    print_benchmarks(rx_data, padded_tx, elapsed, out_path=out_path)


if __name__ == "__main__":
    main()
