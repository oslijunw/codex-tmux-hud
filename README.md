# codex-tmux-hud

**English** · [简体中文](README.zh-CN.md) · [日本語](README.ja.md) · [한국어](README.ko.md) · [Español](README.es.md)

Launch Codex CLI with a per-pane tmux footer on macOS, Linux and Windows via WSL2.

```text
Context ██░░░░░░ 69.1k/258.4k │ 22.1 t/s · 15s ago │ 1h avg 22.8 │ Cache hit: latest 97.4% · session 85.5%
```

## Install

Install tmux, Python 3.9+ and Codex CLI. Run the installer from this checkout.

```sh
./install.sh
oai
oai resume
oai resume --last
```

The installer places the launcher in `~/.local/bin`. Add that directory to PATH if needed. Set `PREFIX` to use another installation prefix. An existing `oai` at the destination is replaced.

## Linux and Windows

Download the Linux/WSL archive from [Releases](https://github.com/oslijunw/codex-tmux-hud/releases). On Windows, run the following inside a WSL2 Linux distribution with the Linux Codex CLI installed there. Native PowerShell and cmd sessions are not supported.

```sh
tar -xzf codex-tmux-hud-linux-wsl.tar.gz
cd codex-tmux-hud
./install.sh
~/.local/bin/oai
```

Linux requires tmux, Python 3.9+, ps (procps), and access to the current user's process file descriptors in /proc. On Debian or Ubuntu, install system dependencies with `sudo apt install tmux python3 procps`.

## Metrics

Context shows the last reported request size and the model context window. Cache hit is cached input tokens divided by all input tokens, shown for the latest request and the cumulative session. Unavailable usage appears as a dash. The launcher identifies a standalone Codex rollout with macOS lsof or Linux /proc. Shared sessions are matched by a unique native terminal title in the pane directory, or a displayed thread ID. Ambiguous titles show unavailable data rather than selecting another session. Speed comes from CodexTPS and the hourly average is for the current session and displayed model.

Click **[Threads]** in the footer to inspect context usage and cache hit rates for the main thread and its open subagents. Press **q** or **Esc** to close the popup. The footer shows main-thread usage when several rollout files are open.

Each launch creates a tmux session with mouse scrolling and runs `codex` with your arguments unchanged. Codex chooses its own background server, session recovery and connection mode; `oai` adds no `--no-daemon`, `--remote`, model, proxy or telemetry overrides. Multiple windows can attach to the same conversation when native Codex supports it. On exit, all messages are preserved, only the standalone reconnect command becomes `oai resume <SESSION_ID>`, and trailing blank lines are removed. Detaching leaves Codex running. Reattach with `tmux attach -t SESSION`.

## Collector

The bundled MIT-licensed CodexTPS receiver runs on loopback. The launcher reuses a running receiver or starts one in the background. By default it listens on port 4319 and stores metrics under `~/Library/Application Support/CodexTPS/data` on macOS and `~/.local/share/codex-tps` on Linux. Existing CodexTPS port settings are honored. To use a compatible CodexTPS checkout, set `OAI_COLLECTOR_APP` to its absolute app.py path.

Telemetry export must already be enabled in Codex. Configure the following exporters in the Codex user configuration, using the receiver's port. If you change these settings, restart the Codex background server after its active tasks finish.

```toml
[otel.exporter.otlp-http]
endpoint = "http://127.0.0.1:4319/v1/logs"
protocol = "json"

[otel.trace_exporter.otlp-http]
endpoint = "http://127.0.0.1:4319/v1/traces"
protocol = "json"
```

## License

MIT. The bundled collector includes the original Codex TPS contributors' license.

## Verification

```sh
python3 -B -m unittest discover -s tests -v
```

TPS is computed once per completed model request from its output tokens and matched request duration. Tool traces and individual stream events are not cached. The receiver uses a bounded ingestion queue, returns HTTP 503 when full, and drains accepted batches on graceful shutdown. Completed numeric samples are saved immediately; small pending correlation checkpoints are saved periodically. Restart a running collector through its existing process manager after upgrading its files. Pending in-memory batches may be lost if the process is forcibly terminated.
