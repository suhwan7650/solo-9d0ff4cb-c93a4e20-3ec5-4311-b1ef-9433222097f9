#!/usr/bin/env python3
"""
试扫服务：驱动采集/验片两个 ELF 进程，复现并判定共享帧槽的撕裂读。

采集进程把每张片的上/下两行灰度轮写入两个共享帧槽（每行带片号标签）；
验片进程按送验片号查片号目录，读该片"原来的槽"。两端都可以停在
上/下行之间，另一端照常读写。试扫后按送验片号查询每行实读灰度与
来源片号，任一行的来源不是送验片号即标记重扫。

在基础模型之上增加：

- 护槽（POST /v1/films 的 guard=true）：护槽片写完上行、补写下行
  之前，同槽的验片读（送验 / 续读）一律拒绝；可传 wait_ms 等待整帧
  写完，等待期间不占全局串行锁，补写下行、查槽、另一槽送验照常进行。
  未传 wait_ms 或等待超时返回 409。
- 采集强退恢复：采集 ELF 被 SIGKILL 后，在途等槽立即 409，恢复前
  读该槽也 409；GET /v1/slots 暴露两进程 PID、采集 SIGKILL 状态与
  护槽/脏槽片号。POST /v1/recover 拉起 --attach 模式的新采集 ELF
  接管原共享帧区（验片 ELF 全程不重启，PID 不变），把未完片作废、
  把受影响槽恢复到曝光前状态并回退轮转计数；原完整旧片仍可读回
  自身两行，新片仍从该槽续轮转。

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
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse, parse_qs

ROW_LEN = 8
GSB_SLOTS = 2
GRAY_MAX = 65535
SHM_PATH = "/dev/shm/gsb_trial_scan"  # 与 elf/shared.h 的 GSB_SHM_NAME 对应

BIN_DIR = Path(os.environ.get("GSB_BIN_DIR", Path(__file__).resolve().parent.parent / "bin"))
ACQUIRE_BIN = os.environ.get("GSB_ACQUIRE", str(BIN_DIR / "acquire"))
INSPECT_BIN = os.environ.get("GSB_INSPECT", str(BIN_DIR / "inspect"))

WAIT_MS_MAX = 600_000  # wait_ms 上限 10 分钟，防止异常长等待占用请求


class BadRequest(Exception):
    status = 400


class NotFound(Exception):
    status = 404


class Conflict(Exception):
    status = 409


class ElfError(Exception):
    status = 502


class ProcessDied(ElfError):
    """ELF 子进程已退出（含被 SIGKILL）。"""


class Elf:
    """一个 ELF 子进程：stdin 发命令，stdout 按行收应答（请求/应答一一对应）。"""

    def __init__(self, path, name, timeout=5.0, attach=False, on_exit=None):
        self.name = name
        self.timeout = timeout
        self.on_exit = on_exit
        args = [path] + (["--attach"] if attach else [])
        self.proc = subprocess.Popen(
            args, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, text=True,
        )
        self.pid = self.proc.pid
        self.lines = queue.Queue()
        self.dead = threading.Event()
        self.exit_code = None
        self.reader = threading.Thread(target=self._pump, daemon=True)
        self.reader.start()
        self.watcher = threading.Thread(target=self._watch_exit, daemon=True)
        self.watcher.start()
        greeting = self._get()
        if not greeting.startswith("READY"):
            raise ElfError(f"{name}: 握手失败: {greeting!r}")

    def _pump(self):
        try:
            for line in self.proc.stdout:
                self.lines.put(line.rstrip("\n"))
        finally:
            self.lines.put(None)  # EOF

    def _watch_exit(self):
        rc = self.proc.wait()
        self.exit_code = rc
        self.dead.set()
        cb = self.on_exit
        if cb is not None:
            try:
                cb(self, rc)
            except Exception:
                pass

    def _get(self):
        try:
            item = self.lines.get(timeout=self.timeout)
        except queue.Empty:
            raise ElfError(f"{self.name}: 应答超时")
        if item is None:
            raise ProcessDied(
                f"{self.name}: 进程已退出（exit={self.exit_code}）")
        return item

    def cmd(self, line):
        if self.dead.is_set() or self.proc.poll() is not None:
            raise ProcessDied(f"{self.name}: 进程已退出（exit={self.exit_code}）")
        try:
            self.proc.stdin.write(line + "\n")
            self.proc.stdin.flush()
        except OSError as e:
            self.dead.set()
            raise ProcessDied(f"{self.name}: 命令写入失败: {e}")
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
        # 切断退出回调：reset/recover 主动停止旧进程时不要触发强退处理。
        self.on_exit = None
        try:
            if self.proc.poll() is None:
                try:
                    self.proc.stdin.write("QUIT\n")
                    self.proc.stdin.flush()
                    self.proc.wait(timeout=2)
                except Exception:
                    try:
                        self.proc.kill()
                        self.proc.wait(timeout=2)
                    except Exception:
                        pass
        finally:
            try:
                if self.proc.poll() is None:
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


def csv_row(values):
    return ",".join(str(v) for v in values)


def parse_wait_ms(body, qs):
    """从 JSON 体或 query 解析 wait_ms；未提供返回 None。"""
    raw = body.get("wait_ms") if isinstance(body, dict) else None
    if raw is None:
        qv = (qs.get("wait_ms") or [None])[0]
        raw = qv
    if raw is None:
        return None
    if isinstance(raw, bool):
        raise BadRequest("wait_ms 必须是非负整数（毫秒）")
    if isinstance(raw, int):
        value = raw
    elif isinstance(raw, float) and raw.is_integer():
        value = int(raw)
    elif isinstance(raw, str) and raw.strip().isdigit():
        value = int(raw.strip())
    else:
        raise BadRequest("wait_ms 必须是非负整数（毫秒）")
    if value < 0 or value > WAIT_MS_MAX:
        raise BadRequest(f"wait_ms 取值范围 0..{WAIT_MS_MAX} 毫秒")
    return value


class Controller:
    """持有两个 ELF 进程与全部试扫状态；ELF 命令经 self.lock 串行化。

    护槽等待使用独立的 guard_cond，且等待期间不持有 self.lock，
    因此一个请求在等槽时，补写下行 / 查槽 / 另一槽送验都能并行进行。
    """

    def __init__(self):
        self.lock = threading.RLock()
        # guard_cond 全程复用：reset/recover 只改状态并 notify，
        # 保证阻塞在 wait_slot 上的请求能被唤醒而不是等到超时。
        self.guard_cond = threading.Condition()
        self.acquire = None
        self.inspect = None
        self.reset()

    # ---- 状态初始化 / 进程与共享帧区 ----

    def _init_state(self):
        self.films = {}             # film_no -> 送采记录
        self.inspections = {}       # film_no -> 验片记录
        self.held_film = None       # 采集端停在上下行之间的片号
        self.held_inspection = None  # 验片端停在上下行之间的片号
        self.slot_guard = [None] * GSB_SLOTS  # 每槽护槽描述符
        self.slot_last_complete = [None] * GSB_SLOTS  # 每槽最近完整旧片号
        self.acquire_dead = False
        self.acquire_exit_code = None

    def reset(self):
        with self.lock:
            self._stop_processes()
            try:
                os.unlink(SHM_PATH)
            except OSError:
                pass
            self._init_state()
            with self.guard_cond:
                self.guard_cond.notify_all()
            self.acquire = Elf(ACQUIRE_BIN, "acquire",
                               on_exit=self._on_acquire_exit)
            try:
                self.inspect = Elf(INSPECT_BIN, "inspect")
            except Exception:
                self.acquire.stop()
                self.acquire = None
                raise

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

    # ---- 采集进程死亡监测 / 护槽条件 ----

    def _on_acquire_exit(self, elf, rc):
        # 只处理当前这一代采集进程；reset/recover 替换后的旧回调直接忽略。
        if self.acquire is not elf:
            return
        with self.guard_cond:
            self.acquire_dead = True
            self.acquire_exit_code = rc
            self.guard_cond.notify_all()

    def _mark_acquire_dead(self, acq):
        with self.guard_cond:
            self.acquire_dead = True
            if self.acquire_exit_code is None:
                self.acquire_exit_code = acq.exit_code
            self.guard_cond.notify_all()

    def _acquire_dead_message(self, acq=None):
        rc = acq.exit_code if acq is not None else self.acquire_exit_code
        if rc == -9:
            return ("采集 ELF 已被 SIGKILL 强杀（exit=-9），护槽在恢复前禁读；"
                    "请 POST /v1/recover 拉起新采集 ELF 接管原共享帧区")
        return f"采集进程已退出（exit={rc}）；请 POST /v1/recover 接管帧区"

    def _acq_cmd(self, line):
        """向采集 ELF 发命令；调用方须持有 self.lock。"""
        acq = self.acquire
        if acq is None:
            raise Conflict("采集进程未运行；请先 POST /v1/reset 或 POST /v1/recover")
        if acq.dead.is_set() or acq.proc.poll() is not None:
            self._mark_acquire_dead(acq)
            raise Conflict(self._acquire_dead_message(acq))
        try:
            return acq.cmd(line)
        except ProcessDied:
            self._mark_acquire_dead(acq)
            raise Conflict(self._acquire_dead_message(acq))

    def _install_guard(self, slot, film_no, seq_before):
        guard = {"slot": slot, "film_no": film_no, "seq_before": seq_before}
        with self.guard_cond:
            self.slot_guard[slot] = guard
            self.guard_cond.notify_all()

    def _clear_guard(self, slot):
        with self.guard_cond:
            self.slot_guard[slot] = None
            self.guard_cond.notify_all()

    def wait_slot(self, slot, wait_ms):
        """等待某槽护槽帧写完。

        不持有 self.lock：等待线程在 guard_cond 上休眠，其他请求可以
        拿 self.lock 补写下行、查槽或验另一槽。槽已开放立即返回；
        未传 wait_ms / 超时 / 采集已强退均抛 Conflict(409)。
        """
        if slot is None or not (0 <= slot < GSB_SLOTS):
            raise Conflict(f"未知槽号: {slot!r}")
        deadline = None
        if wait_ms is not None:
            deadline = time.monotonic() + wait_ms / 1000.0
        with self.guard_cond:
            while True:
                guard = self.slot_guard[slot]
                if guard is None:
                    return
                if self.acquire_dead:
                    raise Conflict(
                        f"槽 {slot} 的护槽片 {guard.get('film_no')} 停在行间时"
                        "采集 ELF 被 SIGKILL 强杀，恢复前该槽禁读；"
                        "请 POST /v1/recover")
                if wait_ms is None:
                    raise Conflict(
                        f"槽 {slot} 正由护槽片 {guard.get('film_no')} 写入"
                        "（上行已写、下行未写，整帧未开放）；"
                        "可传 wait_ms 等待写完，或先 POST /v1/acquisition/continue")
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise Conflict(
                        f"等待槽 {slot}（护槽片 {guard.get('film_no')}）"
                        f"整帧写完超时：wait_ms={wait_ms}")
                self.guard_cond.wait(remaining)

    # ---- 采集端 ----

    def submit_film(self, film_no, upper, lower, hold, guard):
        with self.lock:
            acq = self.acquire
            if acq is not None and (acq.dead.is_set() or acq.proc.poll() is not None):
                self._mark_acquire_dead(acq)
                raise Conflict(self._acquire_dead_message(acq))
            if self.held_film is not None:
                raise Conflict(
                    f"采集端停在片 {self.held_film} 的上/下行之间，"
                    "请先 POST /v1/acquisition/continue")
            resp = self._acq_cmd(
                f"FILM {film_no} {csv_row(upper)} {csv_row(lower)}")
            _, kv = parse_kv(resp)
            slot = int(kv["slot"])
            seq_now = int(kv.get("seq") or "0")
            rec = {
                "film_no": film_no,
                "slot": slot,
                "upper": upper,
                "lower": lower,
                "rows_written": ["upper"],
                "held": True,
                "guard": bool(guard),
                "guarded": bool(guard),
                "voided": False,
                "seq_after_start": seq_now,
                "seq_before": seq_now - 1 if seq_now > 0 else None,
            }
            self.films[film_no] = rec
            if guard:
                # 护槽：采集停在行间，该槽在下行写完前对验片封闭。
                self.held_film = film_no
                self._install_guard(slot, film_no, rec["seq_before"])
            elif hold:
                self.held_film = film_no
            else:
                self._write_lower(rec)
            return rec

    def _write_lower(self, rec):
        resp = self._acq_cmd("STEP")
        _, kv = parse_kv(resp)
        rec["rows_written"].append("lower")
        rec["held"] = False
        rec["complete"] = True
        rec["guarded"] = False
        self.held_film = None
        self.slot_last_complete[rec["slot"]] = rec["film_no"]
        # 整帧已落盘：开放同槽验片并唤醒所有等槽请求。
        self._clear_guard(rec["slot"])

    def continue_acquisition(self):
        with self.lock:
            if self.held_film is None:
                raise Conflict("采集端当前没有停在上下行之间的片")
            acq = self.acquire
            if acq is None or acq.dead.is_set() or acq.proc.poll() is not None:
                if acq is not None:
                    self._mark_acquire_dead(acq)
                    raise Conflict(self._acquire_dead_message(acq))
                raise Conflict("采集进程未运行；请 POST /v1/recover")
            rec = self.films.get(self.held_film)
            if rec is None or rec.get("voided"):
                self.held_film = None
                raise Conflict("采集暂停片记录已作废；请 POST /v1/recover")
            self._write_lower(rec)
            return rec

    def list_films(self):
        with self.lock:
            result = []
            for rec in self.films.values():
                view = dict(rec)
                view["guarded"] = (
                    rec.get("slot") is not None
                    and self.slot_guard[rec["slot"]] is not None)
                result.append(view)
            return {"films": result}

    # ---- 验片端 ----

    def start_inspection(self, film_no, hold, wait_ms=None):
        # 第一阶段：锁内做资源解析与串行化。
        # 片不存在/已作废是资源问题，优先于"验片端忙"返回 404，
        # 这样恢复后即使另有停在行间的验片，作废片送验仍按规约报 404。
        with self.lock:
            rec_film = self.films.get(film_no)
            if rec_film is None or rec_film.get("voided"):
                raise NotFound(f"片 {film_no} 未采集或已作废")
            if self.held_inspection is not None:
                raise Conflict(
                    f"验片端停在片 {self.held_inspection} 的上/下行之间，"
                    f"请先 POST /v1/inspections/{self.held_inspection}/continue")
            slot = rec_film["slot"]
        # 护槽等待在锁外：不阻塞其他请求。
        self.wait_slot(slot, wait_ms)
        # 第二阶段：重新取锁，确认状态后驱动常驻验片 ELF。
        with self.lock:
            rec_film = self.films.get(film_no)
            if rec_film is None or rec_film.get("voided"):
                raise NotFound(f"片 {film_no} 未采集或已作废")
            if self.held_inspection is not None:
                raise Conflict(
                    f"验片端停在片 {self.held_inspection} 的上/下行之间，"
                    f"请先 POST /v1/inspections/{self.held_inspection}/continue")
            resp = self.inspect.cmd(f"FILM {film_no}")
            rec = {"film_no": film_no, "slot": slot,
                   "rows": {}, "complete": False, "rescan": None}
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

    def continue_inspection(self, film_no, wait_ms=None):
        with self.lock:
            if self.held_inspection is None:
                raise Conflict("验片端当前没有停在上下行之间的片")
            if self.held_inspection != film_no:
                raise Conflict(
                    f"验片端停的是片 {self.held_inspection}，不是片 {film_no}")
            rec = self.inspections.get(film_no)
            slot = rec.get("slot") if rec else None
        self.wait_slot(slot, wait_ms)
        with self.lock:
            if self.held_inspection != film_no:
                raise Conflict(
                    f"验片端当前停的不是片 {film_no}（实际停在 "
                    f"{self.held_inspection}）")
            rec = self.inspections[film_no]
            self._read_lower(rec)
            return rec

    def get_inspection(self, film_no):
        with self.lock:
            rec = self.inspections.get(film_no)
            if rec is None:
                raise NotFound(f"片 {film_no} 没有验片记录")
            return rec

    # ---- 槽位排查 ----

    @staticmethod
    def _elf_status(elf):
        if elf is None:
            return {"pid": None, "alive": False, "dead": True,
                    "sigkilled": False, "exit_code": None}
        alive = elf.proc.poll() is None and not elf.dead.is_set()
        rc = elf.exit_code
        return {
            "pid": elf.pid,
            "alive": alive,
            "dead": not alive,
            "sigkilled": rc == -9,  # -9 = SIGKILL
            "exit_code": rc,
        }

    def slots_dump(self):
        with self.lock:
            # DUMP 只回显行标签，属于排查读，不受护槽门禁限制。
            resp = self.inspect.cmd("DUMP")
            _, kv = parse_kv(resp)
            acq_st = self._elf_status(self.acquire)
            insp_st = self._elf_status(self.inspect)
            slots = []
            guard_list = []
            dirty_list = []
            for i in range(GSB_SLOTS):
                upper_film = int(kv[f"s{i}u"])
                lower_film = int(kv[f"s{i}l"])
                guard = self.slot_guard[i]
                held_here = (
                    self.held_film is not None
                    and self.films.get(self.held_film, {}).get("slot") == i)
                # 脏槽片号：优先服务端在途写入者（护槽/暂停片），
                # 否则取物理撕裂时的上行标签（先写上行的新片）。
                writer = None
                if guard is not None:
                    writer = guard["film_no"]
                elif held_here:
                    writer = self.held_film
                torn = upper_film != lower_film
                dirty = guard is not None or torn
                dirty_film = writer if writer is not None else (
                    upper_film if torn else None)
                if guard is not None:
                    state = "guarded"
                elif torn:
                    state = "torn"
                elif upper_film == 0 and lower_film == 0:
                    state = "empty"
                else:
                    state = "complete"
                slot_obj = {
                    "slot": i,
                    "upper_film": upper_film,
                    "lower_film": lower_film,
                    "state": state,
                    "guarded": guard is not None,
                    "guard": guard is not None,
                    "guard_film_no": guard["film_no"] if guard else None,
                    "guard_film": guard["film_no"] if guard else None,
                    "dirty": dirty,
                    "dirty_film_no": dirty_film,
                    "dirty_film": dirty_film,
                }
                slots.append(slot_obj)
                if guard is not None:
                    guard_list.append({
                        "slot": i, "film_no": guard["film_no"],
                        "film": guard["film_no"]})
                if dirty:
                    dirty_list.append({
                        "slot": i,
                        "upper_film": upper_film,
                        "lower_film": lower_film,
                        "film_no": dirty_film,
                        "film": dirty_film,
                    })
            return {
                "slots": slots,
                # 两进程 PID（扁平 + 嵌套两种写法，便于排查脚本取用）
                "pids": {"acquire": acq_st["pid"],
                         "acquisition": acq_st["pid"],
                         "inspect": insp_st["pid"]},
                "acquire_pid": acq_st["pid"],
                "acquisition_pid": acq_st["pid"],
                "inspect_pid": insp_st["pid"],
                "acquire": acq_st,
                "acquisition": acq_st,
                "inspect": insp_st,
                "acquire_alive": acq_st["alive"],
                "acquisition_alive": acq_st["alive"],
                "inspect_alive": insp_st["alive"],
                "acquire_sigkilled": acq_st["sigkilled"],
                "acquire_killed": acq_st["sigkilled"],
                "acquisition_sigkilled": acq_st["sigkilled"],
                "acquisition_killed": acq_st["sigkilled"],
                "sigkilled": acq_st["sigkilled"],
                "acquire_exit_code": acq_st["exit_code"],
                "acquisition_exit_code": acq_st["exit_code"],
                "acquire_dead": self.acquire_dead,
                "acquisition_held": self.held_film,
                "inspection_held": self.held_inspection,
                "guard_slots": guard_list,
                "guards": guard_list,
                "dirty_slots": dirty_list,
            }

    # ---- 免重置恢复 ----

    def recover(self):
        """拉起新采集 ELF（--attach）接管原共享帧区。

        验片 ELF 不在此重启，PID 与在途验片记录（含已读上行）保留。
        """
        with self.lock:
            old_acq = self.acquire
            inspect_elf = self.inspect
            old_pid = old_acq.pid if old_acq is not None else None
            inspect_pid = inspect_elf.pid if inspect_elf is not None else None

            # 找到采集端停在行间的未完片（护槽片是其中一种）。
            incomplete_no = self.held_film
            rec = self.films.get(incomplete_no) if incomplete_no is not None else None
            slot = rec["slot"] if rec is not None else None
            seq_before = rec.get("seq_before") if rec is not None else None
            if slot is None:
                for i, guard in enumerate(self.slot_guard):
                    if guard is not None:
                        slot = i
                        incomplete_no = guard["film_no"]
                        seq_before = guard.get("seq_before")
                        rec = self.films.get(incomplete_no)
                        break

            # 该槽曝光前的最近完整旧片（用于把槽内容与轮转计数恢复回去）。
            prev_no = self.slot_last_complete[slot] if slot is not None else None
            prev = self.films.get(prev_no) if prev_no is not None else None
            if prev is not None and prev.get("voided"):
                prev = None

            # 幂等回收旧采集（SIGKILL 场景下它早已退出）；绝不触碰验片进程。
            if old_acq is not None:
                old_acq.stop()
            self.acquire = None

            new_acq = Elf(ACQUIRE_BIN, "acquire", attach=True,
                          on_exit=self._on_acquire_exit)
            self.acquire = new_acq

            restored = None
            voided = []
            if slot is not None:
                zero_row = csv_row([0] * ROW_LEN)
                target_seq = seq_before if seq_before is not None else slot
                if prev is not None:
                    # 把槽整体写回原完整旧片的两行（服务端保存了送采灰度）。
                    new_acq.cmd(
                        f"RESTORE {slot} {prev['film_no']} {target_seq} "
                        f"{csv_row(prev['upper'])} {csv_row(prev['lower'])} "
                        f"{incomplete_no or 0}")
                    restored = {"slot": slot, "film_no": prev["film_no"]}
                else:
                    # 该槽在未完片之前就是空槽：清零并回退轮转。
                    new_acq.cmd(
                        f"RESTORE {slot} 0 {target_seq} {zero_row} {zero_row} "
                        f"{incomplete_no or 0}")
                    restored = {"slot": slot, "film_no": None}

                # 未完片作废：之后送验按 404 处理。
                if rec is not None:
                    rec["voided"] = True
                    rec["held"] = False
                    rec["complete"] = False
                if incomplete_no is not None:
                    voided.append(incomplete_no)

                with self.guard_cond:
                    self.slot_guard[slot] = None
                    self.guard_cond.notify_all()
                self.held_film = None

            with self.guard_cond:
                self.acquire_dead = False
                self.acquire_exit_code = None
                self.guard_cond.notify_all()

            return {
                "status": "recovered",
                "old_acquire_pid": old_pid,
                "acquire_pid": new_acq.pid,
                "new_acquire_pid": new_acq.pid,
                "inspect_pid": inspect_pid,
                "inspect_pid_unchanged": inspect_elf is self.inspect
                and inspect_pid is not None,
                "voided_films": voided,
                "restored_slot": restored,
                "restored_slots": [restored] if restored else [],
            }


def inspection_view(rec):
    rows = [rec["rows"][k] for k in ("upper", "lower") if k in rec["rows"]]
    return {
        "film_no": rec["film_no"],
        "slot": rec.get("slot"),
        "complete": rec["complete"],
        "rescan": rec["rescan"],
        "rows": rows,
    }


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
    server_version = "GSBTrialScan/1.1"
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
                    "POST /v1/films {film_no, upper[8], lower[8], hold?, guard?}",
                    "POST /v1/acquisition/continue",
                    "GET  /v1/films",
                    "POST /v1/inspections {film_no, hold?, wait_ms?}",
                    "POST /v1/inspections/{film_no}/continue {wait_ms?}",
                    "GET  /v1/inspections/{film_no}",
                    "GET  /v1/inspections",
                    "GET  /v1/slots",
                    "POST /v1/recover",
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
            hold = truthy(body.get("hold")) or truthy(
                (qs.get("hold") or [None])[0])
            guard = truthy(body.get("guard")) or truthy(
                (qs.get("guard") or [None])[0])
            rec = ctl.submit_film(film_no, upper, lower, hold, guard)
            return 201, rec
        if method == "GET" and segs == ["v1", "films"]:
            return 200, ctl.list_films()
        if method == "POST" and segs == ["v1", "acquisition", "continue"]:
            self._body()  # 读尽请求体，保持 HTTP/1.1 连接可复用
            return 200, ctl.continue_acquisition()

        # 验片端
        if method == "POST" and segs == ["v1", "inspections"]:
            body = self._body()
            film_no = valid_film_no(body.get("film_no"))
            hold = truthy(body.get("hold")) or truthy(
                (qs.get("hold") or [None])[0])
            wait_ms = parse_wait_ms(body, qs)
            rec = ctl.start_inspection(film_no, hold, wait_ms)
            return 201, inspection_view(rec)
        if method == "GET" and segs == ["v1", "inspections"]:
            with ctl.lock:
                views = [inspection_view(r) for r in ctl.inspections.values()]
            return 200, {"inspections": views}
        if len(segs) == 3 and segs[:2] == ["v1", "inspections"]:
            film_no = self._path_film_no(segs[2])
            if method == "GET":
                return 200, inspection_view(ctl.get_inspection(film_no))
        if len(segs) == 4 and segs[:2] == ["v1", "inspections"] and segs[3] == "continue":
            film_no = self._path_film_no(segs[2])
            if method == "POST":
                body = self._body()
                wait_ms = parse_wait_ms(body, qs)
                return 200, inspection_view(
                    ctl.continue_inspection(film_no, wait_ms))

        # 帧区排查、恢复与复位
        if method == "GET" and segs == ["v1", "slots"]:
            return 200, ctl.slots_dump()
        if method == "POST" and segs == ["v1", "recover"]:
            self._body()
            return 200, ctl.recover()
        if method == "POST" and segs == ["v1", "reset"]:
            self._body()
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
