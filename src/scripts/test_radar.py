import serial
import time
import struct

RADAR_BUFFER_SIZE = 64
in_packet = bytearray(RADAR_BUFFER_SIZE)
idx = 0
ack = 1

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

    if idx == 0:
        print("No response received.")
        return

    print(f"Packet [len={idx}]:", ' '.join(f'{b:02X}' for b in in_packet[:idx]))

def process_radar_packet(packet):
    test_result = packet[6]
    dist = packet[7] | (packet[8] << 8)
    print("Test Result:", "No One" if test_result == 0x00 else "Someone")
    print("Distance:", dist, "cm")

    num_gates = (len(packet) - 4 - 2 - 3 - 4) // 2
    print("Energy Gates:")
    for i in range(num_gates):
        base = 9 + i * 2
        energy = packet[base] | (packet[base + 1] << 8)
        print(f"Gate {i}: {energy}")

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
            print(f"Invalid footer at i={i}")
            continue

        packet = serial_buffer[i:i + full_frame_len]
        print(f"Valid packet [len={full_frame_len}]:", ' '.join(f'{b:02X}' for b in packet))
        process_radar_packet(packet)

        serial_buffer[:buffer_len - (i + full_frame_len)] = serial_buffer[i + full_frame_len:buffer_len]
        buffer_len -= (i + full_frame_len)
        found_valid = True
        break

    if not found_valid and buffer_len > 0:
        serial_buffer[:buffer_len - 1] = serial_buffer[1:buffer_len]
        buffer_len -= 1

    return found_valid

def read_print_all(uart):
    i = 0
    ascii_buf = []
    while uart.in_waiting:
        temp = uart.read(1)[0]
        print(f'{temp:02X} ', end='')
        ascii_buf.append(chr(temp) if 32 <= temp <= 126 else '.')

        i += 1
        if i % 16 == 0:
            print(" |" + ''.join(ascii_buf) + "|")
            ascii_buf = []

    if ascii_buf:
        print('   ' * (16 - len(ascii_buf)) + " |" + ''.join(ascii_buf) + "|")

# Command wrappers
def open_cmd(uart):
    global ack
    send_cmd(uart, [0x00, 0xFF], [0x00, 0x01])
    uart.reset_input_buffer()
    time.sleep(0.1)
    send_cmd(uart, [0x00, 0xFF], [0x00, 0x01])
    time.sleep(0.3)
    read_cmd(uart)
    if idx < 18:
        print("Loss packet during open command mode")
    elif in_packet[:4] == HEADER_ALT:
        ack = read_le16(in_packet, 8)
        print("Open command mode success" if ack == 0x0000 else "Failed to open command mode")
    else:
        print("Unknown error in open command mode")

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
        print("min_dist param out of range")
        return
    send_cmd(uart, [0x00, 0x07], [0x00, 0x00, 0x00, dist & 0xFF, 0x00, 0x00])
    read_cmd(uart)

def set_max_dist(uart, dist):
    if dist >= 16:
        print("max_dist param out of range")
        return
    send_cmd(uart, [0x00, 0x07], [0x00, 0x01, 0x00, dist & 0xFF, 0x00, 0x00])
    read_cmd(uart)

def set_disappear(uart, time_val):
    if time_val >= 65536:
        print("set_disappear param out of range")
        return
    cmd_val = [0x00, 0x04,
               (time_val >> 12) & 0xFF, (time_val >> 8) & 0xFF,
               (time_val >> 4) & 0xFF, time_val & 0xFF]
    send_cmd(uart, [0x00, 0x07], cmd_val)
    read_cmd(uart)

def set_trigger_threshold(uart, gate, threshold_value):
    if gate > 15:
        print("Gate index out of range")
        return
    param_id = 0x10 + gate
    cmd_val = [0x00, 0x04,
               (threshold_value >> 12) & 0xFF, (threshold_value >> 8) & 0xFF,
               (threshold_value >> 4) & 0xFF, threshold_value & 0xFF]
    send_cmd(uart, [0x00, param_id], cmd_val)

def set_hold_threshold(uart, gate, threshold_value):
    if gate > 15:
        print("Gate index out of range")
        return
    param_id = 0x20 + gate
    cmd_val = [0x00, 0x04,
               (threshold_value >> 12) & 0xFF, (threshold_value >> 8) & 0xFF,
               (threshold_value >> 4) & 0xFF, threshold_value & 0xFF]
    send_cmd(uart, [0x00, param_id], cmd_val)

# === Main ===

if __name__ == '__main__':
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
            # feed_serial_buffer(uart)
            # while parse_radar_frame():
            #     pass
            read_print_all(uart)
            time.sleep(0.05)
    except KeyboardInterrupt:
        uart.close()

