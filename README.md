# 灰阶片试扫服务（trial-scan）

抽验灰阶片时，两条色带（上/下两行）的读数偶尔对不上。本服务复现问题现场，
帮助检定员查明**验片程序实际读的是哪张片**，从而决定是否重扫。

## 问题模型

- **采集进程**（`bin/acquire`，Linux ELF）逐张接收片号和上/下两行灰度，
  轮流转用 **两个共享帧槽**（POSIX 共享内存）：第 11 片进槽 0、第 12 片进槽 1、
  第 13 片又进槽 0……每写一行，连同该行灰度一起写入**片号标签**。
- **验片进程**（`bin/inspect`，Linux ELF）按送验片号查片号目录，
  读该片"原来的槽"——即使槽内容已被后来的片部分覆写。
- 两端都可以**停在上/下行之间**，另一端照常读写（API 的 `hold` / `continue`）。
- 试扫后按送验片号查询每行**实读灰度**和**来源片号**；
  任一行的来源不是送验片号，即标记**重扫**——即使灰度数值完全相同。

在基础撕裂模型之上，本版本增加两项检定员需要的能力：

1. **护槽（guard）**：`POST /v1/films` 带 `"guard": true` 时，护槽片写完上行、
   补写下行之前，**同槽的验片读一律封闭**，另一个槽照常可验；
   送验与续读可带 `wait_ms` 等待整帧写完。
2. **免重置恢复（recover）**：护槽停在行间时采集 ELF 被 SIGKILL 强杀，
   在途等槽立即 409、恢复前读该槽也 409；`POST /v1/recover` 拉起
   `acquire --attach` 新进程**接管原共享帧区**，常驻验片 ELF 的 PID 全程不变，
   未完片作废（送验 404）、受影响槽恢复到曝光前状态、新片仍从该槽续轮转，
   原完整旧片续读或重验都读回自身两行、免重扫。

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
tests/      端到端场景测试（test_scenarios.py 基础场景；test_guard_recovery.py 护槽/恢复）
scripts/    curl 演示脚本（demo.sh 撕裂两结局；demo_guard.sh 护槽/强退/恢复）
Dockerfile / docker-compose.yml
```

## 启动

Docker Compose：

```bash
docker compose up -d --build     # 服务监听 8080
curl http://127.0.0.1:8080/healthz
```

本地（需先编译 ELF）：

```bash
make                             # 产出 bin/acquire、bin/inspect
python3 service/app.py           # PORT 环境变量可改端口，默认 8080
```

测试：

```bash
make test                        # 基础撕裂/暂停场景（tests/test_scenarios.py）
python3 tests/test_guard_recovery.py   # 护槽、wait_ms、SIGKILL、recover 全链路
# 或： make test-guard
./scripts/demo.sh                # 基础两种撕裂结局（需服务已启动）
./scripts/demo_guard.sh          # 护槽等待 + SIGKILL + 免重置恢复演示
```

> `demo_guard.sh` 的强退段在**本机直接启动服务**（`python3 service/app.py`）
> 时可直接用 `/v1/slots` 给出的 PID `kill -9`。在 Docker Compose 下，
> 容器内 PID 与宿主机不同命名空间，可在容器内执行
> `docker compose exec trial-scan kill -9 <acquire_pid>`，或在容器网络内跑测试。

## API

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/v1/films` | 送采一张片：`{"film_no":11,"upper":[8个0..65535],"lower":[...],"hold":false,"guard":false}`；`hold:true` 时采集端停在上下行之间；`guard:true` 开启护槽（见下） |
| POST | `/v1/acquisition/continue` | 采集端补写暂停/护槽片的下行，护槽随即开放并唤醒等待者 |
| GET | `/v1/films` | 已送采的片（含槽号、已写行、`guard`、`voided`、`guarded`） |
| POST | `/v1/inspections` | 送验：`{"film_no":11,"hold":true,"wait_ms":5000}` 读上行后停住；`wait_ms` 可选 |
| POST | `/v1/inspections/{片号}/continue` | 验片端读下行，完成验片；请求体可带 `{"wait_ms":5000}` |
| GET | `/v1/inspections/{片号}` | 按送验片号查每行实读灰度、来源片号与 `rescan` 标记 |
| GET | `/v1/inspections` | 全部验片记录 |
| GET | `/v1/slots` | 各槽行片号标签、两进程 PID、采集 SIGKILL 状态、护槽/脏槽片号（见下） |
| POST | `/v1/recover` | 拉起新采集 ELF（`--attach`）接管原共享帧区，作废未完片并恢复受影响槽；验片进程不重启 |
| POST | `/v1/reset` | 清空帧区与全部记录，重启**两个**进程（旧行为） |

约束：每行固定 8 个灰度采样点（0..65535）；片号目录容量 64；
同一时刻采集端、验片端各只能有一张片停在上下行之间（违反返回 409）。

`guard` 与 `wait_ms` 也支持 query 形式（`/v1/films?guard=true`、
`/v1/inspections?wait_ms=200`）。`wait_ms` 为 0..600000 的非负整数毫秒。

## 护槽语义

- `POST /v1/films` 不带 `guard`（或缺省）时行为与旧版完全一致：
  `hold:false` 请求内连续写完上下两行；`hold:true` 停在行间，同槽读照旧允许。
- `guard:true` 等价于"写完上行后停在行间并给该槽加护"：
  - 护槽期间，任何对**该槽**的实际验片读（`POST /v1/inspections` 送验、
    `POST /v1/inspections/{n}/continue` 续读）在门禁处等待/拒绝；
    `GET /v1/slots` 的 DUMP 标签排查与 `GET /v1/films` 不受限。
  - 未传 `wait_ms`：立即 `409`。
  - 传了 `wait_ms`：请求在服务端条件变量上等待该槽整帧写完；
    期间 `POST /v1/acquisition/continue` 补写下行会立即唤醒等待者，
    等待者随后发出真实读命令并返回**实读结果**（状态码 201/200）。
  - 超过 `wait_ms` 仍未写完：`409`。
  - 等待发生在全局串行锁之外（独立条件变量），因此等待期间
    补写下行、`GET /v1/slots`、对**另一槽**的送验都不会被阻塞。
- 护槽在 `acquisition/continue` 成功写下行后解除；响应记录与
  `/v1/slots` 的 `guard_slots` 同步清除。

## 强退与免重置恢复

复现（`tests/test_guard_recovery.py` 场景 F）：

1. 片 11、12 整帧入槽 0、槽 1；`POST /v1/inspections {"film_no":11,"hold":true}`
   读走槽 0 上行（服务保留该上行记录，验片 ELF 停在片 11 会话上）。
2. `POST /v1/films` 片 13 带 `"guard":true` → 轮转到槽 0，只写上行，
   槽 0 物理撕裂为 上行标签 13 / 下行标签 11。
3. 对片 11 的续读带 `wait_ms` 在途等待；从 `GET /v1/slots` 取
   `acquire_pid`，`kill -9 <pid>`。
4. 在途等待**立即**收到 `409`；之后到恢复前，读槽 0 的送验/续读
   （带不带 `wait_ms`）一律 `409`。

`GET /v1/slots` 在强退后返回（节选）：

```json
{
  "acquire_pid": 931,
  "inspect_pid": 934,
  "pids": {"acquire": 931, "inspect": 934},
  "acquire": {"pid": 931, "alive": false, "sigkilled": true, "exit_code": -9},
  "inspect": {"pid": 934, "alive": true, "sigkilled": false, "exit_code": null},
  "acquire_sigkilled": true,
  "slots": [
    {"slot": 0, "upper_film": 13, "lower_film": 11, "state": "guarded",
     "guarded": true, "guard_film_no": 13, "dirty": true, "dirty_film_no": 13},
    {"slot": 1, "upper_film": 12, "lower_film": 12, "state": "complete",
     "guarded": false, "guard_film_no": null, "dirty": false, "dirty_film": null}
  ],
  "guard_slots": [{"slot": 0, "film_no": 13}],
  "dirty_slots": [{"slot": 0, "upper_film": 13, "lower_film": 11, "film_no": 13}],
  "acquisition_held": 13,
  "inspection_held": 11
}
```

`POST /v1/recover` 的处理：

1. 幂等回收旧采集进程（SIGKILL 时它早已退出），**不触碰验片进程**；
2. 以 `bin/acquire --attach` 启动新采集 ELF，挂接同名 POSIX 共享帧区
   （不 unlink、不 memset），沿用目录与轮转计数；
3. 找到采集端停在行间的未完片（即护槽片）：
   - 把它占用的槽用服务端保存的**曝光前最近完整旧片**两行灰度/标签整体写回
     （`RESTORE` 命令）；若该槽曝光前为空则清零；
   - 把轮转计数 `seq` 回退到该未完片开始之前，使**新片仍从该槽续轮转**；
   - 清掉未完片的目录项并把服务记录标记 `voided`；
4. 清除护槽标记并唤醒所有等待者状态位；返回新旧采集 PID、不变的验片 PID、
   作废片号与恢复的槽/旧片号。

恢复后：

- 作废片（如 13）再送验：`404 {"error": "片 13 未采集或已作废"}`；
- 原先停在行间的验片（片 11）`POST /v1/inspections/11/continue`
  读回恢复后的自身下行，连同已保留的上行得到 `[11,11]`、`rescan:false`；
  重新 `POST /v1/inspections {"film_no":11}` 同样读回自身两行；
- 新片（如 14）分配到被恢复的槽 0；另一槽的完整旧片不受影响；
- 验片 ELF 的 PID 在强退前后与 recover 后完全一致。

`POST /v1/reset` 仍是"推倒重来"：停止并重启两个 ELF、删除并重建共享帧区、
清空全部记录。日常试扫流程在采集意外强退后应使用 `/v1/recover` 而非 reset，
以保住已采完整片与在途验片上行。

## 验片结果示例（场景 B）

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

## 复现两种撕裂结局

```bash
./scripts/demo.sh            # 需服务已启动，BASE 环境变量可改地址
make test                    # 或直接跑端到端断言
python3 tests/test_guard_recovery.py   # 护槽/强退/恢复断言
```

场景 A（`tests/test_scenarios.py` 中有完整断言）：

1. `POST /v1/films` 片 11、12（整帧）
2. `POST /v1/inspections {"film_no":11,"hold":true}` —— 验片端读上行后停住
3. `POST /v1/films` 片 13 带 `"hold":true` —— 只覆写槽 0 的上行
4. `POST /v1/inspections/11/continue` —— 下行仍属 11 → `rescan:false`

场景 B：第 3 步片 13 不带 `hold`（整帧写完），第 4 步下行属 13 → `rescan:true`。

## 说明

- 帧区用 POSIX 共享内存（`/dev/shm/gsb_trial_scan`），采集进程为属主，
  启动时创建（reset）或以 `--attach` 接管（recover）；验片进程只读挂接。
- 服务把对两个进程的命令串行化，撕裂效果完全由 API 调用顺序决定，
  因此两种结局可稳定复现；护槽等待在锁外等待条件变量，并发行为可复现。
- 每个槽的上/下行各有独立的片号标签：覆写只动一行时，
  另一行的标签仍是旧片号——这正是判定"哪一行属于别片"的依据。
