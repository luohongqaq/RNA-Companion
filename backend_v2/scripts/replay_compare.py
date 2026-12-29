"""把两次回放的同一份对话并排摊开，便于对照回复与召回差异。

本脚本既可作为命令行工具单独运行，也会被 `replay_eval.py` 的 `--compare-with`
复用，在回放过程中随每轮更新 `compare.html`。兼容旧版后端与新版 V2 的
`replay_turns.json` 六列格式，一侧尚未跑到时显示“等待中”。
"""

from __future__ import annotations

import argparse
import html
import json
import statistics
from datetime import datetime
from itertools import zip_longest
from pathlib import Path


def load_turns(directory: Path) -> list[list]:
    """读取一个产物目录里的轮次清单，文件尚未生成时返回空列表。

    Args:
        directory: 回放产物目录路径。

    Returns:
        按轮次顺序排列的原始 JSON 列表。
    """
    store_path = Path(directory) / "replay_turns.json"
    if not store_path.is_file():
        return []
    return json.loads(store_path.read_text(encoding="utf-8"))


def mode_label(directory: Path) -> str:
    """优先从回放清单读取展示名称，缺省时退回目录名。

    Args:
        directory: 回放产物目录路径。

    Returns:
        用于对比页表头与卡片标签的名称。
    """
    marker_path = Path(directory) / "replay-run.json"
    if marker_path.is_file():
        try:
            manifest = json.loads(marker_path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            manifest = {}
        label = manifest.get("label") or manifest.get("topic_recall_mode")
        if label:
            return str(label)
    return Path(directory).name


def _selected_count(audit: dict) -> int:
    """统计本轮召回最终选中的材料总数，兼容 V1 与 V2 审计结构。

    Args:
        audit: 单轮召回审计字典。

    Returns:
        选中的记忆与画像条目总数。
    """
    if "selected_count" in audit and audit["selected_count"] is not None:
        return int(audit["selected_count"])
    if "selected_memories" in audit or "selected_profiles" in audit:
        memories = audit.get("selected_memories") or ()
        profiles = audit.get("selected_profiles") or ()
        return len(memories) + len(profiles)
    return len(audit.get("source_refs") or ())


def turn_parts(item: list | None) -> dict | None:
    """把单条轮次记录展开为页面渲染所需字段，兼容缺少记忆正文的旧产物。

    Args:
        item: `replay_turns.json` 中的单轮六列数组；缺失侧为 None。

    Returns:
        包含段号、时间、问答、召回状态与记忆正文的字典；空输入返回 None。
    """
    if not item:
        return None
    audit = item[4] or {}
    return {
        "segment": item[0],
        "moment": datetime.fromisoformat(item[1]),
        "query": item[2],
        "reply": item[3],
        "status": str(audit.get("status", "")),
        "reason": str(audit.get("reason_code", "")),
        "seconds": float(audit.get("total_seconds") or 0),
        "selected": _selected_count(audit),
        "memory": item[5] if len(item) > 5 else "",
    }


def summarize_turns(items: list[list]) -> dict[str, int | float]:
    """汇总一侧回放的顶部统计指标。

    Args:
        items: 单侧全部轮次列表。

    Returns:
        包含总轮数、有记忆轮数、空记忆轮数、召回耗时中位数和注入记忆总字数的字典。
    """
    audits = [item[4] or {} for item in items]
    ready_count = sum(1 for audit in audits if audit.get("status") == "ready")
    empty_count = sum(1 for audit in audits if audit.get("status") == "empty")
    ready_seconds = [
        float(audit.get("total_seconds") or 0)
        for audit in audits
        if audit.get("status") == "ready"
    ]
    memory_chars = sum(len(item[5]) for item in items if len(item) > 5 and item[5])
    return {
        "turns": len(items),
        "ready": ready_count,
        "empty": empty_count,
        "median_seconds": statistics.median(ready_seconds) if ready_seconds else 0.0,
        "memory_chars": memory_chars,
    }


def recall_line(part: dict) -> str:
    """将召回状态、结束原因、耗时与选中条数整理为单行摘要。

    Args:
        part: `turn_parts()` 返回的轮次字典。

    Returns:
        用中点分隔的召回状态摘要文本。
    """
    pieces = [
        part["status"],
        part["reason"],
        f"{part['seconds']:.1f}s",
        f"{part['selected']} 条",
    ]
    if part["memory"]:
        pieces.append(f"记忆 {len(part['memory'])} 字")
    return " · ".join(piece for piece in pieces if piece)


def _render_card(part: dict | None, label: str) -> str:
    """生成单侧回放回复的 HTML 卡片。

    Args:
        part: 单侧轮次字典，尚未跑到时为 None。
        label: 该侧回放的展示名称。

    Returns:
        卡片 HTML 字符串。
    """
    if part is None:
        return (
            f'<div class="card empty"><span class="who">{html.escape(label)}</span>'
            f'<span class="waiting">等待中…</span></div>'
        )
    memory_block = ""
    if part["memory"].strip():
        memory_block = (
            f'<details class="mt"><summary>本轮注入的记忆 {len(part["memory"])} 字</summary>'
            f'<pre>{html.escape(part["memory"])}</pre></details>'
        )
    return (
        f'<div class="card"><span class="who">{html.escape(label)}</span>'
        f'<div class="reply">{html.escape(part["reply"])}</div>'
        f'<div class="recall">{html.escape(recall_line(part))}</div>{memory_block}</div>'
    )


def _render_stats(label: str, items: list[list], side: str) -> str:
    """生成一侧回放的顶部汇总指标区块。

    Args:
        label: 该侧回放的展示名称。
        items: 该侧全部轮次列表。
        side: 样式区分标识（`a` 或 `b`）。

    Returns:
        统计区块 HTML 字符串。
    """
    summary = summarize_turns(items)
    return (
        f'<div class="stat {side}"><span class="who">{html.escape(label)}</span>'
        f'<b>{summary["turns"]}</b> 轮 · 有记忆 {summary["ready"]} · 空 {summary["empty"]}'
        f' · 召回中位 {summary["median_seconds"]:.1f}s · 记忆共 {summary["memory_chars"]} 字</div>'
    )


def render(left: list[list], right: list[list], label_left: str, label_right: str) -> str:
    """按轮次顺序并排渲染两次回放的完整对比 HTML 页面。

    Args:
        left: 左侧（对照组）轮次列表。
        right: 右侧（实验组）轮次列表。
        label_left: 左侧展示名称。
        label_right: 右侧展示名称。

    Returns:
        完整的静态对比 HTML 文本。
    """
    rows: list[str] = []
    nav_links: list[str] = []
    current_segment = None
    current_day = None
    for left_item, right_item in zip_longest(left, right):
        left_part, right_part = turn_parts(left_item), turn_parts(right_item)
        anchor = left_part or right_part
        if anchor is None:
            continue
        if anchor["segment"] != current_segment:
            if current_segment is not None:
                rows.append("</section>")
            current_segment = anchor["segment"]
            nav_links.append(f'<a href="#s{current_segment}">段 {html.escape(str(current_segment))}</a>')
            rows.append(f'<section id="s{current_segment}"><h2>段 {html.escape(str(current_segment))}</h2>')
        if anchor["moment"].date() != current_day:
            current_day = anchor["moment"].date()
            rows.append(f'<div class="day">{current_day:%Y-%m-%d}</div>')
        same_status = (
            left_part is not None
            and right_part is not None
            and left_part["status"] == right_part["status"]
        )
        diff_marker = (
            ""
            if same_status or left_part is None or right_part is None
            else '<span class="diff">召回结果不同</span>'
        )
        rows.append(
            f'<div class="turn">'
            f'<div class="mine">{html.escape(anchor["query"])}'
            f'<time>{anchor["moment"]:%H:%M}</time></div>{diff_marker}'
            f'<div class="pair">{_render_card(left_part, label_left)}'
            f'{_render_card(right_part, label_right)}</div>'
            f'</div>'
        )
    if rows:
        rows.append("</section>")

    generated_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    left_stats = _render_stats(label_left, left, "a")
    right_stats = _render_stats(label_right, right, "b")
    body_html = "".join(rows) or '<p class="meta">两边都还没有轮次。</p>'
    return f"""<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
<title>回放对比 · {html.escape(label_left)} / {html.escape(label_right)}</title>
<style>{STYLE}</style></head><body>
<header><h1>回放对比 <span class="chip a">{html.escape(label_left)}</span>
<span class="chip b">{html.escape(label_right)}</span></h1>
<p class="meta">生成于 {generated_at}</p>
<div class="controls"><button id="refresh" type="button">刷新</button>
<label><input id="follow" type="checkbox"> 每 8 秒自动刷新</label></div>
<div class="stats">{left_stats}{right_stats}</div>
<nav>{"".join(nav_links)}</nav></header>
<main>{body_html}</main>
<script>document.addEventListener("DOMContentLoaded",()=>{{
 const btn=document.getElementById("refresh");
 if(btn)btn.addEventListener("click",()=>location.reload());
 const follow=document.getElementById("follow");
 if(follow){{follow.checked=localStorage.getItem("replay-follow")==="1";
  const apply=()=>{{localStorage.setItem("replay-follow",follow.checked?"1":"0");
   if(window.__replayTimer){{clearInterval(window.__replayTimer);window.__replayTimer=null;}}
   if(follow.checked)window.__replayTimer=setInterval(()=>location.reload(),8000);}};
  follow.addEventListener("change",apply);apply();}}}});</script>
</body></html>"""


def write_page(
    directory: Path,
    left: list[list],
    right: list[list],
    label_left: str,
    label_right: str,
) -> Path:
    """将对比页面写入目标产物目录中的 `compare.html`。

    Args:
        directory: 输出目录。
        left: 左侧轮次列表。
        right: 右侧轮次列表。
        label_left: 左侧名称。
        label_right: 右侧名称。

    Returns:
        生成的 `compare.html` 路径。
    """
    target_path = Path(directory) / "compare.html"
    target_path.parent.mkdir(parents=True, exist_ok=True)
    target_path.write_text(render(left, right, label_left, label_right), encoding="utf-8")
    return target_path


STYLE = (
    "body{margin:0;background:#faf7f2;color:#33302b;font:15px/1.7 system-ui,'Segoe UI','Microsoft YaHei',sans-serif}"
    "header{position:sticky;top:0;z-index:2;background:#fffdf9;border-bottom:1px solid #e8e0d4;padding:10px 20px}"
    "h1{margin:0 0 4px;font-size:16px;display:flex;align-items:center;gap:8px;flex-wrap:wrap}"
    ".chip{display:inline-block;padding:1px 9px;border-radius:999px;font-size:12px;font-weight:400}"
    ".chip.a{background:#e4eef6;color:#3d6480}"
    ".chip.b{background:#f4e9d8;color:#8a6a3d}"
    ".meta{margin:0 0 6px;font-size:12px;color:#8a7a63}"
    ".controls{display:flex;align-items:center;gap:10px;font-size:12px;color:#8a7a63}"
    ".controls button{font:12px inherit;padding:3px 10px;border:1px solid #ddd2c2;border-radius:999px;"
    "background:#fffdf9;color:#7a6a55;cursor:pointer}"
    ".controls label{display:flex;align-items:center;gap:4px;cursor:pointer}"
    ".stats{display:grid;grid-template-columns:1fr 1fr;gap:8px;margin:8px 0 6px}"
    ".stat{font-size:12px;color:#6f6353;background:#fffdf9;border:1px solid #e8e0d4;"
    "border-radius:8px;padding:5px 10px}"
    ".stat.a{border-left:3px solid #7fa8c4}"
    ".stat.b{border-left:3px solid #c9a86a}"
    ".who{display:block;font-size:11px;color:#a89b87;margin-bottom:2px}"
    "nav{display:flex;flex-wrap:wrap;gap:6px;max-height:58px;overflow:auto}"
    "nav a{font-size:12px;padding:2px 8px;border:1px solid #ddd2c2;border-radius:999px;"
    "color:#7a6a55;text-decoration:none}"
    "main{max-width:1180px;margin:0 auto;padding:18px 14px 80px}"
    "section{margin-bottom:28px}"
    "h2{font-size:13px;color:#8a7a63;border-left:3px solid #d9c9ae;padding-left:8px;margin:18px 0 8px}"
    ".day{text-align:center;color:#b0a390;font-size:12px;margin:14px 0}"
    ".turn{margin:14px 0}"
    ".mine{max-width:72%;background:#e8f1e6;padding:8px 12px;border-radius:14px 14px 4px 14px;"
    "white-space:pre-wrap;margin-left:auto;margin-bottom:6px}"
    ".mine time{margin-left:8px;font-size:11px;color:#94a58f}"
    ".diff{display:block;text-align:right;font-size:11px;color:#b0895a;margin-bottom:4px}"
    ".pair{display:grid;grid-template-columns:1fr 1fr;gap:10px}"
    ".card{background:#fff;border-radius:12px;padding:9px 12px;box-shadow:0 1px 3px rgba(0,0,0,.06);"
    "white-space:pre-wrap;font-size:14px;min-height:44px}"
    ".card.empty{color:#b0a390;font-style:italic;box-shadow:none;border:1px dashed #e0d5c6}"
    ".reply{white-space:pre-wrap}"
    ".recall{margin-top:6px;font-size:11px;color:#a89b87}"
    ".mt{margin:2px 0 0;font-size:11px;color:#a89b87}"
    ".mt summary{cursor:pointer}"
    ".mt pre{margin:6px 0;padding:8px 10px;background:#fffdf9;border:1px solid #e8e0d4;"
    "border-radius:8px;white-space:pre-wrap;font:12px/1.7 inherit;color:#6f6353;max-height:320px;overflow:auto}"
    "@media (max-width:860px){.pair,.stats{grid-template-columns:1fr}}"
)


def main() -> int:
    """解析命令行参数并生成两次回放的并排对比页面。

    Returns:
        进程退出码（0 表示成功）。
    """
    parser = argparse.ArgumentParser(description="并排查看两次回放的回复差异")
    parser.add_argument("--a", required=True, type=Path, help="A 侧产物目录（含 replay_turns.json）")
    parser.add_argument("--b", required=True, type=Path, help="B 侧产物目录")
    parser.add_argument("--label-a", default=None, help="A 侧展示名，默认从清单读取")
    parser.add_argument("--label-b", default=None, help="B 侧展示名，默认从清单读取")
    parser.add_argument("--output", type=Path, default=None, help="输出 HTML 路径，默认写入 B 侧目录的 compare.html")
    options = parser.parse_args()

    left_turns = load_turns(options.a)
    right_turns = load_turns(options.b)
    label_left = options.label_a or mode_label(options.a)
    label_right = options.label_b or mode_label(options.b)

    if options.output is None:
        target_path = write_page(options.b, left_turns, right_turns, label_left, label_right)
    else:
        options.output.parent.mkdir(parents=True, exist_ok=True)
        options.output.write_text(
            render(left_turns, right_turns, label_left, label_right),
            encoding="utf-8",
        )
        target_path = options.output
    print(target_path.resolve())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
