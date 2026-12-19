# boardhid

Cardputer Adv 板卡（通过 USB 模拟键盘鼠标的硬件）的主机侧驱动包。它把
bazaar-ai-advisor `host/` 里"控制硬件模拟键鼠"的能力抽成独立包，各项目
`pip install` 后直接使用。

包含九个模块，模块名与公开名字和原仓库一致：

| 模块 | 内容 |
| --- | --- |
| `clock` | `Clock`（墙钟适配）、`VirtualClock`（可手动推进的复现时钟） |
| `gateway` | `Gateway`：协议 v1 主机侧，唯一控制权持有者；`load_cmd_validator`、`PROTOCOL_V`、`TRANSPORT_LOST` 与各超时常量 |
| `transport` | `InProcessTransport`（进程内延迟线）、`TcpTransport`（JSON Lines over TCP/TLS）、`TlsListenerTransport`（板卡拨入主机的 mutual TLS 监听端）、`serve_board`、`encode_line` |
| `pairing` | `load_pairing`、`server_context`、`device_id_of`、`certificate_fingerprint`：读取 wow-ai-assistant `tools.pair` 生成的配对材料并建立 TLS 服务端上下文 |
| `boardlog` | `BoardLogListener`：板卡无串口时发的 UDP 日志（每报文一个 JSON 对象） |
| `boards` | `VirtualBoard`：协议 v1 设备侧的进程内实现（测试与仿真用） |
| `rawinput` | `RawInputMonitor` / `RawInputEvent` / `classify`：Windows Raw Input 监视，标注每个键鼠事件来自板卡、软件注入还是操作者；`AliveMonitor`（fail-closed 停机守卫包装）、`is_foreign_input`（"哪些事件必须让运行停下"的唯一判断）、`BOARD_MATCH`、`SILENT_LIMIT_MS` |
| `sendinput` | `SendInputBackend` / `SendInputRefused`：仅限台架的 SendInput 鼠标后端（移动、左键、滚轮） |
| `gain` | `measure_gain` 等指针增益测量与操作者接管守卫 |

Windows 专属模块：`rawinput` 带不可用守卫（`_AVAILABLE`）——在非 Windows 或 32 位
Python 上可以 `import boardhid`，`devices()` 返回空，`RawInputMonitor.start()`
抛 `OSError`；`sendinput` 没有守卫，导入不受影响，但在非 Windows 上调用会因
`ctypes.windll` 不存在抛 `AttributeError`（沿用抽离前的实现，不加守卫）。


固件源码维护入口：[Cardputer Adv 固件、构建和离线测试](firmware/cardputer_adv/README.md)。

## 安装

```bash
python -m pip install git+https://github.com/vc1235-ui/boardhid.git   # 需要 PATH 上有 git
```

本地开发：克隆仓库后，在仓库根目录执行 `python -m pip install -e .`。

依赖只有 `jsonschema>=4.18`。需要 Python >= 3.12。环境里没有 setuptools 时，
安装会走构建隔离、临时下载 setuptools，需要能联网；离线环境请预装
`setuptools>=77`（或改用已构建好的 wheel）。

包的初始化是惰性的：`import boardhid` 不会预先导入任何子模块。`from boardhid import Gateway`
这类写法对 `boardhid.__all__` 里的 32 个名字都可用。要按子模块使用（例如
`boardhid.rawinput.RawInputMonitor`），请显式写 `import boardhid.rawinput` 或
`from boardhid import rawinput`；只写 `import boardhid` 之后直接访问
`boardhid.rawinput` 会得到 `AttributeError`。

## 最小用法

板卡是 TLS 客户端，主动拨号到主机；主机监听。典型序列（参数名以源码为准）；
标注"真板专用"的两行换成进程内等价物后，这条序列在
`tests/test_gateway.py` 的 `ReadmeMinimalUsageTest` 里有可执行对照版——
改这里的步骤必须同步改它：

```python
from boardhid import (AliveMonitor, BOARD_MATCH, Clock, Gateway,
                      RawInputMonitor, TlsListenerTransport, is_foreign_input)

PAIRING_DIR = ...  # wow-ai-assistant 的 `python -m tools.pair` 生成的目录（pairing.json 所在处）

transport = TlsListenerTransport(PAIRING_DIR)   # ← 真板专用：host/port 取自 pairing.json
gateway = Gateway(Clock(), transport, device_id="adv-A", enabled=True)
raw_monitor = RawInputMonitor(BOARD_MATCH)      # ← 真板专用：板卡需插在 USB 上
monitor = AliveMonitor(raw_monitor)             # 停机守卫：监视器失效时抛异常

class Sink:
    def receive(self, line):
        gateway.receive(line)                   # 板卡的每一行都交给 gateway

transport.bind_host(Sink())
transport.start()                               # 监听，port 是 0 时此刻才定型
raw_monitor.start()

hello = transport.wait_hello(15.0)              # 阻塞等板卡拨入并完成 hello
gateway.receive(hello)                          # wait_hello 消费掉了 hello，手动转交

gateway.arm()                                   # 操作者授权；需五个健康分量全绿
while gateway.armed and not gateway.stopped:    # 周期性驱动：
    transport.pump()                            #   板卡行 -> gateway
    for event in gateway.poll():                #   armed/ack/stopped 与超时事件
        ...
    if any(is_foreign_input(event) for event in monitor.poll()):
        break                                   # 外来输入：停止发命令并收权
    seq = gateway.send({"type": "mouse_move", "dx": 10, "dy": 0}, budget_ms=100)
    ...

gateway.stop("operator")                        # 收权：幂等、可重复
raw_monitor.stop()
transport.close()
```

### 没有真板时的进程内等价物

与 `tests/test_gateway.py::ReadmeMinimalUsageTest` 同款接线（改上面的步骤必须同步改它）：

```python
from boardhid import AliveMonitor, Gateway, InProcessTransport, VirtualBoard, VirtualClock

clock = VirtualClock()                       # 时间只随 advance() 前进，轨迹可复现
board = VirtualBoard(clock)                  # ← 代替真板
transport = InProcessTransport(clock)        # ← 代替 TlsListenerTransport(PAIRING_DIR)
gateway = Gateway(clock, transport, device_id=board.device_id, enabled=True)

class QuietMonitor:                          # ← 代替 RawInputMonitor：任何带
    error = None                             #    error / poll() / silent_for_ms 的对象
    def silent_for_ms(self, now_ms):
        return 0
    def poll(self):
        return []

monitor = AliveMonitor(QuietMonitor())       # 守卫包装照旧

class Sink:
    def receive(self, line):
        gateway.receive(line)                # hello/tick 都经 Sink 自动转交 gateway

transport.bind_host(Sink())
transport.bind_board(board)
transport.start_board()                      # ← 代替 transport.start() + wait_hello()：
                                             #    hello 在这里已经转交，没有 wait_hello 这步
```

之后的 `arm()`、`pump()`/`poll()` 循环、`send(...)`、`stop()` 与真板路径完全相同；
`InProcessTransport` 没有 `close()`，收权后不再驱动即可。

### `gateway.poll()` 的事件

`poll()` 返回并清空待处理事件；每个事件都是 dict，公共键为 `at_ms`（事件时钟毫秒）、
`kind`、`session`、`epoch`：

| `kind` | 附加键 | 含义 |
| --- | --- | --- |
| `device` | `state`：`disarmed` / `armed` / `stopped`；`reason`（仅 `stopped`） | hello 采纳会话（disarmed）、arm 确认（armed）、停止（stopped）。`reason` 取自停机来源：`operator`、`transport_lost`、`link_lost`、`arm_timeout`、`accepted_timeout`、`done_timeout`、`reconnect`、`<component>_stale`（capture/focus/takeover/core/gateway），或板卡 stopped 行自带的 reason |
| `ack` | `seq`、`phase`：`accepted` / `done` / `rejected`；`reason`（仅 `rejected`） | 在途命令的回执。`rejected` 的 `reason` 是板卡拒绝原因：`not_armed`、`ticket_unknown`、`ticket_expired`、`op_violates_schema`、`seq_gap`、`seq_conflict`、`seq_replay` |

传输断链时，`TlsListenerTransport`/`TcpTransport` 把哨兵 `TRANSPORT_LOST`（字符串
`"transport_lost"`）恰好一次地交给 `receive()`，gateway 据此停机（reason
`transport_lost`）；不匹配当前 session/epoch 的行、未知 `kind` 一律忽略。

`measure_gain(send_move, cursor_pos, steps, samples, settle_ms, guard=None,
bounds=None, margin_px=40)` 用于实测指针增益：板卡发的是相对移动，Windows
指针球面放大倍数随步长漂移，runner 的光标跳变接管判据需要它来预测移动后位置。
`send_move(dx, dy)` 由调用方提供（发一条 `mouse_move` 并阻塞到 done ack），
`cursor_pos()` 读屏幕光标；返回每步一个 dict（`step`/`dx_samples`/`dy_samples`/
`dx_median`/`gain`/`skipped_samples`/`truncated_samples`）。

## 安全模型

- **未 arm 不输出。** 板卡只在 `arm`/`armed` 之后执行命令；gateway 侧 `arm()`
  还要求 operator 明确启用、已有会话、五个健康分量全绿。
- **同一时刻只有一条在途命令，绝不重发。** 同 op 的重发只是字节级相同的重传
  （板卡按 seq 去重重放已记录的 ack）；结果未知的命令永不换 seq 重发，任何
  超时/断链都直接 `stop`。
- **五个健康分量** `capture`、`focus`、`takeover`、`core`、`gateway`：任一置
  不健康立即 `stop("<component>_stale")` 并撤权。
- **stop 语义。** 最高优先级、幂等、可重复；stop 后 in-flight 清空、拒绝一切
  正常命令。板卡收到 stop 释放所有按键但不锁存；而 lease 丢失、协议违规、
  传输断开等板卡本地停机会锁存（latched），须板卡上的操作者 `reset()` 解除。
- **超时常量**（`boardhid.gateway`）：
  `ACCEPTED_TIMEOUT_MS = 200`（accepted 必须在发送后 200 ms 内）、
  `DONE_SLACK_MS = 250`（done 在 accepted + budget + 250 ms 内）、
  `ARM_TIMEOUT_MS = 500`、`LINK_LOST_MS = 1000`（会话静默 1 s 即链路已丢）。
  板卡侧（`boardhid.boards`）：tick 周期 `TICK_MS = 100`，租约 `LEASE_MS = 1500`，
  票龄上限 `TICKET_AGE_LIMIT_MS = 250`。
- **Raw Input 监视器必须自证存活；外来输入必须停机。** `monitor.error` 非 None
  或 `monitor.silent_for_ms(now) > 500` 都应视为故障停机——不要把"死"读成
  "安静"。监视器启动后有一小段存活读数空窗（第一次 50 ms 心跳到来之前读数会
  巨大）；包里的 `RawInputMonitor.start()` 已等到第一次心跳才返回，所以 start()
  一回来读数就是小值。若自己驱动别的监视器实现，请先等第一次心跳（或 ≥50 ms）
  再读。同一个实例只能 `start()` 一次（再调用抛 `RuntimeError`），要重新监视就
  新建实例；`stop()` 会等监视线程结束（5 秒上限，超时记在 `error` 里），1 秒内
  等不到心跳时 `start()` 先收回线程再抛 `TimeoutError`。"哪些事件必须让运行停下"的判断在包里只有一份：
  `rawinput.is_foreign_input`：操作者输入、软件注入和未确认来源的板卡键盘事件
  都必须收权；板卡鼠标和显式绑定的 Adv 键盘事件除外。`AliveMonitor` 在监视器
  失效时抛 `OSError`，将可信板卡事件计入 `.board_events`；主循环用同一判断
  检查返回事件。增益测量由 `gain.check_operator` 检查，遇到外来输入抛
  `OperatorTakeover`。

## 配对材料

沿用 wow-ai-assistant `tools.pair` 生成的 `local/` 目录（本包只读它，不动它）。
目录里有一个 `pairing.json` 加证书库，文件名由 `pairing.json` 的键给出，例如：

```
<store>/
  pairing.json
  ca.crt / host.crt / host.key      # 名字来自 pairing.json 的 ca/host_cert/host_key
  devices/
    <device>.pem / <device>.key     # 名字来自 pairing.json 的 devices 条目
```

`pairing.json` 的键：`host`、`port`、`log_port`、`ca`、`host_cert`、`host_key`、
`devices`（键为设备名，值为 `{"cert": 相对路径, "cert_sha256": 该证书 DER 的
SHA-256 指纹}`）；上游生成的文件里还有 `version`，本包不读它。主机私钥只存在于目录里，从不复制、打印或进
仓库；配对哈希不匹配的板卡被拒之门外。

## 协议契约

`src/boardhid/schemas/command.schema.json` 来自私有仓库 wow-ai-assistant 提交
`7e7917a2eddaf02fba4ef1d474c6c73c89c6a081` 的 `contracts/command.schema.json`
（LF 换行逐字节一致；git blob `666c1bd52d0ba63f46634cb0e14d22785c8cda82`，
SHA-256 `2ccfd87a50d78654ed46c3ea76902005eb261ac9511eb78cf1155a396b0b903a`）。
**修改规则：只随上游 wow-ai-assistant 的 `contracts/command.schema.json` 一起
改**；`tests/test_schema.py` 把哈希钉死，单改包内副本会测试失败。

## 开发与测试

```bash
python -m pip install -e .            # 在仓库根目录；会一并装上 jsonschema
python -m unittest discover -s tests  # 在仓库根目录
```

用例导入的是已安装的那份 `boardhid`，不是仓库里的 `src/` 目录：不先安装就直接运行会找不到模块；改了源码要重新安装才能测到，可编辑安装不需要。

- `BOARDHID_BENCH=1`：额外启用向真实桌面注入输入的用例（恰两件事：一对互相
  抵消的 ±2 px 相对鼠标移动、一次 F24 键击）。默认不设，桌面用例跳过。
- TLS 与配对用例需要 `openssl` 在 `PATH` 上，缺了整体跳过。
- 全部用例只用 127.0.0.1 临时端口和临时目录里现生成的证书库，不连真实板卡。

## 已知限制（如实）

1. 板卡是 TLS 客户端主动拨号，主机是监听方——主机不能主动连板卡。
2. 板卡的触摸板鼠标事件与板卡自己的动作来自同一设备，Raw Input 分辨不出
   操作者是否直接碰了板卡。
3. TLS 连接上一个线程读、另一个线程写，照上游参考实现的用法。
4. 默认只允许板卡鼠标事件通过接管判断。仅当确认 Adv 的物理按键不会映射到
   Windows USB HID 键盘时，才可显式绑定该 Adv 的单个 USB 键盘接口；其他
   设备的键盘输入或无法确认来源的键盘输入仍触发操作者接管。
5. 指针增益随步长变化，以 `measure_gain` 实测为准；上游参考值约 1.45-1.56 倍，
   但本包没有在真板上测过。
6. 验证状态：板卡链路（拨入、hello、心跳、arm、stop）用这个包在真板上验证过；
   **用这个包还没有让板卡产生过任何真实键鼠输出**，闭环只在测试窗口与假板
   时序下验证过。板子的按键和鼠标本身到过 Windows（wow-ai-assistant 在
   2026-11-24 的板测记录）。
7. 非 Windows / 32 位分支只有静态核对，没有实测。

## 来源

2026-12-12 从 bazaar-ai-advisor 的 `host/` 抽出：`clock`、`gateway`、`transport`、`pairing`、
`boardlog`、`boards`、`sendinput` 只改了 import、schema 定位与文档字符串；`rawinput` 与
`gain` 有几处有意的改动（`is_foreign_input`、监视器的起停，见上文“安全模型”）。
协议与固件属于 wow-ai-assistant（私有仓库）。

## 许可证

MIT：任何人可以自由使用、修改、再分发本项目，条件是保留版权声明与许可声明。
包内的协议 schema 副本同样按 MIT 随包分发。板卡固件不在本包里，属于上游项目（见“来源”）。

### Adv USB 键盘（显式启用）

默认只把板卡鼠标认作自身输出，键盘仍会触发接管。若你的 Adv 固件只会把通过配对网络收到的键盘命令送到 USB、板载实体键不映射到电脑，可在 Windows 运行 `python -m boardhid.rawinput --show-paths`，核实标有 `keyboard` 的 Adv 键盘完整接口路径，然后由调用方配置：

```python
raw_monitor = RawInputMonitor(BOARD_MATCH, board_keyboard_path=verified_keyboard_path)
```

不要填写 VID/PID 或路径前缀。启动要求完整路径唯一匹配键盘接口；无匹配或有歧义时拒绝启动。与绑定不一致或没有设备路径的键盘事件仍由操作者接管。绑定键盘拔出会停止运行，重新接入后须重新核实路径并重新启动。
