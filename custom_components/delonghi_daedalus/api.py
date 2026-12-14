                )
            except LanAuthRejectedError as second_exc:
                raise DaedalusAuthError(
                    sanitize_text(
                        f"LAN AUTH handshake rejected with both {auth_message!r} and 'auth': {second_exc}",
                        host=host,
                        serial_number=serial_number,
                    )
                ) from second_exc

    async def _open_authed_ws(
        self,
        *,
        host: str,
        serial_number: str,
        jwt: str,
        auth_message: str,
        pin: aiohttp.Fingerprint,
    ) -> DaedalusLanConnection:
        """One WS connect + AUTH attempt.

        Raises `LanAuthRejectedError` (raw, caller decides escalation vs
        lowercase retry) only on a parsed ``Response != OK``; every other
        failure is a `DaedalusConnectionError`. The WS is closed on every
        failure path — no socket leak per cycle (audit 2026-11-05).
        """
        url = build_lan_ws_url(host)
        session = self._get_lan_session()
        try:
            async with asyncio.timeout(15):
                # Some firmware closes the LAN socket on WebSocket PING (issue #12).
                ws = await session.ws_connect(url, ssl=pin, heartbeat=None)
        except aiohttp.ServerFingerprintMismatch:
            raise DaedalusLanIdentityError(
                "LAN certificate changed. Verify the machine identity and update the certificate in Reconfigure."
            ) from None
        except (aiohttp.ClientError, OSError) as exc:
            # Both `{url}` and the aiohttp text carry the host — scrub here so
            # the message is clean in EVERY channel, including the raw
            # traceback HA prints for unexpected errors (no sanitizer runs
            # at that point).
            raise DaedalusConnectionError(sanitize_text(f"LAN WS connect to {url} failed: {exc}", host=host)) from exc

        # H-daedalus-2 (audit 2026-05-08): split network failures from auth
        # failures during the AUTH handshake. Transport errors map to
        # DaedalusConnectionError (transient, no Gigya call), and only an
        # explicit device-side rejection (a parsed frame with Response != OK,
        # audit 2026-11-05) raises LanAuthRejectedError; malformed replies are
        # transient too.
        try:
            # get_extra_info is also available on the minimum supported aiohttp.
            _configure_lan_keepalive(ws)
            await ws.send_str(build_auth_frame(serial_number=serial_number, jwt=jwt, message=auth_message))
            raw = await ws.receive(timeout=10)
            if raw.type not in (aiohttp.WSMsgType.TEXT, aiohttp.WSMsgType.BINARY):
                await ws.close()
                raise DaedalusConnectionError(
                    sanitize_text(f"LAN AUTH: unexpected WS frame type {raw.type!r}", host=host)
                )
            response = parse_message(raw.data)
            # Some machines omit the echo. When present, it must match the
            # serial selected in setup before a rejection can trigger a retry.
            echoed_serial = response.get("SerialNo", serial_number)
            if not isinstance(echoed_serial, str) or echoed_serial.casefold() != serial_number.casefold():
                message = "LAN endpoint reported a different machine serial number. Check the LAN address."
                _LOGGER.error(message)
                raise DaedalusLanSerialMismatchError(message)
            connection_id = parse_auth_response(response)
        except (aiohttp.ClientError, TimeoutError, OSError) as exc:
            # TimeoutError (ws.receive timing out on a machine that accepts
            # TCP but never answers the AUTH frame) and bare OSError (reset,
            # TLS abort) used to escape ALL the handlers below: the ws was
            # never closed and one socket leaked per 30 s cycle (audit
            # 2026-11-05). TimeoutError ⊂ OSError since 3.11; named
            # explicitly for clarity and older-runtime safety.
            await ws.close()
            raise DaedalusConnectionError(sanitize_text(f"LAN AUTH transport failed: {exc}", host=host)) from exc
        except LanAuthRejectedError:
            # Subclass of LanProtocolError: must be caught FIRST so the
            # rejection propagates raw to connect_lan (which owns the
            # lowercase retry / escalation) instead of being downgraded to
            # a transient connection error below.
            await ws.close()
            raise
        except LanProtocolError as exc:
            # Garbled / incomplete reply (non-JSON, missing ConnectionId…):
            # NOT proof of an auth problem — a rebooting machine or any
            # service on port 443 of a mistyped IP lands here. Treat as
            # transient so the coordinator retries next cycle instead of
            # rotating JWTs needlessly or opening a reauth flow the user
            # cannot act on (audit 2026-11-05).
            await ws.close()
            raise DaedalusConnectionError(sanitize_text(f"LAN AUTH got a malformed reply: {exc}", host=host)) from exc
        except (DaedalusLanIdentityError, asyncio.CancelledError):
            await ws.close()
            raise

        return DaedalusLanConnection(ws=ws, connection_id=connection_id, auth_message=auth_message)


class DaedalusLanConnection:
    """Live LAN WebSocket with an authenticated ConnectionId."""

    def __init__(
        self,
        *,
        ws: aiohttp.ClientWebSocketResponse,
        connection_id: int,
        auth_message: str = "AUTH",
    ) -> None:
        self._ws = ws
        self.connection_id = connection_id
        self._reply_waiters: dict[str, tuple[str, asyncio.Future[dict[str, Any]]]] = {}
        # Which Message spelling the machine actually accepted ("AUTH" or
        # "auth", #18) — the coordinator persists it to skip the retry on
        # the next reconnect.
        self.auth_message = auth_message

    @property
    def closed(self) -> bool:
        return self._ws.closed

    async def close(self) -> None:
        await self._ws.close()

    async def send_command(
        self,
        *,
        message: str,
        params: dict[str, Any] | None = None,
        request_id: str | None = None,
    ) -> str:
        """Send a command and return its generated RequestId.

        H-daedalus-1 (audit 2026-05-08): ``build_command_frame`` enforces
        a reserved-key guard against caller-supplied params overriding
        ``Message`` / ``ConnectionId`` / ``RequestId`` and raises
        ``LanProtocolError`` when violated. This wrapper used to catch
        only ``aiohttp.ClientError`` so a malformed-param call from a
        future service handler (e.g. ``delonghi_daedalus.send_raw``)
        bubbled an opaque error AND lost the request_id mapping. We now
        distinguish wire-format violations (``DaedalusError`` — caller
        bug) from transport failures (``DaedalusConnectionError``).
        """
        request_id = request_id or generate_request_id()
        try:
            frame = build_command_frame(
                message=message,
                connection_id=self.connection_id,
                request_id=request_id,
                params=params,
            )
        except LanProtocolError as exc:
            raise DaedalusError(f"LAN command frame build rejected: {exc}") from exc
        try:
            await self._ws.send_str(frame)
        except aiohttp.ClientError as exc:
            raise DaedalusConnectionError(f"LAN send failed: {exc}") from exc
        return request_id

    async def request_reply(
        self, *, request_id: str, message: str, reply_message: str, params: dict[str, Any]
    ) -> dict[str, Any]:
        """Send once and let the existing LAN listener deliver the matching reply."""
        if request_id in self._reply_waiters:
            raise DaedalusError("LAN request ID is already in use")