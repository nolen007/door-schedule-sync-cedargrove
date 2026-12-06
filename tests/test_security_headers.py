import asyncio
import re
from pathlib import Path

import httpx

from app import security
from app.main import create_app  # noqa: F401  (ensures the app module imports)

TEMPLATES = Path(__file__).resolve().parent.parent / "app" / "templates"

REQUIRED = {
    "Content-Security-Policy": security.CSP,
    "X-Frame-Options": "DENY",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "same-origin",
}


def assert_headers(r):
    for name, value in REQUIRED.items():
        assert r.headers.get(name) == value, (name, r.headers.get(name))


def test_headers_on_normal_page(client):
    r = client.get("/login")
    assert r.status_code in (200, 303)
    assert_headers(r)


def test_headers_on_static_file(client):
    r = client.get("/static/style.css")
    assert r.status_code == 200
    assert_headers(r)


def test_headers_on_404(admin):
    r = admin.get("/no-such-page-here")
    assert r.status_code == 404
    assert_headers(r)


def test_headers_on_redirect(admin):
    r = admin.get("/doors/9999")
    assert r.status_code == 303
    assert_headers(r)


def test_oversized_unauthenticated_forms_get_413(client):
    headers = {"Content-Type": "application/x-www-form-urlencoded"}
    assert client.post("/login", content=b"x" * (1024 * 1024 + 1), headers=headers).status_code == 413

    async def chunks():
        for _ in range(3):
            yield b"x" * (384 * 1024)

    async def post_stream():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=client.app),
                                     base_url="http://testserver") as streaming_client:
            return await streaming_client.post("/setup/admin", content=chunks(), headers=headers)

    assert asyncio.run(post_stream()).status_code == 413


def test_multipart_is_refused_on_login(client):
    response = client.post("/login", files={"password": ("test.txt", b"data")})
    assert response.status_code == 415
    assert_headers(response)


def test_hsts_only_over_https(app):
    from fastapi.testclient import TestClient

    with TestClient(app, base_url="http://testserver", follow_redirects=False) as c:
        assert "Strict-Transport-Security" not in c.get("/static/style.css").headers
    with TestClient(app, base_url="https://testserver", follow_redirects=False) as c:
        r = c.get("/static/style.css")
        assert r.headers.get("Strict-Transport-Security") == security.HSTS
        assert_headers(r)


def test_templates_have_no_inline_script_or_style():
    files = sorted(TEMPLATES.rglob("*.html"))
    assert files
    problems = []
    for f in files:
        text = f.read_text(encoding="utf-8")
        for m in re.finditer(r"<script\b([^>]*)>", text, re.I):
            if not re.search(r"\bsrc\s*=", m.group(1), re.I):
                problems.append(f"{f.name}: inline <script>")
        if re.search(r"<style\b", text, re.I):
            problems.append(f"{f.name}: <style> block")
        for m in re.finditer(r"<[a-zA-Z][^>]*>", text):
            tag = m.group(0)
            if re.search(r"\son[a-z]+\s*=\s*[\"']", tag, re.I):
                problems.append(f"{f.name}: inline event handler in {tag[:60]}")
            if re.search(r"\sstyle\s*=\s*[\"']", tag, re.I):
                problems.append(f"{f.name}: style attribute in {tag[:60]}")
    assert not problems, "\n".join(problems)
