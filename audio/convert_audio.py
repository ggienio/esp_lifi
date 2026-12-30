import argparse
import shutil
import subprocess
import tempfile
import wave
from math import gcd
from pathlib import Path

import numpy as np
import soundfile as sf
from scipy.signal import butter, resample_poly, sosfiltfilt

TARGET_SR = 8000
AMR_RATES = ("4.75k", "5.15k", "5.9k", "6.7k", "7.4k", "7.95k", "10.2k", "12.2k")
CODEC2_RATES = ("3200", "2400", "1600", "1400", "1300", "1200", "700C")


def load_mono_8k(in_path: str, start: float = 0.0, end: float | None = None) -> np.ndarray:
    """Load (and optionally trim) audio as float64 mono at 8 kHz with DC offset removed."""
    if start < 0 or (end is not None and end < 0):
        raise ValueError("--start and --end must be non-negative.")
    if end is not None and end <= start:
        raise ValueError(f"--end ({end}s) must be greater than --start ({start}s).")

    info = sf.info(in_path)
    start_frame = int(round(start * info.samplerate))
    stop_frame = None if end is None else int(round(end * info.samplerate))

    if start_frame >= info.frames:
        raise ValueError(
            f"--start ({start}s) is past end of file ({info.frames / info.samplerate:.2f}s)."
        )

    data, sr = sf.read(
        in_path,
        start=start_frame,
        stop=stop_frame,
        dtype="float64",
        always_2d=True,
    )
    x = data.mean(axis=1)
    if len(x) == 0:
        raise ValueError("Selected audio range is empty.")
    x -= np.mean(x)

    if sr != TARGET_SR:
        g = gcd(sr, TARGET_SR)
        x = resample_poly(x, TARGET_SR // g, sr // g)
    return x


def to_pcm16_bytes(x: np.ndarray) -> bytes:
    """Peak-normalize and convert float64 audio to signed 16-bit LE PCM."""
    peak = np.max(np.abs(x))
    if peak > 0:
        x = x * (0.95 / peak)
    return np.clip(np.rint(x * 32767.0), -32768, 32767).astype("<i2").tobytes()


def run_cmd(cmd: list[str], stdin_bytes: bytes | None = None) -> None:
    res = subprocess.run(cmd, input=stdin_bytes, capture_output=True)
    if res.returncode != 0:
        err = res.stderr.decode(errors="replace").strip()
        raise RuntimeError(f"Command failed ({' '.join(cmd)}):\n{err}")


def ffmpeg_has_encoder(name: str) -> bool:
    if not shutil.which("ffmpeg"):
        return False
    res = subprocess.run(["ffmpeg", "-hide_banner", "-encoders"], capture_output=True, text=True)
    return f" {name} " in res.stdout


def convert_u8(x: np.ndarray, out_path: str, use_dither: bool = True) -> None:
    # Speech bandpass (150–3600 Hz): cuts headroom-wasting rumble & edge energy
    if len(x) > 30:
        sos = butter(4, [150, 3600], btype="bandpass", fs=TARGET_SR, output="sos")
        x = sosfiltfilt(sos, x)

    peak = np.max(np.abs(x))
    if peak == 0:
        u8 = np.full(len(x), 128, dtype=np.uint8)
    else:
        x /= peak

        # Gentle 20 ms RMS compressor (lifts quiet consonants relative to vowels)
        win = max(1, min(len(x), int(0.020 * TARGET_SR)))
        env = np.sqrt(np.convolve(x * x, np.ones(win) / win, mode="same") + 1e-12)
        env_db = 20.0 * np.log10(env)
        thresh_db, ratio = -18.0, 3.0
        gain_db = np.where(
            env_db > thresh_db,
            (1.0 / ratio - 1.0) * (env_db - thresh_db),
            0.0,
        )
        x *= 10.0 ** (gain_db / 20.0)

        # Normalize to 99.8th percentile, then soft-limit peaks above 0.80
        ref = np.percentile(np.abs(x), 99.8)
        if ref > 0:
            x *= 0.90 / ref
        knee, span = 0.80, 0.18
        over = np.abs(x) > knee
        x[over] = np.sign(x[over]) * (
            knee + span * np.tanh((np.abs(x[over]) - knee) / span)
        )

        # Quantize to unsigned 8-bit around 128 (0x80 silence) with optional TPDF dither
        scaled = x * 127.0 + 128.0
        if use_dither:
            rng = np.random.default_rng(0)  # deterministic for BER reference files
            scaled += rng.uniform(-0.5, 0.5, len(x)) + rng.uniform(-0.5, 0.5, len(x))

        u8 = np.clip(np.rint(scaled), 0, 255).astype(np.uint8)

    with wave.open(out_path, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(1)
        wf.setframerate(TARGET_SR)
        wf.writeframes(u8.tobytes())


def convert_amr_nb(x: np.ndarray, out_path: str, bitrate: str) -> None:
    if bitrate not in AMR_RATES:
        raise ValueError(f"Invalid AMR-NB bitrate '{bitrate}'. Options: {', '.join(AMR_RATES)}")
    if not shutil.which("ffmpeg"):
        raise RuntimeError("ffmpeg not found on PATH.")
    run_cmd([
        "ffmpeg", "-y", "-v", "error",
        "-f", "s16le", "-ar", str(TARGET_SR), "-ac", "1", "-i", "pipe:0",
        "-c:a", "libopencore_amrnb", "-b:a", bitrate, "-f", "amr",
        out_path,
    ], stdin_bytes=to_pcm16_bytes(x))


def convert_codec2(x: np.ndarray, out_path: str, bitrate: str) -> None:
    if bitrate not in CODEC2_RATES:
        raise ValueError(f"Invalid Codec2 speed '{bitrate}'. Options: {', '.join(CODEC2_RATES)}")
    pcm16 = to_pcm16_bytes(x)
    if ffmpeg_has_encoder("libcodec2"):
        run_cmd([
            "ffmpeg", "-y", "-v", "error",
            "-f", "s16le", "-ar", str(TARGET_SR), "-ac", "1", "-i", "pipe:0",
            "-c:a", "libcodec2", "-mode", bitrate, "-f", "codec2",
            out_path,
        ], stdin_bytes=pcm16)
    elif shutil.which("c2enc"):
        with tempfile.TemporaryDirectory() as tmp:
            raw_in = Path(tmp) / "in.raw"
            raw_in.write_bytes(pcm16)
            run_cmd(["c2enc", bitrate, str(raw_in), out_path])
    else:
        raise RuntimeError("Codec2 needs either ffmpeg with libcodec2 or c2enc on PATH.")


def main() -> None:
    parser = argparse.ArgumentParser(description="Convert (and optionally trim) audio to 8-bit 8 kHz PCM, AMR-NB, or Codec2.")
    parser.add_argument("input", help="Input audio file")
    parser.add_argument("output", help="Output file")
    parser.add_argument("-m", "--mode", choices=("u8", "amr-nb", "codec2"), default="u8")
    parser.add_argument("-b", "--bitrate", help="AMR-NB rate (default: 4.75k) or Codec2 speed (default: 3200)")
    parser.add_argument("--start", type=float, default=0.0, help="Start time in seconds (default: 0)")
    parser.add_argument("--end", type=float, default=None, help="End time in seconds (default: end of file)")
    parser.add_argument("--no-dither", action="store_true", help="Disable TPDF dither (u8 mode only)")
    args = parser.parse_args()

    x = load_mono_8k(args.input, start=args.start, end=args.end)
    if args.mode == "u8":
        convert_u8(x, args.output, use_dither=not args.no_dither)
        label = "8000 Hz, 8-bit mono PCM"
    elif args.mode == "amr-nb":
        rate = args.bitrate or "4.75k"
        convert_amr_nb(x, args.output, rate)
        label = f"AMR-NB {rate}"
    else:
        rate = args.bitrate or "3200"
        convert_codec2(x, args.output, rate)
        label = f"Codec2 {rate} bps"

    size = Path(args.output).stat().st_size
    print(f"Saved '{args.output}' ({label}, {size} bytes, {len(x) / TARGET_SR:.2f}s)")


if __name__ == "__main__":
    main()