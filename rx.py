import argparse, os, time, serial

DEFAULT_BAUD_RATE = 4000

parser = argparse.ArgumentParser(description="Receive binary data over serial and compute BER.")
parser.add_argument("port", help="Serial COM port (e.g. COM4)")
parser.add_argument("ref_path", help="Path to original transmitted file for BER comparison")
parser.add_argument("-s", "--suffix", default="_rx", help="Suffix appended to input filename stem for output (default: _rx)")
parser.add_argument("-b", "--baud", type=int, default=DEFAULT_BAUD_RATE, help=f"Serial baud rate (default: {DEFAULT_BAUD_RATE})")
args = parser.parse_args()

port, ref_path, baud_rate = args.port, args.ref_path, args.baud
stem, ext = os.path.splitext(ref_path)
out_path = f"{stem}{args.suffix}{ext}"

tx_data = open(ref_path, "rb").read()
orig_len = len(tx_data)
rem = orig_len % 64
padded_tx = tx_data + (b"\x00" * (64 - rem) if rem else b"")
expected_len = len(padded_tx)

ser = serial.Serial(port, baud_rate, timeout=3)
ser.reset_input_buffer()
print(f"Listening on {port} at {baud_rate} baud (waiting for data)...")

rx_data = bytearray()
t_start = None
t_end = None
last_log = 0.0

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
        if now - last_log >= 1.0:
            print(f"RX: {len(rx_data)}/{expected_len} bytes ({now - t_start:.1f}s)")
            last_log = now
    elif rx_data:
        print("Reception idle timeout reached; closing port.")
        break  # Stop after 1.5s of idle following data

ser.close()

open(out_path, "wb").write(rx_data[:orig_len])

elapsed = (t_end - t_start) if (t_start is not None and t_end is not None) else 0.0
rx_rate = (len(rx_data) / elapsed) if elapsed > 0 else 0.0

n = min(expected_len, len(rx_data))
bit_errors = sum((a ^ b).bit_count() for a, b in zip(padded_tx[:n], rx_data[:n]))
total_bits = n * 8
ber = bit_errors / total_bits if total_bits else 1.0

print(f"Received {len(rx_data)} / {expected_len} bytes -> {out_path}")
print(f"Reception Time: {elapsed:.3f}s ({rx_rate:.1f} B/s | {rx_rate * 8:.1f} bps)")
print(f"Bit Errors: {bit_errors} / {total_bits} | BER: {ber * 100:.6f}%")
print(f"Excel copyable:\t{rx_rate:.1f}\t{elapsed:.3f}\t{len(rx_data)}\t{ber:.6f}")