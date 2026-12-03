#!/usr/bin/env python3
"""Lightweight zero-dependency RFC 6455 WebSocket + STOMP 1.2 client pool for E5."""

from __future__ import annotations

import base64
import json
import os
import selectors
import socket
import struct
import threading
import time
from typing import Any, Dict, List, Optional


def _encode_ws_text_frame(payload: bytes) -> bytes:
    mask_key = os.urandom(4)
    length = len(payload)
    header = bytearray([0x81])  # FIN + text frame
    if length < 126:
        header.append(0x80 | length)
    elif length < 65536:
        header.append(0x80 | 126)
        header.extend(struct.pack("!H", length))
    else:
        header.append(0x80 | 127)
        header.extend(struct.pack("!Q", length))
    header.extend(mask_key)
    masked = bytes(b ^ mask_key[i % 4] for i, b in enumerate(payload))
    return bytes(header) + masked


def _encode_ws_pong(payload: bytes) -> bytes:
    mask_key = os.urandom(4)
    length = len(payload)
    header = bytearray([0x8A, 0x80 | length])
    header.extend(mask_key)
    masked = bytes(b ^ mask_key[i % 4] for i, b in enumerate(payload))
    return bytes(header) + masked


class _WsStompConn:
    def __init__(self, idx: int, host: str, port: int, path: str, topics: List[str]):
        self.idx = idx
        self.host = host
        self.port = port
        self.path = path
        self.topics = topics
        self.sock: Optional[socket.socket] = None
        self.recv_buf = bytearray()
        self.send_buf = bytearray()
        self.ws_upgraded = False
        self.stomp_connected = False
        self.subscribed = False
        self.closed = False

    def connect(self) -> None:
        s = socket.create_connection((self.host, self.port), timeout=10)
        s.setblocking(False)
        self.sock = s
        key = base64.b64encode(os.urandom(16)).decode("ascii")
        req = (
            f"GET {self.path} HTTP/1.1\r\n"
            f"Host: {self.host}:{self.port}\r\n"
            f"Upgrade: websocket\r\n"
            f"Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            f"Sec-WebSocket-Version: 13\r\n\r\n"
        ).encode("ascii")
        self.send_buf.extend(req)


class StompClientPool:
    """Manages N concurrent STOMP-over-WebSocket subscribers in one selector thread."""

    def __init__(
        self,
        num_clients: int,
        host: str = "localhost",
        port: int = 8080,
        path: str = "/ws-raw",
        topics_fn=None,
    ):
        self.num_clients = num_clients
        self.host = host
        self.port = port
        self.path = path
        self.topics_fn = topics_fn or (lambda idx: [])
        self.conns: List[_WsStompConn] = []
        self.messages: List[Dict[str, Any]] = []
        self.connect_errors = 0
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._ready = threading.Event()

    def start(self, connect_timeout_s: float = 15.0) -> int:
        self._stop.clear()
        self._ready.clear()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()
        self._ready.wait(timeout=connect_timeout_s)
        with self._lock:
            return sum(1 for c in self.conns if c.stomp_connected)

    def stop(self) -> Dict[str, Any]:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=10)
        with self._lock:
            connected = sum(1 for c in self.conns if c.stomp_connected)
            return {
                "requested_clients": self.num_clients,
                "connected_clients": connected,
                "connect_errors": self.connect_errors,
                "messages": list(self.messages),
            }

    def _run(self) -> None:
        sel = selectors.DefaultSelector()
        for i in range(self.num_clients):
            c = _WsStompConn(i, self.host, self.port, self.path, self.topics_fn(i))
            try:
                c.connect()
                sel.register(c.sock, selectors.EVENT_READ | selectors.EVENT_WRITE, data=c)
                self.conns.append(c)
            except Exception:
                self.connect_errors += 1

        start_wait = time.time()
        while not self._stop.is_set():
            if not self._ready.is_set():
                if all(c.subscribed or c.closed for c in self.conns) or (time.time() - start_wait > 10.0):
                    self._ready.set()

            for key in list(sel.get_map().values()):
                c: _WsStompConn = key.data
                events = selectors.EVENT_READ | (selectors.EVENT_WRITE if c.send_buf else 0)
                if key.events != events:
                    try:
                        sel.modify(c.sock, events, data=c)
                    except Exception:
                        pass

            ready = sel.select(timeout=0.05)
            for key, mask in ready:
                c: _WsStompConn = key.data
                if mask & selectors.EVENT_WRITE and c.send_buf:
                    try:
                        sent = c.sock.send(c.send_buf)
                        del c.send_buf[:sent]
                    except BlockingIOError:
                        pass
                    except Exception:
                        c.closed = True
                        try:
                            sel.unregister(c.sock)
                        except Exception:
                            pass
                        continue

                if mask & selectors.EVENT_READ:
                    try:
                        chunk = c.sock.recv(65536)
                        if not chunk:
                            c.closed = True
                            sel.unregister(c.sock)
                            continue
                        c.recv_buf.extend(chunk)
                        self._process_recv(c)
                    except BlockingIOError:
                        pass
                    except Exception:
                        c.closed = True
                        try:
                            sel.unregister(c.sock)
                        except Exception:
                            pass

        for c in self.conns:
            if c.sock:
                try:
                    c.sock.close()
                except Exception:
                    pass
        sel.close()

    def _process_recv(self, c: _WsStompConn) -> None:
        if not c.ws_upgraded:
            idx = c.recv_buf.find(b"\r\n\r\n")
            if idx == -1:
                return
            header_bytes = bytes(c.recv_buf[: idx + 4])
            del c.recv_buf[: idx + 4]
            if b"101 " not in header_bytes:
                c.closed = True
                return
            c.ws_upgraded = True
            connect_frame = b"CONNECT\naccept-version:1.2,1.1,1.0\nhost:localhost\n\n\x00"
            c.send_buf.extend(_encode_ws_text_frame(connect_frame))

        # Parse WebSocket frames
        while len(c.recv_buf) >= 2:
            b0, b1 = c.recv_buf[0], c.recv_buf[1]
            opcode = b0 & 0x0F
            masked = (b1 & 0x80) != 0
            plen = b1 & 0x7F
            pos = 2
            if plen == 126:
                if len(c.recv_buf) < pos + 2:
                    return
                (plen,) = struct.unpack("!H", c.recv_buf[pos : pos + 2])
                pos += 2
            elif plen == 127:
                if len(c.recv_buf) < pos + 8:
                    return
                (plen,) = struct.unpack("!Q", c.recv_buf[pos : pos + 8])
                pos += 8
            if masked:
                if len(c.recv_buf) < pos + 4:
                    return
                mask_key = bytes(c.recv_buf[pos : pos + 4])
                pos += 4
            if len(c.recv_buf) < pos + plen:
                return
            payload = bytes(c.recv_buf[pos : pos + plen])
            del c.recv_buf[: pos + plen]
            if masked:
                payload = bytes(b ^ mask_key[i % 4] for i, b in enumerate(payload))

            if opcode == 0x8:  # close
                c.closed = True
                return
            if opcode == 0x9:  # ping
                c.send_buf.extend(_encode_ws_pong(payload))
                continue
            if opcode in (0x1, 0x2, 0x0):
                self._handle_stomp_payload(c, payload)

    def _handle_stomp_payload(self, c: _WsStompConn, payload: bytes) -> None:
        recv_epoch = time.time()
        text = payload.decode("utf-8", errors="replace")
        for frame in text.split("\x00"):
            frame = frame.lstrip("\r\n")
            if not frame:
                continue
            if frame.startswith("CONNECTED"):
                c.stomp_connected = True
                for j, topic in enumerate(c.topics):
                    sub = f"SUBSCRIBE\nid:sub-{c.idx}-{j}\ndestination:{topic}\n\n\x00".encode("utf-8")
                    c.send_buf.extend(_encode_ws_text_frame(sub))
                c.subscribed = True
            elif frame.startswith("MESSAGE"):
                parts = frame.split("\n\n", 1)
                if len(parts) < 2:
                    continue
                hdr_block, body = parts[0], parts[1]
                dest = ""
                for line in hdr_block.splitlines()[1:]:
                    if line.startswith("destination:"):
                        dest = line.split(":", 1)[1].strip()
                try:
                    data = json.loads(body)
                except Exception:
                    continue
                with self._lock:
                    self.messages.append({
                        "client_idx": c.idx,
                        "received_epoch": recv_epoch,
                        "destination": dest,
                        "payload": data,
                    })
