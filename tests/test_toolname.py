"""AstrBot 4.30 起 MCP 工具名带服务前缀（mcp__<服务名>__<工具名>），规则要照样生效。"""

from core import catalog
from core.caps import ToolCaps
from core.connectivity import match_backend
from core.preference import parse_order
from core.route_view import category_of
from core.router import ToolRouter
from core.spending import provider_of
from core.stats import MonthlyCounter
from core.toolname import bare, matches

GITHUB = "GitHub 上的仓库、代码、Issue 和 PR"


def test_bare_strips_only_the_mcp_prefix():
    assert bare("mcp__github__search_code") == "search_code"
    assert bare("mcp__my-server_2__tavily-search") == "tavily-search"
    # 工具名里本身有双下划线时，只去掉第一段服务名
    assert bare("mcp__abcdef__a__b") == "a__b"
    assert bare("search_code") == "search_code"
    assert bare("deepdeep_deepseek_search") == "deepdeep_deepseek_search"
    assert bare("mcp__github__") == "mcp__github__"


def test_rules_match_old_and_namespaced_names_alike():
    assert matches("mcp__github__search_code", "search_code")
    assert matches("MCP__GitHub__Search_Code", "search_code")
    # 规则写了 mcp__ 时按完整名字比，可以只针对某一个服务
    assert matches("mcp__arxiv__search_papers", "mcp__arxiv__*")
    assert not matches("mcp__other__search_papers", "mcp__arxiv__*")
    assert not matches("search_papers", "mcp__arxiv__*")


def test_router_classifies_namespaced_mcp_tools_like_before():
    r = ToolRouter("guide_only")
    for old, new in [
        ("search_code", "mcp__github__search_code"),
        ("search_papers", "mcp__arxiv__search_papers"),
        ("exa_get_contents", "mcp__exa__exa_get_contents"),
        ("web_search_exa", "mcp__exa__web_search_exa"),
        ("create_issue", "mcp__github__create_issue"),
    ]:
        assert r.specialty(new) == r.specialty(old), new
        assert r.is_fallback(new) == r.is_fallback(old), new
        assert r.is_fetch_like(new) == r.is_fetch_like(old), new
        assert r.search_category(new) == r.search_category(old), new
    assert r.specialty("mcp__github__search_code") == GITHUB
    # "*github*" 只看去掉前缀后的名字：GitHub MCP 里不是搜索的工具不算
    assert r.search_category("mcp__github__create_issue") is None


def test_guide_lists_namespaced_tools_by_their_real_names():
    names = [
        "deepdeep_deepseek_search",
        "mcp__github__search_code",
        "mcp__github__search_issues",
        "mcp__github__create_issue",
        "mcp__exa__web_search_exa",
    ]
    guide = ToolRouter("guide_only").guide(names)
    assert f"{GITHUB}：mcp__github__search_code、mcp__github__search_issues" in guide
    assert "mcp__exa__web_search_exa" in guide
    assert "create_issue" not in guide


def test_user_rules_written_for_old_names_keep_working():
    r = ToolRouter("guide_only", specialist_rules=["search_papers = 论文"])
    assert r.specialty("mcp__arxiv__search_papers") == "论文"
    pref = parse_order(
        ["general = mcp__exa__*, deepdeep_deepseek_search, !web_search_exa"]
    )
    assert pref.sort(
        "general", ["deepdeep_deepseek_search", "mcp__exa__crawling_exa"]
    ) == [
        "mcp__exa__crawling_exa",
        "deepdeep_deepseek_search",
    ]
    assert pref.is_disabled("general", "mcp__exa__web_search_exa")


def test_caps_count_old_and_new_names_under_one_rule():
    caps = ToolCaps(MonthlyCounter(None))
    caps.rules = [("search_code", 2)]
    caps.record("search_code")  # 升级前记下的
    caps.record("mcp__github__search_code")
    assert caps.used("search_code") == 2
    assert "mcp__github__search_code" in caps.blocked(["mcp__github__search_code"])


def test_catalog_backend_and_billing_lookups_ignore_the_prefix():
    for old, new in [
        ("search_code", "mcp__github__search_code"),
        ("tavily-search", "mcp__tavily__tavily-search"),
        ("web_search_exa", "mcp__exa__web_search_exa"),
    ]:
        assert catalog.entry_for(new) == catalog.entry_for(old), new
        assert match_backend(new) == match_backend(old), new
        assert provider_of(new) == provider_of(old), new
        assert category_of(new) == category_of(old), new
    assert catalog.entry_for("mcp__github__search_code") is not None
