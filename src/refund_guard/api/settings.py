"""本机单进程的模型设置。密钥仅写入环境文件，不返回给浏览器。"""

import os
import re
import tempfile
from pathlib import Path

import httpx
from dotenv import set_key
from fastapi import APIRouter, HTTPException, Request, Response

from refund_guard.agent.planner import config, provider, remote_choose

router = APIRouter(prefix="/api/v1/settings")
ENV = Path.cwd() / ".env"
VARIABLES = {
    "deepseek": ("DEEPSEEK_API_KEY", "RG_DEEPSEEK_MODEL"),
    "qwen": ("DASHSCOPE_API_KEY", "RG_QWEN_MODEL"),
    "openai": ("OPENAI_API_KEY", "RG_OPENAI_MODEL"),
    "compatible": ("RG_LLM_KEY", "RG_LLM_MODEL"),
}
LOCAL = ("mlx", "rules")


def local(request):
    if not request.client or request.client.host not in ("127.0.0.1", "::1"):
        raise HTTPException(403, "仅允许在本机配置模型")
    if request.method == "POST" and request.headers.get("origin") != str(request.base_url).rstrip(
        "/"
    ):
        raise HTTPException(403, "请从本机工作台提交设置")


def choices():
    items = {}
    for name in VARIABLES:
        try:
            url, model, key = config(name)
        except KeyError:
            continue
        if not re.fullmatch(r"https://[a-zA-Z0-9.-]+(?::\d+)?(?:/[\w./-]*)?", url):
            continue
        items[name] = {"url": url, "model": model, "configured": bool(key)}
    return items


@router.get("/model")
async def read(request: Request, response: Response):
    local(request)
    response.headers["Cache-Control"] = "no-store"
    return {"active": provider(), "providers": choices()}


def save(changes):
    if ENV.is_symlink():
        raise HTTPException(409, "请直接编辑链接指向的环境文件")
    with tempfile.TemporaryDirectory(dir=ENV.parent) as directory:
        tmp = Path(directory) / ".env"
        tmp.write_bytes(ENV.read_bytes() if ENV.exists() else b"")
        for name, value in changes.items():
            set_key(str(tmp), name, value, quote_mode="always")
        tmp.chmod(0o600)
        os.replace(tmp, ENV)
    os.environ.update(changes)


@router.post("/model")
async def update(request: Request):
    local(request)
    # 避免把密钥包含在默认的表单验证错误响应中。
    try:
        data = await request.json()
    except ValueError as exc:
        raise HTTPException(400, "设置格式不正确") from exc
    if not isinstance(data, dict) or not all(isinstance(v, str) for v in data.values()):
        raise HTTPException(422, "设置格式不正确")
    name = data.get("provider", "")
    action = data.get("action")
    if action not in ("save", "test"):
        raise HTTPException(422, "操作不正确")
    changes = {"RG_PROVIDER": name}
    if name in LOCAL:
        if action != "save":
            raise HTTPException(422, "本地模式无需 API Key")
    else:
        if name not in choices():
            raise HTTPException(422, "请选择支持的模型服务")
        url, default, existing = config(name)
        model = data.get("model", default).strip()
        if not re.fullmatch(r"[A-Za-z0-9_./:-]{1,128}", model):
            raise HTTPException(422, "请填写有效的模型名称")
        key = data.get("key", "").strip()
        if key and not re.fullmatch(r"[A-Za-z0-9._~+/=-]{8,512}", key):
            raise HTTPException(422, "密钥格式不正确，请检查是否包含空格或多余字符")
        key_var, model_var = VARIABLES[name]
        changes[model_var] = model
        if key:
            changes[key_var] = key
        if name == "qwen" and data.get("url", url) != url:
            target = data["url"].strip().rstrip("/")
            if not re.fullmatch(
                r"https://(?:[\w-]+\.(?:cn-beijing|us-east-1|ap-southeast-1|ap-northeast-1)\.maas|dashscope(?:-intl)?)\.aliyuncs\.com/compatible-mode/v1",
                target,
                re.ASCII,
            ):
                raise HTTPException(422, "请使用阿里云百炼工作空间的兼容模式地址")
            if not key:
                raise HTTPException(422, "更换地址时请重新填写密钥")
            changes["RG_QWEN_URL"] = url = target
        if not (key or existing):
            raise HTTPException(422, "请填写 API Key")
        if action == "test":
            try:
                await remote_choose(
                    name,
                    [
                        {
                            "role": "user",
                            "content": "请调用 get_order 工具，参数为空对象，不要生成其他文字。",
                        }
                    ],
                    ["get_order"],
                    connection=(url, model, key or existing),
                )
            except httpx.HTTPStatusError as exc:
                code = exc.response.status_code
                reason = {
                    401: "密钥无效",
                    403: "没有访问权限，请检查模型及地域",
                    402: "余额不足",
                    429: "额度不足或触发限流",
                    404: "模型或地址不存在",
                }.get(code, "请检查服务地址、模型名称和参数")
                raise HTTPException(400, f"测试失败（{code}），{reason}") from None
            except httpx.HTTPError:
                raise HTTPException(502, "无法连接模型服务，请检查网络和服务地址") from None
            except (KeyError, TypeError, ValueError, IndexError):
                raise HTTPException(
                    422, "模型未返回有效的工具调用，请选择支持工具调用的模型"
                ) from None
            return {"ok": True}
    try:
        save(changes)
    except OSError:
        raise HTTPException(500, "无法保存，请检查本机 .env 文件权限") from None
    return {"ok": True, "active": name}
