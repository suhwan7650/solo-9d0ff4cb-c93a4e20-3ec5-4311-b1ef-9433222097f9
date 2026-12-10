#!/usr/bin/env python3
"""
护槽 / 免重置恢复 端到端场景测试。

覆盖任务要求：
  D. guard=true 护槽：下行写完前同槽禁读、另一槽照常可验；
     无 wait_ms / 超时 -> 409；wait_ms 内补写下行 -> 返回实读结果；
     等待期间查槽、另一槽送验、补写下行互不阻塞。
  E. 续读传 wait_ms：等护槽片整帧写完后读到真实下行（来源片号如实）。
  F. 护槽行间采集 ELF 被 SIGKILL：在途等槽立即 409；恢复前读该槽 409；
     /v1/slots 显示两进程 PID、SIGKILL 状态与护槽/脏槽片号；
     停在行间的验片保留上行；POST /v1/recover 后验片 PID 不变、
     未完片 404、槽恢复曝光前状态、新片从该槽续轮转、旧片读回自身两行。
  G. 首张护槽片即被强杀：槽清空恢复，新片仍从该槽起转。
  H. 未强杀直接 recover：新采集 ELF 接管原帧区，目录/轮转/旧片全保留。

用法：python3 tests/test_guard_recovery.py   （需先 make）
"""
import json
import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
APP = os.path.join(ROOT, "service", "app.py")
PORT = int(os.environ.get("TEST_GUARD_PORT", "18081"))
BASE = f"http://127.0.0.1:{PORT}"

G11U = [100, 101, 102, 103, 104, 105, 106, 107]
G11L = [200, 201, 202, 203, 204, 205, 206, 207]
G12U = [110, 111, 112, 113, 114, 115, 116, 117]
G12L = [210, 211, 212, 213, 214, 215, 216, 217]
G13U = [300, 301, 302, 303, 304, 305, 306, 307]
G13L = [400, 401, 402, 403, 404, 405, 406, 407]
G14U = [500, 501, 502, 503, 504, 505, 506, 507]
G14L = [600, 601, 602, 603, 604, 605, 606, 607]
G21U = [700, 701, 702, 703, 704, 705, 706, 707]
G21L = [800, 801, 802, 803, 804, 805, 806, 807]


def req(method, path, body=None, expect=None, timeout=10):
    data = json.dumps(body).encode() if body is not None else None
    r = urllib.request.Request(
        BASE + path, data=data, method=method,
        headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(r, timeout=timeout) as resp:
            status, payload = resp.status, json.loads(resp.read())
    except urllib.error.HTTPError as e:
        status, payload = e.code, json.loads(e.read())
    if expect is not None and status != expect:
        raise AssertionError(
            f"{method} {path} -> {status}（期望 {expect}）: {payload}")
    return status, payload


def check(cond, msg):
    if not cond:
        raise AssertionError(msg)
    print(f"  ok: {msg}")


def wait_slots_predicate(pred, timeout=6.0, interval=0.05):
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        _, slots = req("GET", "/v1/slots", timeout=5)
        last = slots
        if pred(slots):
            return slots
        time.sleep(interval)
    raise AssertionError(f"slots 条件未满足，最后状态: {json.dumps(last, ensure_ascii=False)}")


def slot_of(slots, idx):
    return next(s for s in slots["slots"] if s["slot"] == idx)


def scenario_d_guard_wait():
    print("场景 D：guard 护槽、wait_ms 等待与并发不阻塞")
    req("POST", "/v1/reset", {}, 200)
    req("POST", "/v1/films",
        {"film_no": 11, "upper": G11U, "lower": G11L}, 201)
    req("POST", "/v1/films",
        {"film_no": 12, "upper": G12U, "lower": G12L}, 201)

    _, f13 = req("POST", "/v1/films",
                  {"film_no": 13, "upper": G13U, "lower": G13L,
                   "guard": True}, 201)
    check(f13["slot"] == 0 and f13["guard"] is True and f13["held"] is True
          and f13["rows_written"] == ["upper"],
          "guard 片 13 进槽 0，只写上行并保持护槽")

    _, slots = req("GET", "/v1/slots", expect=200)
    check(isinstance(slots["acquire_pid"], int) and slots["acquire_pid"] > 0
          and isinstance(slots["inspect_pid"], int) and slots["inspect_pid"] > 0
          and slots["acquire_pid"] != slots["inspect_pid"],
          "/v1/slots 给出两个不同的进程 PID")
    check(slots["acquire"]["alive"] is True
          and slots["acquire_sigkilled"] is False,
          "此时采集进程存活、无 SIGKILL 状态")
    s0 = slot_of(slots, 0)
    check(s0["guarded"] is True and s0["guard_film_no"] == 13
          and s0["dirty"] is True and s0["dirty_film_no"] == 13
          and s0["upper_film"] == 13 and s0["lower_film"] == 11,
          "槽 0 显示护槽片 13 与脏槽片号（上行 13/下行 11）")
    check(any(g["slot"] == 0 and g["film_no"] == 13
              for g in slots["guard_slots"]),
          "guard_slots 列出槽 0/片 13")

    # 另一槽照常可验
    _, insp12 = req("POST", "/v1/inspections", {"film_no": 12}, 201)
    check([r["source_film_no"] for r in insp12["rows"]] == [12, 12]
          and insp12["rows"][0]["gray"] == G12U,
          "护槽期间槽 1 的片 12 照常整帧验读")

    # 同槽读：未传 wait_ms -> 409（护槽片自身与旧片 11 都不行）
    st, body = req("POST", "/v1/inspections", {"film_no": 13})
    check(st == 409 and "wait_ms" in body.get("error", ""),
          f"护槽同槽送验未传 wait_ms 报 409（{body.get('error')}）")
    st, _ = req("POST", "/v1/inspections", {"film_no": 11})
    check(st == 409, "护槽期间读同槽旧片 11 也报 409")

    # wait_ms 超时 -> 409
    t0 = time.monotonic()
    st, _ = req("POST", "/v1/inspections",
                {"film_no": 13, "wait_ms": 250}, expect=None)
    elapsed = time.monotonic() - t0
    check(st == 409 and elapsed >= 0.18,
          f"wait_ms 超时报 409（耗时 {elapsed:.2f}s）")

    # 并发：一个长等待送验，期间查槽/另一槽送验/补写下行
    box = {}

    def waiter():
        try:
            st, body = req("POST", "/v1/inspections",
                           {"film_no": 13, "wait_ms": 8000},
                           timeout=20)
            box["st"], box["body"] = st, body
        except Exception as e:  # noqa: BLE001
            box["err"] = repr(e)

    t = threading.Thread(target=waiter, daemon=True)
    t.start()
    time.sleep(0.6)

    t0 = time.monotonic()
    st, slots_mid = req("GET", "/v1/slots", expect=200)
    dt = time.monotonic() - t0
    check(dt < 2.0 and slot_of(slots_mid, 0)["guard_film_no"] == 13,
          f"等待期间查槽不阻塞（{dt*1000:.0f}ms）")

    st, insp12b = req("POST", "/v1/inspections", {"film_no": 12}, expect=201)
    check(st == 201 and insp12b["rescan"] is False,
          "等待期间另一槽送验不阻塞且结果正常")

    _, cont = req("POST", "/v1/acquisition/continue", {}, 200)
    check(cont["film_no"] == 13 and "lower" in cont["rows_written"],
          "等待期间补写片 13 下行成功")

    t.join(10)
    check(not t.is_alive() and "err" not in box, f"等待线程正常返回: {box.get('err')}")
    check(box.get("st") == 201, f"wait_ms 内写完返回 201（实得 {box.get('st')} {box.get('body')}）")
    done = box["body"]
    srcs = [r["source_film_no"] for r in done["rows"]]
    check(done["complete"] is True and srcs == [13, 13]
          and done["rows"][0]["gray"] == G13U and done["rows"][1]["gray"] == G13L
          and done["rescan"] is False,
          "等待者读到片 13 整帧实读结果，两行同源、免重扫")

    _, slots_after = req("GET", "/v1/slots", expect=200)
    s0 = slot_of(slots_after, 0)
    check(s0["guarded"] is False and s0["guard_film_no"] is None
          and s0["upper_film"] == 13 and s0["lower_film"] == 13
          and slots_after["guard_slots"] == [],
          "写完后护槽解除，槽 0 两行标签均为 13")
    _, got = req("GET", "/v1/inspections/13", expect=200)
    check([r["source_film_no"] for r in got["rows"]] == [13, 13],
          "按片号查到片 13 的完整验片记录")


def scenario_e_continue_wait():
    print("场景 E：续读传 wait_ms，等护槽写完读真实下行")
    req("POST", "/v1/reset", {}, 200)
    req("POST", "/v1/films",
        {"film_no": 11, "upper": G11U, "lower": G11L}, 201)
    req("POST", "/v1/films",
        {"film_no": 12, "upper": G12U, "lower": G12L}, 201)

    _, insp = req("POST", "/v1/inspections", {"film_no": 11, "hold": True}, 201)
    check(insp["complete"] is False and insp["rows"][0]["source_film_no"] == 11
          and insp["rows"][0]["gray"] == G11U,
          "验片端读片 11 上行后停在行间")

    req("POST", "/v1/films",
        {"film_no": 13, "upper": G13U, "lower": G13L, "guard": True}, 201)

    box = {}

    def waiter():
        try:
            st, body = req("POST", "/v1/inspections/11/continue",
                           {"wait_ms": 8000}, timeout=20)
            box["st"], box["body"] = st, body
        except Exception as e:  # noqa: BLE001
            box["err"] = repr(e)

    t = threading.Thread(target=waiter, daemon=True)
    t.start()
    time.sleep(0.6)
    _, slots = req("GET", "/v1/slots", expect=200)
    check(slots["inspection_held"] == 11
          and slot_of(slots, 0)["guard_film_no"] == 13,
          "等待续读期间槽状态可见（验片停 11、护槽片 13）")
    req("POST", "/v1/acquisition/continue", {}, 200)
    t.join(10)
    check(not t.is_alive() and box.get("st") == 200,
          f"续读等待在补写后返回 200（{box}）")
    done = box["body"]
    srcs = [r["source_film_no"] for r in done["rows"]]
    check(srcs == [11, 13]
          and done["rows"][0]["gray"] == G11U
          and done["rows"][1]["gray"] == G13L
          and done["rescan"] is True,
          "续读等到整帧写完：上行保留片 11 实读、下行实读为片 13，标记重扫")


def scenario_f_sigkill_recover():
    print("场景 F：护槽行间 SIGKILL 强退 -> 立即 409 -> /v1/recover 免重置接管")
    req("POST", "/v1/reset", {}, 200)
    req("POST", "/v1/films",
        {"film_no": 11, "upper": G11U, "lower": G11L}, 201)
    req("POST", "/v1/films",
        {"film_no": 12, "upper": G12U, "lower": G12L}, 201)

    # 验片端先读片 11 上行并停住（这条上行必须在强退/恢复后保留）
    _, insp11 = req("POST", "/v1/inspections", {"film_no": 11, "hold": True}, 201)
    check(insp11["rows"][0]["gray"] == G11U, "片 11 上行已实读并保存在服务记录")

    _, slots_before = req("GET", "/v1/slots", expect=200)
    acq_pid_before = slots_before["acquire_pid"]
    insp_pid_before = slots_before["inspect_pid"]

    # 护槽片 13 轮转到槽 0，只写上行后停在行间。
    # 在途等槽者是片 11 那条停在行间的验片的"续读等待"。
    _, f13 = req("POST", "/v1/films",
                 {"film_no": 13, "upper": G13U, "lower": G13L, "guard": True}, 201)
    check(f13["slot"] == 0, "片 13 护槽进入槽 0")

    box = {}

    def waiter():
        try:
            st, body = req("POST", "/v1/inspections/11/continue",
                           {"wait_ms": 15000}, timeout=25)
            box["st"], box["body"] = st, body
        except Exception as e:  # noqa: BLE001
            box["err"] = repr(e)

    t = threading.Thread(target=waiter, daemon=True)
    t.start()
    time.sleep(0.6)  # 确保续读等待者已挂在护槽条件上

    _, slots = req("GET", "/v1/slots", expect=200)
    kill_pid = slots["acquire_pid"]
    check(kill_pid == acq_pid_before and kill_pid > 0, "从 /v1/slots 取得采集 PID")

    t_kill = time.monotonic()
    os.kill(kill_pid, signal.SIGKILL)

    t.join(10)
    wait_latency = time.monotonic() - t_kill
    check(not t.is_alive() and "err" not in box,
          f"在途续读等槽线程收到响应（{box.get('err')}）")
    check(box.get("st") == 409 and wait_latency < 5.0
          and "recover" in json.dumps(box.get("body"), ensure_ascii=False),
          f"SIGKILL 后在途等槽立即 409（{wait_latency:.2f}s，body={box.get('body')}）")

    slots_dead = wait_slots_predicate(lambda s: s["acquire"]["sigkilled"] is True)
    check(slots_dead["acquire_pid"] == acq_pid_before
          and slots_dead["acquire"]["alive"] is False
          and slots_dead["acquire"]["exit_code"] == -9
          and slots_dead["acquire_sigkilled"] is True
          and slots_dead["sigkilled"] is True,
          "/v1/slots 显示采集进程已被 SIGKILL（exit=-9）")
    check(slots_dead["inspect_pid"] == insp_pid_before,
          "强退期间常驻验片 ELF PID 不变")
    s0 = slot_of(slots_dead, 0)
    check(s0["upper_film"] == 13 and s0["lower_film"] == 11
          and (s0["guard_film_no"] == 13 or s0["dirty_film_no"] == 13),
          "槽 0 显示护槽/脏槽片号 13（物理上上行 13、下行 11）")
    check(any(d["slot"] == 0 and d["film_no"] == 13
              for d in slots_dead["dirty_slots"]),
          "dirty_slots 列出槽 0 的脏槽片 13")

    # 恢复前读该槽的各种路径一律 409
    st, _ = req("POST", "/v1/inspections", {"film_no": 13})
    check(st == 409, "恢复前送验护槽片 13 报 409")
    st, body = req("POST", "/v1/inspections", {"film_no": 13, "wait_ms": 5000})
    check(st == 409, "恢复前即使带 wait_ms 也立即 409（强退不可等）")
    st, _ = req("POST", "/v1/inspections/11/continue", {})
    check(st == 409, "恢复前续读停在槽 0 的验片报 409")
    st, _ = req("POST", "/v1/inspections/11/continue", {"wait_ms": 5000})
    check(st == 409, "恢复前带 wait_ms 续读同样立即 409")

    # 停在行间的验片保留上行（纯服务记录查询，不触碰槽读）
    st, got11 = req("GET", "/v1/inspections/11", expect=200)
    check(got11["complete"] is False and len(got11["rows"]) == 1
          and got11["rows"][0]["row"] == "upper"
          and got11["rows"][0]["source_film_no"] == 11
          and got11["rows"][0]["gray"] == G11U,
          "停在行间的验片保留片 11 上行实读")

    # 查槽本身仍可用（验片 ELF 只读挂接原帧区）
    st, _ = req("GET", "/v1/slots", expect=200)
    check(st == 200, "强退后 /v1/slots 仍可查询")

    # ---- POST /v1/recover ----
    st, rec = req("POST", "/v1/recover", {}, expect=200)
    check(rec["status"] == "recovered"
          and rec["acquire_pid"] != acq_pid_before
          and rec["new_acquire_pid"] == rec["acquire_pid"],
          f"recover 拉起新采集 ELF（旧 PID={acq_pid_before}，新 PID={rec['acquire_pid']}）")
    check(rec["inspect_pid"] == insp_pid_before
          and rec["inspect_pid_unchanged"] is True,
          "recover 全程未重启验片 ELF，PID 不变")
    check(rec["voided_films"] == [13], f"未完片 13 作废（{rec['voided_films']}）")
    check(rec["restored_slot"] == {"slot": 0, "film_no": 11},
          f"槽 0 恢复到曝光前完整旧片 11（{rec['restored_slot']}）")

    _, slots_rec = req("GET", "/v1/slots", expect=200)
    check(slots_rec["acquire_pid"] == rec["acquire_pid"]
          and slots_rec["acquire"]["alive"] is True
          and slots_rec["acquire_sigkilled"] is False,
          "恢复后新采集进程在线且无 SIGKILL 标记")
    check(slots_rec["inspect_pid"] == insp_pid_before,
          "恢复后验片 PID 仍与最初一致")
    s0 = slot_of(slots_rec, 0)
    check(s0["upper_film"] == 11 and s0["lower_film"] == 11
          and s0["guarded"] is False and s0["dirty"] is False
          and slots_rec["guard_slots"] == [],
          "槽 0 两行标签恢复为 11/11，护槽/脏槽清除")

    # 作废片送验 -> 404（即使片 11 的验片仍停在行间，资源判定优先）
    st, body = req("POST", "/v1/inspections", {"film_no": 13})
    check(st == 404, f"作废片 13 送验报 404（{body.get('error')}）")
    _, films_resp = req("GET", "/v1/films", expect=200)
    films = {f["film_no"]: f for f in films_resp["films"]}
    check(films[13]["voided"] is True, "GET /v1/films 中片 13 标记 voided")

    # 原停在行间的验片续读：读回恢复后的片 11 下行，两行都属 11、免重扫
    st, done11 = req("POST", "/v1/inspections/11/continue", {}, expect=200)
    srcs = [r["source_film_no"] for r in done11["rows"]]
    check(done11["complete"] is True and srcs == [11, 11]
          and done11["rows"][1]["gray"] == G11L and done11["rescan"] is False,
          "原保留上行的验片续读回片 11 自身两行，免重扫")
    _, got11b = req("GET", "/v1/inspections/11", expect=200)
    check([r["source_film_no"] for r in got11b["rows"]] == [11, 11]
          and [r["gray"] for r in got11b["rows"]] == [G11U, G11L]
          and got11b["rescan"] is False,
          "按片号复查片 11：两行灰度与来源均为自身")

    # 重验原完整旧片：同样读回自身两行
    _, re11 = req("POST", "/v1/inspections", {"film_no": 11}, 201)
    check([r["source_film_no"] for r in re11["rows"]] == [11, 11]
          and [r["gray"] for r in re11["rows"]] == [G11U, G11L]
          and re11["rescan"] is False,
          "恢复后重验片 11 读回自身两行且免重扫")

    # 新片仍从恢复的槽 0 续轮转
    _, f14 = req("POST", "/v1/films",
                 {"film_no": 14, "upper": G14U, "lower": G14L}, 201)
    check(f14["slot"] == 0, f"新片 14 仍从槽 0 续轮转（实得槽 {f14['slot']}）")
    _, insp14 = req("POST", "/v1/inspections", {"film_no": 14}, 201)
    check([r["source_film_no"] for r in insp14["rows"]] == [14, 14]
          and insp14["rescan"] is False,
          "新片 14 在槽 0 整帧可验")

    # 另一槽的完整旧片 12 始终未受影响
    _, insp12 = req("POST", "/v1/inspections", {"film_no": 12}, 201)
    check([r["source_film_no"] for r in insp12["rows"]] == [12, 12]
          and insp12["rows"][1]["gray"] == G12L,
          "槽 1 的片 12 恢复后仍读回自身两行")


def scenario_f2_fresh_wait_kill():
    print("场景 F2：全新送验带 wait_ms 等槽时采集被 SIGKILL -> 立即 409 后恢复")
    req("POST", "/v1/reset", {}, 200)
    req("POST", "/v1/films",
        {"film_no": 11, "upper": G11U, "lower": G11L}, 201)
    req("POST", "/v1/films",
        {"film_no": 12, "upper": G12U, "lower": G12L}, 201)
    _, slots_before = req("GET", "/v1/slots", expect=200)
    insp_pid_before = slots_before["inspect_pid"]
    req("POST", "/v1/films",
        {"film_no": 13, "upper": G13U, "lower": G13L, "guard": True}, 201)

    box = {}

    def waiter():
        try:
            st, body = req("POST", "/v1/inspections",
                           {"film_no": 13, "wait_ms": 15000}, timeout=25)
            box["st"], box["body"] = st, body
        except Exception as e:  # noqa: BLE001
            box["err"] = repr(e)

    t = threading.Thread(target=waiter, daemon=True)
    t.start()
    time.sleep(0.6)
    _, slots = req("GET", "/v1/slots", expect=200)
    os.kill(slots["acquire_pid"], signal.SIGKILL)
    t.join(10)
    check(not t.is_alive() and box.get("st") == 409,
          f"全新送验的在途等槽被强杀立即 409（{box}）")

    wait_slots_predicate(lambda s: s["acquire"]["sigkilled"] is True)
    st, _ = req("POST", "/v1/inspections", {"film_no": 13, "wait_ms": 3000})
    check(st == 409, "恢复前新送验仍 409")

    _, rec = req("POST", "/v1/recover", {}, expect=200)
    check(rec["voided_films"] == [13]
          and rec["inspect_pid"] == insp_pid_before,
          "F2 recover 作废 13 且验片 PID 不变")
    st, _ = req("POST", "/v1/inspections", {"film_no": 13})
    check(st == 404, "F2 作废片送验 404")
    _, re11 = req("POST", "/v1/inspections", {"film_no": 11}, 201)
    check([r["source_film_no"] for r in re11["rows"]] == [11, 11]
          and [r["gray"] for r in re11["rows"]] == [G11U, G11L],
          "F2 恢复后旧片 11 读回自身两行")
    _, f14 = req("POST", "/v1/films",
                 {"film_no": 14, "upper": G14U, "lower": G14L}, 201)
    check(f14["slot"] == 0, "F2 新片从槽 0 续轮转")


def scenario_g_first_guard_killed():
    print("场景 G：首张护槽片即被强杀 -> 空槽恢复，新片从该槽起转")
    req("POST", "/v1/reset", {}, 200)
    _, f21 = req("POST", "/v1/films",
                 {"film_no": 21, "upper": G21U, "lower": G21L, "guard": True}, 201)
    check(f21["slot"] == 0, "首张护槽片 21 占槽 0")
    _, slots = req("GET", "/v1/slots", expect=200)
    os.kill(slots["acquire_pid"], signal.SIGKILL)
    wait_slots_predicate(lambda s: s["acquire"]["sigkilled"] is True)

    _, rec = req("POST", "/v1/recover", {}, expect=200)
    check(rec["voided_films"] == [21] and rec["restored_slot"] ==
          {"slot": 0, "film_no": None},
          f"空槽恢复并作废片 21（{rec['restored_slot']}）")
    _, slots = req("GET", "/v1/slots", expect=200)
    s0 = slot_of(slots, 0)
    check(s0["upper_film"] == 0 and s0["lower_film"] == 0
          and s0["state"] == "empty",
          "槽 0 退回曝光前空状态")
    st, _ = req("POST", "/v1/inspections", {"film_no": 21})
    check(st == 404, "作废的首张片 21 送验报 404")
    _, f22 = req("POST", "/v1/films",
                 {"film_no": 22, "upper": G12U, "lower": G12L}, 201)
    check(f22["slot"] == 0, "新片 22 从槽 0 开始轮转")
    _, insp22 = req("POST", "/v1/inspections", {"film_no": 22}, 201)
    check([r["source_film_no"] for r in insp22["rows"]] == [22, 22],
          "片 22 可正常整帧验读")


def scenario_h_recover_clean_takeover():
    print("场景 H：未强退直接 recover，新采集 ELF 接管原帧区")
    req("POST", "/v1/reset", {}, 200)
    req("POST", "/v1/films",
        {"film_no": 11, "upper": G11U, "lower": G11L}, 201)
    req("POST", "/v1/films",
        {"film_no": 12, "upper": G12U, "lower": G12L}, 201)
    _, before = req("GET", "/v1/slots", expect=200)
    acq_pid, insp_pid = before["acquire_pid"], before["inspect_pid"]

    _, rec = req("POST", "/v1/recover", {}, expect=200)
    check(rec["acquire_pid"] != acq_pid and rec["inspect_pid"] == insp_pid,
          "recover 换了采集 PID、验片 PID 不变")
    _, slots = req("GET", "/v1/slots", expect=200)
    check(slot_of(slots, 0)["upper_film"] == 11
          and slot_of(slots, 0)["lower_film"] == 11
          and slot_of(slots, 1)["lower_film"] == 12,
          "接管后原帧区目录与槽内容完整保留")
    _, insp11 = req("POST", "/v1/inspections", {"film_no": 11}, 201)
    check([r["source_film_no"] for r in insp11["rows"]] == [11, 11],
          "接管后旧片 11 照常读回自身两行")
    _, f13 = req("POST", "/v1/films",
                 {"film_no": 13, "upper": G13U, "lower": G13L}, 201)
    check(f13["slot"] == 0, "轮转计数延续：第 3 片仍进槽 0")


def scenario_i_query_params():
    print("场景 I：guard / wait_ms 支持 query 参数")
    req("POST", "/v1/reset", {}, 200)
    req("POST", "/v1/films",
        {"film_no": 11, "upper": G11U, "lower": G11L}, 201)
    req("POST", "/v1/films",
        {"film_no": 12, "upper": G12U, "lower": G12L}, 201)
    # query 形式开 guard
    st, f13 = req("POST", "/v1/films?guard=true",
                  {"film_no": 13, "upper": G13U, "lower": G13L})
    check(st == 201 and f13["guard"] is True, "?guard=true 生效")
    # query 形式 wait_ms 超时
    t0 = time.monotonic()
    st, _ = req("POST", "/v1/inspections?wait_ms=200", {"film_no": 13})
    check(st == 409 and time.monotonic() - t0 >= 0.15,
          "?wait_ms=200 超时返回 409")
    # 非法 wait_ms -> 400
    st, _ = req("POST", "/v1/inspections", {"film_no": 13, "wait_ms": "soon"})
    check(st == 400, "非法 wait_ms 报 400")
    req("POST", "/v1/acquisition/continue", {}, 200)


def main():
    log = tempfile.NamedTemporaryFile(prefix="gsb_guard_service_", suffix=".log",
                                      delete=False)
    log.close()
    env = dict(os.environ, PORT=str(PORT), HOST="127.0.0.1")
    with open(log.name, "wb") as logf:
        proc = subprocess.Popen([sys.executable, "-I", APP], env=env,
                                stdout=logf, stderr=subprocess.STDOUT,
                                cwd=ROOT)
        try:
            for _ in range(100):
                try:
                    req("GET", "/healthz", expect=200)
                    break
                except Exception:
                    time.sleep(0.1)
            else:
                raise RuntimeError("服务未就绪")
            scenario_d_guard_wait()
            scenario_e_continue_wait()
            scenario_f_sigkill_recover()
            scenario_f2_fresh_wait_kill()
            scenario_g_first_guard_killed()
            scenario_h_recover_clean_takeover()
            scenario_i_query_params()
            print("全部护槽/恢复场景通过")
        except Exception:
            print("---- 服务日志尾部 ----")
            try:
                with open(log.name, "rb") as f:
                    data = f.read().decode("utf-8", "replace")
                print("\n".join(data.splitlines()[-80:]))
            except Exception as e:  # noqa: BLE001
                print(f"(读取日志失败: {e})")
            raise
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)
            try:
                os.unlink(log.name)
            except OSError:
                pass


if __name__ == "__main__":
    main()
