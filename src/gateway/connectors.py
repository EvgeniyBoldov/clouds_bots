"""Transport for REST connectors backed by an external system's settings."""

from dataclasses import replace
from urllib.parse import unquote

import httpx

from .integrations import ExternalSystem


class RestConnector:
    """Subclass to keep a service's paths, payloads and response parsing together."""

    def __init__(self, system: ExternalSystem) -> None:
        if system.protocol not in (None, "rest"):
            raise ValueError("REST connector requires a REST external system")
        self.system = system

    async def request(
        self,
        method: str,
        path: str = "",
        *,
        params: httpx.QueryParams | dict | None = None,
        json: object = None,
        extra_headers: dict[str, str] | None = None,
    ) -> httpx.Response:
        """Append a relative path to the configured URL, preserving the API prefix."""
        endpoint = self.system
        if path:
            segments = [unquote(segment) for segment in path.removesuffix("/").split("/")]
            if any(
                segment in ("", ".", "..")
                or any(char in "/\\?#:" or ord(char) < 32 or ord(char) == 127 for char in segment)
                for segment in segments
            ):
                raise ValueError("Use a relative REST path and pass query parameters separately")
            url = httpx.URL(endpoint.url)
            query = url.query
            raw_path = url.raw_path.split(b"?", 1)[0].rstrip(b"/")
            url = url.copy_with(raw_path=raw_path + b"/" + httpx.URL(path).raw_path)
            if query:
                url = url.copy_with(query=query)
            endpoint = replace(endpoint, url=str(url))
        return await endpoint.request(method, params=params, json=json, extra_headers=extra_headers)
