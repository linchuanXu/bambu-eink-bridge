#!/usr/bin/env python3
"""测中转：起假的「打印机 MQTT 服务」（明文 TCP），推报文，再起中转（--no-tls）连它，读 /status 核对。

场景 1（P1S 风格）：老字段、只推增量、风扇档位换算、料盘取下、tray_exist_bits、无舱室传感器。
场景 2（H2 风格）：温度打包在 device.*、喷头 snow 指当前料盘、AMS HT（id 128）、home_flag 关掉余量估算。
"""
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


def publish(c, obj, qos=0):
    t = ("device/%s/report" % SERIAL).encode()
    body = struct.pack("!H", len(t)) + t
    if qos:
        body += b"\x00\x07"
    body += json.dumps(obj).encode()
    c.sendall(bytes([0x30 | (qos << 1)]) + varint(len(body)) + body)


def broker(port, script, got):
    s = socket.socket()
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    s.bind(("127.0.0.1", port))
    s.listen(1)
    c, _ = s.accept()
    kind, data = recv_packet(c)
    assert kind >> 4 == 1, "第一包应是 CONNECT"
    got["connect"] = data
    c.sendall(b"\x20\x02\x00\x00")
    got["requests"] = []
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
            got["requests"].append(data)
            if b"pushall" in data:
                for i, msg in enumerate(script):
                    publish(c, msg, qos=1 if i == len(script) - 1 else 0)
                    time.sleep(0.15)
        elif k == 12:
            c.sendall(b"\xd0\x00")


def run(script, mqtt_port, http_port):
    got = {}
    threading.Thread(target=broker, args=(mqtt_port, script, got), daemon=True).start()
    time.sleep(0.3)
    p = subprocess.Popen([sys.executable, os.path.join(HERE, "bambu_bridge.py"), "--host", "127.0.0.1",
                          "--serial", SERIAL, "--code", "12345678", "--mqtt-port", str(mqtt_port), "--no-tls",
                          "--port", str(http_port), "--name", "Test"], stdin=subprocess.DEVNULL,
                         stdout=subprocess.DEVNULL)
    try:
        time.sleep(1.5 + 0.15 * len(script))
        s = json.load(urllib.request.urlopen("http://127.0.0.1:%d/status" % http_port))
    finally:
        p.terminate()
    return s, got


VERSION_P1S = {"info": {"command": "get_version", "module": [
    {"name": "ota", "product_name": "Bambu Lab P1S"}, {"name": "esp32", "product_name": "", "hw_ver": "AP04"}]}}
P1_FULL = {"print": {
    "command": "push_status", "msg": 0,
    "gcode_state": "RUNNING", "subtask_name": "测试件", "mc_percent": 13, "mc_remaining_time": 118,
    "layer_num": 5, "total_layer_num": 90, "nozzle_temper": 219.8, "nozzle_target_temper": 220,
    "bed_temper": 55.2, "bed_target_temper": 55.9, "chamber_temper": 5,
    "cooling_fan_speed": "15", "big_fan1_speed": "10", "big_fan2_speed": "5", "wifi_signal": "-33dBm",
    "home_flag": 0x80, "hms": [{"attr": 0x0C000300, "code": 0x0003000B}], "print_error": 0,
    "ams": {"tray_now": "1", "tray_exist_bits": "f", "ams": [{"id": "0", "humidity": "4", "humidity_raw": "21", "temp": "24.0", "tray": [
        {"id": "0", "tray_type": "PLA", "tray_color": "FFFFFFFF", "remain": 99, "tray_weight": "1000", "tag_uid": "AB"},
        {"id": "1", "tray_type": "PLA", "remain": 26, "tray_weight": "1000"},
        {"id": "2", "tray_type": "PETG", "remain": 0, "tray_weight": "1000"},
        {"id": "3", "tray_type": "PLA", "remain": 93, "tray_weight": "1000"}]}]},
}}
P1_DELTA1 = {"print": {"command": "push_status", "msg": 1, "mc_percent": 14, "layer_num": 6}}
# 料盘 2 余量变化（只带这一个料盘）、料盘 4 被取下（只剩 id/state），并用 tray_exist_bits 标出
P1_DELTA2 = {"print": {"command": "push_status", "msg": 1,
                       "ams": {"tray_exist_bits": "7", "ams": [{"id": "0", "tray": [{"id": "1", "remain": 25}, {"id": "3", "state": 0}]}]},
                       "hms": [{"attr": 0x03000100, "code": 0x00010001}]}}

VERSION_H2 = {"info": {"command": "get_version", "module": [{"name": "ota", "product_name": "Bambu Lab H2D"}]}}
H2_FULL = {"print": {
    "command": "push_status", "msg": 0, "gcode_state": "PAUSE", "mc_percent": 40, "mc_remaining_time": 30,
    "home_flag": 0,
    "device": {
        "extruder": {"state": 0x12, "info": [
            {"id": 0, "temp": (0 << 16) | 38, "snow": 0xFFFF},
            {"id": 1, "temp": (250 << 16) | 249, "snow": (128 << 8) | 0}]},
        "bed": {"info": {"temp": (100 << 16) | 99}},
        "ctc": {"info": {"temp": 43}},
    },
    "ams": {"tray_now": "255", "ams": [
        {"id": "128", "humidity_raw": "12", "temp": "45.0", "tray": [
            {"id": "0", "tray_type": "PA-CF", "remain": 80, "tray_weight": "500", "remain_g": 333}]}]},
}}


def main():
    s, got = run([VERSION_P1S, P1_FULL, P1_DELTA1, P1_DELTA2], 18883, 18765)
    print(json.dumps(s, ensure_ascii=False)[:600], "...\n")
    assert b"bblp" in got["connect"] and b"12345678" in got["connect"], "CONNECT 没带用户名 / 访问码"
    assert b"device/%s/report" % SERIAL.encode() in got["sub"], "没订阅 report"
    reqs = b" ".join(got["requests"])
    assert b"pushall" in reqs and b"get_version" in reqs, "没发 pushall / get_version"
    assert s["model"] == "P1S" and s["online"] and s["state"] == "RUNNING"
    assert s["pct"] == 14 and s["layer"] == 6 and s["layers"] == 90, "增量没合并"
    assert s["temps"]["nozzle"] == 220 and s["temps"]["bed"] == 55 and s["temps"]["bed_target"] == 55
    assert s["temps"]["chamber"] is None, "P1S 没有舱室传感器，不该显示舱室温度"
    assert s["fans"] == {"part": 100, "aux": 70, "chamber": 40}, s["fans"]
    u = s["ams"][0]
    assert u["label"] == "AMS 1" and u["humidity"] == 21
    trays = u["trays"]
    assert [t["remain_g"] for t in trays] == [990, 250, 0, None], trays
    assert trays[0]["type"] == "PLA" and trays[2]["type"] == "PETG", "增量覆盖掉了别的料盘字段"
    assert trays[3]["empty"] and trays[3]["type"] is None, "取下的料盘应为空"
    assert s["spool"]["src"] == "AMS 1-2" and s["spool"]["remain_g"] == 250
    assert s["alarms"] == 1 and s["hms"] == ["0300_0100_0001_0001"], "提示类 HMS 不该算告警"
    print("场景 1（P1S）通过")

    s, got = run([VERSION_H2, H2_FULL], 18884, 18766)
    print(json.dumps(s, ensure_ascii=False)[:600], "...\n")
    assert s["model"] == "H2D" and s["state"] == "PAUSE"
    t = s["temps"]
    assert (t["nozzle"], t["nozzle_target"]) == (249, 250), "当前喷头（state 高 4 位 = 1）温度解错"
    assert (t["bed"], t["bed_target"], t["chamber"]) == (99, 100, 43), t
    u = s["ams"][0]
    assert u["label"] == "AMS HT 1" and u["humidity"] == 12
    tr = u["trays"][0]
    assert tr["remain_pct"] is None and tr["remain_g"] == 333, "home_flag 关了余量估算时只信 remain_g"
    assert s["spool"] and s["spool"]["src"] == "AMS HT 1-1", "双喷头应按 snow 找当前料盘"
    print("场景 2（H2）通过")
    print("全部通过")


if __name__ == "__main__":
    main()
