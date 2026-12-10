#!/usr/bin/env python3
"""Smoke-test peer standing in for the real server: echoes UDP and TCP on :14242.

Not part of the image; the smoke job copies it into the stand-in container.
"""

import os
import socket
import threading

PORT = 14242

with open("/tmp/fake-vints.pid", "w") as pidfile:
    pidfile.write(str(os.getpid()))


def serve_udp():
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.bind(("127.0.0.1", PORT))
    while True:
        data, addr = sock.recvfrom(65535)
        sock.sendto(b"ack:" + data, addr)


def echo_once(conn):
    with conn:
        data = conn.recv(65535)
        conn.sendall(b"ack:" + data)


def serve_tcp():
    sock = socket.socket()
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind(("127.0.0.1", PORT))
    sock.listen(8)
    while True:
        conn, _ = sock.accept()
        threading.Thread(target=echo_once, args=(conn,), daemon=True).start()


threading.Thread(target=serve_udp, daemon=True).start()
serve_tcp()
