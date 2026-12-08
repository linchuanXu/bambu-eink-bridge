#!/usr/bin/env python3
"""测中转：起一个假的「打印机 MQTT 服务」（明文 TCP），推一份全量 + 两份增量，
再起中转（--no-tls）连它，最后读 /status 核对合并结果。"""
import json
import os
import socket
import struct
import subprocess
import sys
import threading
import time
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
SERIAL = "TESTSERIAL01"
MQTT_PORT, HTTP_PORT = 18883, 18765


def varint(n):
    out = bytearray()
    while True:
        b = n % 128
        n //= 128
        out.append(b | (0x80 if n else 0))
        if not n:
            return bytes(out)


def recv_packet(c):
    head = c.recv(1)
    if not head:
        raise EOFError
    mult, length = 1, 0
    while True:
        b = c.recv(1)[0]
        length += (b & 0x7F) * mult
        if not b & 0x80:
            break
        mult *= 128
    data = b""
    while len(data) < length:
        data += c.recv(length - len(data))
    return head[0], data


def publish(c, topic, obj, qos=0):
    t = topic.encode()
    body = struct.pack("!H", len(t)) + t
    if qos:
        body += b"\x00\x07"
    body += json.dumps(obj).encode()
    c.sendall(bytes([0x30 | (qos << 1)]) + varint(len(body)) + body)


FULL = {"print": {
    "gcode_state": "RUNNING", "subtask_name": "测试件", "mc_percent": 13, "mc_remaining_time": 118,
    "layer_num": 5, "total_layer_num": 90, "nozzle_temper": 219.8, "nozzle_target_temper": 220,
    "bed_temper": 55, "bed_target_temper": 55, "chamber_temper": 27,
    "cooling_fan_speed": "15", "big_fan1_speed": "10", "big_fan2_speed": "5", "wifi_signal": "-33dBm",
    "hms": [], "print_error": 0,
    "ams": {"tray_now": "0", "ams": [{"id": "0", "humidity": "4", "humidity_raw": "5", "temp": "24.0", "tray": [
        {"id": "0", "tray_type": "PLA", "tray_color": "FFFFFFFF", "remain": 99, "tray_weight": "1000", "tag_uid": "AB"},
        {"id": "1", "tray_type": "PLA", "remain": 26, "tray_weight": "1000"},
        {"id": "2", "tray_type": "PETG", "remain": 0, "tray_weight": "1000"},
        {"id": "3", "tray_type": "PLA", "remain": 93, "tray_weight": "1000"}]}]},
}}
# P1 风格增量：只变进度和一个料盘的余量
DELTA1 = {"print": {"mc_percent": 14, "layer_num": 6}}
DELTA2 = {"print": {"ams": {"ams": [{"id": "0", "tray": [{"id": "1", "remain": 25}]}]},
                    "hms": [{"attr": 0x03000100, "code": 0x00010001}]}}

got = {}


def broker():
    s = socket.socket()
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    s.bind(("127.0.0.1", MQTT_PORT))
    s.listen(1)
    c, _ = s.accept()
    kind, data = recv_packet(c)
    assert kind >> 4 == 1, "第一包应是 CONNECT"
    got["connect"] = data
    c.sendall(b"\x20\x02\x00\x00")
    while True:
        try:
            kind, data = recv_packet(c)
        except (EOFError, OSError):
            return
        k = kind >> 4
        if k == 8:
            got["sub"] = data
            c.sendall(b"\x90\x03" + data[:2] + b"\x00")
        elif k == 3:
            got["pushall"] = data
            publish(c, "device/%s/report" % SERIAL, FULL)
            time.sleep(0.2)
            publish(c, "device/%s/report" % SERIAL, DELTA1)
            time.sleep(0.2)
            publish(c, "device/%s/report" % SERIAL, DELTA2, qos=1)
        elif k == 12:
            c.sendall(b"\xd0\x00")


def main():
    threading.Thread(target=broker, daemon=True).start()
    time.sleep(0.3)
    p = subprocess.Popen([sys.executable, os.path.join(HERE, "bambu_bridge.py"), "--host", "127.0.0.1",
                          "--serial", SERIAL, "--code", "12345678", "--mqtt-port", str(MQTT_PORT), "--no-tls",
                          "--port", str(HTTP_PORT), "--name", "H2S"])
    try:
        time.sleep(2.5)
        s = json.load(urllib.request.urlopen("http://127.0.0.1:%d/status" % HTTP_PORT))
        print(json.dumps(s, ensure_ascii=False, indent=1))
        assert b"bblp" in got["connect"] and b"12345678" in got["connect"], "CONNECT 没带用户名 / 访问码"
        assert b"device/%s/report" % SERIAL.encode() in got["sub"], "没订阅 report"
        assert b"pushall" in got["pushall"], "没发 pushall"
        assert s["online"] and s["state"] == "RUNNING"
        assert s["pct"] == 14 and s["layer"] == 6 and s["layers"] == 90, "增量没合并"
        assert s["temps"]["nozzle"] == 220 and s["temps"]["chamber"] == 27
        assert s["fans"] == {"part": 100, "aux": 70, "chamber": 30}, s["fans"]
        trays = s["ams"][0]["trays"]
        assert [t["remain_g"] for t in trays] == [990, 250, 0, 930], trays
        assert trays[0]["type"] == "PLA" and trays[2]["type"] == "PETG", "增量覆盖掉了别的料盘字段"
        assert s["spool"]["src"] == "AMS1-1" and s["spool"]["remain_g"] == 990 and s["spool"]["rfid"]
        assert s["alarms"] == 1 and s["hms"] == ["0300_0100_0001_0001"]
        assert s["finish_hm"]
        print("全部通过")
    finally:
        p.terminate()


if __name__ == "__main__":
    main()
