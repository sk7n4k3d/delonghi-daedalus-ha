        reply = asyncio.get_running_loop().create_future()
        self._reply_waiters[request_id] = (message, reply)

    def deliver_reply(self, request_id: str, params: dict[str, Any]) -> bool:
        """Complete the waiter for ``request_id`` if one is registered.

        Returns ``True`` when a waiter was resolved.  The LAN listener calls
        this for every ``Response``/``Reply`` frame so
        :meth:`request_reply` can wake up.
        """
        entry = self._reply_waiters.pop(request_id, None)
        if entry is None:
            return False
        _message, reply = entry
        if not reply.done():
            reply.set_result(params)
        return True

    async def next_event(self, *, timeout: float | None = None) -> dict[str, Any] | None:
        """Wait for the next inbound frame; returns ``None`` when the WS is closed."""
        try:
            raw = await self._ws.receive(timeout=timeout)
        except (asyncio.TimeoutError, TimeoutError):
            return None
        except (aiohttp.ClientError, OSError):
            return None
        if raw.type not in (aiohttp.WSMsgType.TEXT, aiohttp.WSMsgType.BINARY):
            return None
        try:
            return parse_message(raw.data)
        except LanProtocolError:
            return None


def parse_auth_response(response: dict[str, Any]) -> int:
    """Extract ``ConnectionId`` from a parsed AUTH reply."""
    connection_id = response.get("ConnectionId")
    if not isinstance(connection_id, int):
        raise LanProtocolError("AUTH reply is missing a numeric ConnectionId")
    return connection_id


def build_login_params_legacy(*, loginID: str, password: str, api_key: str) -> dict[str, str]:
    """Legacy Gigya login params (pre-2025 cloud agent)."""
    return {
        "loginID": loginID,
        "password": password,
        "apiKey": api_key,
        "format": "json",
    }


def build_login_params_app_aligned(
    *, loginID: str, password: str, api_key: str, uid: str
) -> dict[str, str]:
    """App-aligned Gigya login params (2025 cloud agent, #119)."""
    return {
        "loginID": loginID,
        "password": password,
        "apiKey": api_key,
        "format": "json",
        "uid": uid,
    }


def build_gigya_login_url(email: str, password: str, api_key: str, uid: str) -> str:
    """Build the full Gigya login URL with app-aligned params (used for debugging)."""
    params = build_login_params_app_aligned(loginID=email, password=password, api_key=api_key, uid=uid)
    return f"{GIGYA_BASE}?{urllib.parse.urlencode(params)}"


__all__ = [
    "DaedalusApiClient",
    "DaedalusAuthError",
    "DaedalusConnectionError",
    "DaedalusError",
    "DaedalusLanConnection",
    "DaedalusLanIdentityError",
    "DaedalusLanSerialMismatchError",
    "GigyaAuthError",
    "LanAuthRejectedError",
    "LanProtocolError",
    "build_login_params_app_aligned",
    "build_login_params_legacy",
    "build_gigya_login_url",
    "parse_auth_response",
    "sanitize_text",
]