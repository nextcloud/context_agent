# SPDX-FileCopyrightText: 2026 Nextcloud GmbH and Nextcloud contributors
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Who may talk to the MCP server, and how clients find out where to log in.

The /mcp route is PUBLIC in appinfo/info.xml, so requests without a login reach us:
the 401 that makes an MCP client start its OAuth login has to come from here, as
AppAPI and HaRP answer such requests with a 404 or 403. This makes MCPAuthGate the
only thing between an anonymous caller and the tools.

It wants two proofs of the same user:

* the user AppAPI or HaRP put into the signed AppAPI header. This alone is not
  enough: on public routes HaRP also passes on users who are disabled, and the user
  may come from the cookies of a browser, which any website can make it send.
* the user Nextcloud says the Authorization header belongs to, looked up each time.
  This alone would make us ask Nextcloud about every made-up password, from our own
  address, which Nextcloud would then throttle for everybody.

The route has no bruteforce_protection for the 401 on purpose: every OAuth login
starts with one, so clients would get their address banned. Nextcloud throttles
wrong passwords itself when AppAPI or HaRP has it check them.
"""
import asyncio
import json
import os
import time
from collections.abc import Iterable
from urllib.parse import urlsplit

import requests

from ex_app.lib.logger import logger
from ex_app.lib.nc_clients import user_client

# Seconds to wait for Nextcloud to tell us whose credentials a request carries
USER_LOOKUP_TIMEOUT = 10

# Where the user the gate let in is kept in the ASGI scope
USER_SCOPE_KEY = "context_agent.mcp_user"

# Where the proxies make this app available, below the address of Nextcloud
APPAPI_PATH = "/index.php/apps/app_api/proxy/context_agent"
HARP_PATH = "/exapps/context_agent"
METADATA_ROUTE = "/.well-known/oauth-protected-resource/mcp"
ABSOLUTE_URL_ENDPOINT = "/ocs/v2.php/apps/app_api/api/v1/info/nextcloud_url/absolute"

# How long the public address of Nextcloud is kept, also when it could not be found
# out, so that anonymous requests cannot make us ask for it over and over
PUBLIC_URL_MAX_AGE = 5 * 60
PUBLIC_URL_RETRY_AFTER = 30

# AppAPI lets browsers and proxies cache answers for an hour unless told otherwise
NO_STORE = {"Cache-Control": "no-store"}


class UserLookupError(Exception):
	"""Nextcloud could not say whose credentials these are; they may well be valid."""


def get_user(authorization_header: str) -> str | None:
	"""Ask Nextcloud whose credentials these are; None if it does not accept them."""
	# The same way nc_py_api derives its endpoint from the environment
	endpoint = os.environ["NEXTCLOUD_URL"].removesuffix("/index.php").removesuffix("/")
	try:
		response = requests.get(
			f"{endpoint}/ocs/v2.php/cloud/user",
			headers={
				"Accept": "application/json",
				"Ocs-Apirequest": "1",
				"Authorization": authorization_header,
			},
			# Without one, a Nextcloud that never answers would hold the thread forever
			timeout=USER_LOOKUP_TIMEOUT,
		)
		if response.status_code in (401, 403):
			return None
		if response.status_code != 200:
			raise UserLookupError(f"Nextcloud answered with status {response.status_code}")
		return response.json()["ocs"]["data"]["id"] or None
	except (requests.RequestException, ValueError, KeyError, TypeError) as e:
		raise UserLookupError(f"Failed to get user info: {type(e).__name__}") from e


_public_url: str | None = None
_public_url_expires = 0.0
_public_url_lock = asyncio.Lock()


async def get_public_url() -> str | None:
	"""The address users reach Nextcloud at (overwrite.cli.url), None if not known.

	Never taken from the request: whoever sends it chooses its Host header, and
	clients send their users to this address to log in.
	"""
	global _public_url, _public_url_expires
	async with _public_url_lock:
		if time.monotonic() < _public_url_expires:
			return _public_url
		try:
			async with user_client(None) as nc:
				result = await nc.ocs("GET", ABSOLUTE_URL_ENDPOINT, params={"url": ""})
			_public_url = _clean_url(result["absolute_url"])
			if _public_url is None:
				logger.warning("MCP clients cannot find the login: overwrite.cli.url is not set to a full URL")
		except Exception as e:
			_public_url = None
			logger.warning(f"Failed to get the public URL of Nextcloud: {e!r}")
		_public_url_expires = time.monotonic() + (PUBLIC_URL_MAX_AGE if _public_url else PUBLIC_URL_RETRY_AFTER)
		return _public_url


def _clean_url(url: str) -> str | None:
	parts = urlsplit(url)
	if parts.scheme not in ("http", "https") or not parts.hostname:
		return None
	# The URL goes into a quoted header value
	if not url.isascii() or not url.isprintable() or any(c in ' "\\' for c in url):
		return None
	return url.rstrip("/").removesuffix("/index.php")


def get_proxy_path(headers: Iterable[tuple[bytes, bytes]]) -> str:
	"""The path the client reached us at; it rejects metadata about any other one.

	Both proxies strip it from the request, but only AppAPI's own proxy adds
	X-Origin-IP, always and whatever the client sent. EX-APP-HOST does not tell them
	apart, as AppAPI only sends it if the app is deployed with HaRP. A client that
	sends X-Origin-IP to HaRP merely gets the other address in its own answer.
	"""
	return APPAPI_PATH if any(k == b"x-origin-ip" for k, _ in headers) else HARP_PATH


async def protected_resource_metadata(proxy_path: str) -> dict | None:
	"""Tells clients that Nextcloud's own OAuth server handles the login (RFC 9728)."""
	public_url = await get_public_url()
	if public_url is None:
		return None
	return {
		"resource": f"{public_url}{proxy_path}/mcp",
		"authorization_servers": [public_url],
		"bearer_methods_supported": ["header"],
		"resource_name": "Nextcloud",
	}


class MCPAuthGate:
	"""Lets only requests of a logged-in user through to the MCP app.

	Goes directly around the MCP app, so that it runs after AppAPIAuthMiddleware has
	checked the signature of the AppAPI header and put its user into the scope.
	"""

	def __init__(self, app):
		self.app = app

	async def __call__(self, scope, receive, send):
		if scope["type"] == "lifespan":
			await self.app(scope, receive, send)
			return
		if scope["type"] != "http":
			raise RuntimeError(f"Unexpected {scope['type']} connection to the MCP server")

		authorization = next((v.decode("latin-1") for k, v in scope["headers"] if k == b"authorization"), "")
		signed_user = scope.get("username")
		if not authorization or not signed_user:
			await self._unauthorized(scope, send, bool(authorization))
			return
		try:
			user = await asyncio.to_thread(get_user, authorization)
		except UserLookupError as e:
			# Not a 401, on which clients would throw away a login that still works
			logger.warning(f"Cannot check the login of an MCP request: {e}")
			await _respond(send, 503, {"error": "temporarily_unavailable"}, {"Retry-After": "10"})
			return
		if user is None or user != signed_user:
			await self._unauthorized(scope, send, True)
			return
		await self.app({**scope, USER_SCOPE_KEY: user}, receive, send)

	@staticmethod
	async def _unauthorized(scope, send, has_credentials: bool):
		params = ['error="invalid_token"'] if has_credentials else []
		public_url = await get_public_url()
		if public_url is not None:
			proxy_path = get_proxy_path(scope["headers"])
			params.append(f'resource_metadata="{public_url}{proxy_path}{METADATA_ROUTE}"')
		challenge = " ".join(["Bearer", ", ".join(params)]).strip()
		await _respond(send, 401, {"error": "unauthorized"}, {"WWW-Authenticate": challenge})


async def _respond(send, status: int, content: dict, headers: dict[str, str]):
	body = json.dumps(content).encode()
	headers = {"Content-Type": "application/json", "Content-Length": str(len(body)), **NO_STORE, **headers}
	await send({
		"type": "http.response.start",
		"status": status,
		"headers": [(k.lower().encode(), v.encode("latin-1")) for k, v in headers.items()],
	})
	await send({"type": "http.response.body", "body": body})
