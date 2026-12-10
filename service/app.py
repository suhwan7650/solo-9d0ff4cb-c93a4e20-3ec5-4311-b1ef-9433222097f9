#!/usr/bin/env python3
"""
试扫服务：驱动采集/验片两个 ELF 进程，复现并判定共享帧槽的撕裂读。

采集进程把每张片的上/下两行灰度轮写入两个共享帧槽（每行带片号标签）；
验片进程按送验片号查片号目录，读该片"原来的槽"。两端都可以停在
上/下行之间，另一端照常读写。试扫后按送验片号查询每行实读灰度与
来源片号，任一行的来源不是送验片号即标记重扫。

仅用 Python 标准库，无第三方依赖。
"""
import atexit
import json
import os
import queue
import signal
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse, parse_qs

ROW_LEN = 8
GRAY_MAX = 65535
SHM_PATH = "/dev/shm/gsb_trial_scan"  # 与 elf/shared.h 的 GSB_SHM_NAME 对应

BIN_DIR = Path(os.environ.get("GSB_BIN_DIR", Path(__file__).resolve().parent.parent / "bin"))
ACQUIRE_BIN = os.environ.get("GSB_ACQUIRE", str(BIN_DIR / "acquire"))
INSPECT_BIN = os.environ.get("GSB_INSPECT", str(BIN_DIR / "inspect"))


class BadRequest(Exception):
    status = 400


class NotFound(Exception):
    status = 404


class Conflict(Exception):
    status = 409


class ElfError(Exception):
    status = 502


class Elf:
    """一个 ELF 子进程：stdin 发命令，stdout 按行收应答（请求/应答一一对应）。"""

    def __init__(self, path, name, timeout=5.0):
        self.name = name
        self.timeout = timeout
        self.proc = subprocess.Popen(
            [path], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, text=True,
        )
        self.lines = queue.Queue()
        self.reader = threading.Thread(target=self._pump, daemon=True)
        self.reader.start()
        greeting = self._get()
        if not greeting.startswith("READY"):
            raise ElfError(f"{name}: 握手失败: {greeting!r}")

    def _pump(self):
        try:
            for line in self.proc.stdout:
                self.lines.put(line.rstrip("\n"))
        finally:
            self.lines.put(None)  # EOF

    def _get(self):
        try:
            item = self.lines.get(timeout=self.timeout)
        except queue.Empty:
            raise ElfError(f"{self.name}: 应答超时")
        if item is None:
            raise ElfError(f"{self.name}: 进程已退出")
        return item

    def cmd(self, line):
        self.proc.stdin.write(line + "\n")
        self.proc.stdin.flush()
        resp = self._get()
        if resp.startswith("ERR"):
            self._raise_mapped(resp)
        return resp

    def _raise_mapped(self, resp):
        msg = f"{self.name}: {resp}"
        if "not-found" in resp:
            raise NotFound(msg)
        if "held" in resp or "not-held" in resp:
            raise Conflict(msg)
        raise ElfError(msg)

    def stop(self):
        try:
            if self.proc.poll() is None:
                self.proc.stdin.write("QUIT\n")
                self.proc.stdin.flush()
                self.proc.wait(timeout=2)
        except Exception:
            try:
                self.proc.kill()
            except Exception:
                pass


def parse_kv(resp):
    """'OK UPPER film=11 slot=0 src=11 gray=1,2,...' -> (动作, {键: 值})"""
    parts = resp.split()
    kv = {}
    for tok in parts[1:]:
        if "=" in tok:
            k, v = tok.split("=", 1)
            kv[k] = v
    return (parts[1] if len(parts) > 1 else ""), kv


def parse_gray(csv):
    return [int(x) for x in csv.split(",")]


class Controller:
    """持有两个 ELF 进程与全部试扫状态；所有操作串行化。"""

    def __init__(self):
        self.lock = threading.RLock()
        self.acquire = None
        self.inspect = None
        self.reset()

    # ---- 进程与共享帧区 ----

    def reset(self):
        with self.lock:
            self._stop_processes()
            try:
                os.unlink(SHM_PATH)
            except OSError:
                pass
            self.acquire = Elf(ACQUIRE_BIN, "acquire")
            try:
                self.inspect = Elf(INSPECT_BIN, "inspect")
            except Exception:
                self.acquire.stop()
                raise
            self.films = {}             # film_no -> 送采记录
            self.inspections = {}       # film_no -> 验片记录
            self.held_film = None       # 采集端停在上下行之间的片号
            self.held_inspection = None # 验片端停在上下行之间的片号

    def _stop_processes(self):
        for proc in (self.acquire, self.inspect):
            if proc is not None:
                proc.stop()
        self.acquire = self.inspect = None

    def stop(self):
        with self.lock:
            self._stop_processes()
            try:
                os.unlink(SHM_PATH)
            except OSError:
                pass

    # ---- 采集端 ----

    def submit_film(self, film_no, upper, lower, hold):
        with self.lock:
            if self.held_film is not None:
                raise Conflict(
                    f"采集端停在片 {self.held_film} 的上/下行之间，"
                    "请先 POST /v1/acquisition/continue")
            resp = self.acquire.cmd(
                f"FILM {film_no} {','.join(map(str, upper))} "
                f"{','.join(map(str, lower))}")
            _, kv = parse_kv(resp)
            rec = {
                "film_no": film_no,
                "slot": int(kv["slot"]),
                "upper": upper,
                "lower": lower,
                "rows_written": ["upper"],
                "held": True,
            }
            if hold:
                self.held_film = film_no
            else:
                self._write_lower(rec)
            self.films[film_no] = rec
            return rec

    def _write_lower(self, rec):
        resp = self.acquire.cmd("STEP")
        _, kv = parse_kv(resp)
        rec["rows_written"].append("lower")
        rec["held"] = False
        self.held_film = None

    def continue_acquisition(self):
        with self.lock:
            if self.held_film is None:
                raise Conflict("采集端当前没有停在上下行之间的片")
            rec = self.films[self.held_film]
            self._write_lower(rec)
            return rec

    # ---- 验片端 ----

    def start_inspection(self, film_no, hold):
        with self.lock:
            if self.held_inspection is not None:
                raise Conflict(
                    f"验片端停在片 {self.held_inspection} 的上/下行之间，"
                    f"请先 POST /v1/inspections/{self.held_inspection}/continue")
            resp = self.inspect.cmd(f"FILM {film_no}")
            rec = {"film_no": film_no, "rows": {}, "complete": False, "rescan": None}
            rec["rows"]["upper"] = self._parse_row(resp, "upper")
            if hold:
                self.held_inspection = film_no
            else:
                self._read_lower(rec)
            self.inspections[film_no] = rec
            return rec

    def _parse_row(self, resp, row_name):
        _, kv = parse_kv(resp)
        return {
            "row": row_name,
            "slot": int(kv["slot"]),
            "source_film_no": int(kv["src"]),
            "gray": parse_gray(kv["gray"]),
        }

    def _read_lower(self, rec):
        resp = self.inspect.cmd("STEP")
        rec["rows"]["lower"] = self._parse_row(resp, "lower")
        rec["complete"] = True
        self.held_inspection = None
        film_no = rec["film_no"]
        rec["rescan"] = any(
            r["source_film_no"] != film_no for r in rec["rows"].values())

    def continue_inspection(self, film_no):
        with self.lock:
            if self.held_inspection is None:
                raise Conflict("验片端当前没有停在上下行之间的片")
            if self.held_inspection != film_no:
                raise Conflict(
                    f"验片端停的是片 {self.held_inspection}，不是片 {film_no}")
            rec = self.inspections[film_no]
            self._read_lower(rec)
            return rec

    def get_inspection(self, film_no):
        with self.lock:
            rec = self.inspections.get(film_no)
            if rec is None:
                raise NotFound(f"片 {film_no} 没有验片记录")
            return rec

    def slots_dump(self):
        with self.lock:
            resp = self.inspect.cmd("DUMP")
            _, kv = parse_kv(resp)
            return {
                "slots": [
                    {
                        "slot": i,
                        "upper_film": int(kv[f"s{i}u"]),
                        "lower_film": int(kv[f"s{i}l"]),
                    }
                    for i in range(2)
                ],
                "acquisition_held": self.held_film,
                "inspection_held": self.held_inspection,
            }


def inspection_view(rec):
    rows = [rec["rows"][k] for k in ("upper", "lower") if k in rec["rows"]]
    return {
        "film_no": rec["film_no"],
        "complete": rec["complete"],
        "rescan": rec["rescan"],
        "rows": rows,
    }


CONTROLLER = None  # main() 里赋值


def valid_row(value, name):
    if (not isinstance(value, list) or len(value) != ROW_LEN
            or any(isinstance(v, bool) or not isinstance(v, int)
                   or v < 0 or v > GRAY_MAX for v in value)):
        raise BadRequest(f"{name} 必须是 {ROW_LEN} 个 0..{GRAY_MAX} 的整数")
    return value


def valid_film_no(value):
    if isinstance(value, bool) or not isinstance(value, int) \
            or value <= 0 or value > 0x7FFFFFFF:
        raise BadRequest("film_no 必须是 1..2147483647 的整数")
    return value


def truthy(v):
    if isinstance(v, bool):
        return v
    if v is None:
        return False
    return str(v).lower() in ("1", "true", "yes", "on")


class Handler(BaseHTTPRequestHandler):
    server_version = "GSBTrialScan/1.0"
    protocol_version = "HTTP/1.1"

    # ---- 基础 ----

    def log_message(self, fmt, *args):
        sys.stderr.write("%s - %s\n" % (self.address_string(), fmt % args))

    def _send(self, status, obj):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _body(self):
        length = int(self.headers.get("Content-Length") or 0)
        if length == 0:
            return {}
        raw = self.rfile.read(length)
        try:
            data = json.loads(raw)
        except ValueError:
            raise BadRequest("请求体不是合法 JSON")
        if not isinstance(data, dict):
            raise BadRequest("请求体必须是 JSON 对象")
        return data

    def _dispatch(self, method):
        try:
            url = urlparse(self.path)
            qs = parse_qs(url.query)
            segs = [s for s in url.path.split("/") if s]
            result = self.route(method, segs, qs)
            status, obj = result
            self._send(status, obj)
        except (BadRequest, NotFound, Conflict, ElfError) as e:
            self._send(e.status, {"error": str(e)})
        except BrokenPipeError:
            pass
        except Exception as e:  # 兜底，保证返回 JSON
            self._send(500, {"error": f"内部错误: {e}"})

    def do_GET(self):
        self._dispatch("GET")

    def do_POST(self):
        self._dispatch("POST")

    # ---- 路由 ----

    def route(self, method, segs, qs):
        ctl = CONTROLLER
        if method == "GET" and segs == ["healthz"]:
            return 200, {"status": "ok"}
        if method == "GET" and not segs:
            return 200, {
                "service": "trial-scan",
                "endpoints": [
                    "POST /v1/films {film_no, upper[8], lower[8], hold?}",
                    "POST /v1/acquisition/continue",
                    "GET  /v1/films",
                    "POST /v1/inspections {film_no, hold?}",
                    "POST /v1/inspections/{film_no}/continue",
                    "GET  /v1/inspections/{film_no}",
                    "GET  /v1/inspections",
                    "GET  /v1/slots",
                    "POST /v1/reset",
                ],
            }

        if segs[:1] != ["v1"]:
            raise NotFound("未知路径")

        # 采集端
        if method == "POST" and segs == ["v1", "films"]:
            body = self._body()
            film_no = valid_film_no(body.get("film_no"))
            upper = valid_row(body.get("upper"), "upper")
            lower = valid_row(body.get("lower"), "lower")
            hold = truthy(body.get("hold")) or truthy((qs.get("hold") or [None])[0])
            rec = ctl.submit_film(film_no, upper, lower, hold)
            return 201, rec
        if method == "GET" and segs == ["v1", "films"]:
            return 200, {"films": list(ctl.films.values())}
        if method == "POST" and segs == ["v1", "acquisition", "continue"]:
            return 200, ctl.continue_acquisition()

        # 验片端
        if method == "POST" and segs == ["v1", "inspections"]:
            body = self._body()
            film_no = valid_film_no(body.get("film_no"))
            hold = truthy(body.get("hold")) or truthy((qs.get("hold") or [None])[0])
            rec = ctl.start_inspection(film_no, hold)
            return 201, inspection_view(rec)
        if method == "GET" and segs == ["v1", "inspections"]:
            return 200, {"inspections": [inspection_view(r)
                                         for r in ctl.inspections.values()]}
        if len(segs) == 3 and segs[:2] == ["v1", "inspections"]:
            film_no = self._path_film_no(segs[2])
            if method == "GET":
                return 200, inspection_view(ctl.get_inspection(film_no))
        if len(segs) == 4 and segs[:2] == ["v1", "inspections"] and segs[3] == "continue":
            film_no = self._path_film_no(segs[2])
            if method == "POST":
                return 200, inspection_view(ctl.continue_inspection(film_no))

        # 帧区与复位
        if method == "GET" and segs == ["v1", "slots"]:
            return 200, ctl.slots_dump()
        if method == "POST" and segs == ["v1", "reset"]:
            ctl.reset()
            return 200, {"status": "reset"}

        raise NotFound("未知路径")

    @staticmethod
    def _path_film_no(seg):
        try:
            return valid_film_no(int(seg))
        except ValueError:
            raise BadRequest(f"片号不是整数: {seg!r}")


def main():
    global CONTROLLER
    port = int(os.environ.get("PORT", "8080"))
    host = os.environ.get("HOST", "0.0.0.0")
    CONTROLLER = Controller()
    atexit.register(CONTROLLER.stop)
    signal.signal(signal.SIGTERM, lambda *a: sys.exit(0))
    server = ThreadingHTTPServer((host, port), Handler)
    server.daemon_threads = True
    print(f"trial-scan service on http://{host}:{port} "
          f"(acquire={ACQUIRE_BIN}, inspect={INSPECT_BIN})", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
