import argparse, time, serial

DEFAULT_BAUD_RATE = 4000

parser = argparse.ArgumentParser(description="Transmit binary data over serial at a paced byte rate.")
parser.add_argument("port", help="Serial COM port (e.g. COM3)")
parser.add_argument("file_path", help="Path to file to transmit")
parser.add_argument("bytes_per_sec", nargs="?", type=float, default=500.0, help="Transmit pacing rate in bytes/sec (default: 500)")
parser.add_argument("-b", "--baud", type=int, default=DEFAULT_BAUD_RATE, help=f"Serial baud rate (default: {DEFAULT_BAUD_RATE})")
args = parser.parse_args()

port = args.port
data = open(args.file_path, "rb").read()
rate = args.bytes_per_sec
baud_rate = args.baud

# Pad to a multiple of 64 bytes so the final packet flushes cleanly
rem = len(data) % 64
if rem:
    data += b"\x00" * (64 - rem)

print(f"Opening {port} at {baud_rate} baud (waiting for ESP32 reset)...")
ser = serial.Serial(port, baud_rate)
time.sleep(1.5)  # Allow ESP32 auto-reset to finish

total = len(data)
print(f"Sending {total} bytes ({total // 64} packets) at {rate:.0f} B/s...")
t0 = time.perf_counter()
last_log = t0

for i in range(0, total, 64):
    ser.write(data[i : i + 64])
    now = time.perf_counter()
    if now - last_log >= 1.0:
        sent = i + 64
        print(f"TX: {sent}/{total} bytes ({100 * sent / total:.0f}%)")
        last_log = now
        now = time.perf_counter()
    sleep_dt = ((i + 64) / rate) - (now - t0)
    if sleep_dt > 0:
        time.sleep(sleep_dt)

print(f"TX finished in {time.perf_counter() - t0:.3f}s. Flushing and draining...")
ser.flush()
time.sleep(10)   # Wait for TX ESP32 Serial1 buffer to finish draining at 9600 baud
ser.dtr = False   # Prevent DTR/RTS reset pulse when closing COM port
ser.rts = False
ser.close()
print("Done.")