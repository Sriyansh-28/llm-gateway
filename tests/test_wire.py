"""The provider client against a real socket, where a cut-off is a closed connection."""

import asyncio

import pytest

from gateway.config import Timeouts
from gateway.providers.base import Failure, ProviderError
from gateway.providers.openai_api import OpenAIProvider

TIMEOUTS = Timeouts(connect_s=0.3, first_token_s=0.5, total_s=1)
CHUNK = b'data: {"choices":[{"index":0,"delta":{"content":"hi"},"finish_reason":null}]}\n\n'
OK = b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nTransfer-Encoding: chunked\r\n\r\n"


def framed(data: bytes) -> bytes:
    return f"{len(data):x}\r\n".encode() + data + b"\r\n"


async def run(answer: bytes, *, stream: bool):
    async def serve(reader, writer):
        await reader.readuntil(b"\r\n\r\n")
        writer.write(answer)
        await writer.drain()
        writer.close()

    server = await asyncio.start_server(serve, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    provider = OpenAIProvider("p", f"http://127.0.0.1:{port}", "k")
    try:
        if stream:
            return [c async for c in provider.stream("m", {}, TIMEOUTS)]
        return await provider.complete("m", {}, TIMEOUTS)
    finally:
        await provider.aclose()
        server.close()


@pytest.mark.parametrize(
    "answer",
    [
        OK + framed(CHUNK),  # the connection drops
        OK + framed(CHUNK) + b"0\r\n\r\n",  # a clean end, but no finish_reason
        OK + framed(CHUNK + b"data: [DONE]\n\n") + b"0\r\n\r\n",
    ],
)
async def test_a_stream_without_an_ending_is_cut_off(answer):
    with pytest.raises(ProviderError) as caught:
        await run(answer, stream=True)
    assert caught.value.failure is Failure.CUT_OFF


async def test_a_whole_reply_cut_in_half():
    with pytest.raises(ProviderError) as caught:
        await run(b'HTTP/1.1 200 OK\r\nContent-Length: 500\r\n\r\n{"choi', stream=False)
    assert caught.value.failure is Failure.CUT_OFF


@pytest.mark.parametrize(
    ("body", "failure"),
    [
        (b'{"error":{"code":429,"message":"slow down"}}', Failure.RATE_LIMITED),
        (b'{"error":{"message":"?"}}', Failure.SERVER),
        (b'{"choices":[]}', Failure.SERVER),
        (b"<html>", Failure.SERVER),
        (b"[]", Failure.SERVER),
    ],
)
async def test_a_200_that_is_really_an_error(body, failure):
    head = f"HTTP/1.1 200 OK\r\nContent-Length: {len(body)}\r\n\r\n".encode()
    with pytest.raises(ProviderError) as caught:
        await run(head + body, stream=False)
    assert caught.value.failure is failure


async def test_nothing_listening():
    provider = OpenAIProvider("p", "http://127.0.0.1:1", "k")
    with pytest.raises(ProviderError) as caught:
        await provider.complete("m", {}, TIMEOUTS)
    assert caught.value.failure in {Failure.NETWORK, Failure.CONNECT_TIMEOUT}
    await provider.aclose()
