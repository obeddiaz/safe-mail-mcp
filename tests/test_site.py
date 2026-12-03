"""The public pages are served without a token; /mcp still requires one."""

from mcp.server.auth.settings import AuthSettings
from starlette.testclient import TestClient

from safe_mail_mcp import remote, server


class RejectAll:
    async def verify_token(self, token):
        return None


def client():
    s = server.build_server(
        auth=AuthSettings(issuer_url="https://auth.example", resource_server_url="https://mcp.example/mcp",
                          validate_token_resource=False),
        token_verifier=RejectAll(),
    )
    remote.add_site_routes(s)
    return TestClient(s.streamable_http_app())


def test_home_and_privacy_are_public():
    c = client()
    home = c.get("/")
    assert home.status_code == 200 and "Safe Mail MCP" in home.text and 'href="/privacy"' in home.text
    for path in ("/privacy", "/privacy.html"):
        r = c.get(path)
        assert r.status_code == 200 and "Política de privacidad" in r.text
        assert "default-src 'none'" in r.headers["content-security-policy"]
        assert r.headers["content-type"].startswith("text/html")


def test_mcp_endpoint_still_requires_a_token():
    r = client().post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    assert r.status_code == 401


def test_pages_only_answer_get():
    assert client().post("/").status_code == 405
