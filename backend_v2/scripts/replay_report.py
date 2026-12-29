"""生成回放过程记录页、指标表与记忆就绪耗时报告。

由 `replay_eval.py` 调用：`TranscriptWriter` 负责每轮实时落盘 `replay.html`、
`replay_turns.json`、`replay_metrics.csv`、`replay_transcript.md` 与可选的
`compare.html`；`write_readiness_report()` 只读打开 V2 业务库与日志库，
汇总封存交接与四条记忆生产链（daily、event、topic、profile）的耗时和就绪率。
"""

from __future__ import annotations

import csv
import html
import json
import math
import re
import sqlite3
from collections import Counter, defaultdict
from collections.abc import Callable
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from statistics import median


DEFAULT_DATABASE_NAME = "companion.db"
# 记忆正文里指代另一位对话者的第三人称；“其他/其它”不计入。
_THIRD_PERSON_PATTERN = re.compile("(?<!其)他")
_INDEX_LOG_PATTERN = re.compile(r"memory\.stage_committed\s+job_id=(\S+)\s+.*\bstage=index\b")

_MEMORY_JOB_KINDS: dict[str, str] = {
    "create_daily": "daily",
    "extract_events": "event",
    "consolidate_topic": "topic",
    "extract_profile": "profile",
}


@dataclass(frozen=True, slots=True)
class SealResponse:
    """回放日志中记录的一次封存接口 HTTP 响应。"""

    status: int
    elapsed_seconds: float
    finished_at: datetime


class TranscriptWriter:
    """把回放过程写成可读对话页、Markdown 对话稿、JSON 轮次和 CSV 指标表。"""

    DAILY_SECTIONS = (
        ("memorable_moments", "情节"),
        ("profile_facts", "事实"),
        ("intentions", "打算"),
        ("commitments", "承诺"),
        ("reflections", "心声"),
    )
    KIND_LABELS = {
        "event": "独立经历",
        "object": "独立经历",
        "topic": "主题",
        "topic_day": "主题日块",
        "topic_overview": "主题概览",
        "daily": "日记",
        "day_block": "日块",
        "profile": "用户画像",
    }
    PROFILE_CATEGORY_LABELS = {
        "identity_background": "身份背景",
        "interests_tastes": "兴趣品味",
        "communication_style": "沟通风格",
        "personality_values": "性格价值观",
        "habits_routines": "习惯作息",
        "emotions_boundaries": "情绪与边界",
        "long_term_aspirations": "长期愿景",
    }

    def __init__(
        self,
        output: Path,
        *,
        resume: bool = False,
        memories: Callable[[], list[dict]] | None = None,
        compare_with: Path | None = None,
        label: str = "",
    ) -> None:
        """初始化产物目录并打开增量写入的对话稿与 CSV 指标文件。

        Args:
            output: 产物输出目录。
            resume: 是否续跑已有产物。
            memories: 返回当前已发布记忆列表的回调，供 `replay.html` 顶部展开面板使用。
            compare_with: 可选对照组产物目录；提供时每轮同步刷新 `compare.html`。
            label: 本次回放在对比页中的展示名称。
        """
        self._output = output
        self._memories = memories
        self._compare_with = compare_with
        self._label = label
        output.mkdir(parents=True, exist_ok=True)
        self._store_path = output / "replay_turns.json"
        self._turns: list[tuple[int, datetime, str, str, dict | None, str]] = (
            self._load_turns() if resume and self._store_path.exists() else []
        )
        mode = "a" if self._turns else "w"
        self._transcript_file = (output / "replay_transcript.md").open(mode, encoding="utf-8")
        self._metrics_file = (output / "replay_metrics.csv").open(
            mode, encoding="utf-8-sig", newline="",
        )
        self._csv_writer = csv.writer(self._metrics_file)
        if mode == "w":
            self._csv_writer.writerow([
                "seq", "segment", "at", "query", "reply",
                "recall_status", "reason_code", "recall_seconds",
                "selected_memories", "selected_profiles", "selected",
                "mem_chars", "mem_user", "mem_ta", "mem_chief",
                "reply_at", "reply_elapsed_seconds",
            ])
            self._transcript_file.write("# V2 回放对话稿\n\n")
        self._sequence = len(self._turns)
        self._finished = False
        self._write_html()

    def completed(self, segment: int) -> list[tuple[datetime, str]]:
        """返回指定段已落盘的用户发言时间和正文，供续跑校验前缀一致性。

        Args:
            segment: 源表中的段号（`session_id`）。

        Returns:
            按轮次顺序排列的 `(历史时间, 用户正文)` 列表。
        """
        return [
            (moment, query)
            for segment_id, moment, query, *_ in self._turns
            if segment_id == segment
        ]

    def turn(
        self,
        segment: int,
        moment: datetime,
        query: str,
        reply: str,
        audit: dict | None,
        seconds: float,
        memory_text: str = "",
        *,
        reply_at: datetime | None,
    ) -> None:
        """记录单轮回放结果并立即刷盘，确保中途中断不丢失已完成轮次。

        Args:
            segment: 所属源段号。
            moment: 原始用户发言时间（带本机时区）。
            query: 用户发言正文。
            reply: 本次生成的角色回复正文。
            audit: 本轮在线召回审计信息；未开启召回或无记录时为 None。
            seconds: 本轮回复端到端墙钟耗时（秒）。
            memory_text: 本轮真正注入回复提示词的记忆总结正文。
            reply_at: 源表中对应的原回复时间；缺失时为 None。
        """
        self._sequence += 1
        audit_data = audit or {}
        selected_memories = len(audit_data.get("selected_memories") or ())
        selected_profiles = len(audit_data.get("selected_profiles") or ())
        selected_total = (
            int(audit_data["selected_count"])
            if audit_data.get("selected_count") is not None
            else selected_memories + selected_profiles
        )
        self._csv_writer.writerow([
            self._sequence,
            segment,
            moment.isoformat(timespec="seconds"),
            query,
            reply,
            audit_data.get("status", ""),
            audit_data.get("reason_code", ""),
            round(float(audit_data.get("total_seconds") or 0), 2),
            selected_memories,
            selected_profiles,
            selected_total,
            len(memory_text),
            *self._person_counts(memory_text),
            reply_at.isoformat() if reply_at is not None else "",
            round(seconds, 3),
        ])
        self._transcript_file.write(
            f"### {self._sequence} · 段 {segment} · {moment:%m-%d %H:%M}\n\n"
            f"**我**：{query}\n\n**她**：{reply}\n\n"
        )
        self._turns.append((segment, moment, query, reply, audit, memory_text))
        self._write_html()
        # 每轮立刻刷盘，长跑中途被打断也不丢已完成轮次。
        self._transcript_file.flush()
        self._metrics_file.flush()

    @staticmethod
    def _person_counts(text: str) -> tuple[int, int, int]:
        """统计记忆正文中“用户”“他”“主人”的出现次数，辅助排查称谓漂移。

        Args:
            text: 本轮注入回复提示词的记忆总结正文。

        Returns:
            依次对应 `(用户次数, 他次数, 主人次数)` 的三元组。
        """
        if not text:
            return (0, 0, 0)
        return (text.count("用户"), len(_THIRD_PERSON_PATTERN.findall(text)), text.count("主人"))

    def close(self) -> None:
        """标记回放完成，刷新最终 HTML 并关闭输出文件。"""
        self._finished = True
        self._write_html()
        self._transcript_file.close()
        self._metrics_file.close()

    def _write_html(self) -> None:
        """同步更新 `replay.html`、`replay_turns.json` 与可选的 `compare.html`。"""
        (self._output / "replay.html").write_text(self._render_html(), encoding="utf-8")
        temp_path = self._store_path.with_suffix(".tmp")
        temp_path.write_text(
            json.dumps(
                [
                    [segment, moment.isoformat(), query, reply, audit, memory_text]
                    for segment, moment, query, reply, audit, memory_text in self._turns
                ],
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        temp_path.replace(self._store_path)
        self._write_compare()

    def _write_compare(self) -> None:
        """配置了对照组目录时，实时生成左右并排的 `compare.html`。"""
        if self._compare_with is None:
            return
        compare_module = self._load_compare_module()
        current_turns = [
            [segment, moment.isoformat(timespec="seconds"), query, reply, audit, memory_text]
            for segment, moment, query, reply, audit, memory_text in self._turns
        ]
        page_html = compare_module.render(
            compare_module.load_turns(self._compare_with),
            current_turns,
            compare_module.mode_label(self._compare_with),
            self._label or self._output.name,
        )
        (self._output / "compare.html").write_text(page_html, encoding="utf-8")

    @staticmethod
    def _load_compare_module():
        """兼容脚本直跑和包导入两种方式加载 `replay_compare`。"""
        try:
            import replay_compare
            return replay_compare
        except ImportError:
            from scripts import replay_compare
            return replay_compare

    def _load_turns(self) -> list[tuple[int, datetime, str, str, dict | None, str]]:
        """续跑时读回已落盘的轮次列表。"""
        raw_items = json.loads(self._store_path.read_text(encoding="utf-8"))
        return [
            (
                int(item[0]),
                datetime.fromisoformat(item[1]),
                str(item[2]),
                str(item[3]),
                item[4],
                str(item[5]) if len(item) > 5 and item[5] is not None else "",
            )
            for item in raw_items
        ]

    def _render_html(self) -> str:
        """渲染可直接在浏览器打开的回放对话页。"""
        grouped: dict[int, list[tuple[int, datetime, str, str, dict | None, str]]] = {}
        for item in self._turns:
            grouped.setdefault(item[0], []).append(item)

        sections: list[str] = []
        nav_links: list[str] = []
        for segment, items in grouped.items():
            nav_links.append(f'<a href="#s{segment}">段 {segment}</a>')
            body_parts: list[str] = []
            current_day = None
            for _, moment, query, reply, audit, memory_text in items:
                if moment.date() != current_day:
                    current_day = moment.date()
                    body_parts.append(f'<div class="day">{current_day:%Y-%m-%d}</div>')
                body_parts.append(self._render_bubble(moment, query, reply, audit, memory_text))
            sections.append(
                f'<section id="s{segment}"><h2>段 {segment}'
                f'<small>{items[0][1]:%m-%d %H:%M} → {items[-1][1]:%m-%d %H:%M} · '
                f'{len(items)} 轮</small></h2>{"".join(body_parts)}</section>'
            )

        memory_panel = self._render_memories_panel()
        controls_html = "" if self._finished else (
            '<div class="controls"><button id="refresh" type="button">刷新</button>'
            '<label><input id="follow" type="checkbox"> 每 8 秒自动刷新</label></div>'
        )
        progress_text = (
            f"已回放 {len(self._turns)} 轮"
            if self._finished
            else f"已回放 {len(self._turns)} 轮 · 生成中，点「刷新」看最新进度"
        )
        compare_link = (
            '<a class="cmp" href="compare.html">两模式对比 →</a>'
            if self._compare_with is not None
            else ""
        )
        return (
            f'<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">'
            f'<title>V2 回放对话</title><style>{self._style()}</style></head><body>'
            f'<header><h1>V2 回放对话</h1><p class="progress">{progress_text}{compare_link}</p>'
            f'{controls_html}<nav>{"".join(nav_links)}</nav></header>'
            f'<main>{memory_panel}{"".join(sections)}</main>{self._script()}</body></html>'
        )

    def _render_memories_panel(self) -> str:
        """渲染页面顶部的记忆库总览面板，覆盖日记、事件卡、主题与用户画像。"""
        if self._memories is None:
            return ""
        items = self._memories()
        if not items:
            return '<details class="mem"><summary>记忆库：还没有产出</summary></details>'

        counts = Counter(item["kind"] for item in items)
        summary_label = (
            f'记忆库：daily {counts["daily"]} 条 · event {counts["event"]} 条 · '
            f'topic {counts["topic"]} 条 · profile {counts["profile"]} 条'
        )
        blocks: list[str] = []
        for item in items:
            kind = str(item["kind"])
            label = str(item["label"])
            document = item.get("doc") or {}
            title = (
                item.get("title")
                or document.get("title")
                or document.get("name")
                or document.get("topic")
                or label
            )
            extra = f' <span class="sub">{html.escape(str(item["meta"]))}</span>' if item.get("meta") else ""
            blocks.append(
                f'<div class="mem-item"><h3><span class="tag">{html.escape(kind)}</span>'
                f'{html.escape(label)} · {html.escape(str(title))}{extra}</h3>'
                f'{self._render_memory_body(kind, document)}</div>'
            )
        return f'<details class="mem"><summary>{summary_label}</summary>{"".join(blocks)}</details>'

    @classmethod
    def _render_memory_body(cls, kind: str, document: dict) -> str:
        """按记忆类型展开正文要点，避免直接输出原始 JSON。"""
        if kind == "daily":
            parts: list[str] = []
            for key, label in cls.DAILY_SECTIONS:
                entries = document.get(key) or []
                if not entries:
                    continue
                lines = "".join(
                    f'<li>{html.escape(str(entry.get("text") if isinstance(entry, dict) else entry))}</li>'
                    for entry in entries
                )
                parts.append(f'<div class="sec"><span class="lab">{label}</span><ul>{lines}</ul></div>')
            if parts:
                return "".join(parts)

        if kind == "profile":
            statement = str(document.get("statement") or "").strip()
            scenarios = document.get("usage_scenarios") or []
            lines = [f"<li>{html.escape(statement)}</li>"] if statement else []
            if scenarios:
                lines.append(f'<li>适用场景：{html.escape("；".join(str(item) for item in scenarios))}</li>')
            return f'<ul>{"".join(lines)}</ul>'

        if kind == "topic":
            identity = (document.get("identity") or {}).get("description", "")
            current_state = (document.get("current_state") or {}).get("text", "")
            entries = document.get("entries") or []
            segments = document.get("segments") or []
            lines = []
            if identity:
                lines.append(f"<li>定位：{html.escape(str(identity))}</li>")
            if current_state:
                lines.append(f"<li>现状：{html.escape(str(current_state))}</li>")
            lines.append(f"<li>时间线条目：{len(entries)} 条 · 分段：{len(segments)} 段</li>")
            return f'<ul>{"".join(lines)}</ul>'

        if kind == "event":
            lines = []
            for key, label in (("events", "事件"), ("plans", "计划")):
                for entry in document.get(key) or []:
                    if isinstance(entry, dict) and entry.get("statement"):
                        lines.append(f'<li>[{label}] {html.escape(str(entry["statement"]))}</li>')
            if lines:
                return f'<ul>{"".join(lines)}</ul>'

        texts = cls._collect_texts(document)[:6]
        return f'<ul>{"".join(f"<li>{html.escape(text)}</li>" for text in texts)}</ul>'

    @staticmethod
    def _collect_texts(node: object, output: list[str] | None = None) -> list[str]:
        """递归提取嵌套结构中的 `text` 或 `statement` 字段作为兜底展示。"""
        result = [] if output is None else output
        if isinstance(node, dict):
            for key, value in node.items():
                if key in ("text", "statement") and isinstance(value, str):
                    result.append(value)
                else:
                    TranscriptWriter._collect_texts(value, result)
        elif isinstance(node, list):
            for item in node:
                TranscriptWriter._collect_texts(item, result)
        return result

    @classmethod
    def _render_bubble(
        cls,
        moment: datetime,
        query: str,
        reply: str,
        audit: dict | None,
        memory_text: str = "",
    ) -> str:
        """渲染单轮对话气泡、双路召回明细与本轮注入的记忆正文。"""
        recall_summary = ""
        if audit:
            selected_memories = len(audit.get("selected_memories") or ())
            selected_profiles = len(audit.get("selected_profiles") or ())
            selected_total = (
                int(audit["selected_count"])
                if audit.get("selected_count") is not None
                else selected_memories + selected_profiles
            )
            recall_summary = (
                f'<span class="recall">{html.escape(str(audit.get("status", "")))}'
                f' · {html.escape(str(audit.get("reason_code", "")))}'
                f' · {float(audit.get("total_seconds") or 0):.1f}s'
                f' · 记忆 {selected_memories} / 画像 {selected_profiles}（共 {selected_total} 条）</span>'
            )

        memory_panel = ""
        if memory_text.strip():
            users, third_person, chief = cls._person_counts(memory_text)
            memory_panel = (
                f'<details class="mt"><summary>本轮注入的记忆 {len(memory_text)} 字 · '
                f'用户 {users} · 他 {third_person} · 主人 {chief}</summary>'
                f'<pre>{html.escape(memory_text)}</pre></details>'
            )
        return (
            f'<div class="turn"><div class="mine">{html.escape(query)}</div>'
            f'<div class="hers">{html.escape(reply)}{recall_summary}</div>'
            f'{cls._render_recall_panel(audit)}{memory_panel}'
            f'<time>{moment:%H:%M}</time></div>'
        )

    @classmethod
    def _render_recall_panel(cls, audit: dict | None) -> str:
        """展开本轮长期记忆与用户画像双路召回的查询词、终选结果与工具轨迹。"""
        if not audit:
            return ""
        selected_memories = audit.get("selected_memories") or []
        selected_profiles = audit.get("selected_profiles") or []
        memory_steps = audit.get("memory_steps") or []
        profile_steps = audit.get("profile_steps") or []
        query_record = audit.get("query_record")
        branches = audit.get("branches") or {}
        if not (selected_memories or selected_profiles or memory_steps or profile_steps or query_record):
            return ""

        sections: list[str] = []
        if query_record:
            query_text = query_record.get("query") or "（无首屏查询词）"
            query_source = query_record.get("source") or ""
            fallback_reason = query_record.get("fallback_reason") or ""
            meta = " · ".join(part for part in (query_source, fallback_reason) if part)
            sections.append(
                f'<h4>首屏查询</h4><div class="rc-card">{html.escape(str(query_text))}'
                f'{" <span class=rc-id>(" + html.escape(meta) + ")</span>" if meta else ""}</div>'
            )

        # 长期记忆分支终选结果
        sections.append("<h4>长期记忆终选</h4>")
        if selected_memories:
            rows = "".join(
                f'<tr><td>{html.escape(cls.KIND_LABELS.get(str(item.get("kind", "")), str(item.get("kind", ""))))}</td>'
                f'<td>{html.escape(str(item.get("title") or item.get("document_id") or ""))}</td>'
                f'<td>{html.escape(str(item.get("acquire_date") or "—"))}</td>'
                f'<td>{html.escape(str(item.get("reason") or ""))}</td>'
                f'<td>{"否" if item.get("include_daily") is False else "是"}</td></tr>'
                for item in selected_memories
            )
            sections.append(
                '<table><tr><th>类型</th><th>标题/ID</th><th>日期</th><th>选择理由</th><th>附日记</th></tr>'
                f'{rows}</table>'
            )
        else:
            memory_branch = branches.get("memory") or {}
            sections.append(
                f'<div class="rc-empty">未选长期记忆（{html.escape(str(memory_branch.get("reason") or audit.get("reason_code", "")))}）</div>'
            )

        # 用户画像分支终选结果
        sections.append("<h4>用户画像终选</h4>")
        if selected_profiles:
            rows = "".join(
                f'<tr><td>{html.escape(cls.PROFILE_CATEGORY_LABELS.get(str(item.get("category", "")), str(item.get("category", ""))))}</td>'
                f'<td>{html.escape(str(item.get("name") or item.get("fact_id") or ""))}</td>'
                f'<td>{html.escape(str(item.get("reason") or ""))}</td></tr>'
                for item in selected_profiles
            )
            sections.append(
                '<table><tr><th>栏目</th><th>画像名称</th><th>选择理由</th></tr>'
                f'{rows}</table>'
            )
        else:
            profile_branch = branches.get("user_profile") or {}
            sections.append(
                f'<div class="rc-empty">未选用户画像（{html.escape(str(profile_branch.get("reason") or "empty"))}）</div>'
            )

        # 分支降级或未决细节
        notes: list[str] = []
        for branch_name, branch_label in (("memory", "长期记忆"), ("user_profile", "用户画像")):
            branch_info = branches.get(branch_name) or {}
            if branch_info.get("degraded"):
                notes.append(
                    f'<div class="rc-error">[{branch_label}降级] '
                    f'{html.escape(str(branch_info.get("error_type") or ""))}：'
                    f'{html.escape(str(branch_info.get("error_message") or ""))}</div>'
                )
            for unresolved_item in branch_info.get("unresolved") or ():
                notes.append(f'<div class="rc-why">[{branch_label}待核实] {html.escape(str(unresolved_item))}</div>')
            hint = branch_info.get("next_turn_hint")
            if hint:
                notes.append(f'<div class="rc-why">[{branch_label}交接备忘] {html.escape(str(hint))}</div>')
        if notes:
            sections.append("<h4>备注与降级</h4>" + "".join(notes))

        # 工具调用轨迹
        if memory_steps:
            sections.append(cls._render_steps_html("长期记忆工具轨迹", memory_steps))
        if profile_steps:
            sections.append(cls._render_steps_html("用户画像工具轨迹", profile_steps))

        total_steps = len(memory_steps) + len(profile_steps)
        total_selected = len(selected_memories) + len(selected_profiles)
        return (
            f'<details class="rc"><summary>召回明细 · '
            f'{total_selected} 条选中 · {total_steps} 步探索 · '
            f'快照 v{html.escape(str(audit.get("snapshot_version") or 0))}</summary>'
            f'<div class="rc-body">{"".join(sections)}</div></details>'
        )

    @staticmethod
    def _render_steps_html(heading: str, steps: list[dict]) -> str:
        """展开单条召回分支的多步工具调用参数与摘要结果。"""
        parts = [f"<h4>{html.escape(heading)}</h4>"]
        for step in steps:
            step_index = step.get("step_index", "?")
            executions = step.get("tool_executions") or []
            if not executions:
                assistant_text = str(step.get("assistant_text") or "").strip()
                parts.append(
                    f'<div class="rc-empty">第 {step_index} 步无工具调用'
                    f'{"：" + html.escape(assistant_text[:80]) if assistant_text else ""}</div>'
                )
                continue
            for execution in executions:
                tool_name = str(execution.get("tool_name") or "")
                status = str(execution.get("status") or "")
                brief = str(execution.get("result_brief") or "")
                arguments = execution.get("arguments") or {}
                summary_line = f"#{step_index} {tool_name} · {status}"
                if brief:
                    summary_line += f" · {brief[:90]}"
                parts.append(
                    f'<details class="rc-tool"><summary>{html.escape(summary_line)}</summary>'
                    f'<pre>{html.escape(json.dumps(arguments, ensure_ascii=False, indent=2))}</pre>'
                    f'</details>'
                )
        return "".join(parts)

    @staticmethod
    def _script() -> str:
        """保持浏览器滚动位置，支持手动刷新与可选自动跟随。"""
        return (
            '<script>document.addEventListener("DOMContentLoaded",()=>{'
            'const y=localStorage.getItem("replay-scroll");'
            'if(y)window.scrollTo(0,Number(y));'
            'const btn=document.getElementById("refresh");'
            'if(btn)btn.addEventListener("click",()=>location.reload());'
            'const follow=document.getElementById("follow");'
            'if(follow){follow.checked=localStorage.getItem("replay-follow")==="1";'
            'const apply=()=>{localStorage.setItem("replay-follow",follow.checked?"1":"0");'
            'if(window.__replayTimer){clearInterval(window.__replayTimer);window.__replayTimer=null;}'
            'if(follow.checked)window.__replayTimer=setInterval(()=>location.reload(),8000);};'
            'follow.addEventListener("change",apply);apply();}});'
            'window.addEventListener("scroll",()=>'
            'localStorage.setItem("replay-scroll",String(window.scrollY)));</script>'
        )

    @staticmethod
    def _style() -> str:
        """返回回放对话页的内嵌样式表。"""
        return (
            "body{margin:0;background:#faf7f2;color:#33302b;"
            "font:16px/1.75 system-ui,'Segoe UI','Microsoft YaHei',sans-serif}"
            "header{position:sticky;top:0;z-index:2;background:#fffdf9;border-bottom:1px solid #e8e0d4;"
            "padding:12px 24px}"
            "h1{margin:0 0 6px;font-size:17px}"
            ".progress{margin:0 0 8px;font-size:12px;color:#8a7a63}"
            ".controls{display:flex;align-items:center;gap:10px;margin:0 0 8px;font-size:12px;color:#8a7a63}"
            ".controls button{font:12px inherit;padding:3px 10px;border:1px solid #ddd2c2;"
            "border-radius:999px;background:#fffdf9;color:#7a6a55;cursor:pointer}"
            ".controls label{display:flex;align-items:center;gap:4px;cursor:pointer}"
            ".cmp{margin-left:10px;color:#7a6a55}"
            ".mem{background:#fffdf9;border:1px solid #e8e0d4;border-radius:10px;padding:10px 14px;margin-bottom:24px}"
            ".mem summary{cursor:pointer;font-size:13px;color:#7a6a55}"
            ".mem-item{margin:12px 0}"
            ".mem-item h3{margin:0 0 4px;font-size:13px;color:#5f5446}"
            ".mem-item .sub{font-size:11px;color:#a89b87;font-weight:400}"
            ".mem-item ul{margin:0;padding-left:18px;font-size:13px;color:#6f6353}"
            ".tag{display:inline-block;margin-right:6px;padding:0 6px;border-radius:999px;"
            "background:#efe6d8;color:#8a7a63;font-size:11px}"
            ".sec{display:flex;gap:8px;margin:6px 0}"
            ".lab{flex:0 0 32px;color:#a3937a;font-size:12px;padding-top:2px}"
            ".sec ul{margin:0}"
            "nav{display:flex;flex-wrap:wrap;gap:6px;max-height:64px;overflow:auto}"
            "nav a{font-size:12px;padding:2px 8px;border:1px solid #ddd2c2;border-radius:999px;"
            "color:#7a6a55;text-decoration:none}"
            "main{max-width:860px;margin:0 auto;padding:24px 16px 80px}"
            "section{margin-bottom:36px}"
            "h2{font-size:14px;color:#8a7a63;border-left:3px solid #d9c9ae;padding-left:8px}"
            "h2 small{margin-left:8px;color:#b0a390;font-weight:400}"
            ".day{text-align:center;color:#b0a390;font-size:12px;margin:18px 0}"
            ".turn{margin:12px 0;display:flex;flex-direction:column;gap:6px}"
            ".mine{align-self:flex-end;max-width:74%;background:#e8f1e6;padding:9px 13px;"
            "border-radius:14px 14px 4px 14px;white-space:pre-wrap}"
            ".hers{align-self:flex-start;max-width:74%;background:#fff;padding:9px 13px;"
            "border-radius:14px 14px 14px 4px;box-shadow:0 1px 3px rgba(0,0,0,.06);white-space:pre-wrap}"
            ".recall{display:block;margin-top:6px;font-size:11px;color:#a89b87}"
            ".mt{margin:2px 0 0 8px;font-size:11px;color:#a89b87}"
            ".mt summary{cursor:pointer}"
            ".mt pre{margin:6px 0;padding:8px 10px;background:#fffdf9;border:1px solid #e8e0d4;"
            "border-radius:8px;white-space:pre-wrap;font:12px/1.7 inherit;color:#6f6353}"
            ".rc{margin:2px 0 0 8px;font-size:11px;color:#8a7a63}"
            ".rc summary{cursor:pointer;color:#8a7a63}"
            ".rc-body{margin-top:6px;padding:8px 10px;background:#fffdf9;border:1px solid #e8e0d4;"
            "border-radius:8px;max-height:460px;overflow:auto}"
            ".rc h4{margin:10px 0 4px;font-size:11px;color:#a3937a;font-weight:600}"
            ".rc h4:first-child{margin-top:0}"
            ".rc table{border-collapse:collapse;width:100%;font-size:11px}"
            ".rc th,.rc td{padding:3px 5px;border-bottom:1px solid #f0e8db;text-align:left;vertical-align:top}"
            ".rc th{color:#a3937a;font-weight:500}"
            ".rc-card{border:1px solid #eee3d4;border-radius:6px;padding:5px 7px;margin:5px 0;background:#fff}"
            ".rc-id{color:#c0b5a2;font-size:10px;margin-left:4px}"
            ".rc-why{margin-top:4px;color:#8a7a63;font-style:italic}"
            ".rc-empty{color:#b0a390;margin:3px 0}"
            ".rc-tool{margin:3px 0}"
            ".rc-tool pre{margin:3px 0;padding:5px 7px;background:#faf7f2;border-radius:5px;"
            "white-space:pre-wrap;font:10px/1.55 ui-monospace,Consolas,monospace;color:#6f6353}"
            ".rc-error{color:#a65d4e;margin:2px 0}"
            "time{font-size:11px;color:#c0b5a2}"
        )


def _duration_stats(seconds: list[float]) -> dict[str, int | float | None]:
    """计算耗时样本的数量与 P50/P95/最大值分位数。"""
    ordered = sorted(seconds)
    return {
        "n": len(ordered),
        **{
            name: round(ordered[math.ceil(len(ordered) * fraction) - 1], 3) if ordered else None
            for name, fraction in (("p50", 0.5), ("p95", 0.95), ("max", 1.0))
        },
    }


def _read_seals(database: sqlite3.Connection) -> dict[str, tuple[datetime, object, datetime | None]]:
    """读取已封存窗口的墙钟交接完成时间、历史段间隔与后继首轮登记时间。

    Args:
        database: 只读打开的 V2 业务库连接。

    Returns:
        按 `window_id` 索引的 `(墙钟封存完成时间, 历史间隔 timedelta | None, 后继首轮墙钟时间 | None)`。
    """
    rows = database.execute("""
        SELECT w.window_id,
               coalesce(
                   (SELECT max(sr.finished_at) FROM seal_requests sr
                    WHERE sr.window_id = w.window_id AND sr.state = 'done'),
                   (SELECT max(cj.finished_at) FROM context_jobs cj
                    WHERE cj.window_id = w.window_id AND cj.state = 'done'),
                   (SELECT min(wse.created_at) FROM window_sealed_events wse
                    WHERE wse.window_id = w.window_id)
               ) AS wall_sealed_at,
               (SELECT max(m.created_at) FROM messages m
                JOIN turns t0 ON t0.turn_id = m.turn_id
                WHERE t0.window_id = w.window_id) AS original_end_at,
               (SELECT min(m.created_at) FROM messages m
                WHERE m.turn_id = next_turn.turn_id AND m.role = 'user') AS original_next_at,
               (SELECT min(rj.created_at) FROM reply_jobs rj
                WHERE rj.turn_id = next_turn.turn_id) AS replay_next_at
        FROM windows w
        LEFT JOIN windows successor ON successor.predecessor_window_id = w.window_id
        LEFT JOIN turns next_turn ON next_turn.window_id = successor.window_id AND next_turn.turn_seq = 1
        WHERE w.status = 'sealed'
    """)
    seals: dict[str, tuple[datetime, object, datetime | None]] = {}
    for window_id, wall_sealed_raw, original_end_raw, original_next_raw, replay_next_raw in rows:
        if not wall_sealed_raw:
            continue
        wall_sealed_at = datetime.fromisoformat(wall_sealed_raw)
        original_gap = None
        if original_end_raw and original_next_raw:
            original_gap = datetime.fromisoformat(original_next_raw) - datetime.fromisoformat(original_end_raw)
        replay_next_at = datetime.fromisoformat(replay_next_raw) if replay_next_raw else None
        seals[window_id] = (wall_sealed_at, original_gap, replay_next_at)
    return seals


def _read_index_times(log_connection: sqlite3.Connection) -> dict[str, datetime]:
    """从 V2 日志库解析每个记忆任务完成 `index` 阶段的真实时间。

    Args:
        log_connection: 只读打开的 `logs.sqlite3` 连接。

    Returns:
        按 `job_id` 索引的索引完成时间。
    """
    rows = log_connection.execute("""
        SELECT timestamp, message FROM logs
        WHERE message LIKE 'memory.stage_committed %'
          AND message LIKE '%stage=index%'
        ORDER BY timestamp
    """)
    index_times: dict[str, datetime] = {}
    for timestamp_raw, message in rows:
        match = _INDEX_LOG_PATTERN.search(message or "")
        if match:
            index_times[match.group(1)] = datetime.fromisoformat(timestamp_raw)
    return index_times


def _read_seal_responses(log_connection: sqlite3.Connection) -> list[SealResponse]:
    """从 V2 日志库读取手动封存 POST 接口的状态码与响应耗时。

    Args:
        log_connection: 只读打开的 `logs.sqlite3` 连接。

    Returns:
        封存提交请求响应列表（不含 GET 状态轮询）。
    """
    rows = log_connection.execute("""
        SELECT status_code, duration_ms, timestamp FROM logs
        WHERE method = 'POST'
          AND route = '/api/v1/conversations/{conversation_id}/seal'
          AND status_code IS NOT NULL AND duration_ms IS NOT NULL
        ORDER BY timestamp
    """)
    return [
        SealResponse(int(status_code), float(duration_ms) / 1000.0, datetime.fromisoformat(timestamp_raw))
        for status_code, duration_ms, timestamp_raw in rows
    ]


def _deadline_state(
    sealed_at: datetime,
    ready_at: datetime | None,
    deadline: datetime | None,
    observed_until: datetime | None,
) -> str:
    """判断任务在指定截止时点是否已正式就绪，观察窗口不足时返回 `unknown`。"""
    if deadline is None or deadline < sealed_at:
        return "unknown"
    if ready_at is not None:
        return "ready" if ready_at <= deadline else "not_ready"
    return "not_ready" if observed_until is not None and deadline <= observed_until else "unknown"


def _summarize_handoffs(
    database: sqlite3.Connection,
    seals: dict[str, tuple[datetime, object, datetime | None]],
    seal_responses: list[SealResponse],
) -> dict:
    """统计 V2 摘要任务与手动封存接口的耗时及状态分布。"""
    jobs: list[dict] = []
    for job_id, window_id, state, created_raw, finished_raw in database.execute("""
        SELECT job_id, window_id, state, created_at, finished_at
        FROM context_jobs
        ORDER BY created_at, job_id
    """):
        created_at = datetime.fromisoformat(created_raw)
        switched_at = seals[window_id][0] if window_id in seals and state == "done" else None
        if switched_at is None and finished_raw and state == "done":
            switched_at = datetime.fromisoformat(finished_raw)
        elapsed = (
            round((switched_at - created_at).total_seconds(), 3)
            if switched_at is not None and switched_at >= created_at
            else None
        )
        jobs.append({
            "job_id": job_id,
            "window_id": window_id,
            "state": state,
            "registered_at": created_at.isoformat(),
            "successor_ready_at": switched_at.isoformat() if switched_at is not None else None,
            "registered_to_successor_seconds": elapsed,
        })

    seal_states = dict(Counter(
        state for (state,) in database.execute("SELECT state FROM seal_requests")
    ))
    return {
        "registered_to_successor_seconds": _duration_stats([
            job["registered_to_successor_seconds"]
            for job in jobs
            if job["registered_to_successor_seconds"] is not None
        ]),
        "seal_http_200_seconds": _duration_stats([
            hit.elapsed_seconds for hit in seal_responses if hit.status == 200
        ]),
        "seal_http_202_seconds": _duration_stats([
            hit.elapsed_seconds for hit in seal_responses if hit.status == 202
        ]),
        "seal_http_response_counts": dict(Counter(str(hit.status) for hit in seal_responses)),
        "seal_request_state_counts": seal_states,
        "job_state_counts": dict(Counter(job["state"] for job in jobs)),
        "jobs": jobs,
    }


def _summarize_kind(jobs: list[dict]) -> dict:
    """按记忆生产链汇总产出状态、耗时分位数及按窗口统计的下一轮就绪率。"""
    summary: dict = {"jobs": dict(Counter(job["outcome"] for job in jobs))}
    for field_name in ("seal_to_index_seconds", "seal_to_ready_seconds"):
        summary[field_name] = _duration_stats([
            job[field_name] for job in jobs if job[field_name] is not None
        ])
    for field_name in ("at_original_gap", "at_replay_next_turn"):
        window_states: dict[str, set[str]] = {}
        for job in jobs:
            if job[field_name] != "not_applicable":
                window_states.setdefault(job["window_id"], set()).add(job[field_name])
        counts = Counter()
        for states in window_states.values():
            if "not_ready" in states:
                state = "not_ready"
            elif "unknown" in states:
                state = "unknown"
            else:
                state = "ready"
            counts[state] += 1
        measured = counts["ready"] + counts["not_ready"]
        summary[field_name] = {
            "ready": counts["ready"],
            "not_ready": counts["not_ready"],
            "unknown": counts["unknown"],
            "not_ready_rate": counts["not_ready"] / measured if measured else None,
        }
    return summary


def _summarize_window_token_cohorts(
    database: sqlite3.Connection,
    seals: dict[str, tuple[datetime, object, datetime | None]],
    jobs_by_kind: dict[str, list[dict]],
) -> dict:
    """按已封存窗口的对话 token 量分组，统计封存后长期记忆就绪耗时区间。"""
    memory_jobs_by_window: dict[str, list[dict]] = defaultdict(list)
    for tasks in jobs_by_kind.values():
        for task in tasks:
            if task["outcome"] not in ("no_output", "obsolete", "cancelled"):
                memory_jobs_by_window[task["window_id"]].append(task)

    samples: list[dict] = []
    for window_id, window_seq, raw_tokens in database.execute("""
        SELECT w.window_id, w.window_seq,
               coalesce((SELECT sum(t.turn_token_count) FROM turns t
                         WHERE t.window_id = w.window_id AND t.turn_state = 'complete'), 0)
        FROM windows w
        WHERE w.status = 'sealed'
        ORDER BY w.conversation_id, w.window_seq
    """):
        if window_id not in seals:
            continue
        sealed_at = seals[window_id][0]
        tasks = memory_jobs_by_window[window_id]
        memory_ready_at = None
        if tasks and all(task["ready_at"] for task in tasks):
            memory_ready_at = max(datetime.fromisoformat(task["ready_at"]) for task in tasks)
        samples.append({
            "window_id": window_id,
            "window_seq": window_seq,
            "raw_tokens": int(raw_tokens),
            "window_to_memory_seconds": (
                round((memory_ready_at - sealed_at).total_seconds(), 3)
                if memory_ready_at is not None and memory_ready_at >= sealed_at
                else None
            ),
        })

    groups: list[dict] = []
    for lower, upper in ((0, 1000), (1000, 2000), (2000, None)):
        members = [
            sample for sample in samples
            if sample["raw_tokens"] >= lower and (upper is None or sample["raw_tokens"] < upper)
        ]
        values = [
            sample["window_to_memory_seconds"]
            for sample in members
            if sample["window_to_memory_seconds"] is not None
        ]
        groups.append({
            "raw_tokens_min": lower,
            "raw_tokens_max_exclusive": upper,
            "windows": len(members),
            "window_to_memory_seconds": {
                "n": len(values),
                "min": min(values) if values else None,
                "median": round(median(values), 3) if values else None,
                "max": max(values) if values else None,
            },
        })
    return {"measured_windows": len(samples), "groups": groups, "samples": samples}


def build_readiness_report(
    database: sqlite3.Connection,
    index_times: dict[str, datetime],
    seal_responses: list[SealResponse],
) -> dict:
    """关联已封存窗口与四条记忆生产链，使用墙钟任务时间计算就绪耗时。

    Args:
        database: 已开启只读事务的 V2 业务库连接。
        index_times: 日志库解析出的各任务索引完成时间。
        seal_responses: 日志库解析出的封存 HTTP 响应列表。

    Returns:
        可直接写入 `replay_memory_readiness.json` 的报告字典。
    """
    seals = _read_seals(database)
    observed_raw, = database.execute("""
        SELECT max(ts) FROM (
            SELECT max(updated_at) AS ts FROM memory_jobs
            UNION ALL SELECT max(updated_at) FROM reply_jobs
            UNION ALL SELECT max(updated_at) FROM context_jobs
        )
    """).fetchone()
    observed_until = datetime.fromisoformat(observed_raw) if observed_raw else None

    published_job_ids = {
        job_id
        for (job_id,) in database.execute(
            "SELECT DISTINCT job_id FROM memory_document_versions WHERE job_id IS NOT NULL"
        )
    }

    jobs_by_kind: dict[str, list[dict]] = {kind: [] for kind in _MEMORY_JOB_KINDS.values()}
    unlinked_jobs = 0
    placeholders = ", ".join("?" for _ in _MEMORY_JOB_KINDS)
    for job_id, job_type, window_id, state, finished_raw in database.execute(
        f"""
        SELECT job_id, job_type, window_id, state, finished_at
        FROM memory_jobs
        WHERE job_type IN ({placeholders})
        ORDER BY created_at, job_id
        """,
        tuple(_MEMORY_JOB_KINDS),
    ):
        if window_id not in seals:
            unlinked_jobs += 1
            continue
        sealed_at, original_gap, replay_next_at = seals[window_id]
        original_deadline = sealed_at + original_gap if original_gap is not None else None
        kind = _MEMORY_JOB_KINDS[job_type]
        if state == "done":
            outcome = "published" if job_id in published_job_ids else "no_output"
        elif state in ("failed", "obsolete", "cancelled"):
            outcome = state
        else:
            outcome = "pending"

        ready_at = datetime.fromisoformat(finished_raw) if outcome == "published" and finished_raw else None
        if ready_at is not None and ready_at < sealed_at:
            ready_at = sealed_at
        indexed_at = index_times.get(job_id) if outcome == "published" else None
        if indexed_at is not None and (
            indexed_at < sealed_at or (ready_at is not None and indexed_at > ready_at)
        ):
            indexed_at = None

        applicable = outcome not in ("no_output", "obsolete", "cancelled")
        jobs_by_kind[kind].append({
            "job_id": job_id,
            "window_id": window_id,
            "outcome": outcome,
            "sealed_at": sealed_at.isoformat(),
            "indexed_at": indexed_at.isoformat() if indexed_at is not None else None,
            "ready_at": ready_at.isoformat() if ready_at is not None else None,
            "original_gap_seconds": original_gap.total_seconds() if original_gap is not None else None,
            "replay_next_turn_at": replay_next_at.isoformat() if replay_next_at is not None else None,
            "seal_to_index_seconds": (
                round((indexed_at - sealed_at).total_seconds(), 3) if indexed_at is not None else None
            ),
            "seal_to_ready_seconds": (
                round((ready_at - sealed_at).total_seconds(), 3) if ready_at is not None else None
            ),
            "at_original_gap": (
                _deadline_state(sealed_at, ready_at, original_deadline, observed_until)
                if applicable else "not_applicable"
            ),
            "at_replay_next_turn": (
                _deadline_state(sealed_at, ready_at, replay_next_at, observed_until)
                if applicable else "not_applicable"
            ),
        })

    sealed_total, = database.execute(
        "SELECT count(*) FROM windows WHERE status = 'sealed'"
    ).fetchone()
    handoff = _summarize_handoffs(database, seals, seal_responses)
    return {
        "sealed_windows": sealed_total,
        "sealed_windows_timed": len(seals),
        "unlinked_jobs": unlinked_jobs,
        "index_logs_used": bool(index_times),
        "observed_until": observed_until.isoformat() if observed_until is not None else None,
        "handoff": handoff,
        "window_token_cohorts": _summarize_window_token_cohorts(database, seals, jobs_by_kind),
        "by_kind": {kind: _summarize_kind(rows) for kind, rows in jobs_by_kind.items()},
        "jobs_by_kind": jobs_by_kind,
    }


def write_readiness_report(
    data_root: Path,
    output: Path,
    *,
    db_name: str = DEFAULT_DATABASE_NAME,
) -> Path:
    """只读打开回放业务库与日志库，输出 `replay_memory_readiness.json`。

    Args:
        data_root: 独立回放数据目录。
        output: 产物输出目录。
        db_name: SQLite 业务库文件名，默认 `companion.db`。

    Returns:
        生成的报告文件路径。
    """
    log_path = (data_root / "logs.sqlite3").resolve()
    index_times: dict[str, datetime] = {}
    seal_responses: list[SealResponse] = []
    if log_path.is_file():
        with closing(sqlite3.connect(log_path.as_uri() + "?mode=ro", uri=True)) as log_connection:
            index_times = _read_index_times(log_connection)
            seal_responses = _read_seal_responses(log_connection)

    database_path = (data_root / db_name).resolve()
    with closing(sqlite3.connect(database_path.as_uri() + "?mode=ro", uri=True)) as database:
        database.execute("BEGIN")
        report = build_readiness_report(database, index_times, seal_responses)

    output.mkdir(parents=True, exist_ok=True)
    destination = output / "replay_memory_readiness.json"
    destination.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return destination
