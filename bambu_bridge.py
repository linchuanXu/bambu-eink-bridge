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
import os
import socket
import ssl
import struct
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

VERSION = "1.0"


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

def deep_merge(dst, src):
    """P1/A1 系列只推变化的字段，要合并成完整状态。列表整体替换，AMS 槽位按 id 合并。"""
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
        if v is None or v == "":
            return default
        return float(v)
    except (TypeError, ValueError):
        return default


def _int(v, default=None):
    n = _num(v)
    return default if n is None else int(round(n))


def _fan_pct(v):
    """风扇值是 0–15 档（字符串）；新固件可能直接给百分比。换成 0–100，按 10 取整。"""
    n = _num(v)
    if n is None:
        return None
    pct = n / 15 * 100 if n <= 15 else n
    return int(round(min(100, max(0, pct)) / 10) * 10)


def _packed_temp(v):
    """H2 系列 device.extruder.info[].temp 等字段把「当前 | 目标<<16」打包成一个整数。"""
    n = _int(v)
    if n is None:
        return None, None
    return n & 0xFFFF, (n >> 16) & 0xFFFF


STAGES = {"IDLE": "空闲", "PREPARE": "准备中", "SLICING": "切片中", "RUNNING": "打印中",
          "PAUSE": "已暂停", "FINISH": "已完成", "FAILED": "失败", "INIT": "启动中"}


def summarize(p, meta):
    """把原始 print 报文整理成轻应用要的精简结构。字段缺就给 null，不猜。"""
    now = time.time()
    state = str(p.get("gcode_state") or "UNKNOWN").upper()
    out = {
        "v": 1,
        "name": meta.get("name"),
        "ip": meta.get("host"),
        "online": meta.get("online", False),
        "age": None if not meta.get("updated") else int(now - meta["updated"]),
        "now": int(now),
        "state": state,
        "state_text": STAGES.get(state, state),
        "file": p.get("subtask_name") or p.get("gcode_file") or None,
        "pct": _int(p.get("mc_percent")),
        "remain_min": _int(p.get("mc_remaining_time")),
        "layer": _int(p.get("layer_num")),
        "layers": _int(p.get("total_layer_num")),
        "wifi": p.get("wifi_signal") or None,
    }
    if out["remain_min"] is not None and state in ("RUNNING", "PAUSE", "PREPARE"):
        out["finish_epoch"] = int(now + out["remain_min"] * 60)
        out["finish_hm"] = time.strftime("%H:%M", time.localtime(out["finish_epoch"]))
    else:
        out["finish_epoch"] = None
        out["finish_hm"] = None

    # 温度：老机型直接给；H2 系列在 device 里打包
    noz, noz_t = _num(p.get("nozzle_temper")), _num(p.get("nozzle_target_temper"))
    bed, bed_t = _num(p.get("bed_temper")), _num(p.get("bed_target_temper"))
    cham = _num(p.get("chamber_temper"))
    dev = p.get("device") if isinstance(p.get("device"), dict) else {}
    ext = dev.get("extruder") if isinstance(dev.get("extruder"), dict) else {}
    infos = ext.get("info") if isinstance(ext.get("info"), list) else []
    if noz is None and infos:
        cur = _int(ext.get("state"), 0) >> 4 & 0xF if ext.get("state") is not None else 0
        pick = next((i for i in infos if isinstance(i, dict) and _int(i.get("id")) == cur), infos[0])
        if isinstance(pick, dict):
            noz, noz_t = _packed_temp(pick.get("temp"))
    if bed is None and isinstance(dev.get("bed"), dict):
        bi = dev["bed"].get("info")
        if isinstance(bi, dict):
            bed, bed_t = _packed_temp(bi.get("temp"))
    if cham is None and isinstance(dev.get("ctc"), dict):
        ci = dev["ctc"].get("info")
        if isinstance(ci, dict):
            cham, _ = _packed_temp(ci.get("temp"))
    out["temps"] = {
        "nozzle": _int(noz), "nozzle_target": _int(noz_t),
        "bed": _int(bed), "bed_target": _int(bed_t),
        "chamber": _int(cham),
    }
    out["fans"] = {
        "part": _fan_pct(p.get("cooling_fan_speed")),
        "aux": _fan_pct(p.get("big_fan1_speed")),
        "chamber": _fan_pct(p.get("big_fan2_speed")),
    }

    # AMS
    ams_root = p.get("ams") if isinstance(p.get("ams"), dict) else {}
    units = []
    tray_now = _int(ams_root.get("tray_now"))
    active = None
    for u in ams_root.get("ams") or []:
        if not isinstance(u, dict):
            continue
        uid = _int(u.get("id"), len(units))
        hum_raw = _int(u.get("humidity_raw"))
        unit = {
            "id": uid,
            "humidity": hum_raw,                     # 百分比（新固件才有）
            "humidity_level": _int(u.get("humidity")),  # 1–5 档
            "temp": _int(u.get("temp")),
            "trays": [],
        }
        for t in u.get("tray") or []:
            if not isinstance(t, dict):
                continue
            tid = _int(t.get("id"), len(unit["trays"]))
            ttype = t.get("tray_type") or None
            remain = _int(t.get("remain"))
            if remain is not None and remain < 0:
                remain = None
            weight = _int(t.get("tray_weight"))
            tray = {
                "slot": tid + 1,
                "type": ttype,
                "color": (t.get("tray_color") or "")[:6] or None,
                "remain_pct": remain,
                "remain_g": int(round(weight * remain / 100)) if weight and remain is not None else None,
                "rfid": bool(t.get("tag_uid") and str(t.get("tag_uid")).strip("0")),
                "empty": not ttype,
            }
            unit["trays"].append(tray)
            if tray_now is not None and tray_now == uid * 4 + tid:
                active = dict(tray, src="AMS%d-%d" % (uid + 1, tid + 1))
        units.append(unit)
    vt = p.get("vt_tray") if isinstance(p.get("vt_tray"), dict) else None
    if active is None and tray_now in (254,) and vt:
        remain = _int(vt.get("remain"))
        active = {"type": vt.get("tray_type") or None, "remain_pct": remain if remain is not None and remain >= 0 else None,
                  "remain_g": None, "rfid": False, "src": "外挂料盘", "color": (vt.get("tray_color") or "")[:6] or None}
    out["ams"] = units
    out["spool"] = active

    hms = p.get("hms") if isinstance(p.get("hms"), list) else []
    codes = []
    for h in hms:
        if isinstance(h, dict) and "attr" in h and "code" in h:
            a, c = _int(h["attr"], 0), _int(h["code"], 0)
            codes.append("%04X_%04X_%04X_%04X" % (a >> 16, a & 0xFFFF, c >> 16, c & 0xFFFF))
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
        self.meta = {"name": name, "host": host, "online": False, "updated": None, "error": None}

    def apply(self, msg):
        p = msg.get("print")
        if not isinstance(p, dict):
            return
        with self.lock:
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
            return s

    def raw_json(self):
        with self.lock:
            return json.dumps({"meta": self.meta, "print": self.raw}, ensure_ascii=False, indent=1)


def run_printer(store, host, serial, code, port, use_tls):
    report, request = "device/%s/report" % serial, "device/%s/request" % serial
    pushall = json.dumps({"pushing": {"sequence_id": "0", "command": "pushall", "version": 1, "push_target": 1}})
    backoff = 2
    while True:
        cli = MQTT(host, port, "bblp", code, use_tls=use_tls)
        try:
            log("连接打印机 %s:%d ..." % (host, port))
            cli.connect()
            cli.subscribe(report)
            cli.publish(request, pushall)
            log("已连上，订阅 %s" % report)
            backoff = 2
            last_ping = last_push = time.time()
            cli.sock.settimeout(10)
            while True:
                try:
                    kind, data = cli.read()
                except socket.timeout:
                    kind = None
                now = time.time()
                if kind == 3:
                    topic, payload = data
                    try:
                        msg = json.loads(payload.decode("utf-8", "replace"))
                    except ValueError:
                        msg = None
                    if isinstance(msg, dict):
                        store.apply(msg)
                if now - last_ping > 30:
                    cli.ping()
                    last_ping = now
                if now - last_push > 300:  # 每 5 分钟要一次全量，防止增量合并漏字段
                    cli.publish(request, pushall)
                    last_push = now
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
    while True:
        el = (time.time() - start) / 60 * 6  # 6 倍速，方便看变化
        pct = min(100, int(el / total_min * 100))
        running = pct < 100
        if not running and el > total_min + 6:
            start = time.time()
        msg = {"print": {
            "gcode_state": "RUNNING" if running else "FINISH",
            "subtask_name": "手机支架_v3",
            "mc_percent": pct,
            "mc_remaining_time": max(0, int(total_min - el)),
            "layer_num": min(total_layers, int(total_layers * pct / 100) + (1 if running else 0)),
            "total_layer_num": total_layers,
            "nozzle_temper": 219.6 if running else 38.0, "nozzle_target_temper": 220 if running else 0,
            "bed_temper": 55.1 if running else 30.0, "bed_target_temper": 55 if running else 0,
            "chamber_temper": 27,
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
        if not getattr(a, k) or (k == "name" and a.name == "Bambu" and saved.get("name")):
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
    nm = input("显示名字（直接回车用 %s）：" % a.name).strip()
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
    ap.add_argument("--name", default=os.environ.get("BAMBU_NAME", "Bambu"), help="屏上显示的名字")
    ap.add_argument("--port", type=int, default=int(os.environ.get("BRIDGE_PORT", "8765")))
    ap.add_argument("--token", default=os.environ.get("BRIDGE_TOKEN", ""), help="可选，访问口令")
    ap.add_argument("--mqtt-port", type=int, default=8883)
    ap.add_argument("--no-tls", action="store_true", help="调试用：MQTT 不走 TLS")
    ap.add_argument("--mock", action="store_true", help="不连打印机，模拟数据")
    a = ap.parse_args()

    if not a.mock:
        load_or_ask(a)

    if a.mock:
        store = Store(a.name if a.name != "Bambu" else "H2S", "模拟")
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
