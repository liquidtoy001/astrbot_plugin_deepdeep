"""在不安装 AstrBot 的情况下加载 main.py：用桩模块替代 astrbot.api，
并按 AstrBot 4.29 的规则（astrbot/core/star/register/star_handler.py）校验工具注释能被解析。"""

import importlib
import json
import re
import sys
import time
import types
from datetime import date
from pathlib import Path

import docstring_parser
import pytest
import yaml
from conftest import make_result
from pydantic.dataclasses import dataclass as pydantic_dataclass

PLUGIN_ROOT = Path(__file__).resolve().parents[1]

# 与 AstrBot 4.29 register_llm_tool 一致
SUPPORTED_TYPES = {"string", "number", "object", "array", "boolean"}
PY_TO_JSON_TYPE = {
    "int": "number",
    "float": "number",
    "bool": "boolean",
    "str": "string",
    "dict": "object",
    "list": "array",
    "tuple": "array",
    "set": "array",
}

registered_tools: dict[str, object] = {}


class FakeQuery(dict):
    def get(self, key, default=None, type=None):
        value = super().get(key, default)
        if type is not None and value is not None:
            try:
                return type(value)
            except (TypeError, ValueError):
                return default
        return value


class FakeRequest:
    def __init__(self):
        self.query = FakeQuery()
        self.body = None

    async def json(self, default=None):
        return default if self.body is None else self.body


CURRENT_REQUEST = FakeRequest()


class ErrorResponse(dict):
    pass


@pydantic_dataclass
class StubFunctionTool:
    """和 AstrBot 的 FunctionTool 一样是 pydantic dataclass。"""

    name: str
    description: str
    parameters: dict
    handler: object = None
    handler_module_path: str | None = None
    active: bool = True

    async def call(self, context, **kwargs):
        raise NotImplementedError


def _install_astrbot_stubs():
    def llm_tool(name=None, **_):
        def deco(fn):
            registered_tools[name or fn.__name__] = fn
            return fn

        return deco

    def passthrough(*_a, **_k):
        return lambda fn: fn

    class PermissionType:
        ADMIN = "admin"
        MEMBER = "member"

    filter_mod = types.SimpleNamespace(
        llm_tool=llm_tool,
        command=passthrough,
        permission_type=passthrough,
        on_llm_request=passthrough,
        on_using_llm_tool=passthrough,
        on_llm_tool_respond=passthrough,
        on_agent_done=passthrough,
        PermissionType=PermissionType,
    )

    class Star:
        def __init__(self, context):
            self.context = context

    class StarTools:
        data_dir: Path | None = None

        @classmethod
        def get_data_dir(cls, name=None):
            return cls.data_dir

    noop = types.SimpleNamespace(
        warning=lambda *a, **k: None,
        info=lambda *a, **k: None,
        debug=lambda *a, **k: None,
    )
    api = types.ModuleType("astrbot.api")
    api.AstrBotConfig = dict
    api.logger = noop
    event = types.ModuleType("astrbot.api.event")
    event.AstrMessageEvent = object
    event.filter = filter_mod
    star = types.ModuleType("astrbot.api.star")
    star.Context = object
    star.Star = Star
    star.StarTools = StarTools
    star.register = passthrough
    provider = types.ModuleType("astrbot.api.provider")
    provider.ProviderRequest = object
    web = types.ModuleType("astrbot.api.web")
    web.request = CURRENT_REQUEST
    web.json_response = lambda data=None, **_: data
    web.file_response = lambda path, filename=None, content_type=None, **_: {
        "file": str(path),
        "filename": filename,
        "content_type": content_type,
    }
    web.error_response = lambda message, status_code=400, **_: ErrorResponse(
        error=message, status_code=status_code
    )
    core = types.ModuleType("astrbot.core")
    agent = types.ModuleType("astrbot.core.agent")
    agent_tool = types.ModuleType("astrbot.core.agent.tool")
    agent_tool.FunctionTool = StubFunctionTool
    sys.modules.update(
        {
            "astrbot.core": core,
            "astrbot.core.agent": agent,
            "astrbot.core.agent.tool": agent_tool,
            "astrbot": types.ModuleType("astrbot"),
            "astrbot.api": api,
            "astrbot.api.event": event,
            "astrbot.api.star": star,
            "astrbot.api.provider": provider,
            "astrbot.api.web": web,
        }
    )
    return StarTools


@pytest.fixture
def plugin_module(tmp_path):
    star_tools = _install_astrbot_stubs()
    # 和 AstrBot 一样放两层：插件会到上两级找 config 目录，这样读不到其他测试留下的文件
    star_tools.data_dir = tmp_path / "data" / "plugin_data" / "astrbot_plugin_deepdeep"
    star_tools.data_dir.mkdir(parents=True)
    CURRENT_REQUEST.query.clear()
    CURRENT_REQUEST.body = None
    # main.py 使用相对导入，需要作为包加载
    pkg_name = "astrbot_plugin_deepdeep"
    parent = str(PLUGIN_ROOT.parent)
    sys.path.insert(0, parent)
    for mod in [m for m in sys.modules if m.startswith(pkg_name)]:
        del sys.modules[mod]
    try:
        yield importlib.import_module(f"{pkg_name}.main")
    finally:
        sys.path.remove(parent)


class FakeConfig(dict):
    def __init__(self, *a, **k):
        super().__init__(*a, **k)
        self.saved = 0

    async def save_config_async(self):
        self.saved += 1


class FakeProvider:
    def __init__(self, api_base, keys, pid="p"):
        self.provider_config = {"api_base": api_base, "id": pid}
        self._keys = keys

    def get_keys(self):
        return self._keys


class FakeTool:
    def __init__(self, name):
        self.name = name
        self.active = True


class FakeToolSet:
    def __init__(self, names):
        self.tools = [FakeTool(n) for n in names]

    def names(self):
        return [t.name for t in self.tools]

    def get_tool(self, name):
        return next((t for t in self.tools if t.name == name), None)

    def remove_tool(self, name):
        self.tools = [t for t in self.tools if t.name != name]

    def add_tool(self, tool):
        self.remove_tool(tool.name)
        self.tools.append(tool)


class FakeContext:
    def __init__(self, providers=(), tool_names=(), web_search_provider=None):
        self._providers = list(providers)
        self.web_apis = {}
        self._tools = types.SimpleNamespace(func_list=[FakeTool(n) for n in tool_names])
        self._config = {
            "provider_settings": {
                "web_search": web_search_provider is not None,
                "websearch_provider": web_search_provider or "",
            }
        }

    def get_all_providers(self):
        return self._providers

    def register_web_api(self, route, handler, methods, desc):
        self.web_apis[(route, methods[0])] = handler

    def get_llm_tool_manager(self):
        return self._tools

    def add_llm_tools(self, *tools):
        self._tools.func_list.extend(tools)

    def unregister_llm_tool(self, name):
        self._tools.func_list = [t for t in self._tools.func_list if t.name != name]

    def _set_active(self, name, active):
        tool = next((t for t in self._tools.func_list if t.name == name), None)
        if tool is None:
            return False
        tool.active = active
        return True

    def deactivate_llm_tool(self, name):
        return self._set_active(name, False)

    def activate_llm_tool(self, name):
        return self._set_active(name, True)

    def get_config(self, umo=None):
        return self._config


class FakeEvent:
    def __init__(self, text=""):
        self.message_str = text
        self.extras = {}

    def plain_result(self, text):
        return text

    def set_extra(self, key, value):
        self.extras[key] = value

    def get_extra(self, key=None, default=None):
        return self.extras.get(key, default)


SEARCH_TOOLS = [
    "deepdeep_deepseek_search",
    "deepdeep_deepseek_fetch",
    "web_search_tavily",
    "tavily_extract_web_page",
    "searxng_web_search_general",
    "searxng_web_search_images",
    "searxng_web_fetch_url",
    "set_user_nickname",
]


def make_plugin(module, fake_api=None, providers=(), **config):
    # 大部分路由测试针对“隐藏同类工具”的模式；只引导模式另有专门的测试
    config.setdefault("routing_mode", "deepseek_first")
    # 按类型分工另有专门的测试；这里关掉，免得 web_search_tavily 成为技术问题首选
    config.setdefault("search_lane_rules", [])
    cfg = FakeConfig({"api_key": "sk-test-key-123456", **config})
    ctx = FakeContext(
        providers,
        tool_names=SEARCH_TOOLS[:2] + SEARCH_TOOLS[4:],
        web_search_provider="tavily",
    )
    plugin = module.DeepSeekSearchPlugin(ctx, cfg)
    if fake_api is not None:
        plugin.service.client._base_url = fake_api.base_url
        plugin.service.client._sleep = _instant
        plugin.service.client._backoff_base = 0
    return plugin


async def _instant(_):
    return None


def api(plugin, route, method="GET"):
    return plugin.context.web_apis[(f"/astrbot_plugin_deepdeep/{route}", method)]


# ---------- 注册与元数据 ----------


def test_tool_docstrings_parse_like_astrbot(plugin_module):
    assert set(registered_tools) == {
        "deepdeep_deepseek_search",
        "deepdeep_deepseek_fetch",
        "deepdeep_tavily_search",
    }
    for name, fn in registered_tools.items():
        doc = docstring_parser.parse(fn.__doc__)
        assert doc.description and len(doc.description) > 20, name
        params = {
            p.arg_name: PY_TO_JSON_TYPE.get(p.type_name, p.type_name)
            for p in doc.params
        }
        assert params and all(t in SUPPORTED_TYPES for t in params.values()), (
            name,
            params,
        )
    search_params = [
        p.arg_name
        for p in docstring_parser.parse(
            registered_tools["deepdeep_deepseek_search"].__doc__
        ).params
    ]
    assert search_params == ["query", "count"]


def test_metadata_schema_view_and_i18n_are_consistent(plugin_module):
    meta = yaml.safe_load((PLUGIN_ROOT / "metadata.yaml").read_text(encoding="utf-8"))
    for field in ("name", "author", "desc", "version", "repo"):
        assert meta.get(field), field
    assert meta["name"] == PLUGIN_ROOT.name == plugin_module.PLUGIN_NAME
    assert meta["version"] == plugin_module.PLUGIN_VERSION

    schema = json.loads((PLUGIN_ROOT / "_conf_schema.json").read_text(encoding="utf-8"))
    for key, spec in schema.items():
        assert spec["type"] in {"string", "int", "float", "bool", "list"}, key
        assert "description" in spec and "default" in spec, key
        if "options" in spec:
            assert spec["default"] in spec["options"], key
            assert len(spec.get("labels", spec["options"])) == len(spec["options"]), key

    assert (PLUGIN_ROOT / "pages" / "dashboard" / "index.html").exists()
    for locale in ("zh-CN", "en-US"):
        data = json.loads(
            (PLUGIN_ROOT / ".astrbot-plugin" / "i18n" / f"{locale}.json").read_text(
                encoding="utf-8"
            )
        )
        assert data["views"]["dashboard"]["title"]
        assert data["pages"] == data["views"]  # 4.26–4.28 读 "pages"
        for key in data.get("config", {}):
            assert key in schema, (locale, key)

    changelog = (PLUGIN_ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
    assert f"## {meta['version']}" in changelog


def test_api_key_resolution(plugin_module):
    P = plugin_module.DeepSeekSearchPlugin
    ctx = FakeContext(
        [
            FakeProvider("https://opencode.ai/zen/v1", ["sk-other"]),
            FakeProvider(
                "https://api.deepseek.com/v1", ["", "sk-deepseek"], "deepseek"
            ),
        ]
    )
    plugin = P(ctx, FakeConfig({"api_key": ""}))
    assert plugin.credentials.deepseek_key_source() == (
        "sk-deepseek",
        "复用提供商 deepseek",
    )
    assert (
        P(ctx, FakeConfig({"api_key": " sk-own "})).credentials.deepseek_key()
        == "sk-own"
    )
    assert (
        P(
            FakeContext([FakeProvider("https://opencode.ai", ["x"])]), FakeConfig()
        ).credentials.deepseek_key()
        is None
    )


# ---------- 工具调用 ----------


async def test_tools_end_to_end(plugin_module, fake_api, tmp_path):
    plugin = make_plugin(plugin_module, fake_api)
    fake_api.search_queue.append((200, {"results": [make_result(1)]}, {}))
    fake_api.fetch_queue.append((200, {"title": "T", "content": "body"}, {}))

    text = await plugin.deepdeep_deepseek_search(
        FakeEvent("沙沙帮我查下 DeepSeek"), "DeepSeek", "3"
    )
    page = await plugin.deepdeep_deepseek_fetch(FakeEvent(), "https://example.com/1")
    assert "标题1" in text and "body" in page
    # 按次计费，至少向 API 要 10 条，给模型看的仍按 count
    assert fake_api.requests[0]["json"]["count"] == 10
    assert "1 条结果" in text
    assert fake_api.requests[0]["json"]["ori_question"] == "沙沙帮我查下 DeepSeek"

    stats = [r async for r in plugin.deepdeep_command(FakeEvent(), "stats")]
    assert "计费 1 次" in stats[0]
    # 事件循环里统计文件在后台线程写，读文件前先等写完
    plugin.service.stats.flush()
    assert (
        tmp_path / "data" / "plugin_data" / "astrbot_plugin_deepdeep" / "usage.json"
    ).exists()

    fake_api.search_queue.append((200, {"results": [make_result(9)]}, {}))
    test = [r async for r in plugin.deepdeep_command(FakeEvent(), "test")]
    assert test[0].startswith("✅") and "标题9" in test[0]
    await plugin.terminate()


async def test_dsearch_test_without_key(plugin_module):
    plugin = plugin_module.DeepSeekSearchPlugin(FakeContext(), FakeConfig())
    out = [r async for r in plugin.deepdeep_command(FakeEvent(), "test")]
    assert "未找到 DeepSeek API Key" in out[0]
    await plugin.terminate()


# ---------- 路由 ----------


async def test_route_hides_fallback_tools_when_deepseek_available(plugin_module):
    plugin = make_plugin(plugin_module)
    toolset = FakeToolSet(SEARCH_TOOLS)
    req = types.SimpleNamespace(func_tool=toolset)
    await plugin.route_search_tools(FakeEvent(), req)
    assert toolset.names() == [
        "deepdeep_deepseek_search",
        "deepdeep_deepseek_fetch",
        "searxng_web_search_images",  # 图片搜索保留
        "set_user_nickname",
    ]
    await plugin.terminate()


async def test_route_uses_fallback_when_budget_exceeded(plugin_module):
    plugin = make_plugin(plugin_module, daily_budget=0.006)
    plugin.service.stats.record("search", "billable")  # 已花 ¥0.005，再来一次就超
    toolset = FakeToolSet(SEARCH_TOOLS)
    await plugin.route_search_tools(
        FakeEvent(), types.SimpleNamespace(func_tool=toolset)
    )
    assert "deepdeep_deepseek_search" not in toolset.names()
    assert "web_search_tavily" in toolset.names()
    await plugin.terminate()


async def test_failure_mid_conversation_restores_fallback(plugin_module, fake_api):
    plugin = make_plugin(plugin_module, fake_api, max_retries=0)
    fake_api.search_queue.append(
        (402, {"error": {"message": "Insufficient Balance"}}, {})
    )
    toolset = FakeToolSet(SEARCH_TOOLS)
    event = FakeEvent("查一下")
    await plugin.route_search_tools(event, types.SimpleNamespace(func_tool=toolset))
    assert "searxng_web_search_general" not in toolset.names()

    text = await plugin.deepdeep_deepseek_search(event, "x")
    assert "余额不足" in text and "已为本次对话启用备用搜索工具" in text
    names = toolset.names()
    assert "searxng_web_search_general" in names and "web_search_tavily" in names
    assert "deepdeep_deepseek_search" not in names  # 服务不可用，撤掉 DeepSeek 工具
    # 402 直接熔断，下一轮请求开始就走备用
    assert not plugin.service.availability().ok
    await plugin.terminate()


async def test_page_specific_fetch_failure_keeps_deepseek_tools(
    plugin_module, fake_api
):
    plugin = make_plugin(plugin_module, fake_api)
    fake_api.fetch_queue.append((404, {"error": {"message": "no content"}}, {}))
    toolset = FakeToolSet(SEARCH_TOOLS)
    event = FakeEvent()
    await plugin.route_search_tools(event, types.SimpleNamespace(func_tool=toolset))
    text = await plugin.deepdeep_deepseek_fetch(event, "https://example.com/x")
    assert "searxng_web_fetch_url" in text and "再读取一次" in text
    assert "web_search_tavily" not in text  # 抓取失败不推荐搜索工具
    assert (
        "deepdeep_deepseek_search" in toolset.names()
        and "searxng_web_fetch_url" in toolset.names()
    )
    assert plugin.service.availability().ok  # 404 不计入熔断
    await plugin.terminate()


async def test_deepseek_only_mode_never_falls_back(plugin_module, fake_api):
    plugin = make_plugin(
        plugin_module, fake_api, routing_mode="deepseek_only", max_retries=0
    )
    fake_api.search_queue.append((500, {"error": {"message": "x"}}, {}))
    toolset = FakeToolSet(SEARCH_TOOLS)
    event = FakeEvent()
    await plugin.route_search_tools(event, types.SimpleNamespace(func_tool=toolset))
    text = await plugin.deepdeep_deepseek_search(event, "x")
    assert "联网搜索暂时不可用" in text
    assert "web_search_tavily" not in toolset.names()
    await plugin.terminate()


# ---------- WebUI 接口 ----------


async def test_web_status_and_usage(plugin_module):
    plugin = make_plugin(plugin_module, monthly_budget=1)
    plugin.service.stats.record("search", "billable")
    status = await api(plugin, "status")()
    assert status["available"] is True
    assert status["key"] == {
        "configured": True,
        "masked": "sk-****3456",
        "source": "插件配置",
    }
    assert status["settings"]["routing_mode"] == "deepseek_first"
    assert status["budget"]["monthly_limit"] == 1
    assert status["budget"]["currency"] == "cny" and status["budget"]["symbol"] == "¥"
    assert "sk-test-key-123456" not in json.dumps(status)

    CURRENT_REQUEST.query.update(days="7")
    usage = await api(plugin, "usage")()
    assert len(usage["days"]) == 7 and usage["days"][-1]["search"]["billable"] == 1
    await plugin.terminate()


async def test_web_tools_preview_includes_builtin_and_unsaved_patterns(plugin_module):
    plugin = make_plugin(plugin_module)
    tools = {t["name"]: t for t in (await api(plugin, "tools")())["tools"]}
    assert tools["web_search_tavily"]["role"] == "fallback"  # 来自内置网页搜索配置
    assert tools["web_search_tavily"]["visible_when_ok"] is False
    assert tools["web_search_tavily"]["visible_when_down"] is True
    assert tools["searxng_web_search_images"]["role"] == "specialist"
    assert tools["searxng_web_search_images"]["specialty"] == "找图片"

    CURRENT_REQUEST.query.update(fallback="set_user_*", specialists="")
    preview = {t["name"]: t for t in (await api(plugin, "tools")())["tools"]}
    assert preview["set_user_nickname"]["role"] == "fallback"
    await plugin.terminate()


async def test_web_save_settings_validates_persists_and_applies(plugin_module):
    plugin = make_plugin(plugin_module)
    save = api(plugin, "settings", "POST")

    CURRENT_REQUEST.body = {"routing_mode": "nope"}
    assert "status_code" in await save()
    CURRENT_REQUEST.body = {"daily_budget": -1}
    assert "status_code" in await save()
    CURRENT_REQUEST.body = {"record_queries": "yes"}
    assert "status_code" in await save()
    assert plugin.config.saved == 0

    CURRENT_REQUEST.body = {
        "routing_mode": "deepseek_first",
        "daily_budget": 0.5,
        "fallback_tool_patterns": [" web_search_* ", ""],
        "exchange_rate": 7.2,
        "billing_currency": "usd",
        "api_key": "should-be-ignored",
    }
    status = await save()
    assert plugin.config.saved == 1
    assert plugin.config["api_key"] == "sk-test-key-123456"
    assert status["settings"]["routing_mode"] == "deepseek_first"
    assert status["settings"]["fallback_tool_patterns"] == ["web_search_*"]
    assert plugin.router.mode == "deepseek_first"
    assert plugin.service.budget.daily_limit == 0.5
    assert status["settings"]["exchange_rate"] == 7.2 and plugin.usd_cny_rate == 7.2
    assert status["settings"]["billing_currency"] == "usd"
    assert abs(plugin.service.stats.price - 0.00075) < 1e-12
    CURRENT_REQUEST.body = {"billing_currency": "eur"}
    assert "status_code" in await save()
    await plugin.terminate()


async def test_web_test_and_reset_circuit(plugin_module, fake_api):
    plugin = make_plugin(plugin_module, fake_api, max_retries=0)
    fake_api.search_queue.append((401, {"error": {"message": "bad key"}}, {}))
    r = await api(plugin, "test", "POST")()
    assert r["ok"] is False

    plugin.service.breaker.record_failure(402, "余额不足")
    assert (await api(plugin, "status")())["circuit"]["open"] is True
    status = await api(plugin, "reset-circuit", "POST")()
    assert status["circuit"]["open"] is False and status["available"] is True

    activity = await api(plugin, "activity")()
    assert activity["items"][0]["target"] == "[连接测试]"
    await plugin.terminate()


# ---------- 调试信息与调用日志 ----------


async def test_fallback_is_annotated_on_activity(plugin_module, fake_api):
    plugin = make_plugin(plugin_module, fake_api, max_retries=0)
    fake_api.search_queue.append((500, {"error": {"message": "x"}}, {}))
    toolset = FakeToolSet(SEARCH_TOOLS)
    event = FakeEvent()
    await plugin.route_search_tools(event, types.SimpleNamespace(func_tool=toolset))
    text = await plugin.deepdeep_deepseek_search(event, "q")
    assert text.startswith("[DeepSeek 搜索 #")
    detail = plugin.service.activity.recent(1)[0]["detail"]
    assert detail["fallback"]["restored_tools"]
    assert detail["fallback"]["deepseek_tools_removed"] is True
    await plugin.terminate()


async def test_diagnostics_has_no_secret(plugin_module, fake_api):
    plugin = make_plugin(plugin_module, fake_api, max_retries=0)
    fake_api.search_queue.append((401, {"error": {"message": "bad key"}}, {}))
    # 按 AstrBot 的顺序触发：调用前钩子 -> 工具 -> 调用后钩子
    event, tool = FakeEvent(), FakeTool("deepdeep_deepseek_search")
    await plugin.record_tool_start(event, tool, {"query": "q"})
    text = await plugin.deepdeep_deepseek_search(event, "q")
    result = types.SimpleNamespace(
        content=[types.SimpleNamespace(text=text)], isError=False
    )
    await plugin.record_tool_end(event, tool, {"query": "q"}, result)
    diag = await api(plugin, "diagnostics")()
    dumped = json.dumps(diag, ensure_ascii=False)
    assert "sk-test-key-123456" not in dumped
    assert diag["plugin_version"] == plugin_module.PLUGIN_VERSION
    assert diag["recent_problems"][0]["http_status"] == 401
    assert diag["recent_problems"][0]["status"] == "error"
    assert diag["call_log"]["total"] == 1
    assert {t["name"] for t in diag["search_tools"]} >= {
        "deepdeep_deepseek_search",
        "web_search_tavily",
    }
    await plugin.terminate()


async def test_call_log_web_endpoints(plugin_module, tmp_path):
    plugin = make_plugin(plugin_module, call_log_record_other_content=True)
    event = FakeEvent()
    for name, text in (("web_search_tavily", "ok"), ("searxng_web_fetch_url", "fail")):
        t = FakeTool(name)
        await plugin.record_tool_start(event, t, {"q": name})
        res = types.SimpleNamespace(
            content=[types.SimpleNamespace(text=text)], isError=text == "fail"
        )
        await plugin.record_tool_end(event, t, {"q": name}, res)

    CURRENT_REQUEST.query.update(status="problems", range="24h")
    data = await api(plugin, "calls")()
    assert data["total"] == 1 and data["items"][0]["tool"] == "searxng_web_fetch_url"
    detail = await api(plugin, "call/<call_id>")(str(data["items"][0]["id"]))
    assert (
        detail["args"] == {"q": "searxng_web_fetch_url"} and detail["result"] == "fail"
    )
    assert "status_code" in await api(plugin, "call/<call_id>")("abc")
    assert (await api(plugin, "call-facets")())["tools"]

    CURRENT_REQUEST.query.clear()
    exported = await api(plugin, "call-export")()
    lines = Path(exported["file"]).read_text(encoding="utf-8").splitlines()
    assert len(lines) == 2 and json.loads(lines[0])["tool"] == "web_search_tavily"

    assert (await api(plugin, "call-clear", "POST")())["removed"] == 2
    assert (await api(plugin, "calls")())["total"] == 0
    await plugin.terminate()


async def test_call_log_settings_editable(plugin_module):
    plugin = make_plugin(plugin_module)
    assert plugin.recorder.record_other_content is False  # 默认只记元数据
    CURRENT_REQUEST.body = {
        "call_log_record_other_content": True,
        "call_log_retention_days": 30,
    }
    status = await api(plugin, "settings", "POST")()
    assert status["settings"]["call_log_record_other_content"] is True
    assert plugin.call_log.retention_days == 30
    await plugin.terminate()


async def test_search_stats_endpoint_only_counts_search_tools(plugin_module):
    plugin = make_plugin(plugin_module)
    event = FakeEvent()
    for name in (
        "web_search_tavily",
        "web_search_tavily",
        "searxng_web_search_images",
        "set_user_nickname",
    ):
        t = FakeTool(name)
        await plugin.record_tool_start(event, t, {})
        res = types.SimpleNamespace(
            content=[types.SimpleNamespace(text="r")], isError=False
        )
        await plugin.record_tool_end(event, t, {}, res)
    CURRENT_REQUEST.query.update(range="7d")
    data = await api(plugin, "search-stats")()
    rows = {r["tool"]: r for r in data["rows"]}
    assert set(rows) == {"web_search_tavily", "searxng_web_search_images"}
    assert (
        rows["web_search_tavily"]["total"] == 2
        and rows["web_search_tavily"]["category"] == "fallback"
    )
    assert rows["searxng_web_search_images"]["category"] == "special"
    assert data["total"] == 3
    report = ""
    async for r in plugin.deepdeep_command(FakeEvent(), "stats"):
        report = r
    assert "web_search_tavily 2 次" in report
    await plugin.terminate()


async def test_search_stats_reports_consecutive_search_rate(plugin_module):
    plugin = make_plugin(plugin_module)
    event = FakeEvent()
    event.unified_msg_origin = "aiocqhttp:GroupMessage:a"
    for name in (
        "web_search_tavily",
        "deepdeep_deepseek_fetch",  # 读网页、知识库和其他工具都不算搜索
        "astr_kb_search",
        "set_user_nickname",
        "web_search_tavily",
    ):
        t = FakeTool(name)
        await plugin.record_tool_start(event, t, {})
        res = types.SimpleNamespace(
            content=[types.SimpleNamespace(text="r")], isError=False
        )
        await plugin.record_tool_end(event, t, {}, res)
    data = await api(plugin, "search-stats")()
    assert data["consecutive_search"]["searches"] == 2
    assert data["consecutive_search"]["followed"] == 1
    assert data["consecutive_search"]["rate"] == 0.5
    report = ""
    async for r in plugin.deepdeep_command(FakeEvent(), "stats"):
        report = r
    assert "连续搜索率：50%（2 次搜索里 1 次" in report
    await plugin.terminate()


async def test_deepdeep_stats_hides_consecutive_rate_without_searches(plugin_module):
    plugin = make_plugin(plugin_module)
    report = ""
    async for r in plugin.deepdeep_command(FakeEvent(), "stats"):
        report = r
    assert "连续搜索率" not in report
    await plugin.terminate()


async def test_route_injects_search_guide(plugin_module):
    plugin = make_plugin(plugin_module)
    toolset = FakeToolSet(SEARCH_TOOLS)
    req = types.SimpleNamespace(func_tool=toolset, system_prompt="你叫沙沙。")
    await plugin.route_search_tools(FakeEvent(), req)
    assert req.system_prompt.startswith("你叫沙沙。")
    assert "【搜索工具分工】" in req.system_prompt
    assert (
        "通用网页搜索（新闻、事实、中文资料等）：deepdeep_deepseek_search"
        in req.system_prompt
    )
    assert "- 找图片：searxng_web_search_images" in req.system_prompt
    assert "web_search_tavily" not in req.system_prompt  # 被隐藏的工具不出现

    # 同样的工具集，提示完全相同（不破坏提示词缓存）
    req2 = types.SimpleNamespace(
        func_tool=FakeToolSet(SEARCH_TOOLS), system_prompt="你叫沙沙。"
    )
    await plugin.route_search_tools(FakeEvent(), req2)
    assert req2.system_prompt == req.system_prompt

    # 关闭后不注入；请求里没有本插件工具时也不注入
    off = make_plugin(plugin_module, inject_search_guide=False)
    req3 = types.SimpleNamespace(func_tool=FakeToolSet(SEARCH_TOOLS), system_prompt="x")
    await off.route_search_tools(FakeEvent(), req3)
    assert req3.system_prompt == "x"
    req4 = types.SimpleNamespace(
        func_tool=FakeToolSet(["web_search_tavily", "searxng_web_search_images"]),
        system_prompt="x",
    )
    await plugin.route_search_tools(FakeEvent(), req4)
    assert req4.system_prompt == "x"
    for p_ in (plugin, off):
        await p_.terminate()


# ---------- 只引导模式（默认） ----------


async def test_guide_only_is_default_and_never_hides(plugin_module):
    plugin = plugin_module.DeepSeekSearchPlugin(
        FakeContext(), FakeConfig({"api_key": "sk-test-key-123456"})
    )
    assert plugin.router.mode == "guide_only"
    toolset = FakeToolSet(SEARCH_TOOLS)
    req = types.SimpleNamespace(func_tool=toolset, system_prompt="")
    await plugin.route_search_tools(FakeEvent(), req)
    assert toolset.names() == SEARCH_TOOLS  # 一个都不藏
    # 默认的按类型分工：技术问题先用 Tavily，其余先用 DeepDeep
    assert (
        "新闻时事、中文资料、海外新闻、比赛和最新动态：优先 deepdeep_deepseek_search；"
        "没有结果或结果不理想时再用 web_search_tavily、searxng_web_search_general"
    ) in req.system_prompt
    assert (
        "编程、软件版本、安全漏洞、官方文档等技术问题：优先 web_search_tavily；不理想时再用 deepdeep_deepseek_search"
        in req.system_prompt
    )
    assert (
        "读取网页全文：优先 deepdeep_deepseek_fetch；读取失败时再用 searxng_web_fetch_url、tavily_extract_web_page"
        in req.system_prompt
    )

    # DeepSeek 不可用时工具列表和提示都不变（保持提示词缓存）
    plugin.service.breaker.record_failure(402, "余额不足")
    toolset2 = FakeToolSet(SEARCH_TOOLS)
    req2 = types.SimpleNamespace(func_tool=toolset2, system_prompt="")
    await plugin.route_search_tools(FakeEvent(), req2)
    assert toolset2.names() == SEARCH_TOOLS and req2.system_prompt == req.system_prompt
    await plugin.terminate()


async def test_guide_only_failure_suggests_alternatives(plugin_module, fake_api):
    plugin = make_plugin(
        plugin_module, fake_api, routing_mode="guide_only", max_retries=0
    )
    fake_api.search_queue.append((500, {"error": {"message": "x"}}, {}))
    toolset = FakeToolSet(SEARCH_TOOLS)
    event = FakeEvent()
    await plugin.route_search_tools(
        event, types.SimpleNamespace(func_tool=toolset, system_prompt="")
    )
    text = await plugin.deepdeep_deepseek_search(event, "q")
    assert "请改用 web_search_tavily、searxng_web_search_general 继续完成任务" in text
    assert toolset.names() == SEARCH_TOOLS  # 不改工具列表
    detail = plugin.service.activity.recent(1)[0]["detail"]
    assert detail["fallback"]["suggested_tools"] == [
        "web_search_tavily",
        "searxng_web_search_general",
    ]
    await plugin.terminate()


async def test_guide_only_budget_excludes_deepseek_billed(plugin_module):
    plugin = make_plugin(plugin_module, routing_mode="guide_only", daily_budget=0.004)
    names = [*SEARCH_TOOLS, "web_search_deepseek"]
    toolset = FakeToolSet(names)
    event = FakeEvent()
    await plugin.route_search_tools(
        event, types.SimpleNamespace(func_tool=toolset, system_prompt="")
    )
    text = await plugin.deepdeep_deepseek_search(event, "q")  # 上限低于单价，直接拦截
    assert "已达到今日费用上限" in text
    assert "web_search_deepseek" not in text.split("请改用", 1)[1].split("继续", 1)[0]
    assert "不要改用其他同样走 DeepSeek 计费的工具" in text
    await plugin.terminate()


async def test_empty_and_low_quality_results_suggest_other_tools(
    plugin_module, fake_api
):
    plugin = make_plugin(
        plugin_module, fake_api, routing_mode="guide_only", min_rerank_score=1.0
    )
    fake_api.search_queue += [
        (200, {"results": []}, {}),
        (200, {"results": [make_result(1, score=0.3), make_result(2, score=0.2)]}, {}),
        (200, {"results": [make_result(3, score=2.0)]}, {}),
    ]
    toolset = FakeToolSet(SEARCH_TOOLS)
    event = FakeEvent()
    await plugin.route_search_tools(
        event, types.SimpleNamespace(func_tool=toolset, system_prompt="")
    )
    empty = await plugin.deepdeep_deepseek_search(event, "冷门问题")
    low = await plugin.deepdeep_deepseek_search(event, "模糊问题")
    good = await plugin.deepdeep_deepseek_search(event, "清楚的问题")
    hint = "如果结果不够好，可以改用 web_search_tavily、searxng_web_search_general 再搜一次"
    assert hint in empty and hint in low and hint not in good
    assert plugin.service.availability().ok  # 不算故障，不触发熔断
    await plugin.terminate()


async def test_hide_mode_soft_fallback_keeps_own_tools(plugin_module, fake_api):
    plugin = make_plugin(plugin_module, fake_api)  # deepseek_first
    fake_api.search_queue.append((200, {"results": []}, {}))
    toolset = FakeToolSet(SEARCH_TOOLS)
    event = FakeEvent()
    await plugin.route_search_tools(
        event, types.SimpleNamespace(func_tool=toolset, system_prompt="")
    )
    text = await plugin.deepdeep_deepseek_search(event, "冷门问题")
    assert "已为本次对话启用" in text
    names = toolset.names()
    assert "deepdeep_deepseek_search" in names and "web_search_tavily" in names
    await plugin.terminate()


# ---------- 关闭自带搜索、健康检测、连通性 ----------


async def test_own_tools_switch_removes_them_per_request(plugin_module, fake_api):
    plugin = make_plugin(
        plugin_module, fake_api, routing_mode="guide_only", own_tools_enabled=False
    )
    toolset = FakeToolSet(SEARCH_TOOLS)
    req = types.SimpleNamespace(func_tool=toolset, system_prompt="")
    await plugin.route_search_tools(FakeEvent(), req)
    assert "deepdeep_deepseek_search" not in toolset.names()
    assert "deepdeep_deepseek_fetch" not in toolset.names()
    assert "web_search_tavily" in toolset.names()
    # 分工说明照常，首选换成其他通用搜索
    assert (
        "优先 web_search_tavily；没有结果或结果不理想时再用 searxng_web_search_general"
        in req.system_prompt
    )
    assert "deepdeep" not in req.system_prompt
    # 万一模型仍调用（比如请求没经过路由），返回说明而不发请求
    text = await plugin.deepdeep_deepseek_search(FakeEvent(), "q")
    assert "已在插件设置中关闭" in text and not fake_api.requests
    await plugin.terminate()


async def test_own_tools_switch_saved_from_webui(plugin_module):
    plugin = make_plugin(plugin_module)
    CURRENT_REQUEST.body = {"own_tools_enabled": False}
    status = await api(plugin, "settings", "POST")()
    assert status["settings"]["own_tools_enabled"] is False
    assert plugin.router.own_enabled is False
    preview = {t["name"]: t for t in plugin.router.preview(SEARCH_TOOLS)}
    assert not preview["deepdeep_deepseek_search"]["visible_when_ok"]
    assert preview["web_search_tavily"]["visible_when_ok"]
    await plugin.terminate()


async def test_overview_flags_broken_tools_without_changing_routing(plugin_module):
    plugin = make_plugin(plugin_module, routing_mode="guide_only")
    event = FakeEvent()
    junk = types.SimpleNamespace(
        content=[
            types.SimpleNamespace(text="1. AliExpress robot arm\nContent: cheap " * 10)
        ],
        isError=False,
    )
    t = FakeTool("searxng_web_search_general")
    for _ in range(4):
        await plugin.record_tool_start(event, t, {"query": "Falcons CS2 latest match"})
        await plugin.record_tool_end(event, t, {}, junk)
    data = await api(plugin, "overview")()
    h = data["health"]["searxng_web_search_general"]
    assert h["verdict"] == "broken" and h["irrelevant"] == 4
    lanes = {lane["key"]: lane for lane in data["lanes"]}
    assert lanes["search"]["primary"] == "deepdeep_deepseek_search"
    assert lanes["search"]["backups"] == [
        "web_search_tavily",
        "searxng_web_search_general",
    ]
    assert data["backends"]["searxng_web_search_general"]["kind"] == "self_hosted"
    # 只提示：分工说明里仍然列出它
    toolset = FakeToolSet(SEARCH_TOOLS)
    req = types.SimpleNamespace(func_tool=toolset, system_prompt="")
    await plugin.route_search_tools(FakeEvent(), req)
    assert "searxng_web_search_general" in req.system_prompt
    report = ""
    async for r in plugin.deepdeep_command(FakeEvent(), "stats"):
        report = r
    assert (
        "可能有问题的搜索工具" in report
        and "searxng_web_search_general（基本失效" in report
    )
    await plugin.terminate()


async def test_network_endpoint_reads_searxng_url(plugin_module, tmp_path):
    plugin = make_plugin(plugin_module)
    # 放在这个测试自己的目录里，别的测试读不到
    config_dir = tmp_path / "network_test" / "config"
    plugin.data_dir = config_dir.parent / "plugin_data" / "astrbot_plugin_deepdeep"
    config_dir.mkdir(parents=True, exist_ok=True)
    (config_dir / "astrbot_plugin_web_search_pro_config.json").write_text(
        '{"searxng_api_url": "http://searxng:8080"}', encoding="utf-8"
    )
    data = await api(plugin, "network")()
    groups = {g["key"]: g for g in data["groups"]}
    assert data["searxng_url"] == "http://searxng:8080"
    assert groups["searxng"]["intranet"] is True
    assert groups["deepseek"]["endpoint"] == "https://api.deepseek.com"
    assert groups["tavily"]["region"] == "foreign"
    assert data["last_check"] is None
    await plugin.terminate()


# ---------- 自带 Tavily 搜索 ----------


async def test_tavily_tool_reuses_builtin_key(plugin_module, fake_api):
    plugin = make_plugin(
        plugin_module, fake_api, routing_mode="guide_only", search_lane_rules=None
    )
    # 内置网页搜索选的是 SerpApi，但 Tavily Key 还在
    plugin.context._config["provider_settings"].update(
        websearch_provider="serpapi", websearch_tavily_key=["tvly-builtin"]
    )
    plugin.tavily.client.api_url = f"{fake_api.base_url}/search"
    assert plugin.credentials.tavily_key_source() == (
        ["tvly-builtin"],
        "复用 AstrBot 网页搜索的 Tavily Key",
    )
    names = [n for n in SEARCH_TOOLS if "tavily" not in n] + ["deepdeep_tavily_search"]
    toolset = FakeToolSet(names)
    req = types.SimpleNamespace(func_tool=toolset, system_prompt="")
    event = FakeEvent()
    await plugin.route_search_tools(event, req)
    assert "deepdeep_tavily_search" in toolset.names()
    assert (
        "技术问题：优先 deepdeep_tavily_search；不理想时再用 deepdeep_deepseek_search"
        in req.system_prompt
    )
    fake_api.tavily_queue.append(
        (
            200,
            {
                "results": [
                    {
                        "title": "PEP",
                        "url": "https://peps.python.org/x",
                        "content": "c",
                        "score": 0.9,
                    }
                ]
            },
            {},
        )
    )
    text = await plugin.deepdeep_tavily_search(event, "python 3.14", 2)
    assert (
        "成功 · 1 条结果" in text
        and fake_api.requests[-1]["auth"] == "Bearer tvly-builtin"
    )
    # 失败时建议改用 DeepDeep
    fake_api.tavily_queue.append((432, {"detail": "limit"}, {}))
    text = await plugin.deepdeep_tavily_search(event, "python 3.15", 2)
    assert "请改用 deepdeep_deepseek_search" in text
    status = await api(plugin, "status")()
    assert status["tavily"]["masked"]
    # 唯一的 Key 额度用完：暂停提供，约 24 小时后再试
    assert status["tavily"]["usable"] is False
    assert "额度用完，约 24 小时后自动重试" in status["tavily"]["reason"]
    _, toolset, _ = await routed(plugin)
    assert "deepdeep_tavily_search" not in toolset.names()
    plugin.tavily.client._wall = lambda: time.time() + 24 * 3600 + 1
    assert plugin.tavily_gate.usable()[0]
    await plugin.terminate()


async def test_tavily_tool_removed_when_unusable(plugin_module):
    # make_plugin 的内置网页搜索就是 Tavily：自带的 Tavily 工具不重复提供
    plugin = make_plugin(
        plugin_module, routing_mode="guide_only", search_lane_rules=None
    )
    plugin.context._config["provider_settings"]["websearch_tavily_key"] = ["tvly-x"]
    toolset = FakeToolSet([*SEARCH_TOOLS, "deepdeep_tavily_search"])
    req = types.SimpleNamespace(func_tool=toolset, system_prompt="")
    await plugin.route_search_tools(FakeEvent(), req)
    assert "deepdeep_tavily_search" not in toolset.names()
    # 技术问题改由内置的 web_search_tavily 负责
    assert "技术问题：优先 web_search_tavily" in req.system_prompt
    # 关闭开关
    CURRENT_REQUEST.body = {"tavily_enabled": False}
    status = await api(plugin, "settings", "POST")()
    assert status["tavily"]["usable"] is False and "关闭" in status["tavily"]["reason"]
    text = await plugin.deepdeep_tavily_search(FakeEvent(), "q")
    assert "暂不可用" in text
    # 没有 Key
    plugin.context._config["provider_settings"]["websearch_tavily_key"] = []
    CURRENT_REQUEST.body = {"tavily_enabled": True}
    status = await api(plugin, "settings", "POST")()
    assert status["tavily"]["configured"] is False
    await plugin.terminate()


TAVILY_HIT = {
    "results": [{"title": "PEP", "url": "https://peps.python.org/x", "content": "c"}]
}


def make_tavily_plugin(plugin_module, fake_api, **config):
    plugin = make_plugin(
        plugin_module,
        fake_api,
        routing_mode="guide_only",
        search_lane_rules=None,
        **config,
    )
    plugin.context._config["provider_settings"].update(
        websearch_provider="serpapi", websearch_tavily_key=["tvly-builtin"]
    )
    plugin.tavily.client.api_url = f"{fake_api.base_url}/search"
    return plugin


async def routed(plugin):
    names = [n for n in SEARCH_TOOLS if "tavily" not in n] + ["deepdeep_tavily_search"]
    toolset = FakeToolSet(names)
    req = types.SimpleNamespace(func_tool=toolset, system_prompt="")
    event = FakeEvent()
    await plugin.route_search_tools(event, req)
    return event, toolset, req.system_prompt


async def test_tavily_monthly_limit_removes_tool_until_next_month(
    plugin_module, fake_api, tmp_path
):
    plugin = make_tavily_plugin(plugin_module, fake_api, tavily_monthly_limit=1)
    month = {"d": date(2026, 10, 30)}
    plugin.tavily.usage._today = lambda: month["d"]
    event, toolset, prompt = await routed(plugin)
    assert "deepdeep_tavily_search" in toolset.names()
    assert "技术问题：优先 deepdeep_tavily_search" in prompt
    fake_api.tavily_queue.append((200, TAVILY_HIT, {}))
    assert "成功" in await plugin.deepdeep_tavily_search(event, "python 3.14", 2)
    # 计数保存在插件数据目录
    plugin.tavily.usage.flush()
    assert json.loads(
        (
            tmp_path
            / "data"
            / "plugin_data"
            / "astrbot_plugin_deepdeep"
            / "tavily_usage.json"
        ).read_text()
    ) == {"2026-10": {"total": 1}}
    # 本次请求里工具还在：直接回复已达上限，并建议改用 DeepDeep，不再发请求
    sent = len(fake_api.requests)
    text = await plugin.deepdeep_tavily_search(event, "python 3.15", 2)
    assert text.startswith("本月 Tavily 调用已达上限（本月 Tavily 已用 1 / 1 次）")
    assert "请改用 deepdeep_deepseek_search" in text and len(fake_api.requests) == sent
    # 之后的请求里拿掉工具，分工说明不再提它；同一个月里每次都一样
    for _ in range(2):
        _, toolset, prompt = await routed(plugin)
        assert "deepdeep_tavily_search" not in toolset.names()
        assert "deepdeep_tavily_search" not in prompt
    status = await api(plugin, "status")()
    assert status["tavily"]["usable"] is False and status["tavily"]["limit_reached"]
    assert "已达上限" in status["tavily"]["reason"]
    assert status["tavily"]["usage_text"] == "本月 Tavily 已用 1 / 1 次"
    # 下个月自动恢复
    month["d"] = date(2026, 11, 1)
    _, toolset, prompt = await routed(plugin)
    assert "deepdeep_tavily_search" in toolset.names()
    assert "技术问题：优先 deepdeep_tavily_search" in prompt
    await plugin.terminate()


async def test_tavily_monthly_limit_saved_from_webui(plugin_module, fake_api):
    plugin = make_tavily_plugin(plugin_module, fake_api)
    assert plugin.tavily.monthly_limit == 0
    CURRENT_REQUEST.body = {"tavily_monthly_limit": 800}
    status = await api(plugin, "settings", "POST")()
    assert status["settings"]["tavily_monthly_limit"] == 800
    assert (
        plugin.tavily.monthly_limit == 800
        and plugin.config["tavily_monthly_limit"] == 800
    )
    assert status["tavily"]["usage_text"] == "本月 Tavily 已用 0 / 800 次"
    CURRENT_REQUEST.body = {"tavily_monthly_limit": -1}
    bad = await api(plugin, "settings", "POST")()
    assert "tavily_monthly_limit" in bad["error"] and plugin.tavily.monthly_limit == 800
    await plugin.terminate()


async def test_tavily_key_failure_shows_in_setup_check(plugin_module, fake_api):
    plugin = make_tavily_plugin(plugin_module, fake_api)
    event, _, _ = await routed(plugin)
    items = {
        it["key"]: it for it in (await api(plugin, "overview")())["setup"]["items"]
    }
    assert items["tavily"]["status"] == "ok"
    assert "本月 Tavily 已用 0 次" in items["tavily"]["detail"]
    fake_api.tavily_queue.append((401, {"detail": "bad"}, {}))
    text = await plugin.deepdeep_tavily_search(event, "q", 1)
    assert "请改用 deepdeep_deepseek_search" in text
    data = await api(plugin, "overview")()
    items = {it["key"]: it for it in data["setup"]["items"]}
    item = items["tavily:http_401"]
    assert item["status"] == "warn" and "Key 无效" in item["detail"]
    assert item["url"] == "https://app.tavily.com" and not item["ignored"]
    assert data["setup"]["tool_status"]["deepdeep_tavily_search"] == "warn"
    status = await api(plugin, "status")()
    assert status["tavily"]["last_failure"]["label"] == "Key 无效"
    # 唯一的 Key 无效：暂停提供，不再发请求
    sent = len(fake_api.requests)
    assert "暂不可用：Tavily Key 无效" in await plugin.deepdeep_tavily_search(
        event, "q1", 1
    )
    assert len(fake_api.requests) == sent
    # 换成有效的 Key 后自动恢复，调用成功，提醒消失
    plugin.context._config["provider_settings"]["websearch_tavily_key"] = ["tvly-new"]
    fake_api.tavily_queue.append((200, TAVILY_HIT, {}))
    await plugin.deepdeep_tavily_search(event, "q2", 1)
    items = {
        it["key"]: it for it in (await api(plugin, "overview")())["setup"]["items"]
    }
    assert items["tavily"]["status"] == "ok"
    assert "本月 Tavily 已用 1 次" in items["tavily"]["detail"]
    await plugin.terminate()


async def test_lane_rules_saved_from_webui(plugin_module):
    plugin = make_plugin(plugin_module, routing_mode="guide_only")
    CURRENT_REQUEST.body = {"search_lane_rules": ["技术问题 = web_search_tavily"]}
    status = await api(plugin, "settings", "POST")()
    assert status["settings"]["search_lane_rules"] == ["技术问题 = web_search_tavily"]
    guide = plugin.router.guide(SEARCH_TOOLS)
    assert (
        "- 技术问题：优先 web_search_tavily；不理想时再用 deepdeep_deepseek_search"
        in guide
    )
    await plugin.terminate()


async def test_overview_setup_flags_plugin_without_key(plugin_module, tmp_path):
    plugin = make_plugin(plugin_module, routing_mode="guide_only")
    grok = FakeTool("grok_web_search")
    grok.handler_module_path = "data.plugins.astrbot_plugin_grok_web_search.main"
    plugin.context._tools.func_list.append(grok)
    plugin.resolve_plugin = lambda module: (
        "astrbot_plugin_grok_web_search" if "grok" in module else None
    )
    config_dir = tmp_path / "cfg" / "config"
    config_dir.mkdir(parents=True)
    plugin.data_dir = config_dir.parent / "plugin_data" / "astrbot_plugin_deepdeep"
    (config_dir / "astrbot_plugin_grok_web_search_config.json").write_text(
        '{"api_key": ""}', encoding="utf-8"
    )
    # 内置网页搜索选了 Tavily 但没填 Key
    data = await api(plugin, "overview")()
    items = {it["key"]: it for it in data["setup"]["items"]}
    assert items["plugin:astrbot_plugin_grok_web_search"]["status"] == "missing"
    assert (
        items["builtin"]["status"] == "missing"
        and "Tavily" in items["builtin"]["detail"]
    )
    assert items["deepseek"]["status"] == "ok"
    assert data["setup"]["tool_status"]["grok_web_search"] == "missing"
    report = ""
    async for r in plugin.deepdeep_command(FakeEvent(), "stats"):
        report = r
    assert "配置不完整" in report and "插件 grok_web_search" in report
    diag = await api(plugin, "diagnostics")()
    assert any(it["key"] == "builtin" for it in diag["setup"])
    await plugin.terminate()


async def test_ignore_and_disable_from_webui(plugin_module, tmp_path):
    plugin = make_plugin(plugin_module, routing_mode="guide_only")
    grok = FakeTool("grok_web_search")
    grok.handler_module_path = "data.plugins.astrbot_plugin_grok_web_search.main"
    plugin.context._tools.func_list.append(grok)
    plugin.resolve_plugin = lambda m: (
        "astrbot_plugin_grok_web_search" if "grok" in m else None
    )
    config_dir = tmp_path / "x" / "config"
    config_dir.mkdir(parents=True)
    plugin.data_dir = config_dir.parent / "plugin_data" / "astrbot_plugin_deepdeep"
    (config_dir / "astrbot_plugin_grok_web_search_config.json").write_text(
        '{"api_key": ""}', encoding="utf-8"
    )
    # SearXNG 综合搜索结果全部不相关 -> 基本失效
    event = FakeEvent()
    junk = types.SimpleNamespace(
        content=[types.SimpleNamespace(text="AliExpress robot arm cheap " * 20)],
        isError=False,
    )
    t = FakeTool("searxng_web_search_general")
    for _ in range(4):
        await plugin.record_tool_start(event, t, {"query": "Falcons CS2 latest match"})
        await plugin.record_tool_end(event, t, {}, junk)

    data = await api(plugin, "overview")()
    grok_item = next(
        it
        for it in data["setup"]["items"]
        if it["key"] == "plugin:astrbot_plugin_grok_web_search"
    )
    assert (
        grok_item["fixable_tools"] == ["grok_web_search"] and not grok_item["ignored"]
    )
    builtin = next(it for it in data["setup"]["items"] if it["key"] == "builtin")
    assert builtin["fixable_tools"] == []  # 内置网页搜索的工具不能从这里停用
    sx = data["health"]["searxng_web_search_general"]
    assert sx["verdict"] == "broken" and sx["fixable"] is True

    # 忽略：不再计入，进“已处理”；持久化到 ui_state.json
    CURRENT_REQUEST.body = {"key": "health:searxng_web_search_general"}
    data = await api(plugin, "ignore", "POST")()
    assert data["health"]["searxng_web_search_general"]["ignored"] is True
    assert '"health:searxng_web_search_general": "bad"' in plugin.web.ui.path.read_text(
        encoding="utf-8"
    )
    CURRENT_REQUEST.body = {"key": "setup:nope"}
    resp = await api(plugin, "ignore", "POST")()
    assert resp["status_code"] == 400
    CURRENT_REQUEST.body = {"key": "health:searxng_web_search_general"}
    data = await api(plugin, "unignore", "POST")()
    assert data["health"]["searxng_web_search_general"]["ignored"] is False

    # 停用：真的调用 AstrBot 的停用接口，并能重新启用；DeepDeep 自己的工具不能这样停用
    CURRENT_REQUEST.body = {
        "tools": ["grok_web_search", "deepdeep_deepseek_search", "web_search_tavily"],
        "reason": "没有 Key",
    }
    data = await api(plugin, "disable-tools", "POST")()
    assert data["done"] == ["grok_web_search"] and grok.active is False
    assert set(data["failed"]) == {"deepdeep_deepseek_search", "web_search_tavily"}
    assert data["handled"]["disabled"][0]["tool"] == "grok_web_search"
    assert data["handled"]["disabled"][0]["still_disabled"] is True
    # 停用后不再出现在配置检查的问题里
    assert "grok_web_search" not in data["setup"]["tool_status"]
    CURRENT_REQUEST.body = {"tools": ["grok_web_search"]}
    data = await api(plugin, "enable-tools", "POST")()
    assert data["done"] == ["grok_web_search"] and grok.active is True
    assert data["handled"]["disabled"] == []
    await plugin.terminate()


# ---------- 按会话读取配置、其他搜索工具的每月上限、模型内置搜索 ----------


async def test_tavily_reads_per_session_config(plugin_module, fake_api):
    plugin = make_tavily_plugin(plugin_module, fake_api)
    default = plugin.context._config
    # 群 A 绑定的配置文件里，内置网页搜索就是 Tavily，Key 也不同
    group_a = {
        "provider_settings": {
            "web_search": True,
            "websearch_provider": "tavily",
            "websearch_tavily_key": ["tvly-group-a"],
        }
    }
    configs = {"aiocqhttp:GroupMessage:a": group_a}
    plugin.context.get_config = lambda umo=None: configs.get(umo, default)
    event_a = FakeEvent()
    event_a.unified_msg_origin = "aiocqhttp:GroupMessage:a"
    names = [n for n in SEARCH_TOOLS if "tavily" not in n] + ["deepdeep_tavily_search"]
    toolset = FakeToolSet(names)
    await plugin.route_search_tools(
        event_a, types.SimpleNamespace(func_tool=toolset, system_prompt="")
    )
    assert "deepdeep_tavily_search" not in toolset.names()  # 避免和内置 Tavily 重复
    assert plugin.credentials.tavily_keys("aiocqhttp:GroupMessage:a") == [
        "tvly-group-a"
    ]
    # 群 B 用默认配置：照常提供，并用默认配置的 Key
    event_b = FakeEvent()
    event_b.unified_msg_origin = "aiocqhttp:GroupMessage:b"
    toolset = FakeToolSet(names)
    await plugin.route_search_tools(
        event_b, types.SimpleNamespace(func_tool=toolset, system_prompt="")
    )
    assert "deepdeep_tavily_search" in toolset.names()
    fake_api.tavily_queue.append((200, TAVILY_HIT, {}))
    await plugin.deepdeep_tavily_search(event_b, "q", 1)
    assert fake_api.requests[-1]["auth"] == "Bearer tvly-builtin"
    await plugin.terminate()


async def test_other_tool_monthly_limit(plugin_module, tmp_path):
    plugin = make_plugin(
        plugin_module, routing_mode="guide_only", tool_monthly_limits=["searxng_* = 2"]
    )
    month = {"d": date(2026, 10, 30)}
    plugin.tool_caps.counter._today = lambda: month["d"]
    event = FakeEvent()
    ok = types.SimpleNamespace(content=[], isError=False)
    err = types.SimpleNamespace(content=[], isError=True)
    tool = FakeTool("searxng_web_search_general")
    await plugin.record_tool_end(event, tool, {}, ok)
    await plugin.record_tool_end(event, tool, {}, err)  # 出错的不算
    await plugin.record_tool_end(
        event, FakeTool("set_user_nickname"), {}, ok
    )  # 非搜索工具不算
    await plugin.record_tool_end(
        event, FakeTool("deepdeep_deepseek_search"), {}, ok
    )  # 自己的工具不算
    assert plugin.tool_caps.counter.counts() == {"searxng_web_search_general": 1}
    toolset = FakeToolSet(SEARCH_TOOLS)
    await plugin.route_search_tools(
        event, types.SimpleNamespace(func_tool=toolset, system_prompt="")
    )
    assert "searxng_web_search_general" in toolset.names()
    await plugin.record_tool_end(event, FakeTool("searxng_web_fetch_url"), {}, ok)
    toolset = FakeToolSet(SEARCH_TOOLS)
    req = types.SimpleNamespace(func_tool=toolset, system_prompt="")
    await plugin.route_search_tools(event, req)
    assert not [n for n in toolset.names() if n.startswith("searxng_")]
    assert "searxng_" not in req.system_prompt
    plugin.tool_caps.counter.flush()
    assert (
        tmp_path
        / "data"
        / "plugin_data"
        / "astrbot_plugin_deepdeep"
        / "tool_usage.json"
    ).exists()
    status = await api(plugin, "status")()
    assert status["tool_caps"][0]["used"] == 2 and status["tool_caps"][0]["limit"] == 2
    overview = await api(plugin, "overview")()
    assert "searxng_web_search_general" in overview["capped"]
    assert not [
        n
        for lane in overview["lanes"]
        for n in [lane["primary"], *lane["backups"]]
        if n.startswith("searxng_")
    ]
    # 下个月恢复
    month["d"] = date(2026, 11, 1)
    toolset = FakeToolSet(SEARCH_TOOLS)
    await plugin.route_search_tools(
        event, types.SimpleNamespace(func_tool=toolset, system_prompt="")
    )
    assert "searxng_web_search_general" in toolset.names()
    await plugin.terminate()


async def test_new_settings_saved_from_webui(plugin_module):
    plugin = make_plugin(plugin_module)
    CURRENT_REQUEST.body = {
        "tool_monthly_limits": ["web_search_bocha = 500", "坏的一行"],
        "panel_language": "en",
    }
    status = await api(plugin, "settings", "POST")()
    assert status["settings"]["tool_monthly_limits"] == ["web_search_bocha = 500"]
    assert (
        status["settings"]["panel_language"] == "en" and plugin.panel_language == "en"
    )
    CURRENT_REQUEST.body = {"panel_language": "fr"}
    bad = await api(plugin, "settings", "POST")()
    assert "panel_language" in bad["error"]
    await plugin.terminate()


async def test_model_builtin_search_in_overview(plugin_module):
    gem = FakeProvider(
        "https://generativelanguage.googleapis.com/", ["sk-gem-secret"], "gem"
    )
    gem.provider_config.update(
        type="googlegenai_chat_completion", gm_native_search=True, model="gemini-3"
    )
    gem.get_model = lambda: "gemini-3"
    plugin = make_plugin(plugin_module, providers=[gem])
    plugin.context.get_using_provider = lambda umo=None: gem
    data = await api(plugin, "overview")()
    assert data["model_search"] == [
        {
            "provider_id": "gem",
            "model": "gemini-3",
            "provider_type": "googlegenai_chat_completion",
            "method": "gemini",
            "label": "Gemini 原生搜索（Google 搜索）",
            "tools_broken": True,
            "extra_cost": False,
            "url_context": False,
            "enabled": True,
            "is_default": True,
            "config_keys": ["gm_native_search"],
        }
    ]
    items = {it["key"]: it for it in data["setup"]["items"]}
    assert items["model:gem"]["status"] == "warn" and not items["model:gem"]["ignored"]
    diag = await api(plugin, "diagnostics")()
    assert diag["model_search"][0]["provider_id"] == "gem"
    assert "sk-gem-secret" not in str(diag["model_search"])  # 不带 Key
    await plugin.terminate()


async def test_search_preference_endpoint_and_route(plugin_module):
    plugin = make_plugin(
        plugin_module, routing_mode="guide_only", search_lane_rules=None
    )
    toolset = FakeToolSet(SEARCH_TOOLS)
    req = types.SimpleNamespace(func_tool=toolset, system_prompt="")
    await plugin.route_search_tools(FakeEvent(), req)
    baseline = req.system_prompt
    data = await api(plugin, "search-tools")()
    keys = {e["key"]: e for e in data["catalog"]}
    assert (
        keys["deepseek"]["status"] == "ok"
        and keys["tavily_builtin"]["status"] == "missing"
    )
    prefs = data["preferences"]
    assert prefs["preset"] == "rec" and set(prefs["orders"]) == {
        "rec",
        "cheap",
        "zh",
        "custom",
    }
    general = [x["name"] for x in prefs["orders"]["rec"]["general"]]
    assert general[0] == "deepdeep_deepseek_search"
    assert prefs["orders"]["rec"]["general"][0]["label"] == "DeepSeek 搜索"
    assert prefs["orders"]["custom"] == prefs["orders"]["rec"]  # 还没自定义过
    # 保存自定义：SearXNG 优先，读网页不用 SearXNG
    CURRENT_REQUEST.body = {
        "search_preference": "custom",
        "search_order": [
            "general = searxng_web_search_general, deepdeep_deepseek_search",
            "read = !searxng_web_fetch_url",
        ],
    }
    status = await api(plugin, "settings", "POST")()
    assert status["settings"]["search_preference"] == "custom"
    toolset = FakeToolSet(SEARCH_TOOLS)
    req = types.SimpleNamespace(func_tool=toolset, system_prompt="")
    await plugin.route_search_tools(FakeEvent(), req)
    assert "searxng_web_fetch_url" not in toolset.names()
    assert "优先 searxng_web_search_general" in req.system_prompt
    assert req.system_prompt != baseline
    data = await api(plugin, "search-tools")()
    read = data["preferences"]["orders"]["custom"]["read"]
    assert {k: read[-1][k] for k in ("name", "disabled")} == {
        "name": "searxng_web_fetch_url",
        "disabled": True,
    }
    # 回到“推荐”：提示词和原来一样
    CURRENT_REQUEST.body = {"search_preference": "rec"}
    await api(plugin, "settings", "POST")()
    toolset = FakeToolSet(SEARCH_TOOLS)
    req = types.SimpleNamespace(func_tool=toolset, system_prompt="")
    await plugin.route_search_tools(FakeEvent(), req)
    assert req.system_prompt == baseline
    CURRENT_REQUEST.body = {"search_preference": "best"}
    assert "search_preference" in (await api(plugin, "settings", "POST")())["error"]
    await plugin.terminate()


async def test_no_deepseek_key_removes_own_tools_from_request(plugin_module):
    plugin = plugin_module.DeepSeekSearchPlugin(
        FakeContext(web_search_provider="tavily"), FakeConfig({})
    )
    assert plugin.service.availability("search").code == "no_key"
    toolset = FakeToolSet(SEARCH_TOOLS)
    req = types.SimpleNamespace(func_tool=toolset, system_prompt="")
    await plugin.route_search_tools(FakeEvent(), req)
    assert "deepdeep_deepseek_search" not in toolset.names()
    assert "deepdeep_deepseek_search" not in req.system_prompt
    assert "web_search_tavily" in req.system_prompt
    # 面板的主力工具和实际请求一致
    assert "deepdeep_deepseek_search" not in plugin.web.search_tool_names()
    data = await api(plugin, "overview")()
    deepseek = next(it for it in data["setup"]["items"] if it["key"] == "deepseek")
    assert deepseek["status"] == "info"
    await plugin.terminate()


async def test_today_cards_count_every_search_tool(plugin_module):
    # 没有 DeepSeek Key：只用博查和 Keenable 的用户也能看到搜索次数
    plugin = plugin_module.DeepSeekSearchPlugin(FakeContext(), FakeConfig({}))
    log = plugin.call_log
    for tool, source, status in (
        ("web_search_bocha", "builtin", "ok"),
        ("web_search_bocha", "builtin", "error"),
        ("keenable_web_search", "plugin:k", "empty"),
        ("keenable_fetch_page", "plugin:k", "ok"),
        ("deepdeep_deepseek_search", "deepseek", "cache_hit"),
        ("web_search_brave", "builtin", "blocked"),
        ("astr_kb_search", "builtin", "ok"),
        ("set_user_nickname", "plugin:x", "ok"),
    ):
        log.add(tool=tool, source=source, status=status)
    # 昨天的不算
    now = log._clock
    log._clock = lambda: now() - 3 * 86400
    log.add(tool="web_search_bocha", source="builtin", status="ok")
    log._clock = now
    data = (await api(plugin, "status")())["today_tools"]
    assert data["logging_enabled"] is True
    assert data["search"] == {
        "total": 4,
        "deepseek": 1,
        "cache_hit": 1,
        "empty": 1,
        "failed": 1,
    }
    assert data["fetch"]["total"] == 1 and data["fetch"]["deepseek"] == 0
    await plugin.terminate()


# ---------- 在面板里填 Key ----------


def _no_secret(data, secret):
    assert secret not in json.dumps(data, ensure_ascii=False, default=str)


async def test_keys_saved_masked_and_never_returned(plugin_module):
    logged = []
    plugin = plugin_module.DeepSeekSearchPlugin(FakeContext(), FakeConfig({}))
    secret = "sk-very-secret-value-123456"
    sys.modules["astrbot.api"].logger.info = lambda msg: logged.append(msg)
    save = api(plugin, "keys", "POST")
    CURRENT_REQUEST.body = {"service": "deepseek", "key": f"  {secret} "}
    data = await save()
    assert data["changed"] is True
    assert plugin.config["api_key"] == secret  # 存进 DeepDeep 自己的配置
    assert plugin.config.saved == 1
    assert plugin.credentials.deepseek_key() == secret
    assert data["status"]["key"]["masked"] == "sk-****3456"
    _no_secret(data, secret)
    _no_secret(logged, secret)
    assert any("sk-****3456" in m for m in logged)
    for route in ("overview", "search-tools", "status", "diagnostics"):
        _no_secret(await api(plugin, route)(), secret)
    await plugin.terminate()


async def test_empty_key_submit_keeps_saved_key_and_clear_is_explicit(plugin_module):
    plugin = plugin_module.DeepSeekSearchPlugin(
        FakeContext(), FakeConfig({"tavily_api_key": "tvly-saved-12345678"})
    )
    save = api(plugin, "keys", "POST")
    for body in (
        {"service": "tavily", "key": ""},
        {"service": "tavily", "key": "   "},
        {"service": "tavily"},
        {"service": "tavily", "key": None},
        {"service": "tavily", "clear": "yes"},
    ):
        CURRENT_REQUEST.body = body
        assert (await save())["changed"] is False, body
        assert plugin.config["tavily_api_key"] == "tvly-saved-12345678"
    assert plugin.config.saved == 0
    CURRENT_REQUEST.body = {"service": "tavily", "clear": True}
    assert (await save())["changed"] is True
    assert plugin.config["tavily_api_key"] == ""
    await plugin.terminate()


async def test_key_api_rejects_bad_input_and_builtin_services(plugin_module):
    ctx = FakeContext()
    before = json.dumps(ctx._config, sort_keys=True)
    plugin = plugin_module.DeepSeekSearchPlugin(ctx, FakeConfig({}))
    save = api(plugin, "keys", "POST")
    for body in (
        {"service": "bocha", "key": "x"},  # AstrBot 内置的归 AstrBot 管
        {"service": "serpapi", "key": "x"},
        {"service": "", "key": "x"},
        {"service": "deepseek", "key": "has space"},
        {"service": "deepseek", "key": "x" * 600},
    ):
        CURRENT_REQUEST.body = body
        assert "error" in await save(), body
    assert json.dumps(ctx._config, sort_keys=True) == before
    assert not plugin.config.get("api_key")
    # 普通的设置接口不能写 Key
    CURRENT_REQUEST.body = {"api_key": "sk-sneaky", "tavily_api_key": "tvly-sneaky"}
    await api(plugin, "settings", "POST")()
    assert "api_key" not in plugin.config
    assert "tavily_api_key" not in plugin.config
    await plugin.terminate()


async def test_own_field_still_wins_over_astrbot_key(plugin_module):
    ctx = FakeContext()
    ctx._config["provider_settings"]["websearch_tavily_key"] = ["tvly-astrbot"]
    plugin = plugin_module.DeepSeekSearchPlugin(ctx, FakeConfig({}))
    save = api(plugin, "keys", "POST")
    CURRENT_REQUEST.body = {"service": "tavily", "key": "tvly-own-12345678"}
    await save()
    assert plugin.credentials.tavily_keys() == ["tvly-own-12345678"]
    CURRENT_REQUEST.body = {"service": "tavily", "clear": True}
    await save()
    # 清除的只是 DeepDeep 自己的，AstrBot 的还在
    assert plugin.credentials.tavily_keys() == ["tvly-astrbot"]
    assert ctx._config["provider_settings"]["websearch_tavily_key"] == ["tvly-astrbot"]
    await plugin.terminate()


async def test_quick_start_only_when_no_search_works(plugin_module):
    own = [
        "deepdeep_deepseek_search",
        "deepdeep_deepseek_fetch",
        "deepdeep_tavily_search",
    ]
    empty = plugin_module.DeepSeekSearchPlugin(
        FakeContext(tool_names=own), FakeConfig({})
    )
    data = await api(empty, "overview")()
    assert data["search_ready"] is False
    assert [s["service"] for s in data["key_services"]][:2] == ["deepseek", "tavily"]
    # 填了 Key 就够了
    CURRENT_REQUEST.body = {"service": "deepseek", "key": "sk-new-key-12345678"}
    await api(empty, "keys", "POST")()
    assert (await api(empty, "overview")())["search_ready"] is True
    await empty.terminate()
    # 没有 DeepSeek Key，但有博查
    bocha = plugin_module.DeepSeekSearchPlugin(
        FakeContext(tool_names=own, web_search_provider="bocha"), FakeConfig({})
    )
    assert (await api(bocha, "overview")())["search_ready"] is True
    await bocha.terminate()


async def test_overview_lanes_speak_plainly(plugin_module):
    ctx = FakeContext(
        tool_names=[
            "deepdeep_deepseek_search",
            "deepdeep_deepseek_fetch",
            "deepdeep_tavily_search",
        ]
    )
    ctx._config["provider_settings"]["websearch_tavily_key"] = ["tvly-x"]
    plugin = plugin_module.DeepSeekSearchPlugin(ctx, FakeConfig({"api_key": "sk-x"}))
    lanes = {x["plain"]: x for x in (await api(plugin, "overview")())["lanes"]}
    assert lanes["一般问题"]["primary_label"] == "DeepSeek 搜索"
    assert lanes["技术问题"]["primary_label"] == "Tavily"
    assert lanes["读取网页"]["primary_label"] == "DeepSeek 读网页"
    await plugin.terminate()


async def test_tavily_can_be_tested_from_the_panel(plugin_module, fake_api):
    ctx = FakeContext()
    plugin = plugin_module.DeepSeekSearchPlugin(ctx, FakeConfig({}))
    plugin.tavily.client.api_url = f"{fake_api.base_url}/search"
    test = api(plugin, "test", "POST")
    CURRENT_REQUEST.body = {"service": "tavily"}
    assert (await test())["ok"] is False  # 还没有 Key
    plugin.config["tavily_api_key"] = "tvly-x-12345678"
    fake_api.tavily_queue.append((200, TAVILY_HIT, {}))
    assert (await test())["ok"] is True
    fake_api.tavily_queue.append((401, {"detail": {"error": "bad key"}}, {}))
    CURRENT_REQUEST.body = {"service": "tavily"}
    plugin.tavily.cache.clear()
    assert (await test())["ok"] is False
    CURRENT_REQUEST.body = {"service": "nope"}
    assert (await test())["ok"] is False
    await plugin.terminate()


def test_hidden_config_fields_stay_reachable_from_the_panel(plugin_module):
    """_conf_schema.json 里藏起来的项，面板上要能改，否则用户就改不了了。"""
    web_api = sys.modules["astrbot_plugin_deepdeep.core.web_api"]
    schema = json.loads((PLUGIN_ROOT / "_conf_schema.json").read_text(encoding="utf-8"))
    hidden = {k for k, v in schema.items() if v.get("invisible")}
    assert hidden and hidden <= set(web_api.EDITABLE_FIELDS)
    visible = set(schema) - hidden
    assert {"api_key", "tavily_api_key", "monthly_budget"} <= visible
    assert len(visible) <= 12
    html = (PLUGIN_ROOT / "pages" / "dashboard" / "index.html").read_text(
        encoding="utf-8"
    )
    # 搜索偏好和顺序在“偏向”里，不是表单字段
    # 各服务的开关在服务卡片上，由接口数据生成
    # 模型价格在知识库监控页每个模型的“改价格”里
    for key in {k for k in hidden if not k.endswith("_enabled")} - {
        "search_order",
        "custom_prices",
        "model_prices",
    }:
        assert f'name="{key}"' in html, key


async def test_nothing_configured_is_reported_as_missing(plugin_module):
    # 注册了 Tavily 工具但没有 Key，不能算“有别的搜索工具”
    ctx = FakeContext(
        tool_names=[
            "deepdeep_deepseek_search",
            "deepdeep_deepseek_fetch",
            "deepdeep_tavily_search",
        ]
    )
    plugin = plugin_module.DeepSeekSearchPlugin(ctx, FakeConfig({}))
    data = await api(plugin, "overview")()
    deepseek = next(it for it in data["setup"]["items"] if it["key"] == "deepseek")
    assert deepseek["status"] == "missing" and data["setup"]["missing"] == 1
    # 请求里保留自带工具，让模型拿到“未配置”的明确说明
    toolset = FakeToolSet(
        [
            "deepdeep_deepseek_search",
            "deepdeep_deepseek_fetch",
            "deepdeep_tavily_search",
        ]
    )
    req = types.SimpleNamespace(func_tool=toolset, system_prompt="")
    await plugin.route_search_tools(FakeEvent(), req)
    assert toolset.names() == ["deepdeep_deepseek_search", "deepdeep_deepseek_fetch"]
    await plugin.terminate()


async def test_diagnostics_leave_out_users_and_content(plugin_module):
    plugin = plugin_module.DeepSeekSearchPlugin(FakeContext(), FakeConfig({}))
    plugin.call_log.add(
        tool="t",
        source="builtin",
        status="error",
        session="qq:GroupMessage:12345",
        top_hit="私密内容",
        error="失败原因",
    )
    data = plugin.web.diagnostics_data()
    problem = data["recent_problems"][0]
    # 其他工具的错误文字可能带用户内容，诊断信息里不带
    assert "error" not in problem
    assert "session" not in problem and "top_hit" not in problem
    assert "12345" not in json.dumps(data, ensure_ascii=False, default=str)
    kb = await plugin.web.diagnostics_kb()
    assert kb["verdict"] == "off" and kb["recent_24h"]["total"] == 0
    assert plugin.web.diagnostics_mcp()["verdict"] == "off"


def test_all_setting_fields_stay_inside_the_form():
    """设置都在“设置”页的表单里；“出问题时会怎样”的选项只影响显示，不触发保存。"""
    html = (PLUGIN_ROOT / "pages" / "dashboard" / "index.html").read_text(
        encoding="utf-8"
    )
    start = html.index('<form id="settings"')
    end = html.index("</form>", start)
    inside = html[start:end]
    for name in (
        "monthly_budget",
        "billing_currency",
        "routing_mode",
        "own_tools_enabled",
    ):
        assert f'name="{name}"' in inside, name
    # 路由选项在“出问题时会怎样”里，会保存；“显示工具名”只影响显示，不保存
    routing = inside[
        inside.index('id="sec-routing"') : inside.index('id="sec-catalog"')
    ]
    for mode in ("guide_only", "deepseek_first", "deepseek_only"):
        assert f'name="routing_mode" value="{mode}"' in routing
    assert 'name="circuit_threshold"' in routing
    assert '<div class="route-foot" data-no-save>' in routing
    assert 'id="sec-catalog"' in inside
    # 主力搜索工具在概览
    overview = html[html.index('data-page="overview" role="tabpanel"') :]
    assert overview.index('id="sec-tools"') < overview.index('data-page="usage"')


@pytest.mark.parametrize(
    ("old", "own_enabled"), [("fallback_only", False), ("coexist", True)]
)
def test_removed_routing_modes_are_migrated_once(plugin_module, old, own_enabled):
    class Saving(FakeConfig):
        saved = 0

        def save_config(self):
            self.saved += 1

    config = Saving({"routing_mode": old})
    plugin = plugin_module.DeepSeekSearchPlugin(FakeContext(), config)
    assert config["routing_mode"] == "guide_only"
    assert plugin.router.mode == "guide_only"
    assert plugin.router.own_enabled is own_enabled
    assert config.saved == 1
    plugin_module.DeepSeekSearchPlugin(FakeContext(), config)
    assert config.saved == 1


def test_removed_routing_modes_cannot_be_saved():
    web_api = sys.modules["astrbot_plugin_deepdeep.core.web_api"]
    for mode in ("fallback_only", "coexist"):
        _clean, error = web_api.validate_settings({"routing_mode": mode})
        assert error
    assert web_api.validate_settings({"routing_mode": "deepseek_only"})[1] is None


def test_old_tool_names_are_migrated(plugin_module, tmp_path):
    class Saving(FakeConfig):
        saved = 0

        def save_config(self):
            self.saved += 1

    config = Saving(
        {
            "tool_monthly_limits": ["deepdeep_web_search = 100"],
            "search_order": ["general = deepdeep_web_search, deepdeep_tavily_search"],
        }
    )
    plugin = plugin_module.DeepSeekSearchPlugin(FakeContext(), config)
    assert config["tool_monthly_limits"] == ["deepdeep_deepseek_search = 100"]
    assert "deepdeep_deepseek_search" in config["search_order"][0]
    assert config.saved == 1
    plugin_module.DeepSeekSearchPlugin(FakeContext(), config)
    assert config.saved == 1
    plugin.call_log.add(tool="deepdeep_web_fetch", source="deepseek", status="ok")
    plugin.call_log.rename_tools({"deepdeep_web_fetch": "deepdeep_deepseek_fetch"})
    assert plugin.call_log.query()[0][0]["tool"] == "deepdeep_deepseek_fetch"


class _Toolset:
    def __init__(self, names):
        self._names = names

    def names(self):
        return self._names


class _Event:
    def __init__(self, names):
        self.extra = {
            "deepseek_routing": types.SimpleNamespace(toolset=_Toolset(names))
        }

    def get_extra(self, key):
        return next(iter(self.extra.values()))


def test_failed_own_tool_names_what_to_use_instead(plugin_module):
    plugin = plugin_module.DeepSeekSearchPlugin(FakeContext(), FakeConfig({}))
    names = [
        "deepdeep_deepseek_search",
        "deepdeep_tavily_search",
        "deepdeep_serper_search",
        "web_search_x",
    ]
    out = plugin._advise_switch(
        _Event(names), "deepdeep_serper_search", "Serper 请求失败。请改用其他搜索工具。"
    )
    assert out.startswith("Serper 请求失败。请改用 deepdeep_deepseek_search")
    assert "deepdeep_serper_search" not in out
    assert "其他搜索工具" not in out


def test_only_deepseek_mode_does_not_suggest_switching(plugin_module):
    plugin = plugin_module.DeepSeekSearchPlugin(
        FakeContext(), FakeConfig({"routing_mode": "deepseek_only"})
    )
    text = "失败。请改用其他搜索工具。"
    event = _Event(["deepdeep_deepseek_search", "web_search_x"])
    assert plugin._advise_switch(event, "deepdeep_tavily_search", text) == text


def test_no_alternative_keeps_the_original_text(plugin_module):
    plugin = plugin_module.DeepSeekSearchPlugin(FakeContext(), FakeConfig({}))
    text = "失败。请改用其他搜索工具。"
    assert (
        plugin._advise_switch(
            _Event(["deepdeep_serper_search"]), "deepdeep_serper_search", text
        )
        == text
    )


def test_spending_fields_moved_to_the_spending_card():
    html = (PLUGIN_ROOT / "pages" / "dashboard" / "index.html").read_text(
        encoding="utf-8"
    )
    card = html[html.index('id="sec-cap"') : html.index('id="sec-pref"')]
    for name in (
        "monthly_budget",
        "billing_currency",
        "exchange_rate",
        "daily_budget",
        "tavily_monthly_limit",
        "tool_monthly_limits",
    ):
        assert f'name="{name}"' in card, name
    advanced = html[html.index('<details class="advanced"') :]
    assert 'name="billing_currency"' not in advanced


def test_register_decorates_the_plugin_class():
    """装饰器要紧贴插件类：装饰错了，工具还能用，但 WebUI 里找不到插件。"""
    import ast

    tree = ast.parse((PLUGIN_ROOT / "main.py").read_text(encoding="utf-8"))
    registered = [
        node.name
        for node in tree.body
        if isinstance(node, (ast.ClassDef, ast.FunctionDef))
        and any(
            isinstance(d, ast.Call) and getattr(d.func, "id", "") == "register"
            for d in node.decorator_list
        )
    ]
    assert registered == ["DeepSeekSearchPlugin"]


def test_spending_ring_and_trend_are_on_the_overview():
    html = (PLUGIN_ROOT / "pages" / "dashboard" / "index.html").read_text(
        encoding="utf-8"
    )
    overview = html[
        html.index('data-page="overview" role="tabpanel"') : html.index(
            'data-page="usage" role="tabpanel"'
        )
    ]
    for element in (
        "spend-ring",
        "spend-forecast",
        "trend",
        "today-search",
        "today-fetch",
    ):
        assert f'id="{element}"' in overview, element


def test_catalog_entries_carry_their_call_limit(plugin_module):
    plugin = plugin_module.DeepSeekSearchPlugin(
        FakeContext(tool_names=["web_search_x"]),
        FakeConfig({"tool_monthly_limits": ["web_search_x = 7"]}),
    )
    entries = {e["key"]: e for e in plugin.web.catalog_data()}
    capped = next(
        e for e in entries.values() if "web_search_x" in (e.get("tools") or [])
    )
    assert capped["cap"]["pattern"] == "web_search_x"
    assert capped["cap"]["limit"] == 7


def test_setting_links_point_at_real_settings():
    pages = PLUGIN_ROOT / "pages" / "dashboard"
    html = (pages / "index.html").read_text(encoding="utf-8")
    script = (pages / "app.js").read_text(encoding="utf-8")
    targets = set(re.findall(r'data-setting="([a-z_-]+)"', html))
    targets |= set(re.findall(r'settingLink\("([a-z_-]+)"', script))
    targets |= set(
        re.findall(
            r'settingLink\(call\.source === "deepseek" \? "([a-z_]+)" : "([a-z_]+)"',
            script,
        )[0]
    )
    assert len(targets) >= 10
    form = html[
        html.index('<form id="settings"') : html.index(
            "</form>", html.index('<form id="settings"')
        )
    ]
    for target in targets:
        assert f'name="{target}"' in form or f'id="{target}"' in form, target
