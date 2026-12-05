import serial
import time
import struct
import asyncio
import logging
import re
from lantern_common.mqtt import mqtt_publish
from lantern_common.config import load

log = logging.getLogger("radar")

RADAR_BUFFER_SIZE = 64
in_packet = bytearray(RADAR_BUFFER_SIZE)
idx = 0
ack = 1

_line_buf: str = ""    # persistent across poll calls — survives ON/Range split
_pending_on: bool = False  # ON received, waiting for the matching Range line

HEADER = bytes([0xF4, 0xF3, 0xF2, 0xF1])
FOOTER = bytes([0xF8, 0xF7, 0xF6, 0xF5])
HEADER_ALT = bytes([0xFD, 0xFC, 0xFB, 0xFA])
FOOTER_ALT = bytes([0x04, 0x03, 0x02, 0x01])
MAX_PACKET_SIZE = 128
serial_buffer = bytearray(MAX_PACKET_SIZE)
buffer_len = 0

def write_le16(val):
    return struct.pack('<H', val)

def write_bytes_le16(src):
    out = bytearray()
    for i in range(0, len(src), 2):
        be_val = (src[i] << 8) | src[i+1]
        out.extend(write_le16(be_val))
    return out

def read_le16(buffer, index):
    return buffer[index] | (buffer[index + 1] << 8)

def has_footer(buf):
    return buf[-4:] == FOOTER_ALT

def send_cmd(uart, cmd_wrd, cmd_val=None):
    packet = bytearray()
    packet += HEADER_ALT
    payload = bytearray()
    payload += write_le16((cmd_wrd[0] << 8) | cmd_wrd[1])

    if cmd_val:
        if len(cmd_val) == 2:
            payload += write_le16((cmd_val[0] << 8) | cmd_val[1])
        else:
            payload += write_bytes_le16(cmd_val)

    packet += write_le16(len(payload))
    packet += payload
    packet += FOOTER_ALT
    uart.write(packet)

def read_cmd(uart):
    global in_packet, idx
    in_packet = bytearray(RADAR_BUFFER_SIZE)
    idx = 0
    start = time.time()
    
    while time.time() - start < 0.1 and idx < RADAR_BUFFER_SIZE:
        if uart.in_waiting:
            b = uart.read(1)[0]
            if idx == 0 and b != 0xFD:
                continue
            in_packet[idx] = b
            idx += 1
            if idx >= 10 and has_footer(in_packet[:idx]):
                break


def feed_serial_buffer(uart):
    global buffer_len
    while uart.in_waiting and buffer_len < MAX_PACKET_SIZE:
        serial_buffer[buffer_len] = uart.read(1)[0]
        buffer_len += 1

def parse_radar_frame():
    global buffer_len
    found_valid = False

    for i in range(buffer_len - 15):
        if serial_buffer[i:i+4] != HEADER:
            continue

        len_index = i + 4
        if len_index + 1 >= buffer_len:
            break

        data_len = serial_buffer[len_index] | (serial_buffer[len_index + 1] << 8)
        full_frame_len = 4 + 2 + data_len + 4

        if i + full_frame_len > buffer_len:
            break

        footer_index = i + 6 + data_len
        if serial_buffer[footer_index:footer_index + 4] != FOOTER:
            continue

        packet = serial_buffer[i:i + full_frame_len]
        process_radar_packet(packet)

        serial_buffer[:buffer_len - (i + full_frame_len)] = serial_buffer[i + full_frame_len:buffer_len]
        buffer_len -= (i + full_frame_len)
        found_valid = True
        break

    if not found_valid and buffer_len > 0:
        serial_buffer[:buffer_len - 1] = serial_buffer[1:buffer_len]
        buffer_len -= 1

    return found_valid

def _drain_lines(uart) -> list:
    """Drain UART into the persistent buffer; return completed lines.

    Bytes arrive mid-message across poll cycles (ON\\r\\n can land before
    Range N\\r\\n). Keeping state in _line_buf means both lines are always
    parsed together regardless of when the bytes show up.
    """
    global _line_buf
    while uart.in_waiting:
        b = uart.read(1)[0]
        if b == 10 or b == 13 or (32 <= b <= 126):
            _line_buf += chr(b)
    lines = []
    while "\n" in _line_buf:
        line, _line_buf = _line_buf.split("\n", 1)
        line = line.strip()
        if line:
            lines.append(line)
    return lines


async def _process_lines(lines: list) -> None:
    """State-machine: ON arms the flag, Range <N> completes the pair."""
    global _pending_on
    for line in lines:
        if line == "ON":
            _pending_on = True
        elif line == "OFF":
            _pending_on = False
            await mqtt_publish("lantern/sensor/radar", {
                "presence": False,
                "distance": 0,
                "ts": time.time(),
            }, qos=0)
            log.debug("Radar: no presence")
        elif _pending_on and line.startswith("Range"):
            m = re.search(r"(\d+)", line)
            dist = int(m.group(1)) if m else 0
            _pending_on = False
            await mqtt_publish("lantern/sensor/radar", {
                "presence": True,
                "distance": dist,
                "ts": time.time(),
            }, qos=0)
            log.debug("Radar: presence=True distance=%dcm", dist)

# Command wrappers
def open_cmd(uart):
    global ack
    send_cmd(uart, [0x00, 0xFF], [0x00, 0x01])
    uart.reset_input_buffer()
    time.sleep(0.1)
    send_cmd(uart, [0x00, 0xFF], [0x00, 0x01])
    time.sleep(0.3)
    read_cmd(uart)
    if idx >= 18 and in_packet[:4] == HEADER_ALT:
        ack = read_le16(in_packet, 8)
        log.info("Radar command mode: %s", "opened" if ack == 0x0000 else "failed")

def off_cmd(uart):
    send_cmd(uart, [0x00, 0xFE])
    read_cmd(uart)

def set_report_mode(uart):
    send_cmd(uart, [0x00, 0x12], [0x00, 0x00, 0x00, 0x04, 0x00, 0x00])
    read_cmd(uart)

def set_normal_mode(uart):
    send_cmd(uart, [0x00, 0x12], [0x00, 0x00, 0x00, 0x64, 0x00, 0x00])
    read_cmd(uart)

def set_min_dist(uart, dist):
    if dist >= 16:
        log.warning("min_dist param out of range")
        return
    send_cmd(uart, [0x00, 0x07], [0x00, 0x00, 0x00, dist & 0xFF, 0x00, 0x00])
    read_cmd(uart)

def set_max_dist(uart, dist):
    if dist >= 16:
        log.warning("max_dist param out of range")
        return
    send_cmd(uart, [0x00, 0x07], [0x00, 0x01, 0x00, dist & 0xFF, 0x00, 0x00])
    read_cmd(uart)

def set_disappear(uart, time_val):
    if time_val >= 65536:
        log.warning("set_disappear param out of range")
        return
    cmd_val = [0x00, 0x04,
               (time_val >> 12) & 0xFF, (time_val >> 8) & 0xFF,
               (time_val >> 4) & 0xFF, time_val & 0xFF]
    send_cmd(uart, [0x00, 0x07], cmd_val)
    read_cmd(uart)

def set_trigger_threshold(uart, gate, threshold_value):
    if gate > 15:
        log.warning("Gate index out of range")
        return
    param_id = 0x10 + gate
    cmd_val = [0x00, 0x04,
               (threshold_value >> 12) & 0xFF, (threshold_value >> 8) & 0xFF,
               (threshold_value >> 4) & 0xFF, threshold_value & 0xFF]
    send_cmd(uart, [0x00, param_id], cmd_val)

def set_hold_threshold(uart, gate, threshold_value):
    if gate > 15:
        log.warning("Gate index out of range")
        return
    param_id = 0x20 + gate
    cmd_val = [0x00, 0x04,
               (threshold_value >> 12) & 0xFF, (threshold_value >> 8) & 0xFF,
               (threshold_value >> 4) & 0xFF, threshold_value & 0xFF]
    send_cmd(uart, [0x00, param_id], cmd_val)

# === Main ===

async def main():
    uart = serial.Serial('/dev/serial0', baudrate=115200, timeout=0.1)
    time.sleep(1)

    open_cmd(uart)
    set_min_dist(uart, 0)
    set_max_dist(uart, 2)
    set_disappear(uart, 0)
    set_normal_mode(uart)
    off_cmd(uart)

    try:
        while True:
            await _process_lines(_drain_lines(uart))
            await asyncio.sleep(0.05)
    except KeyboardInterrupt:
        uart.close()

if __name__ == '__main__':
    logging.basicConfig(level=logging.INFO)
    asyncio.run(main())