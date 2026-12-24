#!/usr/bin/env python3
"""Analyze chat trends for a specific WeChat contact from AI-ready JSONL export."""
from __future__ import annotations

import argparse
import json
import re
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path

import jieba

STOPWORDS = {
    "的", "了", "在", "是", "我", "你", "他", "她", "它", "们", "这", "那",
    "就", "也", "都", "还", "要", "会", "有", "没", "没有", "不", "很", "啊",
    "吧", "呢", "吗", "哦", "嗯", "哈", "哈哈", "哈哈哈", "呀", "啦", "嘛",
    "好的", "好", "行", "对", "可以", "什么", "怎么", "为什么", "一下", "一个",
    "图片", "语音", "动画表情", "视频", "引用", "链接", "撤回", "系统消息",
}


def _load_records(jsonl_path: Path) -> list[dict]:
    records: list[dict] = []
    with open(jsonl_path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line:
                records.append(json.loads(line))
    records.sort(key=lambda r: (r.get("createTime") or 0, r.get("localId") or 0))
    return records


def _extract_tokens(text: str) -> list[str]:
    if not text or text.startswith("["):
        return []
    tokens = []
    for tok in jieba.lcut(text):
        t = tok.strip()
        if len(t) >= 2 and t not in STOPWORDS and not re.fullmatch(r"[\W\d_]+", t):
            tokens.append(t)
    return tokens


def analyze(records: list[dict], contact_label: str) -> dict:
    if not records:
        return {"error": "empty"}

    total = len(records)
    me_cnt = sum(1 for r in records if r.get("isSend"))
    other_cnt = total - me_cnt
    first_ts, last_ts = records[0]["createTime"], records[-1]["createTime"]

    type_counts = Counter(r.get("typeName") or str(r.get("localType")) for r in records)
    monthly = defaultdict(lambda: {"total": 0, "me": 0, "other": 0, "voice": 0, "voice_sec": 0.0})
    hourly, weekday, daily = Counter(), Counter(), Counter()
    init_counts = Counter()
    me_reply_gaps: list[float] = []
    other_reply_gaps: list[float] = []
    max_silence = (0, None, None)

    prev = None
    voice_total = voice_transcribed = 0
    voice_sec = 0.0
    kw_by_quarter: dict[str, Counter] = defaultdict(Counter)

    for r in records:
        ts = r["createTime"]
        dt = datetime.fromtimestamp(ts)
        ym = dt.strftime("%Y-%m")
        q = f"{dt.year}-Q{(dt.month - 1) // 3 + 1}"
        day_str = dt.strftime("%Y-%m-%d")

        hourly[dt.hour] += 1
        weekday[dt.weekday()] += 1
        daily[day_str] += 1

        monthly[ym]["total"] += 1
        monthly[ym]["me" if r.get("isSend") else "other"] += 1

        ltype = r.get("localType")
        if ltype == 34:
            voice_total += 1
            monthly[ym]["voice"] += 1
            dur = float(r.get("voiceDurationSec") or 0)
            voice_sec += dur
            monthly[ym]["voice_sec"] += dur
            if r.get("voiceTranscript"):
                voice_transcribed += 1

        text_for_kw = (r.get("content") or "") if ltype == 1 else (r.get("voiceTranscript") or "" if ltype == 34 else "")
        for tok in _extract_tokens(text_for_kw):
            kw_by_quarter[q][tok] += 1

        if prev is None:
            init_counts["me" if r.get("isSend") else "other"] += 1
        else:
            gap = ts - prev["createTime"]
            if gap > max_silence[0]:
                max_silence = (gap, prev["createTime"], ts)
            if gap >= 4 * 3600:
                init_counts["me" if r.get("isSend") else "other"] += 1
            elif bool(r.get("isSend")) != bool(prev.get("isSend")) and gap >= 0:
                (me_reply_gaps if r.get("isSend") else other_reply_gaps).append(gap)
        prev = r

    def _median(vals: list[float]) -> float | None:
        if not vals:
            return None
        s = sorted(vals)
        n = len(s)
        return round(s[n // 2] if n % 2 else (s[n // 2 - 1] + s[n // 2]) / 2, 1)

    return {
        "contact": contact_label,
        "first_time": datetime.fromtimestamp(first_ts).strftime("%Y-%m-%d %H:%M:%S"),
        "last_time": datetime.fromtimestamp(last_ts).strftime("%Y-%m-%d %H:%M:%S"),
        "span_days": round((last_ts - first_ts) / 86400, 1),
        "active_days": len(daily),
        "total_messages": total,
        "me_messages": me_cnt,
        "other_messages": other_cnt,
        "type_counts": dict(type_counts.most_common()),
        "voice_total": voice_total,
        "voice_total_minutes": round(voice_sec / 60.0, 1),
        "voice_transcribed": voice_transcribed,
        "session_initiations": dict(init_counts),
        "me_median_reply_sec": _median(me_reply_gaps),
        "other_median_reply_sec": _median(other_reply_gaps),
        "max_silence_days": round(max_silence[0] / 86400, 1),
        "max_silence_range": (
            [datetime.fromtimestamp(max_silence[1]).strftime("%Y-%m-%d"),
             datetime.fromtimestamp(max_silence[2]).strftime("%Y-%m-%d")]
            if max_silence[1] else None
        ),
        "top_days": daily.most_common(10),
        "monthly": {k: dict(v) for k, v in sorted(monthly.items())},
        "hourly": {f"{h:02d}": hourly.get(h, 0) for h in range(24)},
        "weekday": {
            ["周一", "周二", "周三", "周四", "周五", "周六", "周日"][i]: weekday.get(i, 0)
            for i in range(7)
        },
        "quarterly_top_keywords": {q: kw.most_common(12) for q, kw in sorted(kw_by_quarter.items())},
    }


def render_markdown(report: dict) -> str:
    lines = [
        f"# 与「{report['contact']}」聊天趋势分析报告",
        "",
        "## 1. 总体概览",
        f"- 时间跨度：`{report['first_time']}` ~ `{report['last_time']}`（共 {report['span_days']} 天，活跃 {report['active_days']} 天）",
        f"- 消息总量：**{report['total_messages']}** 条（我方：{report['me_messages']} 条，对方：{report['other_messages']} 条）",
        f"- 语音统计：共 **{report['voice_total']}** 条，总时长 **{report['voice_total_minutes']}** 分钟，含转文字 **{report['voice_transcribed']}** 条",
        f"- 发起会话次数（间隔≥4h）：我方 {report['session_initiations'].get('me', 0)} 次 / 对方 {report['session_initiations'].get('other', 0)} 次",
        f"- 回复速度中位数：我方 {report['me_median_reply_sec']} 秒 / 对方 {report['other_median_reply_sec']} 秒",
        f"- 最长沉默间隔：{report['max_silence_days']} 天（{report['max_silence_range']}）",
        "",
        "## 2. 消息类型分布",
    ]
    for k, v in report["type_counts"].items():
        lines.append(f"- {k}：{v} 条")

    lines.extend(["", "## 3. 月度互动趋势", "", "| 月份 | 总计 | 我方 | 对方 | 语音条数 | 语音分钟 |", "|---|---:|---:|---:|---:|---:|"])
    for ym, m in report["monthly"].items():
        lines.append(f"| {ym} | {m['total']} | {m['me']} | {m['other']} | {m['voice']} | {round(m['voice_sec']/60, 1)} |")

    lines.extend(["", "## 4. 最活跃日期 Top 10"])
    for d, c in report["top_days"]:
        lines.append(f"- {d}：{c} 条")

    lines.extend(["", "## 5. 时段分布（24 小时）"])
    peak_hours = sorted(report["hourly"].items(), key=lambda x: x[1], reverse=True)[:5]
    lines.append("- 最活跃时段：" + "，".join(f"{h}:00 ({c}条)" for h, c in peak_hours))

    lines.extend(["", "## 6. 季度关键词演化"])
    for q, kws in report["quarterly_top_keywords"].items():
        lines.append(f"- **{q}**：" + "、".join(f"{w}({c})" for w, c in kws[:10]))
    return "\n".join(lines) + "\n"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("jsonl", type=Path, help="Path to *_AI可读聊天记录.jsonl")
    ap.add_argument("--contact", default="")
    ap.add_argument("--outdir", type=Path, default=None)
    args = ap.parse_args()

    contact = args.contact or args.jsonl.stem.replace("_AI可读聊天记录", "")
    records = _load_records(args.jsonl)
    report = analyze(records, contact)
    outdir = args.outdir or args.jsonl.parent
    outdir.mkdir(parents=True, exist_ok=True)
    md_out = outdir / f"{contact}_趋势分析.md"
    json_out = outdir / f"{contact}_趋势统计.json"
    md_out.write_text(render_markdown(report), encoding="utf-8")
    json_out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"Done:\n  - {md_out}\n  - {json_out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
