# SPDX-FileCopyrightText: 2026 Nextcloud GmbH and Nextcloud contributors
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Who gets through to the MCP server, and what everybody else is told.

Runs against the real app of ex_app/lib/main.py, so that it notices if the gate is
no longer in front of the MCP server. Nextcloud is replaced by a fake.
"""
import asyncio
import os
import sys
import tempfile
import xml.etree.ElementTree as ET
from base64 import b64encode
from contextlib import asynccontextmanager
from pathlib import Path

import pytest
import requests

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
for name, value in {
	"APP_ID": "context_agent",
	"APP_VERSION": "1.0.0",
	"APP_SECRET": "secret",
	"NEXTCLOUD_URL": "http://nextcloud.internal/index.php",
	"APP_PERSISTENT_STORAGE": tempfile.gettempdir(),
}.items():
	os.environ.setdefault(name, value)

from starlette.testclient import TestClient  # noqa: E402

from ex_app.lib import main, mcp_auth, mcp_server  # noqa: E402

PUBLIC_URL = "https://cloud.example.com"
APPAPI_BASE = PUBLIC_URL + "/index.php/apps/app_api/proxy/context_agent"
HARP_BASE = PUBLIC_URL + "/exapps/context_agent"
INITIALIZE = {
	"jsonrpc": "2.0", "id": 1, "method": "initialize",
	"params": {"protocolVersion": "2025-03-26", "capabilities": {}, "clientInfo": {"name": "test", "version": "1"}},
}
LIST_TOOLS = {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}


class FakeNextcloud:
	"""Knows alice's and bob's tokens and counts what it is asked."""

	def __init__(self):
		self.absolute_url = PUBLIC_URL + "/"
		self.tokens = {"Bearer alice-token": "alice", "Bearer bob-token": "bob"}
		self.lookups = []
		self.url_requests = 0
		self.acted_as = []
		self.failure = None

	def get(self, url, headers, timeout):
		assert url == mcp_endpoint() + "/ocs/v2.php/cloud/user"
		self.lookups.append(headers["Authorization"])
		if isinstance(self.failure, Exception):
			raise self.failure
		response = requests.Response()
		user = self.tokens.get(headers["Authorization"])
		response.status_code = self.failure or (200 if user else 401)
		response._content = ('{"ocs": {"data": {"id": "%s"}}}' % user).encode()
		return response

	async def ocs(self, method, path, params=None):
		assert path == mcp_auth.ABSOLUTE_URL_ENDPOINT
		self.url_requests += 1
		if isinstance(self.absolute_url, Exception):
			raise self.absolute_url
		return {"absolute_url": self.absolute_url}


def mcp_endpoint():
	return os.environ["NEXTCLOUD_URL"].removesuffix("/index.php").removesuffix("/")


@pytest.fixture
def nextcloud(monkeypatch):
	fake = FakeNextcloud()

	@asynccontextmanager
	async def fake_client(user_id):
		fake.acted_as.append(user_id)
		yield fake

	async def no_tools(nc):
		return []

	monkeypatch.setattr(mcp_auth.requests, "get", fake.get)
	monkeypatch.setattr(mcp_auth, "user_client", fake_client)
	monkeypatch.setattr(mcp_server, "user_client", fake_client)
	monkeypatch.setattr(mcp_server, "get_tools", no_tools)
	monkeypatch.setattr(mcp_auth, "_public_url", None)
	monkeypatch.setattr(mcp_auth, "_public_url_expires", 0.0)
	monkeypatch.setattr(mcp_auth, "_public_url_lock", asyncio.Lock())
	return fake


@pytest.fixture(scope="module")
def client():
	# The MCP app can only be started once, so all tests share it. The lifespan of the
	# whole app would start polling Nextcloud for tasks.
	@asynccontextmanager
	async def mcp_only(app):
		async with main.http_mcp_app.lifespan(app):
			yield

	original = main.APP.router.lifespan_context
	main.APP.router.lifespan_context = mcp_only
	try:
		with TestClient(main.APP) as test_client:
			yield test_client
	finally:
		main.APP.router.lifespan_context = original


def harp(user, secret=None):
	"""The headers HaRP adds; user is empty if it knows of none."""
	token = f"{user}:{secret or os.environ['APP_SECRET']}"
	return {
		"EX-APP-ID": os.environ["APP_ID"],
		"EX-APP-VERSION": os.environ["APP_VERSION"],
		"AUTHORIZATION-APP-API": b64encode(token.encode()).decode(),
	}


def appapi(user, secret=None):
	"""The headers AppAPI's own proxy adds if the app is not deployed with HaRP."""
	return {**harp(user, secret), "X-Origin-IP": "192.0.2.1"}


def appapi_with_harp(user):
	"""The headers AppAPI's own proxy adds if the app is deployed with HaRP."""
	return {**appapi(user), "EX-APP-HOST": "127.0.0.1", "EX-APP-PORT": "9081"}


# What each proxy adds, and where clients reach the app through it
PROXIES = pytest.mark.parametrize("proxy, base", [
	(appapi, APPAPI_BASE), (appapi_with_harp, APPAPI_BASE), (harp, HARP_BASE),
])


def post(client, message=INITIALIZE, path="/mcp", **headers):
	headers = {k.replace("_", "-"): v for k, v in headers.items()}
	return client.post(path, json=message, headers={"Accept": "application/json, text/event-stream", **headers})


def assert_login_wanted(response, has_credentials, base=APPAPI_BASE):
	assert response.status_code == 401
	assert response.headers["cache-control"] == "no-store"
	error = 'error="invalid_token", ' if has_credentials else ""
	metadata_url = base + "/.well-known/oauth-protected-resource/mcp"
	assert response.headers["www-authenticate"] == f'Bearer {error}resource_metadata="{metadata_url}"'


@pytest.mark.parametrize("path", ["/mcp", "/mcp/"])
@pytest.mark.parametrize("message", [INITIALIZE, LIST_TOOLS])
def test_anonymous_requests_are_told_to_log_in(client, nextcloud, message, path):
	assert_login_wanted(post(client, message, path, **appapi("")), False)
	assert nextcloud.lookups == []
	assert nextcloud.acted_as == [None]  # only to ask for the public URL


def test_a_logged_in_user_gets_through_as_themselves(client, nextcloud):
	for message in (INITIALIZE, LIST_TOOLS):
		response = post(client, message, Authorization="Bearer alice-token", **appapi("alice"))
		assert response.status_code == 200, response.text
		assert '"result"' in response.text
	assert set(nextcloud.acted_as) == {"alice"}


def test_credentials_nextcloud_did_not_accept_are_not_looked_up_again(client, nextcloud):
	assert_login_wanted(post(client, Authorization="Bearer made-up", **appapi("")), True)
	assert nextcloud.lookups == []


def test_a_disabled_user_is_rejected(client, nextcloud):
	"""HaRP names disabled users on public routes, but Nextcloud refuses their login."""
	del nextcloud.tokens["Bearer alice-token"]
	assert_login_wanted(post(client, Authorization="Bearer alice-token", **appapi("alice")), True)


def test_cookies_alone_are_not_enough(client, nextcloud):
	"""AppAPI also names the user of a browser session, which any website can use."""
	assert_login_wanted(post(client, Cookie="session=alice", **appapi("alice")), False)


def test_two_different_users_are_rejected(client, nextcloud):
	assert_login_wanted(post(client, Authorization="Bearer bob-token", **appapi("alice")), True)


def test_requests_not_signed_by_appapi_are_rejected(client, nextcloud):
	assert post(client, Authorization="Bearer alice-token").status_code == 401
	assert post(client, Authorization="Bearer alice-token", **appapi("alice", "wrong")).status_code == 401
	assert nextcloud.lookups == []


@pytest.mark.parametrize("failure", [500, 503, 429, requests.ConnectionError(), requests.Timeout()])
def test_an_outage_does_not_invalidate_the_login(client, nextcloud, failure):
	nextcloud.failure = failure
	response = post(client, Authorization="Bearer alice-token", **appapi("alice"))
	assert response.status_code == 503
	assert "www-authenticate" not in response.headers
	assert response.headers["cache-control"] == "no-store"


def test_the_user_cannot_be_set_by_the_client(client, nextcloud):
	assert_login_wanted(post(client, **{mcp_auth.USER_SCOPE_KEY: "alice"}, username="alice", **appapi("")), False)


@PROXIES
def test_metadata_points_to_nextcloud(client, nextcloud, proxy, base):
	"""Clients refuse to log in unless "resource" is the address they were given."""
	response = client.get(mcp_auth.METADATA_ROUTE, headers={"Host": "evil.example", **proxy("")})
	assert response.status_code == 200
	assert response.headers["cache-control"] == "no-store"
	assert response.json() == {
		"resource": base + "/mcp",
		"authorization_servers": [PUBLIC_URL],
		"bearer_methods_supported": ["header"],
		"resource_name": "Nextcloud",
	}


@PROXIES
def test_the_login_address_only_depends_on_the_proxy(client, nextcloud, proxy, base):
	assert_login_wanted(post(client, Host="evil.example", **proxy("")), False, base)
	assert_login_wanted(post(client, Host="evil.example", Authorization="Bearer x", **proxy("")), True, base)
	assert_login_wanted(post(client, Authorization="Bearer bob-token", **proxy("alice")), True, base)


@pytest.mark.parametrize("absolute_url", ["/", "", "cloud.example.com/", 'https://x"y.example/', RuntimeError("down")])
def test_without_a_public_url_requests_are_still_rejected(client, nextcloud, absolute_url):
	nextcloud.absolute_url = absolute_url
	for _ in range(3):
		response = post(client, **appapi(""))
		assert response.status_code == 401
		assert response.headers["www-authenticate"] == "Bearer"
	assert client.get(mcp_auth.METADATA_ROUTE, headers=appapi("")).status_code == 503
	assert nextcloud.url_requests == 1


@pytest.mark.parametrize("url, expected", [
	("https://example.com/cloud/", "https://example.com/cloud"),
	("https://example.com/index.php/", "https://example.com"),
	("http://localhost:8080/", "http://localhost:8080"),
])
def test_public_url_is_normalized(url, expected):
	assert mcp_auth._clean_url(url) == expected


def test_routes_in_info_xml():
	routes = {r.findtext("url"): r for r in ET.parse(ROOT / "appinfo" / "info.xml").iter("route")}
	assert set(routes) == {"^/mcp/?$", r"^/\.well-known/oauth-protected-resource/mcp$"}
	for route in routes.values():
		assert route.findtext("access_level") == "PUBLIC"
		# Every OAuth login starts with a 401, so counting those would ban clients
		assert route.find("bruteforce_protection") is None
