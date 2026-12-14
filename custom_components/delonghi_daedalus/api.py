            payload = await self._post_gigya(
                "/accounts.login",
                build_login_params_legacy(loginID=email, password=password, api_key=api_key),
            )
            return parse_login_response(payload)
        except GigyaAuthError as exc:
            message = _augment_400093(sanitize_text(exc), api_key)
            if is_credential_error(exc):
                raise DaedalusAuthError(message, login_error_code=exc.error_code) from None
            raise DaedalusConnectionError(message) from None

    async def _gigya_get_jwt(
        self,
        session_token: str,
        api_key: str,
        *,
        session_secret: str | None = None,
    ) -> str:
        if session_secret:
            try:
                query, body, headers = build_jwt_app_request(
                    session_token=session_token, session_secret=session_secret, api_key=api_key
                )
                payload = await self._post_gigya("/accounts.getJWT", body, query=query, headers=headers)
                return parse_jwt_response(payload)
            except GigyaAuthError as exc:
                message = _augment_400093(sanitize_text(exc), api_key)
                if is_transient_error(exc):
                    raise DaedalusConnectionError(message) from None
                if is_session_error(exc):
                    raise DaedalusAuthError(message) from None
                _LOGGER.debug("Daedalus: app-aligned getJWT rejected (%s), retrying legacy format", message)
        try:
            payload = await self._post_gigya(
                "/accounts.getJWT",
                build_jwt_request_params(session_token=session_token, api_key=api_key),
            )
            return parse_jwt_response(payload)
        except GigyaAuthError as exc:
            message = _augment_400093(sanitize_text(exc), api_key)
            if is_session_error(exc):
                raise DaedalusAuthError(message) from None
            raise DaedalusConnectionError(message) from None

    async def _post_gigya(
        self,
        path: str,
        data: dict[str, str],
        *,
        query: dict[str, str] | None = None,
        headers: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        session = self._get_session()
        url = f"{self._gigya_base_url}{path}"
        try:
            async with session.post(
                url, data=data, params=query, headers=headers, timeout=_REQUEST_TIMEOUT, allow_redirects=False
            ) as resp:
                if 300 <= resp.status < 400:
                    raise DaedalusConnectionError(f"Gigya request to {path} returned an unexpected redirect")
                if resp.status in {408, 429} or resp.status >= 500:
                    raise DaedalusConnectionError(f"Gigya request to {path} failed: HTTP {resp.status}")
                payload = await resp.json(content_type=None)
                if not isinstance(payload, dict):
                    raise DaedalusConnectionError(f"Gigya request to {path} returned an invalid response")
                if resp.status >= 400:
                    # Some Gigya deployments send a 4xx with the application
                    # code. Preserve the code so a credential refusal stops
                    # both format fallback and pool probing.
                    check_gigya_error(payload)
                    raise DaedalusConnectionError(f"Gigya request to {path} failed: HTTP {resp.status}")
                return payload
        except (aiohttp.ClientError, TimeoutError, ValueError, RecursionError) as exc:
            raise DaedalusConnectionError(f"Gigya request to {path} failed: {type(exc).__name__}") from None

    def _get_session(self) -> aiohttp.ClientSession:
        if self._session is None:
            self._session = aiohttp.ClientSession(trace_configs=[_no_redirects_trace()])
            self._owns_session = True
        return self._session

    @property
    def http_session(self) -> aiohttp.ClientSession:
        """Shared aiohttp session (used by the optional cloud telemetry path)."""
        return self._get_session()

    # ------------------------------------------------------------------ LAN --
    def _get_lan_session(self) -> aiohttp.ClientSession:
        if self._lan_session is None:
            self._lan_session = aiohttp.ClientSession(
                connector=aiohttp.TCPConnector(force_close=True),
                timeout=_REQUEST_TIMEOUT,
                trace_configs=[_no_redirects_trace()],
            )
        return self._lan_session

    async def probe_lan_fingerprint(self, *, host: str) -> str:
        """Observe the TLS leaf certificate without sending any application data."""
        register_lan_host(host)
        try:
            validate_lan_host(host)
            context = await _get_trust_all_ssl_context()
            async with asyncio.timeout(10):
                _, writer = await asyncio.open_connection(host, LAN_WS_PORT, ssl=context)
                try:
                    ssl_object = writer.get_extra_info("ssl_object")
                    certificate = ssl_object.getpeercert(binary_form=True) if ssl_object is not None else None
                    if not certificate:
                        raise DaedalusConnectionError("Machine TLS endpoint did not present a certificate")
                    return hashlib.sha256(certificate).hexdigest()
                finally:
                    writer.close()
        except (LanProtocolError, OSError) as exc:
            raise DaedalusConnectionError(sanitize_text(f"LAN TLS probe failed: {exc}", host=host)) from None

    async def connect_lan(
        self,
        *,
        host: str,
        serial_number: str,
        jwt: str,
        auth_message: str = "AUTH",
        fingerprint: str | None = None,
    ) -> DaedalusLanConnection:
        """Open a LAN WS, perform AUTH, return a live connection handle.

        Refuses to connect to a non-private / hostname target — see
        `lan_protocol.validate_lan_host` for the rationale.

        Issue #18 (mimasek71): some Eletta Ultra firmwares answer
        `UNAUTHORIZED` to the `AUTH` frame and only accept the lowercase
        `auth` Message. A rejection therefore triggers exactly one
        reconnect with the lowercase spelling before escalating — a
        proven rejection either way, so no extra credential attempts are
        burned on a wrong JWT.
        """
        # Remember the host so the logger filter and every downstream
        # sanitize_text scrub it even without the value in hand: aiohttp's
        # own exception texts (chained via `from exc`, rendered in tracebacks
        # and last_exception) repeat it — audit 2026-11-05 (F1/F2).
        pin = aiohttp.Fingerprint(bytes.fromhex(normalize_fingerprint(fingerprint)))
        register_lan_host(host)
        try:
            validate_lan_host(host)
        except LanProtocolError as exc:
            # The error echoes the host repr; scrub it at birth so no public
            # channel (flow WARNING, UpdateFailed, diagnostics) ever carries
            # it, IPv6 forms included.
            raise DaedalusConnectionError(sanitize_text(str(exc), host=host)) from exc
        try:
            return await self._open_authed_ws(
                host=host, serial_number=serial_number, jwt=jwt, auth_message=auth_message, pin=pin
            )
        except LanAuthRejectedError as first_exc:
            if auth_message == "auth":
                raise DaedalusAuthError(
                    sanitize_text(f"LAN AUTH handshake rejected: {first_exc}", host=host, serial=serial_number)
                ) from first_exc
            _LOGGER.info(
                "Daedalus: LAN AUTH frame rejected (%s), retrying once with lowercase 'auth' (#18)",
                auth_message,
            )
            try:
                return await self._open_authed_ws(
                    host=host, serial_number=serial_number, jwt=jwt, auth_message="auth", pin=pin
                )
            except LanAuthRejectedError:
                raise DaedalusAuthError(
                    sanitize_text(f"LAN AUTH handshake rejected: {first_exc}", host=host, serial=serial_number)
                ) from first_exc

    async def _open_authed_ws(
        self,
        *,
        host: str,
        serial_number: str,
        jwt: str,
        auth_message: str,
        pin: aiohttp.Fingerprint,
    ) -> DaedalusLanConnection:
        """Open one LAN WS and perform the AUTH handshake (no retry policy)."""
        try:
            async with asyncio.timeout(_REQUEST_TIMEOUT):
                session = self._get_lan_session()
                url = f"wss://{host}:{LAN_WS_PORT}/websocket/1.0.0?serial={serial_number}"
                ws = await session.ws_connect(url, ssl=False, heartbeat=None,autoclose=True)
        except asyncio.TimeoutError as exc:
            raise DaedalusConnectionError(
                sanitize_text(f"LAN TLS handshake timed out for {host}", host=host)
            ) from exc
        except (LanProtocolError, OSError) as exc:
            raise DaedalusConnectionError(
                sanitize_text(f"LAN TLS handshake failed: {exc}", host=host)
            ) from exc

        try:
            frame = build_auth_frame(auth_message, jwt, serial_number)
            await ws.send_bytes(frame)
            response = await ws.receive(timeout=_REQUEST_TIMEOUT)
        except (LanProtocolError, OSError, asyncio.TimeoutError) as exc:
            await ws.close()
            raise DaedalusConnectionError(
                sanitize_text(f"LAN AUTH handshake failed: {exc}", host=host, serial=serial_number)
            ) from exc

        try:
            decision = parse_auth_response(response.data)
        except LanProtocolError as exc:
            await ws.close()
            raise DaedalusConnectionError(
                sanitize_text(f"LAN AUTH response parse failed: {exc}", host=host, serial=serial_number)
            ) from exc

        if decision is not AuthDecision.AUTHORIZED:
            await ws.close()
            raise LanAuthRejectedError(
                f"LAN AUTH rejected ({decision.value}) for serial {serial_number}"
            )

        return DaedalusLanConnection(ws, host=host, serial_number=serial_number)

    async def login(
        self,
        email: str,
        password: str,
        api_key: str = GIGYA_API_KEY,
        *,
        secret: str | None = None,
    ) -> GigyaLoginResult:
        """Email + password -> login token + user data (read-only).

        Two Gigya login formats are tried in order, then the secret is retried:

        1. **App-aligned**: ``/accounts.login`` with a ``sig1`` HMAC-SHA1
           signature over the canonicalised parameters (the secret the official
           app sends). A ``400093`` here is treated as a *format* mismatch, not
           a credential refusal, so format 2 is still tried.
        2. **Legacy**: the plain ``/accounts.login`` (no signature).

        If neither format succeeds outright, the secret is tried against both
        again. The result is returned only when both formats *agree*; on any
        disagreement a :class:`DaedalusConnectionError` (transient) is raised so
        no false "invalid credentials" is shown.

        ``secret`` is the Gigya account secret when configured; it is used for
        the app-aligned signature and is never logged.
        """
        app_aligned: GigyaLoginResult | None = None
        legacy: GigyaLoginResult | None = None

        # Format 1: app-aligned signature (when a secret is available).
        if secret:
            try:
                query, body, headers = build_login_app_request(
                    loginID=email,
                    password=password,
                    api_key=api_key,
                    secret=secret,
                )
                payload = await self._post_gigya("/accounts.login", body, query=query, headers=headers)
                app_aligned = parse_login_response(payload)
            except GigyaAuthError as exc:
                message = _augment_400093(sanitize_text(exc), api_key)
                # A credential refusal (bad email/password) is definitive: stop
                # both format fallback and secret retry.  Treat only the
                # app-aligned signature mismatch (400093) as a format issue and
                # fall through to the legacy format.
                if is_credential_error(exc):
                    raise DaedalusAuthError(message, login_error_code=exc.error_code) from None
                _LOGGER.debug("Daedalus: app-aligned login rejected (%s), retrying legacy format", message)

        # Format 2: legacy (no signature).
        try:
            legacy = await self._login_legacy(email=email, password=password, api_key=api_key)
        except DaedalusAuthError as exc:
            # A legacy credential refusal is definitive too.
            raise DaedalusAuthError(sanitize_text(str(exc)), login_error_code=exc.login_error_code) from None

        if app_aligned is not None:
            # Both formats answered: they must agree on the account.
            if app_aligned.user_id == legacy.user_id:
                # Prefer the app-aligned result (it carries the richer data).
                return app_aligned
            raise DaedalusConnectionError(
                sanitize_text("Gigya login formats disagree (app-aligned vs legacy)")
            )

        # Only the legacy format answered.
        return legacy

    async def _login_legacy(
        self,
        *,
        email: str,
        password: str,
        api_key: str,
    ) -> GigyaLoginResult:
        try:
            payload = await self._post_gigya(
                "/accounts.login",
                build_login_params_legacy(loginID=email, password=password, api_key=api_key),
            )
            return parse_login_response(payload)
        except GigyaAuthError as exc:
            message = _augment_400093(sanitize_text(exc), api_key)
            if is_credential_error(exc):
                raise DaedalusAuthError(message, login_error_code=exc.error_code) from None
            raise DaedalusConnectionError(message) from None