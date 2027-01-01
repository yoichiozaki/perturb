"""The part of httpx that the HTTP adapter uses, for unit tests without a client
library: the adapter answers in the library of the request's own module, which
is this one. ``integrations/agents`` runs the real clients."""

import json as _json


class ReadTimeout(Exception):
    def __init__(self, message, *, request=None):
        super().__init__(message)
        self.request = request


class RemoteProtocolError(ReadTimeout):
    pass


class SyncByteStream:
    def close(self):
        pass


class AsyncByteStream:
    async def aclose(self):
        pass


class Body(SyncByteStream, AsyncByteStream):
    """A body in two chunks, which counts its reads and closes. ``error`` breaks
    it after the first."""

    def __init__(self, content=b"", error=None):
        middle = len(content) // 3
        self.chunks = [content[:middle], content[middle:]]
        self.error = error
        self.closed = 0

    def __iter__(self):
        yield self.chunks[0]
        if self.error is not None:
            raise self.error
        yield self.chunks[1]

    async def __aiter__(self):
        for chunk in self:
            yield chunk

    def close(self):
        self.closed += 1

    async def aclose(self):
        self.closed += 1


class Headers:
    def __init__(self, items=()):
        pairs = items.multi_items() if isinstance(items, Headers) else items
        pairs = pairs.items() if isinstance(pairs, dict) else pairs
        self._items = [(name.lower(), value) for name, value in pairs]

    def multi_items(self):
        return list(self._items)

    def get(self, name, default=None):
        return dict(self._items).get(name.lower(), default)


class URL:
    def __init__(self, path):
        self.path = path


class _Message:
    def _hold(self, headers, content, json, stream, extensions):
        if json is not None:
            content = _json.dumps(json).encode()
            headers = [*Headers(headers).multi_items(), ("content-type", JSON)]
        self.headers = Headers(headers)
        self.stream = Body(content) if stream is None else stream
        self.extensions = extensions or {}

    def read(self):
        if not hasattr(self, "content"):
            assert isinstance(self.stream, SyncByteStream)
            try:
                self.content = b"".join(self.stream)
            except BaseException:
                self.stream.close()
                raise
        return self.content

    async def aread(self):
        if not hasattr(self, "content"):
            assert isinstance(self.stream, AsyncByteStream)
            try:
                self.content = b"".join([chunk async for chunk in self.stream])
            except BaseException:
                await self.stream.aclose()
                raise
        return self.content

    def close(self):
        self.stream.close()

    async def aclose(self):
        await self.stream.aclose()


JSON = "application/json"


class Request(_Message):
    def __init__(
        self, method, url, *, headers=(), content=b"", json=None, extensions=None
    ):
        self.method = method
        self.url = url if isinstance(url, URL) else URL(url)
        self._hold(headers, content, json, None, extensions)


class Response(_Message):
    def __init__(
        self,
        status_code,
        *,
        headers=(),
        content=b"",
        json=None,
        stream=None,
        request=None,
        extensions=None,
    ):
        self.status_code = status_code
        self.request = request
        self._hold(headers, content, json, stream, extensions)
