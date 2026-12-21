import asyncio

from dwarf_relay.proxy import UdpRelay


class Events:
    def __init__(self):
        self.items: list[dict] = []

    def write(self, **event):
        self.items.append(event)


class Echo(asyncio.DatagramProtocol):
    """A scope that answers each discovery datagram."""

    def connection_made(self, transport):
        self.transport = transport

    def datagram_received(self, data, addr):
        self.transport.sendto(b"reply:" + data, addr)


class Inbox(asyncio.DatagramProtocol):
    def __init__(self):
        self.got: asyncio.Queue = asyncio.Queue()

    def datagram_received(self, data, addr):
        self.got.put_nowait(data)


async def start(idle_s: float):
    loop = asyncio.get_running_loop()
    scope, _ = await loop.create_datagram_endpoint(Echo, local_addr=("127.0.0.1", 0))
    relay = UdpRelay("127.0.0.1", scope.get_extra_info("sockname")[1], Events(), idle_s=idle_s)
    listener, _ = await loop.create_datagram_endpoint(lambda: relay, local_addr=("127.0.0.1", 0))
    return scope, relay, listener, listener.get_extra_info("sockname")


async def sender():
    transport, inbox = await asyncio.get_running_loop().create_datagram_endpoint(Inbox, local_addr=("127.0.0.1", 0))
    return transport, inbox


def test_reply_returns_to_the_sender():
    async def run():
        scope, relay, listener, addr = await start(idle_s=5)
        app, inbox = await sender()
        app.sendto(b"who", addr)
        reply = await asyncio.wait_for(inbox.got.get(), 2)
        for t in (app, listener, scope):
            t.close()
        return reply
    assert asyncio.run(run()) == b"reply:who"


def test_quiet_sender_socket_closes():
    """The app searches from a new port each time: one socket per search must not stay open."""
    async def run():
        scope, relay, listener, addr = await start(idle_s=0.2)
        endpoints = []
        for _ in range(5):
            app, inbox = await sender()
            app.sendto(b"who", addr)
            await asyncio.wait_for(inbox.got.get(), 2)
            endpoints.append(relay.clients[app.get_extra_info("sockname")].result())
            app.close()
        assert len(relay.clients) == 5
        await asyncio.sleep(0.4)
        left = len(relay.clients), [e.is_closing() for e in endpoints]
        for t in (listener, scope):
            t.close()
        return left
    count, closing = asyncio.run(run())
    assert count == 0 and all(closing)


def test_one_socket_per_sender_even_for_datagrams_in_a_burst():
    async def run():
        scope, relay, listener, addr = await start(idle_s=5)
        app, inbox = await sender()
        for i in range(3):
            app.sendto(b"who%d" % i, addr)
        replies = sorted([await asyncio.wait_for(inbox.got.get(), 2) for _ in range(3)])
        count = len(relay.clients)
        for t in (app, listener, scope):
            t.close()
        return replies, count
    replies, count = asyncio.run(run())
    assert replies == [b"reply:who0", b"reply:who1", b"reply:who2"] and count == 1
