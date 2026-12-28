"""Skill 注册表：把「分析方法论」写成带触发条件的 Markdown 文件，按问题路由并按需载入。

设计对齐 EchoFrame 的 Skill 治理思路，但刻意保持轻量：
- 每个 Skill 一个 Markdown 文件，文件头是 front matter（name / title / description / triggers / tools）；
- 正文就是注入给模型的方法论文本（何时必须调用哪些工具、按什么口径计算、怎么表述结论）；
- 路由只用规则打分（零 Token、可解释、可单测），命中的 Skill 原文会作为 Trace 节点被记录，
  模型最终用到的提示词可完整回放；
- tools 字段声明该 Skill 允许使用的工具白名单，越权调用会被 Agent 拒绝并记入 Trace。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path

SKILLS_DIR = Path(__file__).resolve().parent

# 路由得分阈值：至少命中一个触发词/正则，且得分达到该值才会载入 Skill
ROUTE_THRESHOLD = 2


@dataclass(frozen=True)
class Skill:
    name: str
    title: str
    description: str
    triggers: tuple[str, ...]
    tools: tuple[str, ...]
    version: str
    body: str
    path: str
    # 路由用的编译结果（不进 Trace）
    _patterns: tuple[re.Pattern, ...] = field(default=(), repr=False, compare=False)

    def meta(self) -> dict:
        return {
            "name": self.name,
            "title": self.title,
            "description": self.description,
            "triggers": list(self.triggers),
            "tools": list(self.tools),
            "version": self.version,
        }


def _parse_front_matter(text: str) -> tuple[dict, str]:
    """极简 YAML 子集：key: value / key: [a, b, c]。不引入第三方依赖。"""
    if not text.startswith("---"):
        return {}, text
    parts = text.split("---", 2)
    if len(parts) < 3:
        return {}, text
    raw, body = parts[1], parts[2].lstrip("\n")
    meta: dict = {}
    for line in raw.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or ":" not in line:
            continue
        key, _, value = line.partition(":")
        value = value.strip()
        if value.startswith("[") and value.endswith("]"):
            meta[key.strip()] = [x.strip().strip('"').strip("'") for x in value[1:-1].split(",") if x.strip()]
        else:
            meta[key.strip()] = value.strip('"').strip("'")
    return meta, body.strip()


def _compile_trigger(t: str) -> re.Pattern:
    # 以 re: 开头的触发词按正则处理，其余按字面子串（忽略大小写）。
    # 纯 ASCII 的短词（如 vs）加词边界，避免在英文单词内部误命中；中文没有词边界，保持子串匹配。
    if t.startswith("re:"):
        return re.compile(t[3:], re.IGNORECASE)
    if re.fullmatch(r"[A-Za-z0-9]+", t):
        return re.compile(rf"(?<![A-Za-z0-9]){re.escape(t)}(?![A-Za-z0-9])", re.IGNORECASE)
    return re.compile(re.escape(t), re.IGNORECASE)


@lru_cache(maxsize=1)
def load_skills() -> tuple[Skill, ...]:
    skills: list[Skill] = []
    for path in sorted(SKILLS_DIR.glob("*.md")):
        meta, body = _parse_front_matter(path.read_text(encoding="utf-8"))
        if not meta.get("name"):
            continue
        triggers = tuple(meta.get("triggers") or [])
        tools = tuple(meta.get("tools") or [])
        skills.append(
            Skill(
                name=meta["name"],
                title=meta.get("title", meta["name"]),
                description=meta.get("description", ""),
                triggers=triggers,
                tools=tools,
                version=str(meta.get("version", "1")),
                body=body,
                path=str(path),
                _patterns=tuple(_compile_trigger(t) for t in triggers),
            )
        )
    return tuple(skills)


def skill_names() -> list[str]:
    return [s.name for s in load_skills()]


def get_skill(name: str) -> Skill | None:
    for s in load_skills():
        if s.name == name:
            return s
    return None


def score_skill(skill: Skill, question: str) -> tuple[int, list[str]]:
    """返回 (得分, 命中项)。中文触发词按子串计 2 分，正则命中计 2 分。"""
    score = 0
    hits: list[str] = []
    for raw, pattern in zip(skill.triggers, skill._patterns):
        if pattern.search(question):
            score += 2
            hits.append(raw)
    return score, hits


def route_skills(question: str) -> list[dict]:
    """按问题路由 Skill，返回按得分降序的候选列表（含未达阈值的，便于 Trace 记录「为什么没选」）。"""
    out: list[dict] = []
    for skill in load_skills():
        score, hits = score_skill(skill, question)
        out.append({"name": skill.name, "title": skill.title, "score": score, "hits": hits, "selected": score >= ROUTE_THRESHOLD})
    out.sort(key=lambda x: (-x["score"], x["name"]))
    return out


def select_skills(question: str, limit: int = 2) -> list[Skill]:
    picked = [x for x in route_skills(question) if x["selected"]][:limit]
    by_name = {s.name: s for s in load_skills()}
    return [by_name[x["name"]] for x in picked]


def catalog() -> list[dict]:
    return [s.meta() for s in load_skills()]
