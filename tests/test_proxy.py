import asyncio
import json
import struct

import pytest

from dwarf_relay.proxy import AppLink, Log, Relay, WsStream, decode_packet, http_requests, redact, rename
from dwarf_relay.protocol import base
from dwarf_relay.wire import parse

HANDSHAKE = b"GET /?client_id=x HTTP/1.1\r\nUpgrade: websocket\r\n\r\n"


def frame(payload: bytes, opcode: int = 2, mask: bool = False) -> bytes:
    size = len(payload)
    if size < 126:
        head = bytes([0x80 | opcode, size | (0x80 if mask else 0)])
    else:
        head = bytes([0x80 | opcode, 126 | (0x80 if mask else 0)]) + struct.pack(">H", size)
    if not mask:
        return head + payload
    key = b"\x01\x02\x03\x04"
    return head + key + bytes(b ^ key[i % 4] for i, b in enumerate(payload))


def test_ws_stream_decodes_masked_extended_frames_split_at_every_byte():
    payload = bytes(range(256)) * 2
    data = HANDSHAKE + frame(payload, mask=True) + frame(b"\x03\xe8bye", opcode=8)
    stream = WsStream()
    frames = []
    for i in range(len(data)):
        frames += stream.feed(data[i : i + 1])
    assert frames == [(2, payload), (8, b"\x03\xe8bye")]


def test_decode_packet_keeps_undecodable_body_as_hex():
    packet = base.WsPacket(module_id=3, cmd=11005, type=3, data=b"\xff", client_id="id").SerializeToString()
    decoded = decode_packet(packet)
    assert (decoded["module"], decoded["cmd"], decoded["data"]) == (3, 11005, "ff")
    assert "fields" not in decoded


def test_redact_removes_scope_credentials_and_keeps_other_values():
    body = b'{"staWifiPwd": "secret1", "devicePwd":"secret2", "ble_psd":"secret3", "staWifiName": "net"}'
    result = redact(body)
    assert b"secret" not in result
    assert b'"staWifiName": "net"' in result


def test_relay_passes_bytes_unchanged_and_logs_control_traffic(tmp_path):
    packet = base.WsPacket(module_id=6, cmd=14011, type=0).SerializeToString()
    request = HANDSHAKE + frame(packet, mask=True)
    reply = b"HTTP/1.1 101 Switching\r\n\r\n" + frame(base.WsPacket(cmd=14011, type=3).SerializeToString())

    async def scenario():
        seen = []

        async def scope(reader, writer):
            seen.append(await reader.readexactly(len(request)))
            writer.write(reply)
            await writer.drain()
            writer.close()

        upstream = await asyncio.start_server(scope, "127.0.0.1", 0)
        upstream_port = upstream.sockets[0].getsockname()[1]
        log = Log(tmp_path / "proxy.jsonl")
        relay = Relay("127.0.0.1", log, ports=(0,))
        relay._upstream_port = lambda _: upstream_port
        relay_server = await asyncio.start_server(lambda r, w: relay.handle(9900, r, w), "127.0.0.1", 0)
        reader, writer = await asyncio.open_connection("127.0.0.1", relay_server.sockets[0].getsockname()[1])
        writer.write(request)
        await writer.drain()
        received = await asyncio.wait_for(reader.read(), 5)
        writer.close()
        await asyncio.sleep(0.05)
        relay_server.close()
        upstream.close()
        return seen[0], received

    sent, received = asyncio.run(scenario())
    assert sent == request
    assert received == reply
    events = [json.loads(line) for line in (tmp_path / "proxy.jsonl").read_text().splitlines()]
    cmds = {(e["source"], e["cmd"], e["type"]) for e in events if e["event"] == "ws"}
    assert cmds == {("mcp", 14011, 0), ("scope", 14011, 3)}, "localhost clients are local tools"


class FakeWriter:
    def __init__(self):
        self.data = bytearray()

    def write(self, data):
        self.data += data

    async def drain(self):
        pass


def linked_relay(tmp_path):
    stream = WsStream()
    stream.feed(HANDSHAKE)
    writer = FakeWriter()
    relay = Relay("scope", Log(tmp_path / "proxy.jsonl"))
    relay.app_link = AppLink(5, stream, writer)
    relay.app_link.header = {1: 1, 2: 7, 3: 2, 8: b"app-id"}
    return relay, stream, writer


def test_inject_uses_app_identity_in_a_valid_masked_frame(tmp_path):
    relay, _, writer = linked_relay(tmp_path)
    asyncio.run(relay.inject(6, 14008, b""))

    assert writer.data[1] & 0x80, "scope requires masked client frames"
    reader = WsStream()
    reader.handshake = b"done"
    [(opcode, payload)] = reader.feed(bytes(writer.data))
    decoded = decode_packet(payload)
    assert (opcode, decoded["module"], decoded["cmd"], decoded["client"]) == (2, 6, 14008, "app-id")


def test_inject_waits_for_app_frame_to_finish(tmp_path):
    relay, stream, writer = linked_relay(tmp_path)
    partial = frame(b"payload", mask=True)
    stream.feed(partial[:3])

    async def scenario():
        task = asyncio.create_task(relay.inject(6, 14008, b""))
        await asyncio.sleep(0.02)
        assert not writer.data
        stream.feed(partial[3:])
        await task

    asyncio.run(scenario())
    assert writer.data


def test_inject_fails_with_no_app_connection(tmp_path):
    relay = Relay("scope", Log(tmp_path / "proxy.jsonl"))
    with pytest.raises(RuntimeError, match="no app connection"):
        asyncio.run(relay.inject(6, 14008, b""))


def test_rename_keeps_protobuf_length_prefix_valid():
    reply = base.WsPacket(cmd=13500, client_id="DWARF3_57D0EC").SerializeToString()
    assert parse(rename(reply)) == [(5, 13500), (8, b"DWARF3_RELAY1")]


def test_http_requests_finds_pipelined_requests_and_keeps_a_body_only_for_writes():
    chunk = (
        b"GET /thumb/a.jpg HTTP/1.1\r\nHost: x\r\n\r\n"
        b'POST /album/delete HTTP/1.1\r\nHost: x\r\nContent-Length: 20\r\n\r\n{"path":"/Astronomy/s"}'
    )
    assert http_requests(chunk) == [
        {"method": "GET", "path": "/thumb/a.jpg"},
        {"method": "POST", "path": "/album/delete", "body": '{"path":"/Astronomy/s"}'},
    ]
    assert http_requests(b"\x81\x05binary") == []


def test_scope_falls_back_when_the_app_connection_goes_away():
    """The app leaving mid-command must not fail the command: the Scope reconnects with the relay's own link."""
    from dwarf_relay.client import ConnectionLost
    from dwarf_relay.scope import Scope

    class Gone:
        def send(self, module, cmd, data=b""):
            raise ConnectionLost("no app connection to carry the command")

        def call(self, module, cmd, data=b"", timeout=20.0):
            raise ConnectionLost("no app connection to carry the command")

        def close(self):
            pass

    class Own:
        def __init__(self):
            self.sent = []

        def send(self, module, cmd, data=b""):
            self.sent.append((module, cmd, data))

        def call(self, module, cmd, data=b"", timeout=20.0):
            self.sent.append((module, cmd, data))
            return [(1, 0)]

        def close(self):
            pass

    own = Own()
    scope = Scope("scope", log=lambda *_: None, client=Gone(), reconnect=lambda: own)
    scope._send(6, 14008, b"x")
    assert own.sent == [(6, 14008, b"x")]
    assert scope._call(6, 14011, b"") == [(1, 0)]


def test_inject_failure_is_a_lost_connection(tmp_path):
    from dwarf_relay.client import ConnectionLost

    relay = Relay("scope", Log(tmp_path / "proxy.jsonl"))
    with pytest.raises(ConnectionLost):
        asyncio.run(relay.inject(6, 14008, b""))


def test_stdout_gets_full_events_but_not_video_or_images(tmp_path, capsys):
    log = Log(tmp_path / "proxy.jsonl", full=True)
    log.write(event="ws", conn=1, source="scope", cmd=15209, data="0a0b")
    log.write(event="open", conn=2, port=554, peer="x")
    log.write(event="http_request", conn=3, port=8092, method="GET", path="/photo/IMG_1.jpg")
    log.write(event="http_request", conn=3, port=8092, method="GET", path="/list")
    log.write(event="ws_close", conn=1, source="app", code=1000, reason="")
    lines = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert [(line["event"], line.get("path")) for line in lines] == [
        ("ws", None), ("http_request", "/list"), ("ws_close", None)]
    assert lines[0]["data"] == "0a0b" and lines[2]["source"] == "app"
    assert len((tmp_path / "proxy.jsonl").read_text().splitlines()) == 5  # The file keeps everything.


def test_log_full_off_prints_only_the_summary(tmp_path, capsys):
    log = Log(tmp_path / "proxy.jsonl", full=False)
    log.write(event="ws", conn=1, source="app", cmd=13010, type=None, fields=[], data="ff")
    assert json.loads(capsys.readouterr().out) == {"event": "command", "source": "app", "command": "13010"}


def test_a_local_connection_never_displaces_the_app(tmp_path):
    relay = Relay("scope", Log(tmp_path / "proxy.jsonl", full=False))
    app, poll = AppLink(1, WsStream(), None), AppLink(2, WsStream(), None, local=True)
    relay.claim_app_link(poll)
    assert relay.app_link is poll and not relay.app_connected  # A poll alone is not the app.
    relay.claim_app_link(app)
    assert relay.app_link is app and relay.app_connected
    relay.claim_app_link(poll)
    assert relay.app_link is app and relay.app_connected  # The app stays through each poll.
    relay.claim_app_link(AppLink(3, WsStream(), None, local=True))
    assert relay.app_link is app


def test_the_app_takes_the_scope_slot_from_the_relays_own_connection(tmp_path, monkeypatch):
    monkeypatch.setattr("dwarf_relay.proxy.SLOT_SETTLE_S", 0)

    async def scenario():
        holder = []  # The scope takes one control client and refuses the rest.

        async def scope(reader, writer):
            if holder:
                writer.write(b"OCCUPIED")
                writer.close()
                return
            holder.append(writer)
            try:
                while data := await reader.read(1024):
                    writer.write(b"scope:" + data)
                    await writer.drain()
            finally:
                holder.clear()
                writer.close()

        upstream = await asyncio.start_server(scope, "127.0.0.1", 0)
        upstream_port = upstream.sockets[0].getsockname()[1]
        relay = Relay("127.0.0.1", Log(tmp_path / "proxy.jsonl", full=False), ports=(0,))
        relay._upstream_port = lambda _: upstream_port
        kinds = iter([True, False])  # The relay's own tool connects first, then the app.
        relay.is_local = lambda peer: next(kinds)
        server = await asyncio.start_server(lambda r, w: relay.handle(9900, r, w), "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]

        tool_reader, tool_writer = await asyncio.open_connection("127.0.0.1", port)
        tool_writer.write(b"tool")
        assert await asyncio.wait_for(tool_reader.read(1024), 5) == b"scope:tool"

        app_reader, app_writer = await asyncio.open_connection("127.0.0.1", port)
        app_writer.write(b"app")
        app_reply = await asyncio.wait_for(app_reader.read(1024), 5)
        tool_after = await asyncio.wait_for(tool_reader.read(1024), 5)

        app_writer.close()
        tool_writer.close()
        server.close()
        upstream.close()
        return app_reply, tool_after, relay.local_control

    app_reply, tool_after, local_control = asyncio.run(scenario())
    assert app_reply == b"scope:app"
    assert tool_after == b"", "the tool's connection was closed so the app could have the slot"
    assert local_control == {}
