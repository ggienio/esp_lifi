import argparse
import os
import subprocess
import threading
import time
import wave
from types import SimpleNamespace

import serial

DEFAULT_BAUD_RATE = 4000
PACKET_SIZE = 64
SERIAL_TIMEOUT_S = 3
PREBUFFER_MS = 50
AMR_SAMPLE_RATE = 8000
AMR_CHANNELS = 1
AMR_SAMPWIDTH = 2
FFMPEG_AMR_CMD = [
    "ffmpeg",
    "-v",
    "error",
    "-f",
    "amr",
    "-i",
    "pipe:0",
    "-f",
    "s16le",
    "-ar",
    str(AMR_SAMPLE_RATE),
    "-ac",
    str(AMR_CHANNELS),
    "pipe:1",
]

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


class AmrDecoder:
    """Streaming AMR-to-PCM decoder backed by an ffmpeg subprocess."""

    def __init__(self, player: AudioPlayer | None = None, collect: bool = False):
        self._player = player
        self._collect = collect
        self._pcm = bytearray()
        self._proc: subprocess.Popen | None = None
        self._thread: threading.Thread | None = None
        self._stdin_closed = False

    @property
    def pcm_bytes(self) -> bytes:
        return bytes(self._pcm)

    def start(self) -> None:
        self._proc = subprocess.Popen(
            FFMPEG_AMR_CMD,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            bufsize=0,
        )
        self._thread = threading.Thread(target=self._reader, daemon=True)
        self._thread.start()

    def write(self, data: bytes) -> None:
        if not data or self._stdin_closed or self._proc is None or self._proc.stdin is None:
            return
        try:
            self._proc.stdin.write(data)
        except OSError:
            self._stdin_closed = True

    def _reader(self) -> None:
        assert self._proc is not None and self._proc.stdout is not None
        while True:
            chunk = self._proc.stdout.read(4096)
            if not chunk:
                break
            if self._collect:
                self._pcm.extend(chunk)
            if self._player is not None:
                self._player.write(chunk)

    def close(self) -> None:
        if self._proc is None:
            return
        if not self._stdin_closed and self._proc.stdin is not None:
            self._stdin_closed = True
            try:
                self._proc.stdin.close()
            except OSError:
                pass
        if self._thread is not None:
            self._thread.join()
            self._thread = None
        if self._proc.stdout is not None:
            try:
                self._proc.stdout.close()
            except OSError:
                pass
        self._proc.wait()
        self._proc = None

    def __enter__(self) -> "AmrDecoder":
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
    seq_stats: dict | None = None,
) -> None:
    expected_len = len(padded_tx)
    dest = f" -> {out_path}" if out_path else ""

    if seq_stats is not None:
        received_pkts = seq_stats["received_pkts"]
        expected_pkts = expected_len // PACKET_SIZE
        lost_pkts = max(0, expected_pkts - received_pkts)
        per = lost_pkts / expected_pkts if expected_pkts else 1.0
        bit_errors = seq_stats["bit_errors"]
        total_bits = seq_stats["total_bits"]
        ber = bit_errors / total_bits if total_bits else 1.0
        rx_bytes = received_pkts * PACKET_SIZE
        rx_rate = (rx_bytes / elapsed) if elapsed > 0 else 0.0

        print(f"Received {received_pkts} / {expected_pkts} packets (lost {lost_pkts} | PER: {per * 100:.4f}%){dest}")
        print(f"Reception Time: {elapsed:.3f}s ({rx_rate:.1f} B/s | {rx_rate * 8:.1f} bps)")
        print(f"True Payload Bit Errors: {bit_errors} / {total_bits} | BER: {ber * 100:.6f}%")
        print(f"Excel copyable:\t{rx_rate:.1f}\t{elapsed:.3f}\t{rx_bytes}\t{ber:.6f}\t{per:.6f}")
        return

    rx_rate = (len(rx_data) / elapsed) if elapsed > 0 else 0.0

    n = min(expected_len, len(rx_data))
    bit_errors = sum((a ^ b).bit_count() for a, b in zip(padded_tx[:n], rx_data[:n]))
    total_bits = n * 8
    ber = bit_errors / total_bits if total_bits else 1.0

    print(f"Received {len(rx_data)} / {expected_len} bytes{dest}")
    print(f"Reception Time: {elapsed:.3f}s ({rx_rate:.1f} B/s | {rx_rate * 8:.1f} bps)")
    print(f"Bit Errors: {bit_errors} / {total_bits} | BER: {ber * 100:.6f}%")
    print(f"Excel copyable:\t{rx_rate:.1f}\t{elapsed:.3f}\t{len(rx_data)}\t{ber:.6f}")


def receive_stream(
    port: str,
    baud_rate: int,
    expected_len: int,
    player: AudioPlayer | None = None,
    decoder: AmrDecoder | None = None,
    orig_len: int | None = None,
) -> tuple[bytearray, float]:
    ser = serial.Serial(port, baud_rate, timeout=SERIAL_TIMEOUT_S)
    ser.reset_input_buffer()
    print(f"Listening on {port} at {baud_rate} baud (waiting for data)...")

    rx_data = bytearray()
    t_start = None
    t_end = None
    last_log = 0.0
    payload_limit = orig_len if orig_len is not None else expected_len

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
                prev_len = len(rx_data)
                rx_data.extend(chunk)
                if player is not None:
                    player.write(chunk)
                if decoder is not None and prev_len < payload_limit:
                    decoder.write(chunk[: payload_limit - prev_len])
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


def receive_stream_seq(
    port: str,
    baud_rate: int,
    padded_tx: bytes,
    pad_byte: bytes,
    player: AudioPlayer | None = None,
    decoder: AmrDecoder | None = None,
    orig_len: int | None = None,
) -> tuple[bytearray, float, dict]:
    ser = serial.Serial(port, baud_rate, timeout=SERIAL_TIMEOUT_S)
    ser.reset_input_buffer()
    print(f"Listening on {port} at {baud_rate} baud (--seq mode, waiting for data)...")

    frame_size = PACKET_SIZE + 1
    expected_len = len(padded_tx)
    payload_limit = orig_len if orig_len is not None else expected_len
    raw_buf = bytearray()
    rx_data = bytearray()
    expected_seq = 0
    pkt_idx = 0
    received_pkts = 0
    bit_errors = 0
    total_bits = 0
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
                raw_buf.extend(chunk)

                while len(raw_buf) >= frame_size:
                    frame = bytes(raw_buf[:frame_size])
                    del raw_buf[:frame_size]
                    seq = frame[0]
                    payload = frame[1:]

                    delta = (seq - expected_seq) & 0xFF
                    if delta >= 128:
                        continue  # Skip out-of-order or duplicate frame

                    if delta > 0:
                        gap = pad_byte * (delta * PACKET_SIZE)
                        rx_data.extend(gap)
                        if player is not None:
                            player.write(gap)
                        pkt_idx += delta

                    slot_start = pkt_idx * PACKET_SIZE
                    slot_end = slot_start + PACKET_SIZE
                    if slot_end <= expected_len:
                        bit_errors += sum(
                            (a ^ b).bit_count()
                            for a, b in zip(padded_tx[slot_start:slot_end], payload)
                        )
                        total_bits += PACKET_SIZE * 8

                    received_pkts += 1
                    rx_data.extend(payload)
                    if player is not None:
                        player.write(payload)
                    if decoder is not None and slot_start < payload_limit:
                        decoder.write(payload[: payload_limit - slot_start])

                    pkt_idx += 1
                    expected_seq = (seq + 1) & 0xFF

                if now - last_log >= 1.0:
                    print(f"RX: {received_pkts}/{expected_len // PACKET_SIZE} pkts ({now - t_start:.1f}s)")
                    last_log = now
            elif t_start is not None:
                print("Reception idle timeout reached; closing port.")
                break
    finally:
        ser.close()

    elapsed = (t_end - t_start) if (t_start is not None and t_end is not None) else 0.0
    stats = {
        "received_pkts": received_pkts,
        "bit_errors": bit_errors,
        "total_bits": total_bits,
    }
    return rx_data, elapsed, stats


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
    parser.add_argument(
        "--seq",
        action="store_true",
        help="Expect 65-byte [seq][64B payload] frames (matches PC_SEND_SEQ true)",
    )
    parser.add_argument(
        "--decode",
        choices=["amr"],
        default=None,
        help="Decode compressed stream (amr: pipe raw AMR bytes through ffmpeg to 8 kHz 16-bit mono PCM)",
    )
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    amr_mode = args.decode == "amr"
    audio_mode = (args.audio or args.play) and not amr_mode

    tx_data, pad_byte, wav_params = load_reference(args.ref_path, audio_mode)
    orig_len = len(tx_data)
    padded_tx = pad_to_packet(tx_data, pad_byte)

    if amr_mode:
        print(f"AMR decode mode: {orig_len} reference bytes -> {AMR_CHANNELS}ch, {AMR_SAMPWIDTH * 8}-bit, {AMR_SAMPLE_RATE} Hz PCM")
    elif audio_mode and wav_params is not None:
        print(
            f"Audio mode: {wav_params.nchannels}ch, {wav_params.sampwidth * 8}-bit, "
            f"{wav_params.framerate} Hz ({orig_len} sample bytes)"
        )

    out_path = None
    if args.save:
        stem, ext = os.path.splitext(args.ref_path)
        out_ext = ".wav" if amr_mode else ext
        out_path = f"{stem}{args.suffix}{out_ext}"

    seq_stats = None
    decoded_pcm = b""
    if amr_mode:
        if args.play:
            with AudioPlayer(AMR_SAMPLE_RATE, AMR_CHANNELS, AMR_SAMPWIDTH) as player:
                with AmrDecoder(player=player, collect=args.save) as decoder:
                    if args.seq:
                        rx_data, elapsed, seq_stats = receive_stream_seq(
                            args.port, args.baud, padded_tx, pad_byte, decoder=decoder, orig_len=orig_len
                        )
                    else:
                        rx_data, elapsed = receive_stream(
                            args.port, args.baud, len(padded_tx), decoder=decoder, orig_len=orig_len
                        )
                decoded_pcm = decoder.pcm_bytes
                player.drain()
        else:
            with AmrDecoder(collect=args.save) as decoder:
                if args.seq:
                    rx_data, elapsed, seq_stats = receive_stream_seq(
                        args.port, args.baud, padded_tx, pad_byte, decoder=decoder, orig_len=orig_len
                    )
                else:
                    rx_data, elapsed = receive_stream(
                        args.port, args.baud, len(padded_tx), decoder=decoder, orig_len=orig_len
                    )
            decoded_pcm = decoder.pcm_bytes
    elif args.play:
        with AudioPlayer(wav_params.framerate, wav_params.nchannels, wav_params.sampwidth) as player:
            if args.seq:
                rx_data, elapsed, seq_stats = receive_stream_seq(
                    args.port, args.baud, padded_tx, pad_byte, player=player
                )
            else:
                rx_data, elapsed = receive_stream(args.port, args.baud, len(padded_tx), player=player)
            player.drain()
    elif args.seq:
        rx_data, elapsed, seq_stats = receive_stream_seq(args.port, args.baud, padded_tx, pad_byte)
    else:
        rx_data, elapsed = receive_stream(args.port, args.baud, len(padded_tx))

    if out_path is not None:
        if amr_mode:
            amr_wav_params = SimpleNamespace(
                nchannels=AMR_CHANNELS,
                sampwidth=AMR_SAMPWIDTH,
                framerate=AMR_SAMPLE_RATE,
            )
            save_output(out_path, decoded_pcm, amr_wav_params)
        else:
            save_output(out_path, bytes(rx_data[:orig_len]), wav_params)

    print_benchmarks(rx_data, padded_tx, elapsed, out_path=out_path, seq_stats=seq_stats)


if __name__ == "__main__":
    main()
