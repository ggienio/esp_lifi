import sys
import wave
from math import gcd
import numpy as np
import soundfile as sf
from scipy.signal import butter, resample_poly, sosfiltfilt

TARGET_SR = 8000

def convert_speech_to_u8(in_path: str, out_path: str, use_dither: bool = True) -> None:
    # 1. Load as float64, downmix to mono, remove DC offset
    data, sr = sf.read(in_path, dtype="float64", always_2d=True)
    x = data.mean(axis=1)
    x -= np.mean(x)

    if len(x) == 0:
        raise ValueError("Input audio is empty.")

    # 2. Anti-aliased resample to 8000 Hz
    if sr != TARGET_SR:
        g = gcd(sr, TARGET_SR)
        x = resample_poly(x, TARGET_SR // g, sr // g)

    # 3. Speech bandpass (150–3600 Hz): cuts headroom-wasting rumble & edge energy
    if len(x) > 30:
        sos = butter(4, [150, 3600], btype="bandpass", fs=TARGET_SR, output="sos")
        x = sosfiltfilt(sos, x)

    peak = np.max(np.abs(x))
    if peak == 0:
        u8 = np.full(len(x), 128, dtype=np.uint8)
    else:
        x /= peak

        # 4. Gentle 20 ms RMS compressor (lifts quiet consonants relative to vowels)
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

        # 5. Normalize to 99.8th percentile so isolated spikes don't starve loudness,
        #    then softly limit only peaks above 0.80 (capped cleanly below 0.98)
        ref = np.percentile(np.abs(x), 99.8)
        if ref > 0:
            x *= 0.90 / ref
        knee, span = 0.80, 0.18
        over = np.abs(x) > knee
        x[over] = np.sign(x[over]) * (
            knee + span * np.tanh((np.abs(x[over]) - knee) / span)
        )

        # 6. Quantize to unsigned 8-bit around 128 (0x80 silence) with optional TPDF dither
        scaled = x * 127.0 + 128.0
        if use_dither:
            rng = np.random.default_rng(0)  # deterministic for BER reference files
            scaled += rng.uniform(-0.5, 0.5, len(x)) + rng.uniform(-0.5, 0.5, len(x))

        u8 = np.clip(np.rint(scaled), 0, 255).astype(np.uint8)

    # 7. Write canonical 44-byte mono 8-bit unsigned PCM WAV
    with wave.open(out_path, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(1)
        wf.setframerate(TARGET_SR)
        wf.writeframes(u8.tobytes())

    print(f"Saved '{out_path}' (8000 Hz, 8-bit mono, {len(u8)} bytes, {len(u8)/TARGET_SR:.2f}s)")

if __name__ == "__main__":
    if len(sys.argv) < 3:
        print("Usage: python convert_speech.py <input_audio> <output_8bit_8khz.wav> [--no-dither]")
        sys.exit(1)
    convert_speech_to_u8(sys.argv[1], sys.argv[2], use_dither="--no-dither" not in sys.argv[3:])