# S Y N H E L M

**Synchronize. Control. Orchestrate.**
by Dr. Michael B.Khani, Ing.

An offline-first control panel for the [opencode](https://opencode.ai) coding agent. It downloads or loads
local models, runs them behind an OpenAI-compatible server, and connects opencode to that server, from a
browser UI or the command line. Windows, macOS and Linux.

## Start

```
python run.py
```

That is the whole install. Python 3.9+ is the only prerequisite. The first run installs the Python
requirements by itself (into `data/.deps`, never into your system Python) and opens the panel at
<http://127.0.0.1:7860>. The Overview page walks through four steps:

1. **Engine** - llama.cpp's `llama-server`, downloaded for your OS and hardware.
2. **Model** - download a GGUF from Hugging Face, or load one from disk.
3. **Server** - start a model; the API appears at `http://127.0.0.1:8080/v1`.
4. **opencode** - install it, write its config, launch it.

## What it does

| Area | Details |
|---|---|
| Models | Search Hugging Face and download with resume; load a `.gguf` in place, or copy/move it into the library; link whole folders (for example an LM Studio models folder); save a model to another drive; delete. |
| Compute mode | **GPU accelerated** (default) or **CPU only**. Choosing a mode installs the engine build it needs if that build is missing. |
| Server | Start/stop, context size, GPU layers, threads, port, API key, live log, one-click test, built-in chat page. Keeps running after the panel is closed. |
| Tools | opencode, ripgrep, fzf, fd and uv are detected or downloaded into `data/tools`. llama.cpp's benchmark and quantize utilities are wired in: measure tokens per second, or make a smaller copy of a model. |
| opencode | Writes a `synhelm` provider into opencode's global or per-project config (existing settings kept, previous file backed up), and can make a local model the default for both the main and the small model so nothing calls a cloud service. Can open opencode in a normal or an administrator terminal. |
| Ports | Shows which program holds the model port and the sharing port, and can close it when a leftover server keeps a port busy. |
| Network | Optionally share a chat page with other devices on your local network, with user accounts and limits. Only the chat is shared. |
| Look | Minimal terminal style with a light/dark switch. |

Models must be in **GGUF** format, the format llama.cpp runs. Most popular models have a GGUF conversion on
Hugging Face; the Download page lists known-good ones, including Qwen, gpt-oss, Devstral and Liquid AI's
LFM family, with a hint whether each fits your memory.

## Command line

Everything in the UI is also a command. `python run.py --help` lists them all.

```
python run.py doctor                                  # check the whole setup
python run.py hf starters                             # well-known models
python run.py hf search qwen coder
python run.py hf files unsloth/Qwen3-4B-GGUF
python run.py hf download unsloth/Qwen3-4B-GGUF Qwen3-4B-Q4_K_M.gguf
python run.py models import D:\models\my.gguf         # --copy / --move to bring it into the library
python run.py models export qwen3-4b E:\backup
python run.py server start qwen3-4b                   # add --cpu for CPU only, --ctx 16384, ...
python run.py server status | stop | logs | test
python run.py engine mode cpu                         # or gpu; installs what is missing
python run.py tools install all                       # opencode, ripgrep, fzf, fd, uv
python run.py tools bench qwen3-4b
python run.py tools quantize my-model-f16 Q4_K_M
python run.py opencode configure                      # --project DIR for one project
python run.py opencode run                            # opencode in this folder, tools on PATH
python run.py opencode run --admin                    # same, with administrator rights (UAC prompt / sudo)
python run.py ports list                              # who holds the model and sharing ports
python run.py ports free 8080                         # close the program holding a port (asks first; -y to skip)
```

**Administrator mode.** `--admin`, or "Open as administrator" on the opencode page, starts opencode in an
elevated terminal: a Windows UAC prompt, or `sudo` on macOS and Linux. The agent can then change anything on
the computer, including system files, so use it only for tasks that need it.

## Sharing on your network

The Network page (or `python run.py share ...`) starts a small gateway that other phones and computers on the
same network can open in a browser, at an address like `http://192.168.1.20:8090/`.

- **The same chat as on the host.** After signing in, visitors get the full llama.cpp chat interface that
  "Open chat" shows on the host: conversation list, formatting, attachments, per-conversation settings.
  Conversations are stored in each visitor's own browser.
- **Only chat is shared.** The gateway passes through the chat page and the calls it needs to converse, and
  blocks the rest: the control panel, loading or unloading models, server-side tools, the web proxy, other
  users' activity, and raw completion or embedding endpoints. File paths on the host are removed from what
  visitors can see.
- **Users.** Add users with passwords, disable or remove them, and see each user's messages and tokens for
  the day. Login can be switched off to allow guests.
- **Limits.** Longest reply (off by default, so answers run until the model finishes), longest conversation, messages per user per minute and per day, how many
  replies run at once, how long a login lasts, and optional instructions placed before every conversation.
- **Saved.** Everything is kept in `data/share.json` (passwords as salted hashes) and reused on later runs.
  Changes to users and limits apply to a running gateway immediately.
- **Visitors stay signed in** when the gateway restarts. Sign-ins are kept in `data/share_sessions.json`
  (as hashes, not usable as cookies) until they expire, the visitor signs out, or their password changes.

```
python run.py share adduser alice          # asks for a password
python run.py share set max_tokens 2048
python run.py share start | stop | status
```

The first start may trigger a firewall question about Python accepting connections; allow it for private
networks. The connection is plain HTTP, so passwords and chats are readable by anyone who can capture traffic
on that network. Use it on a network you trust, and do not forward the port to the internet.

## Working offline

Once the engine, a model and the tools are on disk, nothing needs the network.

- Everything lives in `data/` next to `run.py`. Copy the whole project folder to an offline machine with the
  same OS and it works there. Set `SYNHELM_HOME` to keep data elsewhere.
- To prepare an air-gapped machine by hand: put `.gguf` files anywhere and load them; install the engine with
  `engine install --archive <llama.cpp release archive>`; install tools with `tools install <name> --archive <file>`.
- For the Python requirement, drop wheels into a `wheels/` folder next to `run.py` and the first run uses
  them instead of the network. If they cannot be installed at all, the panel still runs (the requirement,
  `psutil`, is optional).
- opencode fetches its `@ai-sdk/openai-compatible` provider package the first time it uses a custom provider.
  Run opencode once while online so that package is cached.

## Notes

- Agents send large prompts. Use at least a 16k context for opencode; 32k is the default here. Small models
  (under about 7B parameters) can chat but often struggle with multi-step tool use.
- The default GPU engine is the Vulkan build: small, and it works on NVIDIA, AMD and Intel graphics. NVIDIA
  users can install a CUDA build from the Server page for more speed (a much larger download).
- The panel listens on 127.0.0.1 only and rejects requests from other sites. If you change the model
  server's listen address so other machines can reach it, set an API key in Settings.

## Layout

```
run.py              launcher
requirements.txt    installed automatically on first run
synhelm/            the application (standard library + optional psutil)
data/               created on first run: models, engine, tools, settings, logs
```

## License

MIT. See [LICENSE](LICENSE).
