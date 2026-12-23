import httpx
import pytest
from dotenv import dotenv_values
from fastapi import FastAPI

from refund_guard.agent.planner import config, provider
from refund_guard.api import settings

URL = "/api/v1/settings/model"
ORIGIN = "http://127.0.0.1:8000"


@pytest.fixture
async def local(tmp_path, monkeypatch):
    app = FastAPI()
    app.include_router(settings.router)
    file = tmp_path / ".env"
    file.write_text("RG_PROVIDER=mlx\nRG_SEMANTIC=1\n")
    monkeypatch.setattr(settings, "ENV", file)
    monkeypatch.setenv("RG_PROVIDER", "mlx")
    for key in ("DEEPSEEK_API_KEY", "RG_DEEPSEEK_MODEL", "RG_DEEPSEEK_URL"):
        monkeypatch.setenv(key, "")
        monkeypatch.delenv(key)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url=ORIGIN, headers={"origin": ORIGIN}
    ) as client:
        yield client


async def test_model_settings(local, monkeypatch):
    key = "test-only-fake-key"
    body = {"provider": "deepseek", "key": key, "model": "deepseek-flash", "action": "test"}

    async def fake(name, messages, choices, connection):
        assert name == "deepseek" and connection[2] == key
        assert choices == ["get_order"]

    monkeypatch.setattr(settings, "remote_choose", fake)
    r = await local.post(URL, json=body)
    assert r.status_code == 200 and key not in r.text
    assert provider() == "mlx" and key not in dotenv_values(settings.ENV).values()
    r = await local.post(URL, json=body | {"action": "save"})
    assert r.status_code == 200 and key not in r.text
    assert provider() == "deepseek" and config("deepseek")[2] == key
    stored = dotenv_values(settings.ENV)
    assert stored["DEEPSEEK_API_KEY"] == key and stored["RG_SEMANTIC"] == "1"
    assert settings.ENV.stat().st_mode & 0o777 == 0o600
    r = await local.get(URL)
    assert key not in r.text and r.json()["providers"]["deepseek"]["configured"]
    assert (await local.post(URL, json=body | {"action": "save", "key": ""})).is_success
    assert config("deepseek")[2] == key
    assert (await local.post(URL, json={"action": "save", "provider": "mlx"})).is_success
    assert provider() == "mlx"


async def test_settings_denials(local):
    bad = "invalid\nRG_PROVIDER=oops"
    body = {"provider": "deepseek", "action": "save", "key": bad}
    r = await local.post(URL, json=body)
    assert r.status_code == 422 and "oops" not in r.text
    r = await local.post(URL, json=body, headers={"origin": "https://example.com"})
    assert r.status_code == 403
    r = await local.post(
        URL, json=body | {"provider": "qwen", "url": "https://example.com", "key": "fake-test-only"}
    )
    assert r.status_code == 422 and provider() == "mlx"
