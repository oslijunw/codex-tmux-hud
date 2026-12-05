# codex-tmux-hud

[English](README.md) · **简体中文** · [日本語](README.ja.md) · [한국어](README.ko.md) · [Español](README.es.md)

在 macOS、Linux 和 Windows（WSL2）上启动 Codex CLI，并为每个 tmux 窗格显示状态栏。

```text
Context ██░░░░░░ 69.1k/258.4k │ 22.1 t/s · 15s ago │ 1h avg 22.8 │ Cache hit: latest 97.4% · session 85.5%
```

## 安装

安装 tmux、Python 3.9 或更高版本及 Codex CLI。在源码目录中运行：

```sh
./install.sh
oai
oai resume
oai resume --last
```

安装脚本将启动器放在 `~/.local/bin`。如有需要，将该目录加入 `PATH`。可通过 `PREFIX` 指定其他安装位置。目标位置已有的 `oai` 会被替换。

## Linux 和 Windows

从 [GitHub Releases](https://github.com/oslijunw/codex-tmux-hud/releases) 下载 Linux/WSL 安装包。在 Windows 上，请先在 WSL2 的 Linux 发行版中安装 Linux 版 Codex CLI，然后在其中执行以下命令：

```sh
tar -xzf codex-tmux-hud-linux-wsl.tar.gz
cd codex-tmux-hud
./install.sh
~/.local/bin/oai
```

Linux 需要 tmux、Python 3.9 或更高版本、`ps`（procps），并要求当前用户可以读取自己进程在 `/proc` 中的文件描述符。在 Debian 或 Ubuntu 上，使用 `sudo apt install tmux python3 procps` 安装系统依赖。

## 状态栏和会话恢复

- **Context** 显示最近一次请求的上下文用量与模型的上下文窗口大小。
- **TPS** 由 CodexTPS 采集。状态栏显示最近的生成速度和当前会话中该模型最近一小时的平均速度。
- **Cache hit** 是命中缓存的输入 token 占全部输入 token 的比例，分别显示最近一次请求和整个会话的数值。暂无数据时显示短横线。

点击状态栏的 **[Threads]** 查看主线程和仍打开的子代理各自的上下文用量和缓存命中率。按 **q** 或 **Esc** 关闭弹窗。状态栏显示主线程的用量。独立运行的 Codex 通过 macOS 的 `lsof` 或 Linux 的 `/proc` 查找会话日志，共享后台模式通过窗格目录中唯一的原生会话标题或已显示的会话 ID 查找；标题不明确时不借用其他会话的数据。

每次启动都会创建支持鼠标滚动的 tmux 会话，并原样转发参数给 `codex`。后台连接、会话恢复和连接方式由 Codex 自己决定；`oai` 不额外注入 `--no-daemon`、`--remote`、模型、代理或遥测配置。原生 Codex 支持共享会话时，多个窗口可打开同一条会话。退出消息完整保留，只将独立的重连命令改为 `oai resume <会话 ID>`，并移除末尾空白行。分离 tmux 后 Codex 继续运行，可用 `tmux attach -t SESSION` 重新连接。

## TPS 采集器

内置的 CodexTPS 接收端使用 MIT 许可证，并监听本机回环地址。启动器会复用已有接收端，或在后台启动一个。默认端口是 4319。数据在 macOS 上存放于 `~/Library/Application Support/CodexTPS/data`，在 Linux 上存放于 `~/.local/share/codex-tps`。已有的 CodexTPS 端口设置优先。设置 `OAI_COLLECTOR_APP` 可使用兼容的 CodexTPS 安装，值为其 `app.py` 的绝对路径。

启动器不再传入采集参数。TPS 使用 Codex 用户配置及后台已有的 OTLP 设置。如果没有 TPS 数据，在 Codex 用户配置中设置以下导出器，并按接收端端口调整。仅在修改这些配置后，等待任务结束再重启 Codex 后台使其生效。

```toml
[otel.exporter.otlp-http]
endpoint = "http://127.0.0.1:4319/v1/logs"
protocol = "json"

[otel.trace_exporter.otlp-http]
endpoint = "http://127.0.0.1:4319/v1/traces"
protocol = "json"
```

## 许可证

本项目采用 MIT 许可证。内置采集器保留原 Codex TPS 贡献者的许可证。

## 验证

```sh
python3 -B -m unittest discover -s tests -v
```

TPS 按每次模型请求完成时的输出 token 和对应请求耗时计算。工具内部追踪和逐事件记录不进入缓存。接收队列有容量限制，满时返回 HTTP 503；正常关闭时处理完已接收批次。最终数值样本立即保存，少量待配对数据定期保存。升级采集器文件后，按已有进程管理方式重启采集器。强制终止进程可能丢失内存中尚未处理的批次。
