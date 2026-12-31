#!/usr/bin/env python3
"""vints stand-in: owns the game port while the real server is scaled to zero.

Counts client traffic (the KEDA wake signal) and relays it to the server when the
server has endpoints. Client UDP flows get one upstream socket each, so the server
still demuxes one flow per player.

This listener is reachable from the internet, so every resource a client can make is
capped, and a client only counts toward a wake once it has behaved like a client
rather than a port scan: a UDP burst, a protobuf handshake, or a connection that is
still open after WAKE_HOLD_SECONDS.

Every client event is also written to stdout as one Cilium-Gateway-shaped JSON
access-log line, so CrowdSec parses this port with the format it parses for a
Gateway. A failed attempt only becomes a 403 once a client is past
SCAN_REPORT_AFTER of them, and its path carries the attempt number, so one probe
never reads as an attack while a scanner still fills the http-probing bucket.
"""

import asyncio
import contextlib
import json
import logging
import os
import signal
import socket
import time


def _env_int(name, default):
    return int(os.environ.get(name, str(default)))


PORT = _env_int("PORT", 42420)
METRICS_PORT = _env_int("METRICS_PORT", 9091)
VINTS_TARGET = os.environ.get("VINTS_TARGET", "vints-internal.vintagestory:42420")
LOG_LEVEL = os.environ.get("LOG_LEVEL", "INFO").upper()

# Upstream sockets are per client; drop one once its client stops talking.
UDP_IDLE_SECONDS = _env_int("UDP_IDLE_SECONDS", 120)
# The server's address is re-read on this interval: a Service replace changes its IP.
RESOLVE_INTERVAL_SECONDS = _env_int("RESOLVE_INTERVAL_SECONDS", 30)
# Caps for an internet-facing listener.
MAX_UDP_FLOWS = _env_int("MAX_UDP_FLOWS", 512)
MAX_UDP_FLOWS_PER_CLIENT = _env_int("MAX_UDP_FLOWS_PER_CLIENT", 8)
MAX_TCP_SESSIONS = _env_int("MAX_TCP_SESSIONS", 64)
MAX_TCP_SESSIONS_PER_CLIENT = _env_int("MAX_TCP_SESSIONS_PER_CLIENT", 4)
# A scan sends one packet and leaves; a real client sends a burst and speaks first.
WAKE_MIN_PACKETS = max(1, _env_int("WAKE_MIN_PACKETS", 3))
# Scanners also speak and hang up, so plain speech is not enough: a client that sends
# no protobuf handshake must stay connected this long before it counts. A real
# player sits through the cold start, so the wait costs them nothing.
WAKE_HOLD_SECONDS = max(0, _env_int("WAKE_HOLD_SECONDS", 5))
# A real client speaks within milliseconds; this bounds how long a silent connection
# can hold one of the session slots.
TCP_CLIENT_HELLO_SECONDS = _env_int("TCP_CLIENT_HELLO_SECONDS", 5)
# A client that arrives while the server cold-starts must not be dropped.
TCP_CONNECT_ATTEMPT_SECONDS = _env_int("TCP_CONNECT_ATTEMPT_SECONDS", 3)
TCP_CONNECT_DEADLINE_SECONDS = _env_int("TCP_CONNECT_DEADLINE_SECONDS", 150)
HTTP_READ_TIMEOUT_SECONDS = _env_int("HTTP_READ_TIMEOUT_SECONDS", 5)
# Failed attempts from one client before its access-log line becomes a 403.
SCAN_REPORT_AFTER = max(0, _env_int("SCAN_REPORT_AFTER", 5))
# A failure counter is dropped this long after a client's last failure.
FAILURE_TTL_SECONDS = _env_int("FAILURE_TTL_SECONDS", 600)
# Hard cap on tracked clients: this listener is reachable from the internet.
MAX_TRACKED_CLIENTS = _env_int("MAX_TRACKED_CLIENTS", 4096)

log = logging.getLogger("standin")

# Plain ints: one event loop, and KEDA wants whole numbers.
# packets: everything clients sent (tcp counts connections, not packets).
# wake_events: only clients that got past the scan filter.
# abandoned: clients that woke the server and then hung up before it answered.
packets = {"udp": 0, "tcp": 0}
wake_events = {"udp": 0, "tcp": 0}
forward_errors = {"udp": 0, "tcp": 0}
abandoned = {"udp": 0, "tcp": 0}
rejected = {"udp": 0, "tcp": 0}

# Live slots, one table per protocol, so caps have a single owner.
_CAPS = {
    "udp": (MAX_UDP_FLOWS, MAX_UDP_FLOWS_PER_CLIENT),
    "tcp": (MAX_TCP_SESSIONS, MAX_TCP_SESSIONS_PER_CLIENT),
}
_live = {"udp": 0, "tcp": 0}
_live_per_client: dict[str, dict[str, int]] = {"udp": {}, "tcp": {}}

# Failed attempts per client ip: ip -> (count, last_seen).
_failures: dict[str, tuple[int, float]] = {}

target = None  # (ip, port) of the server, refreshed by the resolver


def _acquire(kind, client_ip):
    """Reserve one slot for a client. False when a global or per-client cap is hit."""
    total_cap, per_client_cap = _CAPS[kind]
    used = _live_per_client[kind].get(client_ip, 0)
    if _live[kind] >= total_cap or used >= per_client_cap:
        rejected[kind] += 1
        return False
    _live[kind] += 1
    _live_per_client[kind][client_ip] = used + 1
    return True


def _release(kind, client_ip):
    _live[kind] -= 1
    used = _live_per_client[kind].get(client_ip, 1) - 1
    if used:
        _live_per_client[kind][client_ip] = used
    else:
        _live_per_client[kind].pop(client_ip, None)


def _start_time():
    """Envoy's %START_TIME% shape, e.g. 2026-12-31T02:14:07.123Z."""
    now = time.time()
    stamp = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(now))
    return f"{stamp}.{int(now % 1 * 1000):03d}Z"


def _access_line(client, proto, status, path):
    """One access-log line per client event, in Cilium's default JSON shape.

    Cilium's key names stay as they are, and the names the hub's envoy parser
    reads sit next to them: without downstream_remote_address it finds no source_ip.
    """
    ip, port = client[0], client[1]
    user_agent = "vintagestory-client"  # never empty: empty UAs match a bad-UA scenario
    entry = {
        "start_time": _start_time(),
        "method": "CONNECT" if proto == "tcp" else "DATAGRAM",
        "path": path,
        "protocol": proto.upper(),
        "response_code": status,
        "response_flags": "-",
        "bytes_received": 0,
        "bytes_sent": 0,
        "duration": 0,
        "authority": "vints-standin",
        "upstream_host": "-",
        "upstream_service_time": "-",
        "request_id": "",
        "user_agent": user_agent,
        "x_forwarded_for": ip,
        "x-envoy-origin-path": path,
        ":authority": "vints-standin",
        "user-agent": user_agent,
        "downstream_remote_address": f"{ip}:{port}",
    }
    print(json.dumps(entry), flush=True)


def _prune_failures(now):
    """Forget clients that stopped failing."""
    for ip, (_, last_seen) in list(_failures.items()):
        if now - last_seen > FAILURE_TTL_SECONDS:
            del _failures[ip]


def _failed_attempt(client, proto, verdict):
    """Count one failed attempt, and report a 403 only past SCAN_REPORT_AFTER."""
    ip = client[0]
    at_cap = ip not in _failures and len(_failures) >= MAX_TRACKED_CLIENTS
    if at_cap:
        _prune_failures(time.monotonic())
        if len(_failures) >= MAX_TRACKED_CLIENTS:
            return  # at the cap: forget the client instead of growing without bound
    count = _failures.get(ip, (0, 0.0))[0] + 1
    _failures[ip] = (count, time.monotonic())
    if count > SCAN_REPORT_AFTER:
        # Attempt number in the path: http-probing counts distinct paths.
        _access_line(client, proto, 403, f"/game/{proto}/{verdict}/{count}")


def _client_ok(client, proto):
    """Report a client that behaved like a client."""
    _access_line(client, proto, 200, f"/game/{proto}/accept")


async def _resolve_target(stop):
    """Keep the server's address fresh: a recreated Service gets a new ClusterIP."""
    global target
    host, _, port = VINTS_TARGET.rpartition(":")
    while not stop.is_set():
        try:
            infos = await asyncio.get_running_loop().getaddrinfo(
                host, port, type=socket.SOCK_DGRAM, family=socket.AF_INET
            )
        except OSError as exc:
            log.warning("cannot resolve %s: %s", VINTS_TARGET, exc)
        else:
            resolved = (infos[0][4][0], int(port))
            if resolved != target:
                log.info("forwarding to %s", resolved)
                target = resolved
        # Retry fast until the first resolution, then settle into the interval.
        delay = RESOLVE_INTERVAL_SECONDS if target else 2
        with contextlib.suppress(asyncio.TimeoutError):
            await asyncio.wait_for(stop.wait(), delay)


class UdpRelay:
    """Upstream socket for exactly one client address."""

    def __init__(self, client, server):
        self.client = client
        self.server = server
        self.packets = 0
        self.last_seen = time.monotonic()
        self.closed = False
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.setblocking(False)
        self.sock.connect(target)
        self.task = asyncio.create_task(self._pump())

    async def _pump(self):
        loop = asyncio.get_running_loop()
        try:
            while True:
                try:
                    data = await loop.sock_recv(self.sock, 65535)
                except ConnectionRefusedError:
                    # Server asleep: ICMP unreachable is transient, keep the flow.
                    continue
                self.server.sendto(data, self.client)
        except OSError as exc:
            log.debug("udp upstream for %s failed: %s", self.client, exc)
        finally:
            self.close(from_pump=True)

    def send(self, data):
        self.last_seen = time.monotonic()
        try:
            self.sock.send(data)
        except ConnectionRefusedError:
            # Server asleep: the packet is still counted, and the flow stays.
            pass
        except OSError as exc:
            forward_errors["udp"] += 1
            log.debug("udp forward for %s failed: %s", self.client, exc)
            self.close()

    def close(self, from_pump=False):
        if self.closed:
            return
        self.closed = True
        if not from_pump:
            self.task.cancel()
        self.sock.close()
        _release("udp", self.client[0])


class UdpRelays:
    """UDP flows, keyed by client address."""

    def __init__(self, server):
        self.server = server
        self.relays = {}

    def relay_for(self, client):
        """Return this client's relay, creating one if the caps allow it."""
        relay = self.relays.get(client)
        if relay is not None and relay.closed:
            relay = None
        if relay is None:
            if not _acquire("udp", client[0]):
                _failed_attempt(client, "udp", "reject")
                return None
            try:
                relay = UdpRelay(client, self.server)
            except OSError as exc:
                _release("udp", client[0])
                log.debug("cannot relay for %s: %s", client, exc)
                return None
            self.relays[client] = relay
        relay.last_seen = time.monotonic()
        relay.packets += 1
        if relay.packets == WAKE_MIN_PACKETS:
            wake_events["udp"] += 1
            _client_ok(client, "udp")
        return relay

    def expire(self, idle):
        for client, relay in list(self.relays.items()):
            if relay.closed or time.monotonic() - relay.last_seen > idle:
                if relay.packets < WAKE_MIN_PACKETS:
                    _failed_attempt(client, "udp", "probe")
                relay.close()
                del self.relays[client]


class UdpListener(asyncio.DatagramProtocol):
    def __init__(self):
        self.relays = None

    def connection_made(self, transport):
        self.relays = UdpRelays(transport)

    def datagram_received(self, data, addr):
        packets["udp"] += 1
        if target is None:
            forward_errors["udp"] += 1
            return
        relay = self.relays.relay_for(addr)
        if relay is not None:
            relay.send(data)

    def error_received(self, exc):
        log.debug("udp listener error: %s", exc)


async def _expire_state(listener):
    while True:
        await asyncio.sleep(UDP_IDLE_SECONDS / 2)
        listener.relays.expire(UDP_IDLE_SECONDS)
        _prune_failures(time.monotonic())


async def _read_client_hello(reader):
    """The first bytes a client sends; None when it says nothing, which is a scan."""
    try:
        data = await asyncio.wait_for(reader.read(65536), TCP_CLIENT_HELLO_SECONDS)
    except (asyncio.TimeoutError, OSError):
        return None
    return data or None


def _looks_like_client(data):
    """A VS client opens with a protobuf NetworkPacket, so field 1 (0x08) comes first.

    Scanners open with TLS (0x16), HTTP (a letter) or a Minecraft length varint, so a
    mismatch costs only the hold wait, never a dropped player.
    """
    return len(data) >= 4 and data[0] == 0x08


async def _connect_upstream(client, reader, writer, on_wait=None):
    """Keep retrying while the server cold-starts, so the client never sees a drop.

    Returns (upstream, None) on success and (None, "left" | "deadline") when it gives
    up, because a client leaving is the client's business, not a forward failure.
    """
    deadline = time.monotonic() + TCP_CONNECT_DEADLINE_SECONDS
    while True:
        if writer.is_closing() or reader.at_eof():
            log.info("client %s left while waiting for the server", client)
            return None, "left"
        if on_wait is not None:
            on_wait()
        try:
            upstream = await asyncio.wait_for(
                asyncio.open_connection(*target), TCP_CONNECT_ATTEMPT_SECONDS
            )
            return upstream, None
        except (OSError, asyncio.TimeoutError) as exc:
            if time.monotonic() >= deadline:
                log.info(
                    "giving up on %s after %ss: %s",
                    client,
                    TCP_CONNECT_DEADLINE_SECONDS,
                    exc,
                )
                return None, "deadline"
            await asyncio.sleep(1)


async def _pipe(src, dst):
    try:
        while True:
            data = await src.read(65536)
            if not data:
                break
            dst.write(data)
            await dst.drain()
    except OSError as exc:
        log.debug("pipe closed: %s", exc)
    finally:
        dst.close()


async def handle_tcp(reader, writer):
    """Count the connection once it behaves like a client, then forward it."""
    client = writer.get_extra_info("peername") or ("unknown", 0)
    ip = client[0]
    packets["tcp"] += 1
    if not _acquire("tcp", ip):
        _failed_attempt(client, "tcp", "reject")
        writer.close()
        with contextlib.suppress(OSError):
            await writer.wait_closed()
        return
    try:
        first = await _read_client_hello(reader)
        if first is None:
            # Silence is a scan or an abandoned click: hold no server awake for it.
            _failed_attempt(client, "tcp", "scan")
            return
        started = time.monotonic()
        counted = _looks_like_client(first)
        if counted:
            wake_events["tcp"] += 1
            _client_ok(client, "tcp")
            log.info("client %s sent a handshake: counting a wake", client)

        def on_wait():
            # A scanner speaks once and hangs up, so only a client still here after
            # the hold counts. The handshake path above never reaches this.
            nonlocal counted
            if not counted and time.monotonic() - started >= WAKE_HOLD_SECONDS:
                counted = True
                wake_events["tcp"] += 1
                _client_ok(client, "tcp")
                log.info("client %s stayed: counting a wake", client)

        if target is None:
            # Nothing to forward to, so the handshake test cannot run; count the
            # speech anyway, because the wake is what brings the target back.
            if not counted:
                counted = True
                wake_events["tcp"] += 1
                _client_ok(client, "tcp")
            forward_errors["tcp"] += 1
            return
        upstream, reason = await _connect_upstream(client, reader, writer, on_wait)
        if upstream is None:
            if reason == "left":
                # Only a counted client held the server awake; a scan that speaks and
                # hangs up never woke anything, so it is not an abandoned wake.
                if counted:
                    abandoned["tcp"] += 1
                else:
                    _failed_attempt(client, "tcp", "scan")
            else:
                forward_errors["tcp"] += 1
            return
        upstream_reader, upstream_writer = upstream
        upstream_writer.write(first)
        await upstream_writer.drain()
        await asyncio.gather(
            _pipe(reader, upstream_writer),
            _pipe(upstream_reader, writer),
        )
    finally:
        _release("tcp", ip)
        writer.close()
        with contextlib.suppress(OSError):
            await writer.wait_closed()


def _render_metrics():
    lines = [
        "# HELP vints_standin_packets_total Packets clients sent (tcp counts connections).",
        "# TYPE vints_standin_packets_total counter",
    ]
    for proto, value in packets.items():
        lines.append(f'vints_standin_packets_total{{proto="{proto}"}} {value}')
    lines += [
        "# HELP vints_standin_wake_events_total Client traffic past the scan filter.",
        "# TYPE vints_standin_wake_events_total counter",
    ]
    for proto, value in wake_events.items():
        lines.append(f'vints_standin_wake_events_total{{proto="{proto}"}} {value}')
    lines += [
        "# HELP vints_standin_forward_errors_total Packets the stand-in could not deliver.",
        "# TYPE vints_standin_forward_errors_total counter",
    ]
    for proto, value in forward_errors.items():
        lines.append(f'vints_standin_forward_errors_total{{proto="{proto}"}} {value}')
    lines += [
        "# HELP vints_standin_abandoned_total Clients that woke the server and left.",
        "# TYPE vints_standin_abandoned_total counter",
    ]
    for proto, value in abandoned.items():
        lines.append(f'vints_standin_abandoned_total{{proto="{proto}"}} {value}')
    lines += [
        "# HELP vints_standin_rejected_total Clients refused because a cap was hit.",
        "# TYPE vints_standin_rejected_total counter",
    ]
    for proto, value in rejected.items():
        lines.append(f'vints_standin_rejected_total{{proto="{proto}"}} {value}')
    lines += [
        "# HELP vints_standin_sessions TCP sessions held, including cold-start waits.",
        "# TYPE vints_standin_sessions gauge",
        f"vints_standin_sessions {_live['tcp']}",
        "# HELP vints_standin_udp_flows Upstream UDP flows open.",
        "# TYPE vints_standin_udp_flows gauge",
        f"vints_standin_udp_flows {_live['udp']}",
        "# HELP vints_standin_tracked_clients Clients holding a failed-attempt count.",
        "# TYPE vints_standin_tracked_clients gauge",
        f"vints_standin_tracked_clients {len(_failures)}",
    ]
    return "\n".join(lines) + "\n"


async def handle_http(reader, writer):
    """Just enough HTTP for /metrics and /healthz."""
    try:
        request = await asyncio.wait_for(
            reader.readuntil(b"\r\n\r\n"), HTTP_READ_TIMEOUT_SECONDS
        )
        path = request.split(b" ")[1].decode()
    except (
        asyncio.TimeoutError,
        asyncio.IncompleteReadError,
        asyncio.LimitOverrunError,
        IndexError,
        OSError,
    ):
        writer.close()
        return
    if path == "/metrics":
        body = _render_metrics().encode()
        status, content_type = "200 OK", "text/plain; version=0.0.4"
    elif path == "/healthz":
        body, status, content_type = b"ok\n", "200 OK", "text/plain"
    else:
        body, status, content_type = b"not found\n", "404 Not Found", "text/plain"
    headers = (
        f"HTTP/1.1 {status}\r\n"
        f"Content-Type: {content_type}\r\n"
        f"Content-Length: {len(body)}\r\n"
        "Connection: close\r\n\r\n"
    )
    writer.write(headers.encode() + body)
    await writer.drain()
    writer.close()
    with contextlib.suppress(OSError):
        await writer.wait_closed()


async def main():
    logging.basicConfig(level=LOG_LEVEL, format="%(asctime)s %(levelname)s %(message)s")
    # As PID 1 the kernel drops signals with no handler, so shutdown would wait out
    # the whole grace period. Turn SIGTERM/SIGINT into an orderly stop.
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stop.set)

    log.info(
        "stand-in: game port %s, metrics %s, target %s",
        PORT,
        METRICS_PORT,
        VINTS_TARGET,
    )
    listener = UdpListener()
    udp_transport, _ = await loop.create_datagram_endpoint(
        lambda: listener, local_addr=("0.0.0.0", PORT)
    )
    tcp = await asyncio.start_server(handle_tcp, "0.0.0.0", PORT)
    http = await asyncio.start_server(handle_http, "0.0.0.0", METRICS_PORT)
    log.info("tcp/udp listening on %s", PORT)

    tasks = [
        asyncio.create_task(tcp.serve_forever()),
        asyncio.create_task(http.serve_forever()),
        asyncio.create_task(_expire_state(listener)),
        asyncio.create_task(_resolve_target(stop)),
    ]
    await stop.wait()
    log.info("shutting down")
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)
    tcp.close()
    http.close()
    udp_transport.close()


if __name__ == "__main__":
    asyncio.run(main())
