# 灰阶片试扫服务（trial-scan）

抽验灰阶片时，两条色带（上/下两行）的读数偶尔对不上。本服务复现问题现场，
帮助检定员查明**验片程序实际读的是哪张片**，从而决定是否重扫。

## 问题模型

- **采集进程**（`bin/acquire`，Linux ELF）逐张接收片号和上/下两行灰度，
  轮流转用 **两个共享帧槽**（POSIX 共享内存）：第 11 片进槽 0、第 12 片进槽 1、
  第 13 片又进槽 0……每写一行，连同该行灰度一起写入**片号标签**。
- **验片进程**（`bin/inspect`，Linux ELF）按送验片号查片号目录，
  读该片**原来的槽**——即使槽内容已被后来的片部分覆写。
- 两端都可以**停在上/下行之间**，另一端照常读写（API 的 `hold` / `continue`）。
- 试扫后按送验片号查询每行**实读灰度**和**来源片号**；
  任一行的来源不是送验片号，即标记**重扫**——即使灰度数值完全相同。

典型结局（11、12、13 依次曝光，验片端先读 11 的上行）：

| 读下行的时机 | 上行来源 | 下行来源 | 结论 |
| --- | --- | --- | --- |
| 13 只覆写了上行 | 11 | 11 | 两行同属 11，不重扫 |
| 等 13 整帧写完 | 11 | 13 | 来源不符，**重扫**（灰度相同也报） |

## 目录结构

```
elf/        采集/验片 ELF 样例源码（shared.h 为共享帧区布局）
bin/        预编译的 Linux ELF 样例（make 生成）
service/    试扫 HTTP 服务（仅 Python 标准库）
tests/      端到端场景测试
scripts/    curl 演示脚本
Dockerfile / docker-compose.yml
```

## 启动

Docker Compose：

```bash
docker compose up -d --build     # 服务监听 8080
```

本地（需先编译 ELF）：

```bash
make                             # 产出 bin/acquire、bin/inspect
python3 service/app.py           # PORT 环境变量可改端口，默认 8080
```

## API

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/v1/films` | 送采一张片：`{"film_no":11,"upper":[8个0..65535],"lower":[...],"hold":false}`；`hold:true` 时采集端停在上下行之间 |
| POST | `/v1/acquisition/continue` | 采集端补写暂停片的下行 |
| GET | `/v1/films` | 已送采的片（含槽号、已写行） |
| POST | `/v1/inspections` | 送验：`{"film_no":11,"hold":true}` 读上行后停住 |
| POST | `/v1/inspections/{片号}/continue` | 验片端读下行，完成验片 |
| GET | `/v1/inspections/{片号}` | 按送验片号查每行实读灰度、来源片号与 `rescan` 标记 |
| GET | `/v1/inspections` | 全部验片记录 |
| GET | `/v1/slots` | 各槽当前的行片号标签（排查用） |
| POST | `/v1/reset` | 清空帧区与全部记录，重启两个进程 |

验片结果示例（场景 B）：

```json
{
  "film_no": 11,
  "complete": true,
  "rescan": true,
  "rows": [
    {"row": "upper", "slot": 0, "source_film_no": 11, "gray": [100,101,102,103,104,105,106,107]},
    {"row": "lower", "slot": 0, "source_film_no": 13, "gray": [200,201,202,203,204,205,206,207]}
  ]
}
```

约束：每行固定 8 个灰度采样点（0..65535）；片号目录容量 64；
同一时刻采集端、验片端各只能有一张片停在上下行之间（违反返回 409）。

## 复现两种结局

```bash
./scripts/demo.sh            # 需服务已启动，BASE 环境变量可改地址
make test                    # 或直接跑端到端断言
```

场景 A（`tests/test_scenarios.py` 中有完整断言）：

1. `POST /v1/films` 片 11、12（整帧）
2. `POST /v1/inspections {"film_no":11,"hold":true}` —— 验片端读上行后停住
3. `POST /v1/films` 片 13 带 `"hold":true` —— 只覆写槽 0 的上行
4. `POST /v1/inspections/11/continue` —— 下行仍属 11 → `rescan:false`

场景 B：第 3 步片 13 不带 `hold`（整帧写完），第 4 步下行属 13 → `rescan:true`。

## 说明

- 帧区用 POSIX 共享内存（`/dev/shm/gsb_trial_scan`），采集进程为属主，
  启动时重建；验片进程只读挂接。
- 服务把对两个进程的命令串行化，撕裂效果完全由 API 调用顺序决定，
  因此两种结局可稳定复现。
- 每个槽的上/下行各有独立的片号标签：覆写只动一行时，
  另一行的标签仍是旧片号——这正是判定"哪一行属于别片"的依据。
