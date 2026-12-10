#!/usr/bin/env python3
"""
端到端场景测试：启动试扫服务，复现两种撕裂读结局。

场景 A：验片端读片 11 下行时，片 13 只覆写了槽的上行
        -> 两行都属 11，不标记重扫。
场景 B：验片端等片 13 整帧写完才读下行
        -> 上行属 11、下行属 13，即使灰度值完全相同也标记重扫。

用法：python3 tests/test_scenarios.py   （需先 make 出 bin/acquire、bin/inspect）
"""
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
APP = os.path.join(ROOT, "service", "app.py")
PORT = int(os.environ.get("TEST_PORT", "18080"))
BASE = f"http://127.0.0.1:{PORT}"

# 片 11 与片 13 用完全相同的灰度值，证明判定只看来源片号、不看数值
G11U = [100, 101, 102, 103, 104, 105, 106, 107]
G11L = [200, 201, 202, 203, 204, 205, 206, 207]
G12U = [110, 111, 112, 113, 114, 115, 116, 117]
G12L = [210, 211, 212, 213, 214, 215, 216, 217]


def req(method, path, body=None, expect=None):
    data = json.dumps(body).encode() if body is not None else None
    r = urllib.request.Request(BASE + path, data=data, method=method,
                               headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(r, timeout=10) as resp:
            status, payload = resp.status, json.loads(resp.read())
    except urllib.error.HTTPError as e:
        status, payload = e.code, json.loads(e.read())
    if expect is not None and status != expect:
        raise AssertionError(f"{method} {path} -> {status}（期望 {expect}）: {payload}")
    return status, payload


def check(cond, msg):
    if not cond:
        raise AssertionError(msg)
    print(f"  ok: {msg}")


def scenario_a():
    print("场景 A：读下行时片 13 只覆写了上行 -> 两行都属 11")
    req("POST", "/v1/reset", {}, 200)

    _, f11 = req("POST", "/v1/films",
                 {"film_no": 11, "upper": G11U, "lower": G11L}, 201)
    check(f11["slot"] == 0 and f11["rows_written"] == ["upper", "lower"],
          "片 11 整帧进槽 0")
    _, f12 = req("POST", "/v1/films",
                 {"film_no": 12, "upper": G12U, "lower": G12L}, 201)
    check(f12["slot"] == 1, "片 12 整帧进槽 1（两个槽轮转）")

    # 验片端先读 11 的上行，然后停在上下行之间
    _, insp = req("POST", "/v1/inspections", {"film_no": 11, "hold": True}, 201)
    check(insp["rows"][0]["source_film_no"] == 11
          and insp["rows"][0]["gray"] == G11U,
          "上行实读灰度来自片 11")
    check(insp["complete"] is False, "验片端停在上下行之间")

    # 采集端照常工作：片 13 开始曝光，只写了上行（也停在上下行之间）
    _, f13 = req("POST", "/v1/films",
                 {"film_no": 13, "upper": G11U, "lower": G11L, "hold": True}, 201)
    check(f13["slot"] == 0 and f13["held"] is True,
          "片 13 轮转到槽 0，只覆写上行")
    _, slots = req("GET", "/v1/slots", expect=200)
    s0 = slots["slots"][0]
    check(s0["upper_film"] == 13 and s0["lower_film"] == 11,
          "槽 0 撕裂：上行标签=13，下行标签=11")

    # 验片端此时读下行：仍是片 11 的下行
    _, done = req("POST", "/v1/inspections/11/continue", {}, 200)
    srcs = [r["source_film_no"] for r in done["rows"]]
    check(srcs == [11, 11], f"两行都属 11（实得 {srcs}）")
    check(done["rescan"] is False, "不标记重扫")

    # 采集端补写片 13 的下行，帧区恢复一致
    req("POST", "/v1/acquisition/continue", {}, 200)
    _, slots = req("GET", "/v1/slots", expect=200)
    check(slots["slots"][0]["lower_film"] == 13, "片 13 下行补写完成")


def scenario_b():
    print("场景 B：等片 13 整帧写完才读下行 -> 报 11、13，标记重扫")
    req("POST", "/v1/reset", {}, 200)

    req("POST", "/v1/films", {"film_no": 11, "upper": G11U, "lower": G11L}, 201)
    req("POST", "/v1/films", {"film_no": 12, "upper": G12U, "lower": G12L}, 201)

    _, insp = req("POST", "/v1/inspections", {"film_no": 11, "hold": True}, 201)
    check(insp["rows"][0]["source_film_no"] == 11, "上行实读灰度来自片 11")

    # 片 13 整帧写完（灰度值与片 11 完全相同）
    req("POST", "/v1/films", {"film_no": 13, "upper": G11U, "lower": G11L}, 201)

    _, done = req("POST", "/v1/inspections/11/continue", {}, 200)
    srcs = [r["source_film_no"] for r in done["rows"]]
    check(srcs == [11, 13], f"上行属 11、下行属 13（实得 {srcs}）")
    check(done["rows"][0]["gray"] == G11U, "上行灰度值与片 11 一致")
    check(done["rows"][1]["gray"] == G11L, "下行灰度值与片 11 下行完全相同")
    check(done["rescan"] is True, "灰度相同仍标记重扫（来源片号不符）")

    # 试扫后按送验片号查询
    _, got = req("GET", "/v1/inspections/11", expect=200)
    check([r["source_film_no"] for r in got["rows"]] == [11, 13]
          and got["rescan"] is True,
          "按片号 11 查到每行实读灰度与来源片号")


def scenario_guards():
    print("场景 C：暂停语义与错误处理")
    req("POST", "/v1/reset", {}, 200)
    req("POST", "/v1/films", {"film_no": 11, "upper": G11U, "lower": G11L,
                              "hold": True}, 201)
    st, body = req("POST", "/v1/films",
                   {"film_no": 12, "upper": G12U, "lower": G12L})
    check(st == 409, "采集端暂停时拒绝新片（409）")
    req("POST", "/v1/acquisition/continue", {}, 200)
    st, _ = req("POST", "/v1/acquisition/continue", {})
    check(st == 409, "无暂停片时 continue 报 409")
    st, _ = req("POST", "/v1/inspections", {"film_no": 99})
    check(st == 404, "验未采集的片报 404")
    st, _ = req("POST", "/v1/films",
                {"film_no": 12, "upper": [1, 2], "lower": G12L})
    check(st == 400, "灰度行长度不对报 400")
    st, _ = req("GET", "/v1/inspections/12")
    check(st == 404, "查无验片记录的片报 404")


def main():
    env = dict(os.environ, PORT=str(PORT), HOST="127.0.0.1")
    proc = subprocess.Popen([sys.executable, APP], env=env,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            text=True)
    try:
        for _ in range(100):
            try:
                req("GET", "/healthz", expect=200)
                break
            except Exception:
                time.sleep(0.1)
        else:
            raise RuntimeError("服务未就绪")
        scenario_a()
        scenario_b()
        scenario_guards()
        print("全部场景通过")
    except Exception:
        if proc.stdout:
            print("---- 服务输出 ----")
            print(proc.stdout.read())
        raise
    finally:
        proc.terminate()
        proc.wait(timeout=5)


if __name__ == "__main__":
    main()
