"""Skills 渐进式披露注册表：平时仅向 System Prompt 注入一句话索引，命中时按需加载完整 SKILL.md。"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any


@dataclass(frozen=True)
class SkillSpec:
    """单个领域技能包的元信息与完整流程正文。"""

    name: str
    description: str
    path: Path
    body: str


class SkillRegistry:
    """自动扫描 `skills/*/SKILL.md` 并实现按需加载（Progressive Disclosure）的技能管理器。"""

    def __init__(self, skills_dir: Path) -> None:
        """初始化技能注册表并扫描目录中的全部 `SKILL.md` 文件。

        Args:
            skills_dir: 存放技能子目录的根目录路径（通常为项目下 `skills/`）。
        """
        self.skills_dir = skills_dir
        self._skills: dict[str, SkillSpec] = {}
        self.reload()

    def reload(self) -> None:
        """重新扫描磁盘上的全部技能文件，解析 YAML frontmatter 中的 `name` 与 `description`。"""
        self._skills.clear()
        if not self.skills_dir.is_dir():
            return
        for skill_md in sorted(self.skills_dir.glob("*/SKILL.md")):
            raw = skill_md.read_text(encoding="utf-8")
            name = skill_md.parent.name
            description = ""
            body = raw.strip()

            fm_match = re.match(r"^---\s*\n(.*?)\n---\s*\n(.*)$", raw, flags=re.DOTALL)
            if fm_match:
                fm_text, body = fm_match.group(1), fm_match.group(2).strip()
                n_m = re.search(r"^name:\s*(.+)$", fm_text, flags=re.MULTILINE)
                d_m = re.search(r"^description:\s*(.+)$", fm_text, flags=re.MULTILINE)
                if n_m:
                    name = n_m.group(1).strip().strip('"').strip("'")
                if d_m:
                    description = d_m.group(1).strip().strip('"').strip("'")

            self._skills[name] = SkillSpec(
                name=name,
                description=description or f"领域技能：{name}",
                path=skill_md,
                body=body,
            )

    def list_index(self) -> list[dict[str, str]]:
        """返回所有可用技能的精简索引列表（仅含 `name` 与一句话 `description`）。"""
        return [
            {"name": s.name, "description": s.description}
            for s in self._skills.values()
        ]

    def format_compact_index(self) -> str:
        """生成适合固定在静态 System Prompt 中的极简技能目录文本（最大化前缀缓存命中）。"""
        if not self._skills:
            return "（暂无额外领域技能）"
        lines = [f"- `{s.name}`: {s.description}" for s in self._skills.values()]
        return "\n".join(lines)

    def load_skill(self, skill_name: str) -> dict[str, Any]:
        """按名称按需加载某个技能的完整 `SKILL.md` 操作指南正文。

        Args:
            skill_name: 技能名称（如 `quant_audit`、`esports_bot_copy`、`risk_review_guard`）。

        Returns:
            包含 `name`、`description` 与 `instructions` 的字典；未找到时返回错误信息与可用列表。
        """
        spec = self._skills.get((skill_name or "").strip())
        if not spec:
            return {
                "error": f"未找到技能 '{skill_name}'",
                "available_skills": list(self._skills.keys()),
            }
        return {
            "name": spec.name,
            "description": spec.description,
            "instructions": spec.body,
        }
