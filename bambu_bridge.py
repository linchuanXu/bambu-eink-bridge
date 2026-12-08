#!/usr/bin/env python3
"""拓竹打印机 → 墨水屏中转（只用 Python 标准库，不用装任何包）

打印机局域网里只说 MQTT over TLS（8883），墨水屏轻应用只能发 HTTP / WebSocket。
这个脚本连上打印机的 MQTT，把推送合并成一份完整状态，再用 HTTP 吐出一份精简 JSON：

    GET /status   精简状态（轻应用用这个，约 1 KB）
    GET /raw      合并后的原始 print 报文（排查字段用）
    GET /         简单说明页

用法（打印机屏幕 设置 → 网络 里看 IP 和「局域网访问码」，序列号在 设置 → 设备）：

    python3 bambu_bridge.py --host 192.168.1.50 --serial 01P00A123456789 --code 12345678
    python3 bambu_bridge.py --mock          # 不连打印机，模拟一台正在打印的机器

可选：--port 8765（HTTP 端口）、--name H2S（显示名）、--token xxx（要求 ?token=xxx）。
参数也能用环境变量 BAMBU_HOST / BAMBU_SERIAL / BAMBU_CODE / BRIDGE_TOKEN 给。
"""
import argparse
import json
import math
import os
import socket
import ssl
import struct
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

VERSION = "1.1"


def log(*a):
    print(time.strftime("%H:%M:%S"), *a, flush=True)


# ---------------------------------------------------------------- 极简 MQTT 3.1.1 客户端（QoS 0）

def _varint(n):
    out = bytearray()
    while True:
        b = n % 128
        n //= 128
        out.append(b | (0x80 if n else 0))
        if not n:
            return bytes(out)


def _str(s):
    b = s.encode()
    return struct.pack("!H", len(b)) + b


def _packet(kind, body):
    return bytes([kind]) + _varint(len(body)) + body


class MQTT:
    def __init__(self, host, port, user, password, use_tls=True, keepalive=60):
        self.host, self.port, self.user, self.password = host, port, user, password
        self.use_tls, self.keepalive = use_tls, keepalive
        self.sock = None
        self.lock = threading.Lock()
        self.pid = 0

    def connect(self):
        raw = socket.create_connection((self.host, self.port), timeout=15)
        if self.use_tls:
            # 打印机用自签证书，只能不校验
            ctx = ssl.create_default_context()
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE
            raw = ctx.wrap_socket(raw, server_hostname=self.host)
        self.sock = raw
        cid = "xtapp-bridge-%d" % (int(time.time()) % 100000)
        body = _str("MQTT") + bytes([4, 0xC2]) + struct.pack("!H", self.keepalive)
        body += _str(cid) + _str(self.user) + _str(self.password)
        self._send(_packet(0x10, body))
        kind, data = self.read()
        if kind != 2 or len(data) < 2:
            raise ConnectionError("没有收到 CONNACK")
        if data[1] != 0:
            codes = {4: "用户名或访问码不对", 5: "没有授权（访问码不对？）"}
            raise ConnectionError("MQTT 拒绝连接：%s" % codes.get(data[1], data[1]))
        self.sock.settimeout(self.keepalive * 1.5)

    def _send(self, b):
        with self.lock:
            self.sock.sendall(b)

    def subscribe(self, topic):
        self.pid = self.pid % 65535 + 1
        self._send(_packet(0x82, struct.pack("!H", self.pid) + _str(topic) + b"\x00"))

    def publish(self, topic, payload):
        self._send(_packet(0x30, _str(topic) + payload.encode()))

    def ping(self):
        self._send(b"\xc0\x00")

    def _read_exact(self, n):
        buf = bytearray()
        while len(buf) < n:
            chunk = self.sock.recv(n - len(buf))
            if not chunk:
                raise ConnectionError("连接被打印机关闭")
            buf += chunk
        return bytes(buf)

    def read(self):
        """返回 (包类型, 数据)；PUBLISH 的数据是 (topic, payload)。"""
        head = self._read_exact(1)[0]
        mult, length = 1, 0
        while True:
            b = self._read_exact(1)[0]
            length += (b & 0x7F) * mult
            if not b & 0x80:
                break
            mult *= 128
        data = self._read_exact(length) if length else b""
        kind = head >> 4
        if kind == 3:
            tl = struct.unpack("!H", data[:2])[0]
            topic = data[2:2 + tl].decode(errors="replace")
            pos = 2 + tl
            qos = (head >> 1) & 3
            if qos:
                pid = data[pos:pos + 2]
                pos += 2
                if qos == 1:
                    self._send(b"\x40\x02" + pid)  # PUBACK
            return 3, (topic, data[pos:])
        return kind, data

    def close(self):
        try:
            self._send(b"\xe0\x00")
            self.sock.close()
        except Exception:
            pass


# ---------------------------------------------------------------- 状态合并与精简
# 字段依据（2026-12 核对）：
#   社区协议文档 OpenBambuAPI  https://github.com/Doridian/OpenBambuAPI/blob/main/mqtt.md
#   Home Assistant 拓竹插件源码 https://github.com/greghesp/ha-bambulab （pybambu/models.py、utils.py）
#   拓竹官方 wiki「第三方集成」 https://wiki.bambulab.com/en/software/third-party-integration

def deep_merge(dst, src):
    """P1/A1 系列只推变化的字段（OpenBambuAPI：pushing.pushall 一节），要合并成完整状态。
    AMS 单元和料盘按 id 合并（ha-bambulab 也是逐个料盘按 id 更新）。"""
    for k, v in src.items():
        if k == "ams" and isinstance(v, dict) and isinstance(dst.get(k), dict):
            merge_ams(dst[k], v)
        elif isinstance(v, dict) and isinstance(dst.get(k), dict):
            deep_merge(dst[k], v)
        else:
            dst[k] = v
    return dst


def _merge_by_id(old, new, sub=None):
    if not isinstance(old, list) or not isinstance(new, list):
        return new
    # 增量里只出现变了的那几项：没提到的保留，提到的按 id 合并，新 id 追加
    out = [dict(x) if isinstance(x, dict) else x for x in old]
    pos = {str(x.get("id")): i for i, x in enumerate(out) if isinstance(x, dict)}
    for x in new:
        if not isinstance(x, dict):
            continue
        i = pos.get(str(x.get("id")))
        if i is None:
            pos[str(x.get("id"))] = len(out)
            out.append(x)
            continue
        merged = out[i]
        if sub is None and set(x.keys()) <= {"id", "state"}:
            # 只有 id / state 的料盘 = 没有料（ha-bambulab 的 metadata_only → _reset_empty_slot）
            merged.clear()
        for k, v in x.items():
            merged[k] = _merge_by_id(merged.get(k), v) if sub and k == sub else v
    return out


def merge_ams(dst, src):
    for k, v in src.items():
        if k == "ams":
            dst["ams"] = _merge_by_id(dst.get("ams"), v, sub="tray")
        else:
            dst[k] = v


def _num(v, default=None):
    try:
        if v is None or v == "" or isinstance(v, bool):
            return default
        return float(v)
    except (TypeError, ValueError):
        return default


def _int(v, default=None):
    n = _num(v)
    return default if n is None else int(round(n))


def _fan_pct(v):
    """风扇报的是 0–15 的 PWM 档（字符串）。和 ha-bambulab utils.fan_percentage 一样：
    v/15*100 再向上取整到 10%（实际值会在相邻两档间跳，向上取整才稳定）。"""
    n = _num(v)
    if n is None:
        return None
    if n <= 0:
        return 0
    return min(100, int(math.ceil(n / 15 * 100 / 10) * 10))


def _packed(v):
    """新固件把温度打包成一个整数：低 16 位当前值，高 16 位目标值（ha-bambulab models.py）。"""
    n = _int(v)
    if n is None or n < 0:
        return None, None
    return n & 0xFFFF, (n >> 16) & 0xFFFF


# get_version 回复里的 product_name → 机型（ha-bambulab utils.get_printer_type）
PRODUCTS = {
    "Bambu Lab A1": "A1", "Bambu Lab A1 mini": "A1 mini", "Bambu Lab A2L": "A2L",
    "Bambu Lab P1P": "P1P", "Bambu Lab P1S": "P1S", "Bambu Lab P2S": "P2S", "Bambu Lab P3C": "P3C",
    "Bambu Lab H2C": "H2C", "Bambu Lab H3C": "H3C", "Bambu Lab H2D": "H2D", "Bambu Lab H2D Pro": "H2D Pro",
    "Bambu Lab H2S": "H2S", "Bambu Lab X2D": "X2D",
}
# 老固件没有 product_name 时按主板识别（同一出处的注释）
PROJECTS = {"C11": "P1P", "C12": "P1S", "N1": "A1 mini", "N2S": "A1"}
# 有舱室温度传感器的系列（ha-bambulab Features.CHAMBER_TEMPERATURE：H2 / H3 / P2 / X1 / X1E / X2）
CHAMBER_SERIES = ("H2", "H3", "P2", "X1", "X2")


def model_from_version(info):
    mods = info.get("module") if isinstance(info, dict) else None
    if not isinstance(mods, list):
        return None
    mods = [m for m in mods if isinstance(m, dict)]
    for m in mods:
        if m.get("product_name") in PRODUCTS:
            return PRODUCTS[m["product_name"]]
    for m in mods:
        if m.get("project_name") in PROJECTS:
            return PROJECTS[m["project_name"]]
    for m in mods:
        if m.get("name") == "rv1126" and m.get("hw_ver") == "AP05":
            return "X1C"
        if m.get("name") == "ap" and m.get("hw_ver") == "AP02":
            return "X1E"
    return None


# 只是提示、不算故障的 HMS（ha-bambulab const.HMS_STATUS_CODES）
HMS_INFO_ONLY = {"0C00_0300_0003_000B"}
AMS_CALIBRATE_REMAINING = 0x80  # home_flag 里「估算剩余耗材」开关（ha-bambulab const.Home_Flag_Values）


def _active_slot(p):
    """当前在用的料：返回 (ams_id, tray_id)；外挂料盘 ams_id=254/255 时见下；没有返回 None。
    双喷头机型看 device.extruder.info[当前喷头].snow（unit<<8 | tray，0xFF/0xFFFF 为无）；
    其余看 ams.tray_now：255 无，254 外挂料盘，>=80 是 AMS HT（单元 id 本身，料盘 0），
    其余 >>2 是单元、&3 是料盘（ha-bambulab models.py）。"""
    dev = p.get("device") if isinstance(p.get("device"), dict) else {}
    ext = dev.get("extruder") if isinstance(dev.get("extruder"), dict) else {}
    infos = ext.get("info") if isinstance(ext.get("info"), list) else []
    st = _int(ext.get("state"))
    if infos and st is not None:
        idx = (st >> 4) & 0xF
        e = next((i for i in infos if isinstance(i, dict) and _int(i.get("id")) == idx), None)
        snow = _int(e.get("snow")) if e else None
        if snow is not None:
            if snow in (0xFF, 0xFFFF):
                return None
            return snow >> 8, snow & 0xFF
    ams = p.get("ams") if isinstance(p.get("ams"), dict) else {}
    tn = _int(ams.get("tray_now"))
    if tn is None or tn == 255:
        return None
    if tn == 254:
        return 254, 0
    if tn >= 80:
        return tn, 0
    return tn >> 2, tn & 3


def summarize(p, meta):
    """把原始 print 报文整理成轻应用要的精简结构。字段缺就给 null，不猜。"""
    now = time.time()
    state = str(p.get("gcode_state") or "UNKNOWN").upper()
    model = meta.get("model")
    out = {
        "v": 2,
        "name": meta.get("name") or model or "Bambu",
        "model": model,
        "ip": meta.get("host"),
        "online": meta.get("online", False),
        "age": None if not meta.get("updated") else int(now - meta["updated"]),
        "now": int(now),
        "state": state,                           # IDLE / PREPARE / SLICING / RUNNING / PAUSE / FINISH / FAILED / INIT
        "file": p.get("subtask_name") or p.get("gcode_file") or None,
        "pct": _int(p.get("mc_percent")),
        "remain_min": _int(p.get("mc_remaining_time")),   # 分钟
        "layer": _int(p.get("layer_num")),
        "layers": _int(p.get("total_layer_num")),
        "wifi": p.get("wifi_signal") or None,     # 形如 "-53dBm"
    }
    if out["remain_min"] is not None and state in ("RUNNING", "PAUSE", "PREPARE"):
        out["finish_epoch"] = int(now + out["remain_min"] * 60)
        out["finish_hm"] = time.strftime("%H:%M", time.localtime(out["finish_epoch"]))
    else:
        out["finish_epoch"] = out["finish_hm"] = None

    # 温度：新固件的 device.* 优先，没有再用老字段（ha-bambulab 同样顺序）
    dev = p.get("device") if isinstance(p.get("device"), dict) else {}
    def dget(*ks):
        x = dev
        for k in ks:
            x = x.get(k) if isinstance(x, dict) else None
        return x
    noz = noz_t = None
    infos = dget("extruder", "info")
    if isinstance(infos, list) and infos:
        st = _int(dget("extruder", "state"))
        idx = ((st >> 4) & 0xF) if st is not None else 0
        e = next((i for i in infos if isinstance(i, dict) and _int(i.get("id")) == idx), None)
        if e is None:  # 换喷头过程中 idx 为 15
            e = next((i for i in infos if isinstance(i, dict) and _int(i.get("id")) == 0), None)
        if e is not None:
            noz, noz_t = _packed(e.get("temp"))
    if noz is None:
        noz, noz_t = _int(p.get("nozzle_temper")), _int(p.get("nozzle_target_temper"))
    bed, bed_t = _packed(dget("bed", "info", "temp"))
    if bed is None:
        bed = _int(p.get("bed_temper"))
        bt = _num(p.get("bed_target_temper"))
        bed_t = None if bt is None else int(math.floor(bt))   # Bambu Studio 取整方式
    cham, cham_t = _packed(dget("ctc", "info", "temp"))
    if cham is None:
        cham, cham_t = _int(p.get("chamber_temper")), None
    if model and not model.startswith(CHAMBER_SERIES):
        cham = cham_t = None                      # P1 / A1 没有舱室温度传感器
    out["temps"] = {"nozzle": noz, "nozzle_target": noz_t, "bed": bed, "bed_target": bed_t,
                    "chamber": cham, "chamber_target": cham_t or None}
    out["fans"] = {
        "part": _fan_pct(p.get("cooling_fan_speed")),
        "aux": _fan_pct(p.get("big_fan1_speed")),
        "chamber": _fan_pct(p.get("big_fan2_speed")),
    }

    # AMS
    ams_root = p.get("ams") if isinstance(p.get("ams"), dict) else {}
    hf = _int(p.get("home_flag"))
    remain_ok = True if hf is None else bool(hf & AMS_CALIBRATE_REMAINING)
    exist = None
    if ams_root.get("tray_exist_bits") is not None:
        try:
            exist = int(str(ams_root["tray_exist_bits"]), 16)
        except ValueError:
            exist = None
    active = _active_slot(p)
    units, spool = [], None
    for u in ams_root.get("ams") or []:
        if not isinstance(u, dict):
            continue
        uid = _int(u.get("id"))
        if uid is None:
            continue
        hum = _int(u.get("humidity_raw"))
        unit = {
            "id": uid,
            "label": ("AMS HT %d" % (uid - 127)) if uid >= 128 else ("AMS %d" % (uid + 1)),
            "humidity": hum if hum is not None and 1 <= hum <= 100 else None,   # 百分比，只有新固件有
            "temp": _int(u.get("temp")),
            "trays": [],
        }
        for t in u.get("tray") or []:
            if not isinstance(t, dict):
                continue
            tid = _int(t.get("id"))
            if tid is None:
                continue
            ttype = t.get("tray_type") or None
            empty = not ttype
            if exist is not None and uid < 128 and tid < 4 and not (exist >> (uid * 4 + tid)) & 1:
                empty = True
            remain = _int(t.get("remain")) if remain_ok else None
            if remain is not None and not 0 <= remain <= 100:
                remain = None
            grams = _num(t.get("remain_g"))
            if grams is not None and grams >= 0:
                grams = int(round(grams))
            else:
                weight = _int(t.get("tray_weight"))
                grams = int(round(weight * remain / 100)) if weight and remain is not None else None
            tray = {
                "slot": tid + 1,
                "type": None if empty else ttype,
                "color": None if empty else ((t.get("tray_color") or "")[:6] or None),
                "remain_pct": None if empty else remain,
                "remain_g": None if empty else grams,
                "rfid": (not empty) and bool(t.get("tag_uid") and str(t.get("tag_uid")).strip("0")),
                "empty": empty,
            }
            unit["trays"].append(tray)
            if active and active == (uid, tid):
                spool = dict(tray, src=unit["label"] + "-" + str(tid + 1))
        units.append(unit)
    if spool is None and active and active[0] in (254, 255):
        vts = p.get("vir_slot") if isinstance(p.get("vir_slot"), list) else []
        vt = p.get("vt_tray") if isinstance(p.get("vt_tray"), dict) else (vts[0] if vts and isinstance(vts[0], dict) else None)
        if vt:
            r = _int(vt.get("remain"))
            spool = {"type": vt.get("tray_type") or None, "remain_pct": r if r is not None and 0 <= r <= 100 else None,
                     "remain_g": None, "rfid": False, "src": "EXT", "color": (vt.get("tray_color") or "")[:6] or None}
    out["ams"] = units
    out["spool"] = spool

    codes = []
    for h in p.get("hms") if isinstance(p.get("hms"), list) else []:
        if not isinstance(h, dict):
            continue
        a, c = _int(h.get("attr"), 0), _int(h.get("code"), 0)
        if a > 0 and c > 0:
            s = "%04X_%04X_%04X_%04X" % (a >> 16, a & 0xFFFF, c >> 16, c & 0xFFFF)
            if s not in HMS_INFO_ONLY:
                codes.append(s)
    err = _int(p.get("print_error"), 0) or 0
    out["alarms"] = len(codes) + (1 if err else 0)
    out["hms"] = codes[:8]
    out["print_error"] = err or None
    return out


# ---------------------------------------------------------------- 状态源：真打印机 / 模拟

class Store:
    def __init__(self, name, host):
        self.lock = threading.Lock()
        self.raw = {}
        self.meta = {"name": name, "host": host, "model": None, "online": False, "updated": None, "error": None}

    def apply(self, msg):
        info = msg.get("info")
        if isinstance(info, dict) and info.get("command") == "get_version":
            m = model_from_version(info)
            if m:
                with self.lock:
                    self.meta["model"] = m
                log("机型：%s" % m)
            return
        p = msg.get("print")
        if not isinstance(p, dict):
            return
        with self.lock:
            # msg=0 的 push_status 是全量（ha-bambulab models.py）：AMS 整体替换，取下的料盘不会残留
            if p.get("command") == "push_status" and p.get("msg", 0) == 0 and isinstance(p.get("ams"), dict):
                self.raw.pop("ams", None)
            deep_merge(self.raw, p)
            self.meta["online"] = True
            self.meta["updated"] = time.time()
            self.meta["error"] = None

    def offline(self, err):
        with self.lock:
            self.meta["online"] = False
            self.meta["error"] = str(err)

    def snapshot(self):
        with self.lock:
            s = summarize(self.raw, self.meta)
            s["bridge_error"] = self.meta["error"]
            s["bridge_version"] = VERSION
            return s

    def raw_json(self):
        with self.lock:
            return json.dumps({"meta": self.meta, "print": self.raw}, ensure_ascii=False, indent=1)


PUSHALL = json.dumps({"pushing": {"sequence_id": "0", "command": "pushall", "version": 1, "push_target": 1}})
GET_VERSION = json.dumps({"info": {"sequence_id": "0", "command": "get_version"}})


def run_printer(store, host, serial, code, port, use_tls):
    report, request = "device/%s/report" % serial, "device/%s/request" % serial
    backoff = 2
    while True:
        cli = MQTT(host, port, "bblp", code, use_tls=use_tls)
        try:
            log("连接打印机 %s:%d ..." % (host, port))
            cli.connect()
            cli.subscribe(report)
            # 只在连上时要一次全量和机型（ha-bambulab 也是只在连接时发 pushall；
            # OpenBambuAPI 提醒 P1P 上间隔别短于 5 分钟）。之后靠打印机自己推送 + 增量合并。
            cli.publish(request, GET_VERSION)
            cli.publish(request, PUSHALL)
            log("已连上，订阅 %s" % report)
            backoff = 2
            last_ping = time.time()
            cli.sock.settimeout(10)
            while True:
                try:
                    kind, data = cli.read()
                except socket.timeout:
                    kind = None
                if kind == 3:
                    topic, payload = data
                    try:
                        msg = json.loads(payload.decode("utf-8", "replace"))
                    except ValueError:
                        msg = None
                    if isinstance(msg, dict):
                        store.apply(msg)
                if time.time() - last_ping > 30:
                    cli.ping()
                    last_ping = time.time()
        except Exception as e:  # noqa: BLE001 断线就等一会儿重连
            log("打印机连接断开：%s，%d 秒后重连" % (e, backoff))
            store.offline(e)
            cli.close()
            time.sleep(backoff)
            backoff = min(60, backoff * 2)


def run_mock(store):
    """模拟一台 H2S：90 层的 PETG 件，大约 2 小时打完，打完歇 1 分钟再来一遍。"""
    total_layers, total_min = 90, 130
    start = time.time() - 15 * 60
    store.apply({"info": {"command": "get_version", "module": [{"name": "ota", "product_name": "Bambu Lab H2S"}]}})
    while True:
        el = (time.time() - start) / 60 * 6  # 6 倍速，方便看变化
        pct = min(100, int(el / total_min * 100))
        running = pct < 100
        if not running and el > total_min + 6:
            start = time.time()
        msg = {"print": {
            "gcode_state": "RUNNING" if running else "FINISH",
            "subtask_name": "phone_stand_v3",
            "mc_percent": pct,
            "mc_remaining_time": max(0, int(total_min - el)),
            "layer_num": min(total_layers, int(total_layers * pct / 100) + (1 if running else 0)),
            "total_layer_num": total_layers,
            "nozzle_temper": 219.6 if running else 38.0, "nozzle_target_temper": 220 if running else 0,
            "bed_temper": 55.1 if running else 30.0, "bed_target_temper": 55 if running else 0,
            "chamber_temper": 27, "home_flag": 0x80,
            "cooling_fan_speed": "15" if running else "0",
            "big_fan1_speed": "10" if running else "0",
            "big_fan2_speed": "5",
            "wifi_signal": "-33dBm",
            "print_error": 0, "hms": [],
            "ams": {"tray_now": "0", "ams": [{"id": "0", "humidity": "4", "humidity_raw": "5", "temp": "24.0", "tray": [
                {"id": "0", "tray_type": "PLA", "tray_color": "FFFFFFFF", "remain": max(0, 99 - pct // 10), "tray_weight": "1000", "tag_uid": "A1B2C3D4"},
                {"id": "1", "tray_type": "PLA", "tray_color": "000000FF", "remain": 26, "tray_weight": "1000", "tag_uid": "0000000000000000"},
                {"id": "2", "tray_type": "PETG", "tray_color": "1E5AA8FF", "remain": 0, "tray_weight": "1000", "tag_uid": "B2C3D4E5"},
                {"id": "3", "tray_type": "PLA", "tray_color": "E0301EFF", "remain": 93, "tray_weight": "1000", "tag_uid": "C3D4E5F6"},
            ]}]},
        }}
        store.apply(msg)
        time.sleep(5)


# ---------------------------------------------------------------- HTTP

INDEX = """<!doctype html><meta charset=utf-8><title>拓竹中转</title>
<h3>拓竹打印机中转 v%s</h3><p><a href=status>/status</a> 精简状态 · <a href=raw>/raw</a> 原始报文</p>
<p>轻应用里填：<code>http://本机局域网IP:%d</code></p>"""


def make_handler(store, token, port):
    class H(BaseHTTPRequestHandler):
        def log_message(self, fmt, *a):
            pass

        def _out(self, code, body, ctype="application/json; charset=utf-8"):
            b = body.encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(b)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Access-Control-Allow-Origin", "*")
            self.end_headers()
            self.wfile.write(b)

        def do_GET(self):
            u = urlparse(self.path)
            if token:
                q = parse_qs(u.query)
                got = (q.get("token") or [""])[0] or self.headers.get("X-Token", "")
                if got != token:
                    return self._out(401, '{"error":"token"}')
            if u.path in ("/status", "/status.json"):
                return self._out(200, json.dumps(store.snapshot(), ensure_ascii=False, separators=(",", ":")))
            if u.path == "/raw":
                return self._out(200, store.raw_json())
            if u.path == "/":
                return self._out(200, INDEX % (VERSION, port), "text/html; charset=utf-8")
            self._out(404, '{"error":"not_found"}')
    return H


def lan_ip():
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("10.255.255.255", 1))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except OSError:
        return "127.0.0.1"


CONF = os.path.join(os.path.dirname(os.path.abspath(__file__)), "bambu_bridge.json")


def load_or_ask(a):
    """命令行没给全时：先读脚本旁边的 bambu_bridge.json；还缺就在终端里问一次并存下来（双击启动用）。"""
    keys = ("host", "serial", "code", "name", "token")
    saved = {}
    if os.path.exists(CONF):
        try:
            with open(CONF, encoding="utf-8") as f:
                saved = json.load(f)
        except (OSError, ValueError):
            saved = {}
    for k in keys:
        if not getattr(a, k):
            if saved.get(k):
                setattr(a, k, saved[k])
    missing = [k for k in ("host", "serial", "code") if not getattr(a, k)]
    if not missing or not sys.stdin.isatty():
        return
    print("第一次运行，填一下打印机信息（会存进 %s，下次不用再填）" % CONF)
    print("IP 和局域网访问码在打印机屏幕「设置 → 网络」，序列号在「设置 → 设备」。\n")
    prompts = {"host": "打印机 IP", "serial": "序列号", "code": "局域网访问码"}
    for k in missing:
        v = ""
        while not v:
            v = input(prompts[k] + "：").strip()
        setattr(a, k, v)
    nm = input("显示名字（直接回车用识别出的机型）：").strip()
    if nm:
        a.name = nm
    try:
        with open(CONF, "w", encoding="utf-8") as f:
            json.dump({k: getattr(a, k) for k in keys if getattr(a, k)}, f, ensure_ascii=False, indent=1)
    except OSError as e:
        print("没能保存配置：", e)


def main():
    for s in (sys.stdout, sys.stderr):
        try:
            s.reconfigure(errors="replace")
        except (AttributeError, ValueError):
            pass
    ap = argparse.ArgumentParser(description="拓竹打印机 MQTT → HTTP JSON 中转")
    ap.add_argument("--host", default=os.environ.get("BAMBU_HOST"), help="打印机 IP")
    ap.add_argument("--serial", default=os.environ.get("BAMBU_SERIAL"), help="打印机序列号")
    ap.add_argument("--code", default=os.environ.get("BAMBU_CODE"), help="局域网访问码")
    ap.add_argument("--name", default=os.environ.get("BAMBU_NAME", ""), help="屏上显示的名字（默认用识别出的机型）")
    ap.add_argument("--port", type=int, default=int(os.environ.get("BRIDGE_PORT", "8765")))
    ap.add_argument("--token", default=os.environ.get("BRIDGE_TOKEN", ""), help="可选，访问口令")
    ap.add_argument("--mqtt-port", type=int, default=8883)
    ap.add_argument("--no-tls", action="store_true", help="调试用：MQTT 不走 TLS")
    ap.add_argument("--mock", action="store_true", help="不连打印机，模拟数据")
    a = ap.parse_args()

    if not a.mock:
        load_or_ask(a)

    if a.mock:
        store = Store(a.name, a.host or "模拟")
        threading.Thread(target=run_mock, args=(store,), daemon=True).start()
    else:
        missing = [n for n in ("host", "serial", "code") if not getattr(a, n)]
        if missing:
            ap.error("缺少参数：" + "、".join("--" + m for m in missing) + "（或用 --mock 先试）")
        store = Store(a.name, a.host)
        threading.Thread(target=run_printer, args=(store, a.host, a.serial, a.code, a.mqtt_port, not a.no_tls),
                         daemon=True).start()

    srv = ThreadingHTTPServer(("0.0.0.0", a.port), make_handler(store, a.token, a.port))
    log("HTTP 已启动：轻应用里填 http://%s:%d%s" % (lan_ip(), a.port, ("  口令 " + a.token) if a.token else ""))
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        log("退出")
        sys.exit(0)


if __name__ == "__main__":
    main()
