from __future__ import annotations

from collections.abc import Callable
from copy import deepcopy
from typing import Any, Literal, Optional

from supertokens_python.framework.response import BaseResponse


class BufferedAuthenticationResponse(BaseResponse):
    """Stage direct writes made by API overrides to ``api_options.response``.

    SDK session tokens use request-attached response mutators instead. Rejected
    issuance must detach that session separately before middleware runs them.
    """

    def __init__(self, response: BaseResponse):
        super().__init__({}, 200)
        self._response = response
        self._writes: list[Callable[[], object]] = []
        self._headers: dict[str, Optional[str]] = {}

    def set_cookie(
        self, key: str, value: str, expires: int, path: str = "/", domain: Optional[str] = None,
        secure: bool = False, httponly: bool = False, samesite: Literal["lax", "strict", "none"] = "lax",
    ) -> None:
        self._writes.append(lambda: self._response.set_cookie(
            key, value, expires, path, domain, secure, httponly, samesite,
        ))

    def set_header(self, key: str, value: str) -> None:
        self._headers[key.lower()] = value
        self._writes.append(lambda: self._response.set_header(key, value))

    def get_header(self, key: str) -> Optional[str]:
        if key.lower() in self._headers:
            return self._headers[key.lower()]
        return self._response.get_header(key)

    def remove_header(self, key: str) -> None:
        self._headers[key.lower()] = None
        self._writes.append(lambda: self._response.remove_header(key))

    def set_status_code(self, status_code: int) -> None:
        self.status_code = status_code
        self._writes.append(lambda: self._response.set_status_code(status_code))

    def set_json_content(self, content: dict[str, Any]) -> None:
        snapshot = deepcopy(content)
        self._writes.append(lambda: self._response.set_json_content(snapshot))

    def set_html_content(self, content: str) -> None:
        self._writes.append(lambda: self._response.set_html_content(content))

    def redirect(self, url: str) -> BaseResponse:
        self._writes.append(lambda: self._response.redirect(url))
        return self

    def publish(self) -> None:
        writes, self._writes = self._writes, []
        for write in writes:
            write()
