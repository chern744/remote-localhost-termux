#!/usr/bin/env python3
"""Remote Localhost - Termux client.

Binds 127.0.0.1:<android port> for every route the host server sends, and
relays each accepted connection over one authenticated TCP tunnel. The host
then dials the configured target (usually 127.0.0.1 on the PC).

Standard library only. Python 3.8+.
"""

from __future__ import annotations

import argparse
import json
import os
import queue
import signal
import socket
import struct
import sys
import threading
import time

VERSION = "1.0.1"
PROTOCOL_VERSION = 1

HELLO, WELCOME, OPEN, DATA, END, RESET, PING, PONG, ROUTES, STATUS = range(1, 11)
HEADER = struct.Struct(">BII")
MAX_PAYLOAD = 64 * 1024
CHUNK = 32 * 1024
QUEUE_CHUNKS = 64

CONNECT_TIMEOUT = 10.0
HANDSHAKE_TIMEOUT = 10.0
PING_INTERVAL = 15.0
DEAD_AFTER = 60.0
RECONNECT_MAX = 30.0


class ProtocolError(Exception):
    pass


class AuthError(Exception):
    pass


class Logger:
    COLORS = {"info": "36", "ok": "32", "warn": "33", "error": "31", "dim": "90"}

    def __init__(self, verbose=False):
        self.verbose = verbose
        self.lock = threading.Lock()
        self.tty = sys.stdout.isatty() and not os.environ.get("NO_COLOR")

    def _emit(self, level, text):
        stamp = time.strftime("%H:%M:%S")
        if self.tty:
            color = self.COLORS.get(level, "0")
            line = f"\x1b[90m[{stamp}]\x1b[0m \x1b[{color}m{text}\x1b[0m"
        else:
            line = f"[{stamp}] {text}"
        with self.lock:
            print(line, flush=True)

    def info(self, text):
        self._emit("info", text)

    def ok(self, text):
        self._emit("ok", text)

    def warn(self, text):
        self._emit("warn", text)

    def error(self, text):
        self._emit("error", text)

    def dim(self, text):
        self._emit("dim", text)

    def debug(self, text):
        if self.verbose:
            self._emit("dim", text)


class FrameReader:
    def __init__(self, sock):
        self.sock = sock
        self.buffer = bytearray()

    def _read_exact(self, size):
        while len(self.buffer) < size:
            try:
                chunk = self.sock.recv(max(4096, size - len(self.buffer)))
            except socket.timeout as exc:
                raise TimeoutError("timed out waiting for the server") from exc
            if not chunk:
                raise ConnectionError("server closed the connection")
            self.buffer.extend(chunk)
        out = bytes(self.buffer[:size])
        del self.buffer[:size]
        return out

    def read(self):
        header = self._read_exact(HEADER.size)
        frame_type, channel, length = HEADER.unpack(header)
        if length > MAX_PAYLOAD:
            raise ProtocolError(f"server sent an oversized frame ({length} bytes)")
        payload = self._read_exact(length) if length else b""
        return frame_type, channel, payload


def send_frame(sock, lock, frame_type, channel=0, payload=b""):
    if isinstance(payload, (dict, list)):
        payload = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    elif isinstance(payload, str):
        payload = payload.encode("utf-8")
    frame = HEADER.pack(frame_type, channel, len(payload)) + payload
    with lock:
        sock.sendall(frame)


def human_bytes(count):
    if count < 1024:
        return f"{count} B"
    if count < 1024 * 1024:
        return f"{count / 1024:.1f} KB"
    return f"{count / (1024 * 1024):.1f} MB"


def split_host_port(value):
    """Split host input into (host, port).

    Accepts "192.168.1.105", "192.168.1.105:8788", "http://192.168.1.105:8787/",
    "[fd00::1]:8788" and a bare IPv6 literal such as "fd00::1". A trailing colon
    is dropped, which is what a half-pasted "ip:port" usually leaves behind.

    An http(s) URL is assumed to be the dashboard address, so its port is
    ignored; "tcp://host:port" keeps the port because that is the tunnel.
    """
    text = str(value or "").strip()
    if not text:
        return "", None

    lowered = text.lower()
    dashboard_url = False
    for scheme in ("http://", "https://", "tcp://"):
        if lowered.startswith(scheme):
            dashboard_url = scheme != "tcp://"
            text = text[len(scheme):]
            break
    text = text.split("/", 1)[0].strip()
    if not text:
        return "", None

    host, port = _split(text)
    if dashboard_url:
        port = None
    return host, port


def _split(text):
    if text.startswith("["):
        end = text.find("]")
        if end < 0:
            raise ValueError(f"{text!r} is missing the closing ']'")
        host = text[1:end].strip()
        rest = text[end + 1:].strip()
        if rest and not rest.startswith(":"):
            raise ValueError(f"unexpected text after the IPv6 address: {rest!r}")
        return host, port_or_none(rest[1:] if rest else "")

    # A single colon means host:port; two or more is a bare IPv6 literal.
    if text.count(":") == 1:
        host, _, port = text.partition(":")
        return host.strip(), port_or_none(port)

    return text, None


def port_or_none(value):
    text = str(value or "").strip()
    if not text:
        return None
    try:
        port = int(text)
    except ValueError as exc:
        raise ValueError(f"{text!r} is not a port number") from exc
    if not 1 <= port <= 65535:
        raise ValueError(f"port {port} is out of range (1-65535)")
    return port


def platform_name():
    if os.environ.get("TERMUX_VERSION") or "com.termux" in os.environ.get("PREFIX", ""):
        return "termux"
    if sys.platform.startswith("linux") and "ANDROID_ROOT" in os.environ:
        return "android"
    return sys.platform


class Channel:
    """One relayed connection: local phone socket <-> tunnel channel id."""

    def __init__(self, tunnel, channel_id, conn, address, route):
        self.tunnel = tunnel
        self.id = channel_id
        self.conn = conn
        self.address = address
        self.route = route
        self.queue = queue.Queue(maxsize=QUEUE_CHUNKS)
        self.closed = False
        self.local_ended = False
        self.remote_ended = False
        self.reset_sent = False
        self.started = time.monotonic()
        self.bytes_up = 0
        self.bytes_down = 0
        self.reader = None
        self.writer = None

    def start(self):
        self.reader = threading.Thread(
            target=self._read_local, name=f"ch{self.id}-read", daemon=True
        )
        self.writer = threading.Thread(
            target=self._write_local, name=f"ch{self.id}-write", daemon=True
        )
        self.reader.start()
        self.writer.start()

    def _send(self, frame_type, payload=b""):
        if self.closed:
            return False
        sock = self.tunnel.sock
        if sock is None:
            self.close()
            return False
        try:
            send_frame(sock, self.tunnel.send_lock, frame_type, self.id, payload)
            return True
        except OSError:
            self.close()
            return False

    def _read_local(self):
        try:
            while not self.closed:
                data = self.conn.recv(CHUNK)
                if not data:
                    self.local_ended = True
                    self._send(END)
                    break
                self.bytes_up += len(data)
                if not self._send(DATA, data):
                    return
        except OSError:
            if not self.closed:
                self.reset("local socket read failed")
        finally:
            self._maybe_close()

    def _write_local(self):
        while True:
            try:
                item = self.queue.get(timeout=0.5)
            except queue.Empty:
                if self.closed:
                    return
                continue
            if item is None:
                try:
                    self.conn.shutdown(socket.SHUT_WR)
                except OSError:
                    pass
                self.remote_ended = True
                self._maybe_close()
                return
            try:
                self.conn.sendall(item)
                self.bytes_down += len(item)
            except OSError:
                self.reset("local socket write failed")
                return

    def feed(self, data):
        if self.closed or self.remote_ended:
            return
        try:
            self.queue.put_nowait(data)
        except queue.Full:
            self.reset("local app is not reading fast enough")

    def remote_end(self):
        if self.closed or self.remote_ended:
            return
        try:
            self.queue.put_nowait(None)
        except queue.Full:
            self.reset("local app is not reading fast enough")

    def remote_reset(self):
        self.close()

    def reset(self, reason):
        if self.closed:
            return
        if not self.reset_sent:
            self.reset_sent = True
            sock = self.tunnel.sock
            if sock is not None:
                try:
                    send_frame(
                        sock,
                        self.tunnel.send_lock,
                        RESET,
                        self.id,
                        {"error": reason},
                    )
                except OSError:
                    pass
        self.close()

    def _maybe_close(self):
        if self.local_ended and self.remote_ended:
            self.close()

    def close(self):
        if self.closed:
            return
        self.closed = True
        try:
            self.conn.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        try:
            self.conn.close()
        except OSError:
            pass
        self.tunnel.remove_channel(self.id)
        duration = time.monotonic() - self.started
        self.tunnel.log.debug(
            f"closed {self.route.get('android')} after {duration:.1f}s "
            f"({human_bytes(self.bytes_up)} up / {human_bytes(self.bytes_down)} down)"
        )


class Listener:
    """Accepts local connections on one Android-side port."""

    def __init__(self, tunnel, route):
        self.tunnel = tunnel
        self.route = route
        self.port = route["android"]
        self.alive = True
        self.server = None
        self.thread = None
        self.last_error = None
        self.listening = False

    def start(self):
        self.thread = threading.Thread(
            target=self._run, name=f"listen-{self.port}", daemon=True
        )
        self.thread.start()

    def update_route(self, route):
        self.route = route

    def stop(self):
        self.alive = False
        self._close_server()
        self.tunnel.clear_listener_status(self.port)

    def _close_server(self):
        if self.server is not None:
            try:
                self.server.close()
            except OSError:
                pass
            self.server = None
        self.listening = False

    def _run(self):
        while self.alive:
            if self.server is None:
                try:
                    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                    server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                    server.bind((self.tunnel.opts.bind, self.port))
                    server.listen(64)
                    server.settimeout(1.0)
                    self.server = server
                    self.last_error = None
                    self.listening = True
                    self.tunnel.set_listener_status(self.port, True)
                    self.tunnel.log.ok(
                        f"listening  {self.tunnel.opts.bind}:{self.port}  ->  "
                        f"{self.route['host']}:{self.route['target']}"
                    )
                except OSError as exc:
                    message = str(exc)
                    self.tunnel.set_listener_status(self.port, False, message)
                    if message != self.last_error:
                        self.tunnel.log.warn(
                            f"cannot listen on 127.0.0.1:{self.port}: {message}"
                        )
                        self.last_error = message
                    if self.tunnel.stop_event.wait(5.0):
                        break
                    continue

            try:
                conn, address = self.server.accept()
            except socket.timeout:
                continue
            except OSError as exc:
                if not self.alive:
                    break
                self._close_server()
                self.tunnel.set_listener_status(self.port, False, str(exc))
                if self.tunnel.stop_event.wait(1.0):
                    break
                continue

            try:
                conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            except OSError:
                pass
            self.tunnel.open_channel(conn, address, self.route)


class Tunnel:
    def __init__(self, opts):
        self.opts = opts
        self.log = Logger(opts.verbose)
        self.sock = None
        self.send_lock = threading.Lock()
        self.channels_lock = threading.RLock()
        self.channels = {}
        self.listeners_lock = threading.RLock()
        self.listeners = {}
        self.status_lock = threading.Lock()
        self.listener_status = {}
        self.override_routes = opts.routes
        self.routes = {}
        self.next_channel = 1
        self.running = True
        self.stop_event = threading.Event()
        self.connected = False
        self.last_rx = 0.0
        self.welcome = None
        self.reader = None
        self.generation = 0

    # -- lifecycle -------------------------------------------------------

    def run(self):
        attempt = 0
        try:
            while self.running:
                try:
                    self._connect()
                    attempt = 0
                    self._announce()
                    initial = (
                        self.override_routes
                        if self.override_routes is not None
                        else self.welcome.get("routes") or []
                    )
                    self._apply_routes(initial)
                    self._start_helpers()
                    self._reader_loop()
                except AuthError as exc:
                    self.log.error(f"connection rejected: {exc}")
                    return 2
                except (OSError, ProtocolError, ConnectionError, TimeoutError) as exc:
                    if self.running:
                        self.log.warn(f"tunnel closed: {exc}")
                finally:
                    self._teardown()

                if not self.running or not self.opts.reconnect:
                    break

                attempt += 1
                delay = min(RECONNECT_MAX, 1.5 ** attempt)
                self.log.dim(f"reconnecting in {delay:.0f}s (Ctrl+C to stop)")
                if self.stop_event.wait(delay):
                    break
        except KeyboardInterrupt:
            self.log.info("interrupted")
        finally:
            self.running = False
            self.stop_event.set()
            self._teardown()
            self._stop_listeners()
        return 0

    def check(self):
        try:
            self._connect()
            server = self.welcome.get("server") or {}
            self.log.ok(
                f"connected to {self.opts.host}:{self.opts.port} "
                f"({server.get('name', 'server')}, {server.get('platform', '?')})"
            )
            routes = (
                self.override_routes
                if self.override_routes is not None
                else self.welcome.get("routes") or []
            )
            if not routes:
                self.log.warn("the server has no routes configured yet")
            for route in routes:
                self.log.info(
                    f"  {route.get('android')}  ->  "
                    f"{route.get('host', '127.0.0.1')}:{route.get('target')}  "
                    f"{route.get('name', '')}"
                )
            return 0
        except AuthError as exc:
            self.log.error(f"connection rejected: {exc}")
            return 2
        except (OSError, ProtocolError, ConnectionError, TimeoutError) as exc:
            self.log.error(f"cannot connect: {exc}")
            return 1
        finally:
            self._teardown()

    def _connect(self):
        self.log.dim(f"connecting to {self.opts.host}:{self.opts.port} ...")
        try:
            sock = socket.create_connection(
                (self.opts.host, self.opts.port), timeout=CONNECT_TIMEOUT
            )
        except socket.gaierror as exc:
            raise ConnectionError(
                f"cannot resolve {self.opts.host!r} ({exc.strerror or exc}). "
                f"Pass just the host or IP, for example --host 192.168.1.105 --port 8788"
            ) from exc
        except OSError as exc:
            detail = exc.strerror or str(exc)
            raise ConnectionError(
                f"cannot reach {self.opts.host}:{self.opts.port} ({detail}). "
                f"Check that the PC server is running and that its firewall allows "
                f"port {self.opts.port}"
            ) from exc
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        sock.settimeout(HANDSHAKE_TIMEOUT)
        reader = FrameReader(sock)
        try:
            send_frame(
                sock,
                self.send_lock,
                HELLO,
                0,
                {
                    "protocol": PROTOCOL_VERSION,
                    "token": self.opts.token,
                    "device": {
                        "name": self.opts.name,
                        "platform": platform_name(),
                        "version": VERSION,
                    },
                },
            )
            while True:
                frame_type, _, payload = reader.read()
                if frame_type == PING:
                    send_frame(sock, self.send_lock, PONG, 0, payload)
                    continue
                if frame_type != WELCOME:
                    continue
                try:
                    data = json.loads(payload.decode("utf-8"))
                except ValueError as exc:
                    raise ProtocolError("invalid WELCOME from server") from exc
                if not data.get("ok"):
                    raise AuthError(data.get("error") or "server rejected the connection")
                self.welcome = data
                break
        except Exception:
            try:
                sock.close()
            except OSError:
                pass
            raise

        sock.settimeout(None)
        self.sock = sock
        self.reader = reader
        self.connected = True
        self.generation += 1
        self.last_rx = time.monotonic()

    def _announce(self):
        server = self.welcome.get("server") or {}
        name = server.get("name") or "server"
        platform = server.get("platform") or "?"
        self.log.ok(
            f"connected to {self.opts.host}:{self.opts.port} ({name}, {platform})"
        )
        routes = (
            self.override_routes
            if self.override_routes is not None
            else self.welcome.get("routes") or []
        )
        if not routes:
            self.log.warn("no routes yet - add some in the dashboard")

    def _start_helpers(self):
        generation = self.generation
        threading.Thread(
            target=self._ping_loop, args=(generation,), name="ping", daemon=True
        ).start()
        threading.Thread(
            target=self._watchdog, args=(generation,), name="watchdog", daemon=True
        ).start()

    def _ping_loop(self, generation):
        while (
            self.running and self.connected and self.generation == generation
        ):
            if self.stop_event.wait(PING_INTERVAL):
                return
            if self.generation != generation:
                return
            self._send(PING, 0, struct.pack(">d", time.time()))

    def _watchdog(self, generation):
        while (
            self.running and self.connected and self.generation == generation
        ):
            if self.stop_event.wait(5.0):
                return
            if self.generation != generation:
                return
            if time.monotonic() - self.last_rx > DEAD_AFTER:
                self.log.warn("server stopped responding")
                self._drop_socket()
                return

    def _reader_loop(self):
        reader = self.reader
        while self.running and self.connected:
            try:
                frame_type, channel, payload = reader.read()
            except (ConnectionError, OSError, ProtocolError, TimeoutError) as exc:
                if self.running and self.connected:
                    self.log.warn(str(exc))
                return
            self.last_rx = time.monotonic()
            try:
                self._dispatch(frame_type, channel, payload)
            except Exception as exc:  # keep the tunnel alive on odd frames
                self.log.error(f"frame error: {exc}")

    def _dispatch(self, frame_type, channel, payload):
        if frame_type == ROUTES:
            try:
                data = json.loads(payload.decode("utf-8"))
            except ValueError:
                return
            if self.override_routes is None:
                self._apply_routes(data.get("routes") or [])
            return
        if frame_type == PING:
            self._send(PONG, 0, payload)
            return
        if frame_type == DATA:
            target = self.channels.get(channel)
            if target is not None:
                target.feed(payload)
            return
        if frame_type == END:
            target = self.channels.get(channel)
            if target is not None:
                target.remote_end()
            return
        if frame_type == RESET:
            target = self.channels.get(channel)
            if target is not None:
                target.remote_reset()
            return

    # -- routes / status -------------------------------------------------

    def _apply_routes(self, routes):
        parsed = {}
        for raw in routes or []:
            try:
                android = int(raw.get("android"))
                target = int(raw.get("target"))
            except (AttributeError, TypeError, ValueError):
                continue
            if not (1 <= android <= 65535 and 1 <= target <= 65535):
                continue
            host = str(raw.get("host") or "127.0.0.1").strip() or "127.0.0.1"
            parsed[android] = {
                "android": android,
                "target": target,
                "host": host,
                "name": str(raw.get("name") or ""),
            }

        with self.listeners_lock:
            for port in [p for p in self.listeners if p not in parsed]:
                self.listeners.pop(port).stop()
            for port, route in parsed.items():
                existing = self.listeners.get(port)
                if existing is not None:
                    existing.update_route(route)
                else:
                    listener = Listener(self, route)
                    self.listeners[port] = listener
                    listener.start()

        self.routes = parsed
        self._report_status()

    def set_listener_status(self, port, ok, error=None):
        entry = {"ok": bool(ok)}
        if error:
            entry["error"] = error
        with self.status_lock:
            if self.listener_status.get(str(port)) == entry:
                return
            self.listener_status[str(port)] = entry
        self._report_status()

    def clear_listener_status(self, port):
        with self.status_lock:
            self.listener_status.pop(str(port), None)

    def _report_status(self):
        with self.status_lock:
            payload = {
                "listeners": {
                    port: dict(info) for port, info in self.listener_status.items()
                }
            }
        if self.connected:
            self._send(STATUS, 0, payload)

    # -- channels --------------------------------------------------------

    def open_channel(self, conn, address, route):
        if not self.connected or self.sock is None:
            try:
                conn.close()
            except OSError:
                pass
            return

        with self.channels_lock:
            channel_id = self.next_channel
            self.next_channel = 1 if channel_id >= 0xFFFFFFFF else channel_id + 1
            channel = Channel(self, channel_id, conn, address, route)
            self.channels[channel_id] = channel

        opened = self._send(
            OPEN,
            channel_id,
            {
                "host": route["host"],
                "port": route["target"],
                "name": route.get("name", ""),
            },
        )
        if not opened:
            channel.close()
            return

        channel.start()
        self.log.debug(
            f"open {route['android']} -> {route['host']}:{route['target']} "
            f"from {address[0]}:{address[1]}"
        )

    def remove_channel(self, channel_id):
        with self.channels_lock:
            self.channels.pop(channel_id, None)

    def _close_channels(self):
        with self.channels_lock:
            channels = list(self.channels.values())
            self.channels.clear()
        for channel in channels:
            channel.close()

    # -- transport helpers ----------------------------------------------

    def _send(self, frame_type, channel=0, payload=b""):
        sock = self.sock
        if sock is None:
            return False
        try:
            send_frame(sock, self.send_lock, frame_type, channel, payload)
            return True
        except OSError:
            self._drop_socket()
            return False

    def _drop_socket(self):
        sock = self.sock
        self.sock = None
        if sock is not None:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

    def _teardown(self):
        self.connected = False
        self._close_channels()
        sock = self.sock
        self.sock = None
        if sock is not None:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                sock.close()
            except OSError:
                pass
        self.reader = None

    def _stop_listeners(self):
        with self.listeners_lock:
            listeners = list(self.listeners.values())
            self.listeners.clear()
        for listener in listeners:
            listener.stop()


def default_config_path():
    base = os.environ.get("XDG_CONFIG_HOME") or os.path.join(
        os.path.expanduser("~"), ".config"
    )
    return os.path.join(base, "rlh", "config.json")


def load_config(path):
    try:
        with open(path, "r", encoding="utf-8") as handle:
            data = json.load(handle)
        return data if isinstance(data, dict) else {}
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:
        raise SystemExit(f"cannot read {path}: {exc}") from exc


def parse_route(spec):
    android_part, separator, rest = spec.partition("=")
    if not separator:
        raise ValueError("--route must look like 1001=3000 or 1001=3000@192.168.1.5")
    host = "127.0.0.1"
    if "@" in rest:
        target_part, host = rest.split("@", 1)
    else:
        target_part = rest
    try:
        android = int(android_part)
        target = int(target_part)
    except ValueError as exc:
        raise ValueError(f"invalid route: {spec}") from exc
    if not (1 <= android <= 65535 and 1 <= target <= 65535):
        raise ValueError(f"port out of range: {spec}")
    host = host.strip() or "127.0.0.1"
    return {"android": android, "target": target, "host": host, "name": ""}


def build_parser():
    parser = argparse.ArgumentParser(
        prog="rlh",
        description=(
            "Relay localhost ports to a Remote Localhost server. Without --route, "
            "the route table comes from the server dashboard."
        ),
    )
    parser.add_argument(
        "--host",
        help="server host or IP; host:port and URLs are accepted (e.g. 192.168.1.105)",
    )
    parser.add_argument("--port", type=int, help="tunnel port (default 8788)")
    parser.add_argument("--token", help="authentication token")
    parser.add_argument(
        "--config",
        default=os.environ.get("RLH_CONFIG") or default_config_path(),
        help="config file (default: %(default)s)",
    )
    parser.add_argument(
        "--bind", help="local bind address (default 127.0.0.1)"
    )
    parser.add_argument("--name", help="device name shown in the dashboard")
    parser.add_argument(
        "--route",
        action="append",
        default=[],
        metavar="ANDROID=TARGET[@HOST]",
        help="local route; repeatable. Overrides the server route table.",
    )
    parser.add_argument(
        "--check", action="store_true", help="test the connection and exit"
    )
    parser.add_argument(
        "--no-reconnect", action="store_true", help="exit when the tunnel drops"
    )
    parser.add_argument("-v", "--verbose", action="store_true")
    parser.add_argument(
        "--version", action="version", version=f"%(prog)s {VERSION}"
    )
    return parser


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    stored = load_config(args.config)

    raw_host = args.host if args.host is not None else stored.get("host")
    try:
        host, host_port = split_host_port(raw_host)
    except ValueError as exc:
        parser.error(str(exc))

    token = args.token or stored.get("token")
    try:
        stored_port = int(stored.get("port") or 8788)
    except (TypeError, ValueError):
        parser.error("the config file has an invalid port")
    port = args.port or host_port or stored_port

    bind = args.bind or stored.get("bind") or "127.0.0.1"
    name = args.name or stored.get("name") or socket.gethostname()

    if not host:
        parser.error(f"no server host; pass --host or create {args.config}")
    if not token:
        parser.error(f"no token; pass --token or create {args.config}")
    if not 1 <= port <= 65535:
        parser.error("port must be between 1 and 65535")
    if host_port and args.port and host_port != args.port:
        print(
            f"note: using tunnel port {args.port} (--port) instead of {host_port} from --host",
            file=sys.stderr,
        )

    routes = None
    if args.route:
        try:
            routes = [parse_route(spec) for spec in args.route]
        except ValueError as exc:
            parser.error(str(exc))

    opts = argparse.Namespace(
        host=host,
        port=port,
        token=token,
        bind=bind,
        name=name,
        routes=routes,
        reconnect=not args.no_reconnect,
        verbose=args.verbose,
    )
    tunnel = Tunnel(opts)
    if args.check:
        return tunnel.check()
    return tunnel.run()


def _terminate(_signum, _frame):
    raise KeyboardInterrupt


if __name__ == "__main__":
    try:
        signal.signal(signal.SIGTERM, _terminate)
    except (AttributeError, ValueError):
        pass
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(130)
