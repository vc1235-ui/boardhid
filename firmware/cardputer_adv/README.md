# Cardputer Adv 固件

这是 Adv 固件的维护目录。固件通过 USB HID 输出，通过与配对主机的双向 TLS 会话接收命令。现有 USB 描述符、JSON Lines 协议、250 ms 票龄、1500 ms 租约和本地停止机制不变。固件源码在 Git 仓库中维护，不随 Python wheel 安装。

## 构建

- 检出你要构建的 boardhid 提交。将配对工具生成的本地文件放到 `firmware/cardputer_adv/src/secrets.h`；现有配对材料可复用。
- 只检查编译时可将同目录的 `secrets.example.h` 复制成 `secrets.h`。例子没有可用证书和密钥，不能用于连接或烧录。不要提交真实配置。
- 从仓库根目录执行 `pio run -d firmware/cardputer_adv -e adv`。版本由该目录的 `platformio.ini` 锁定。产物在 `.pio/build/adv/` 下；命令只编译，不烧录。
- Windows 注意（已踩两次）：中文代码页（GBK/cp936）控制台里把 pio 输出重定向（`>`、`*>` 或管道）会卡死——pio 改写了 click 的 echo，进度条字符 `░` 写 GBK 流抛 `UnicodeEncodeError`，烧录看似挂着不动。先设 `$env:PYTHONIOENCODING='utf-8'` 再重定向；交互式直跑不受影响。

## 离线测试

- `python -m unittest discover -s tests -p test_firmware_tx.py`：验证 TLS 暂不可写、部分写入和超时。只需桌面 C++ 编译器，不接板。
- 使用 ArduinoJson 7.4.3 的头文件，以 C++17 编译 `src/board/board.cpp` 和 `test/sim_main.cpp`。给生成的模拟器传 `--check-output-queues` 可检查输出队列，也可输入 JSONL 模拟操作。模拟器不产生真实 USB 输入。

记录结果时区分：桌面模拟、ESP32-S3 整板编译、实际连接、USB 输入以及人工接管。前一项通过不代表后一项通过。

### On-device status

The screen uses larger text and shows the most recent USB report that the host
acknowledged at the USB transport layer: keyboard press/release (HID usage
number), mouse button press/release, movement, or wheel. A timed tap or click
shows as such only after its own release report completes at the USB layer; its
initial press leaves the previous entry on screen. `Op -` means none has
completed since boot. Input queued, refused, or unsuccessful does not replace
this status. An automatic release still counts as an actual output; this
display does not say that any application acted on the report.

Link, epoch, held input count (`H`), pending USB output count (`Q`), and stop
reason remain visible. The bottom `Log` line keeps the latest diagnostic
separate from completed operations. The red latch still requires holding G0 for two seconds
to reset; networking cannot clear it.
