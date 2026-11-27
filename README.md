# Remote Localhost — Termux client

The phone half of [**remote-localhost**](https://github.com/chern744/remote-localhost).
It makes services running on your PC's `localhost` reachable from Android apps as
`http://127.0.0.1:1001`, `:1002`, `:1003`, …

```
Android app ──► 127.0.0.1:1001 ──┐
Android app ──► 127.0.0.1:1002 ──┼─► this client ──► tunnel  PC :8788 ──► 127.0.0.1:3000
Android app ──► 127.0.0.1:1003 ──┘
```

Android will not let an unprivileged app listen on a LAN interface, but `127.0.0.1` is allowed.
So the phone keeps its loopback ports, this client multiplexes every connection over one
authenticated TCP tunnel, and the PC dials the real target. Nothing needs to be exposed on the
PC's LAN, and anything that can reach loopback on the phone — Chrome, curl, an emulator, a
WebView app — just works.

This repository contains only what the phone needs: `client.py` and `install.sh`.
The PC-side controller (dashboard, tunnel server, firewall helper) lives in
[`remote-localhost`](https://github.com/chern744/remote-localhost).

## Requirements

- Termux (F-Droid or GitHub build) — the Play Store build is outdated
- Python 3 (`pkg install python`)
- The PC side running and reachable on your LAN, with a token

## Install

**Option A — clone this repo (works on its own)**

```bash
pkg install python git
git clone https://github.com/chern744/remote-localhost-termux
cd remote-localhost-termux
bash install.sh --host 192.168.1.105 --token <token>
```

**Option B — one-liner from the PC dashboard** (*Connect from Termux* panel)

```bash
curl -fsSL "http://192.168.1.105:8787/install.sh?token=<token>" | bash
```

Either way you get:

| Path | Purpose |
| --- | --- |
| `$PREFIX/bin/rlh` | launcher |
| `~/.local/share/rlh/client.py` | the client |
| `~/.config/rlh/config.json` | host, tunnel port, token (`0600`) |

Add `--boot` to create `~/.termux/boot/rlh.sh` (autostart after a reboot; requires the
Termux:Boot app). Without installing, you can also just run the script:

```bash
python client.py --host 192.168.1.105 --port 8788 --token <token>
```

## Use

```bash
rlh --check    # verify host, token and the route table, then exit
rlh            # start relaying (Ctrl+C to stop)
```

```
[16:18:44] connected to 127.0.0.1:8788 (LAPTOP, win32)
[16:18:44] listening  127.0.0.1:1001  ->  127.0.0.1:1001
[16:18:44] listening  127.0.0.1:1002  ->  127.0.0.1:1002
[16:18:44] listening  127.0.0.1:1003  ->  127.0.0.1:1003
```

Now, on the phone, open `http://127.0.0.1:1001/` and you are talking to the PC.

Keep the process alive: run `termux-wake-lock` first so Android does not freeze it, and stop
battery optimization for Termux. The client reconnects automatically (1.5 s, doubling to 30 s)
when the PC restarts, and the PC pushes route changes live — no need to restart `rlh` after
editing routes in the dashboard.

### Options

```
rlh [options]

  --host <host>            server host or IP; host:port, tcp://host:port and pasted
                         dashboard URLs (http://ip:8787) are accepted too
  --port <port>            tunnel port, default 8788
  --token <token>          auth token
  --config <file>          default ~/.config/rlh/config.json (or $RLH_CONFIG)
  --bind <addr>            local bind address, default 127.0.0.1
  --name <name>            name shown in the dashboard
  --route ANDROID=TARGET[@HOST]   local mapping; repeatable, overrides the server table
  --check                  test the connection and exit
  --no-reconnect           exit when the tunnel drops
  -v, --verbose            log every relayed connection
  -h, --help / --version
```

`--route` is for one-off mappings the PC does not know about, for example
`rlh --route 1001=3000 --route 1002=3000@10.0.0.5`. Without it, the route table comes from the
server dashboard and stays in sync.

### Config file

`~/.config/rlh/config.json`:

```json
{
  "host": "192.168.1.105",
  "port": 8788,
  "token": "…",
  "bind": "127.0.0.1"
}
```

Command-line flags win over the file. Nothing else is stored; the token is the only secret.

## Troubleshooting

| Symptom | Fix |
| --- | --- |
| `cannot connect` / timeout | PC server not running, wrong `--host`, firewall blocking 8788, or phone on a different network |
| `cannot connect: [Errno 7] No address associated with hostname` | a stray port or colon in the host (`192.168.1.105:8787`, or a trailing `:`); use `--host 192.168.1.105 --port 8788`. 1.0.1+ strips `http://`, `host:port` and a trailing `:` for you |
| `connection rejected: invalid token` | re-run `install.sh` with the current token |
| `cannot listen on 127.0.0.1:1001` | another app on the phone owns that port — remove the duplicate route or pick another port |
| Connects, but the request fails instantly | nothing is listening on the PC-side target port for that route |
| Dies when the screen turns off | `termux-wake-lock`; disable battery optimization for Termux |
| Works in Chrome, not in another app | that app may ignore the proxy/loopback — test with `curl 127.0.0.1:1001` in Termux first |

## Protocol

Raw TCP over a small binary framing: `1 byte type | 4 bytes channel | 4 bytes length | payload`.
Frames are `HELLO`/`WELCOME` (token auth), `OPEN` (target host+port), `DATA`, `END` (half-close),
`RESET`, `PING`/`PONG`, `ROUTES` and `STATUS`. Protocol version 1; the server in the main repo is
the reference implementation.

## License

MIT — see [LICENSE](LICENSE).
