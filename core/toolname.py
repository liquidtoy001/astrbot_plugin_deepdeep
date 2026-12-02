"""按规则匹配工具名。

AstrBot 4.30 起，MCP 工具名带上服务名前缀：``mcp__<服务名>__<工具名>``，
比如 GitHub MCP 的 ``search_code`` 变成 ``mcp__github__search_code``。
DeepDeep 的规则（默认的和用户写的）都是按原来的工具名写的，所以匹配时去掉前缀再比；
规则里写了 ``mcp__`` 的，按完整名字比，方便只针对某一个服务。
这样 ``*github*`` 仍然只命中名字里带 github 的工具，不会把 GitHub MCP 的所有工具都算进来。
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from fnmatch import fnmatchcase

MCP_PREFIX = "mcp__"
# 服务名段只含字母、数字和单个 - 或 _，不会出现连续两个下划线，第一个 "__" 就是分隔
_MCP_NAME = re.compile(r"^mcp__(.+?)__(.+)$", re.IGNORECASE)


def bare(name: str) -> str:
    """去掉 MCP 服务前缀后的工具名；不带前缀的原样返回。"""
    match = _MCP_NAME.match(name)
    return match.group(2) if match else name


def match_key(name: str) -> str:
    """用来比对规则的小写工具名。"""
    return bare(name).lower()


def matches(name: str, pattern: str) -> bool:
    """工具名是否符合规则。规则须是小写。"""
    target = name.lower() if MCP_PREFIX in pattern else match_key(name)
    return fnmatchcase(target, pattern)


def matches_any(name: str, patterns: Iterable[str]) -> bool:
    return any(matches(name, p) for p in patterns)
