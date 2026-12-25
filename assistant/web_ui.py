"""Local desktop console for WeChat Cloud Sync Assistant (standalone window + real-time progress, 127.0.0.1 only)."""

from __future__ import annotations

import json
import os
import secrets
import shutil
import subprocess
import sys
import threading
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import backup_restore
import config
import jobs
import media_archive
import permissions
import qq_local
import redaction
import scheduler
import server_control
import sync_engine
import voice_stt
import wechat_local


HTML_PAGE = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8" />
<meta name="viewport" content="width=device-width, initial-scale=1.0" />
<title>微信云同步助手</title>
<style>
  :root {
    --bg: #0b0f19; --card: #111827; --card2: #172033; --card3: #0d1322;
    --border: rgba(255,255,255,.085); --border2: rgba(56,189,248,.32);
    --txt: #f1f5f9; --muted: #94a3b8; --dim: #64748b;
    --accent: #38bdf8; --accent2: #0ea5e9; --ok: #34d399; --warn: #fbbf24; --danger: #f43f5e;
  }
  * { box-sizing: border-box; }
  html, body { height: 100%; }
  body {
    margin: 0; background: var(--bg); color: var(--txt);
    font-family: -apple-system, BlinkMacSystemFont, "SF Pro Text", "PingFang SC", "Microsoft YaHei", sans-serif;
    font-size: 13px; line-height: 1.5;
    -webkit-font-smoothing: antialiased;
    overflow-x: hidden;
  }
  .wrap { max-width: 1020px; margin: 0 auto; padding: 18px 24px 42px; }
  header {
    display: flex; justify-content: space-between; align-items: center;
    flex-wrap: wrap; gap: 10px; margin-bottom: 14px;
    user-select: none; -webkit-user-select: none;
  }
  .brand { display: flex; align-items: center; gap: 9px; }
  .brand-icon {
    width: 28px; height: 28px; border-radius: 8px;
    background: linear-gradient(135deg, #0ea5e9, #10b981);
    display: flex; align-items: center; justify-content: center;
    font-size: 15px; box-shadow: 0 3px 12px rgba(14,165,233,.25);
  }
  h1 { font-size: 17px; font-weight: 700; margin: 0; letter-spacing: -.01em; }
  .badge {
    font-size: 11px; padding: 2px 8px; border-radius: 999px;
    background: rgba(52,211,153,.11); color: var(--ok);
    border: 1px solid rgba(52,211,153,.24); font-weight: 600;
  }
  .dep-row { display: flex; flex-wrap: wrap; gap: 6px; margin: 8px 0 4px; }
  .dep-pill {
    font-size: 11px; padding: 2px 8px; border-radius: 999px;
    border: 1px solid var(--border); background: var(--card3); color: var(--muted);
  }
  .dep-pill.ok { color: #6ee7b7; border-color: rgba(52,211,153,.32); background: rgba(16,185,129,.08); }
  .dep-pill.miss { color: #fde68a; border-color: rgba(251,191,36,.32); background: rgba(251,191,36,.08); }
  details.fold {
    margin-top: 10px; border: 1px solid var(--border); border-radius: 10px;
    background: var(--card3); padding: 8px 12px;
  }
  details.fold > summary {
    cursor: pointer; font-size: 12px; color: var(--muted); font-weight: 600;
    user-select: none; -webkit-user-select: none; list-style: none;
    display: flex; align-items: center; justify-content: space-between;
  }
  details.fold > summary::-webkit-details-marker { display: none; }
  details.fold > summary::after { content: "展开 ▾"; font-size: 11px; color: var(--dim); font-weight: 500; }
  details.fold[open] > summary::after { content: "收起 ▴"; }
  details.fold[open] > summary { margin-bottom: 8px; }
  details.danger-fold { border-color: rgba(244,63,94,.28); background: rgba(244,63,94,.04); }
  .stat-line {
    display: flex; flex-wrap: wrap; gap: 14px; align-items: center;
    font-size: 12px; color: var(--muted); font-variant-numeric: tabular-nums;
    padding-top: 2px;
  }
  .stat-line strong { color: #e2e8f0; font-weight: 600; }
  .header-right { display: flex; align-items: center; gap: 10px; flex-wrap: wrap; }
  .live-pill {
    display: none; align-items: center; gap: 7px;
    background: rgba(56,189,248,.12); border: 1px solid rgba(56,189,248,.35);
    color: #bae6fd; padding: 4px 12px; border-radius: 999px;
    font-size: 11.5px; font-weight: 600; cursor: pointer;
    font-variant-numeric: tabular-nums;
  }
  .live-pill.show { display: inline-flex; }
  .live-pill.ok { background: rgba(52,211,153,.12); border-color: rgba(52,211,153,.35); color: #a7f3d0; }
  .live-pill.warn { background: rgba(251,191,36,.12); border-color: rgba(251,191,36,.35); color: #fde68a; }
  .live-pill.err { background: rgba(244,63,94,.12); border-color: rgba(244,63,94,.35); color: #fecdd3; }
  .dot { width: 7px; height: 7px; border-radius: 50%; background: var(--accent); flex-shrink: 0; }
  .dot.pulse { animation: pulse 1.2s ease-in-out infinite; }
  .live-pill.ok .dot { background: var(--ok); }
  .live-pill.warn .dot { background: var(--warn); }
  .live-pill.err .dot { background: var(--danger); }
  @keyframes pulse { 0%,100% { opacity: 1; transform: scale(1); } 50% { opacity: .35; transform: scale(.8); } }

  .tabs {
    display: flex; gap: 6px; flex-wrap: wrap; margin-bottom: 16px;
    border-bottom: 1px solid var(--border); padding-bottom: 11px;
    user-select: none; -webkit-user-select: none;
  }
  .tab {
    border: 1px solid var(--border); background: var(--card); color: var(--muted);
    padding: 6px 13px; border-radius: 999px; cursor: pointer;
    font-size: 12.5px; transition: all .15s ease;
  }
  .tab:hover { border-color: rgba(255,255,255,.18); color: var(--txt); }
  .tab.active { background: var(--accent); color: #05121f; border-color: var(--accent); font-weight: 700; }
  .panel { display: none; }
  .panel.active { display: block; }
  .grid { display: grid; grid-template-columns: repeat(2, 1fr); gap: 14px; }
  @media (max-width: 820px) { .grid { grid-template-columns: 1fr; } }
  .card {
    background: var(--card); border: 1px solid var(--border);
    border-radius: 14px; padding: 16px 18px; margin-bottom: 14px;
  }
  .card h2 { font-size: 14px; font-weight: 700; margin: 0 0 10px; color: #e2e8f0; display: flex; align-items: center; gap: 8px; }
  .kpis { display: grid; grid-template-columns: repeat(4, 1fr); gap: 10px; margin-bottom: 14px; }
  @media (max-width: 720px) { .kpis { grid-template-columns: repeat(2, 1fr); } }
  .kpi {
    background: linear-gradient(180deg, #172033, #121a2b);
    border: 1px solid var(--border); border-radius: 12px; padding: 12px 14px;
  }
  .kpi .v { font-size: 19px; font-weight: 800; font-variant-numeric: tabular-nums; }
  .kpi .v.ok { color: var(--ok); }
  .kpi .v.warn { color: var(--warn); }
  .kpi .l { font-size: 11px; color: var(--muted); margin-top: 2px; }
  .kpi .sub { font-size: 10.5px; color: var(--dim); margin-top: 2px; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }

  label { display: block; color: var(--muted); font-size: 12px; margin: 9px 0 4px; }
  input[type=text], input[type=password], input[type=number], input[type=date], input[type=time], select, textarea {
    width: 100%; background: var(--bg); color: var(--txt); border: 1px solid var(--border);
    border-radius: 9px; padding: 7px 10px; font-size: 13px; font-family: inherit; outline: none;
  }
  input:focus, select:focus, textarea:focus { border-color: var(--accent); box-shadow: 0 0 0 2px rgba(56,189,248,.16); }
  textarea { min-height: 70px; resize: vertical; }
  .chk { display: flex; align-items: center; gap: 8px; margin: 6px 0; color: var(--txt); cursor: pointer; font-size: 12.8px; }
  .chk input { width: auto; accent-color: var(--accent); }
  .btns { display: flex; gap: 8px; flex-wrap: wrap; align-items: center; margin-top: 10px; user-select: none; -webkit-user-select: none; }
  button.btn {
    border: 1px solid var(--border); background: var(--card2); color: var(--txt);
    padding: 7px 13px; border-radius: 9px; cursor: pointer; font-size: 12.5px;
    font-weight: 600; transition: all .14s ease; display: inline-flex; align-items: center; gap: 5px;
  }
  button.btn:hover:not(:disabled) { background: #1e2940; border-color: rgba(255,255,255,.18); }
  button.btn:disabled { opacity: .48; cursor: not-allowed; }
  button.btn.sm { padding: 4px 10px; font-size: 11.5px; border-radius: 7px; }
  button.btn.pri { background: linear-gradient(180deg, #38bdf8, #0ea5e9); color: #05121f; border-color: #38bdf8; }
  button.btn.pri:hover:not(:disabled) { filter: brightness(1.07); }
  button.btn.ok { background: var(--ok); color: #052e16; border-color: var(--ok); }
  button.btn.danger { background: rgba(244,63,94,.16); color: #fda4af; border-color: rgba(244,63,94,.42); }
  button.btn.danger:hover:not(:disabled) { background: rgba(244,63,94,.26); }

  /* Progress panel */
  .prog-head { display: flex; justify-content: space-between; align-items: center; flex-wrap: wrap; gap: 10px; margin-bottom: 12px; }
  .prog-title-row { display: flex; align-items: center; gap: 9px; flex-wrap: wrap; }
  .prog-title { font-size: 14.5px; font-weight: 700; color: #f8fafc; }
  .status-tag {
    font-size: 11px; padding: 2px 9px; border-radius: 999px; font-weight: 700;
    background: rgba(148,163,184,.14); color: var(--muted); border: 1px solid rgba(148,163,184,.25);
  }
  .status-tag.running { background: rgba(56,189,248,.16); color: #7dd3fc; border-color: rgba(56,189,248,.4); }
  .status-tag.done { background: rgba(52,211,153,.14); color: #6ee7b7; border-color: rgba(52,211,153,.38); }
  .status-tag.cancelled { background: rgba(251,191,36,.14); color: #fde68a; border-color: rgba(251,191,36,.38); }
  .status-tag.error { background: rgba(244,63,94,.16); color: #fda4af; border-color: rgba(244,63,94,.4); }
  .elapsed { font-size: 12px; color: var(--muted); font-variant-numeric: tabular-nums; }

  .stepper {
    display: grid; grid-template-columns: repeat(6, 1fr); gap: 7px; margin-bottom: 14px;
  }
  @media (max-width: 820px) { .stepper { grid-template-columns: repeat(3, 1fr); } }
  .step {
    background: var(--card3); border: 1px solid var(--border); border-radius: 10px;
    padding: 8px 9px; min-width: 0; transition: all .2s ease;
  }
  .step .s-top { display: flex; align-items: center; gap: 6px; font-size: 12px; font-weight: 600; color: var(--muted); }
  .step .s-ico {
    width: 16px; height: 16px; border-radius: 50%; display: inline-flex; align-items: center; justify-content: center;
    font-size: 10px; flex-shrink: 0; background: rgba(148,163,184,.16); color: var(--muted);
  }
  .step .s-sub { font-size: 10.5px; color: var(--dim); margin-top: 3px; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; font-variant-numeric: tabular-nums; }
  .step.running { border-color: rgba(56,189,248,.48); background: rgba(14,165,233,.09); }
  .step.running .s-top { color: #e0f2fe; }
  .step.running .s-ico { background: var(--accent); color: #05121f; animation: pulse 1.1s infinite; }
  .step.done { border-color: rgba(52,211,153,.32); background: rgba(16,185,129,.06); }
  .step.done .s-top { color: #d1fae5; }
  .step.done .s-ico { background: var(--ok); color: #052e16; }
  .step.skipped { opacity: .68; }
  .step.error { border-color: rgba(244,63,94,.45); background: rgba(244,63,94,.08); }
  .step.error .s-top { color: #fecdd3; }
  .step.error .s-ico { background: var(--danger); color: #fff; }

  .bar-block { margin-bottom: 11px; }
  .bar-meta { display: flex; justify-content: space-between; align-items: baseline; gap: 10px; margin-bottom: 5px; font-variant-numeric: tabular-nums; }
  .bar-label { font-size: 12.2px; font-weight: 600; color: #e2e8f0; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
  .bar-pct { font-size: 13px; font-weight: 800; color: var(--accent); flex-shrink: 0; }
  .bar-track {
    width: 100%; height: 12px; border-radius: 999px; background: #070b14;
    border: 1px solid var(--border); overflow: hidden; position: relative;
  }
  .bar-track.sub { height: 7px; }
  .bar-fill {
    height: 100%; width: 0%; border-radius: 999px;
    background: linear-gradient(90deg, #0ea5e9, #38bdf8 55%, #34d399);
    transition: width .22s ease;
    position: relative;
  }
  .bar-fill.sub { background: linear-gradient(90deg, #6366f1, #38bdf8); }
  .bar-fill.done { background: linear-gradient(90deg, #10b981, #34d399); }
  .bar-fill.err { background: linear-gradient(90deg, #e11d48, #fb7185); }
  .bar-fill.warn { background: linear-gradient(90deg, #d97706, #fbbf24); }
  .bar-fill.running::after {
    content: ""; position: absolute; inset: 0;
    background: linear-gradient(90deg, transparent, rgba(255,255,255,.28), transparent);
    animation: shimmer 1.4s linear infinite;
  }
  .bar-fill.indet {
    width: 36% !important;
    animation: indet 1.35s ease-in-out infinite;
  }
  @keyframes shimmer { from { transform: translateX(-100%); } to { transform: translateX(100%); } }
  @keyframes indet { 0% { margin-left: -36%; } 50% { margin-left: 64%; } 100% { margin-left: 100%; } }

  .detail-banner {
    background: var(--card3); border: 1px solid var(--border); border-left: 3px solid var(--accent);
    border-radius: 9px; padding: 9px 12px; font-size: 12.4px; color: #cbd5e1;
    margin-bottom: 12px; min-height: 36px; display: flex; align-items: center; justify-content: space-between; gap: 10px;
  }
  .detail-banner.ok { border-left-color: var(--ok); }
  .detail-banner.warn { border-left-color: var(--warn); }
  .detail-banner.err { border-left-color: var(--danger); color: #fecdd3; }

  .metrics-grid {
    display: grid; grid-template-columns: repeat(6, 1fr); gap: 8px; margin-bottom: 12px;
  }
  @media (max-width: 900px) { .metrics-grid { grid-template-columns: repeat(3, 1fr); } }
  @media (max-width: 560px) { .metrics-grid { grid-template-columns: repeat(2, 1fr); } }
  .m-tile {
    background: var(--card3); border: 1px solid var(--border); border-radius: 10px; padding: 8px 10px;
  }
  .m-tile .mv { font-size: 13.5px; font-weight: 700; color: #f1f5f9; font-variant-numeric: tabular-nums; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
  .m-tile .ml { font-size: 10.5px; color: var(--dim); margin-top: 2px; }

  .chips { display: flex; gap: 6px; flex-wrap: wrap; margin-bottom: 12px; }
  .chip {
    font-size: 11px; padding: 2px 8px; border-radius: 999px;
    background: rgba(251,191,36,.1); color: #fde68a; border: 1px solid rgba(251,191,36,.28);
    font-variant-numeric: tabular-nums;
  }

  .log-box {
    background: #060911; border: 1px solid var(--border); border-radius: 10px;
    padding: 8px 10px; height: 220px; overflow-y: auto;
    font-family: ui-monospace, "SF Mono", Menlo, Consolas, monospace; font-size: 11.5px; line-height: 1.55;
  }
  .log-ln { display: flex; gap: 8px; padding: 1px 0; word-break: break-word; }
  .log-ts { color: #475569; flex-shrink: 0; font-variant-numeric: tabular-nums; }
  .log-msg.info { color: #cbd5e1; }
  .log-msg.ok { color: #6ee7b7; }
  .log-msg.warn { color: #fde68a; }
  .log-msg.err { color: #fda4af; }
  .log-toolbar { display: flex; justify-content: space-between; align-items: center; gap: 8px; flex-wrap: wrap; margin-bottom: 6px; }
  .log-toolbar-right { display: flex; align-items: center; gap: 8px; user-select: none; -webkit-user-select: none; }

  .summary-grid { display: grid; grid-template-columns: 1fr 1.4fr; gap: 12px; margin-top: 12px; }
  @media (max-width: 820px) { .summary-grid { grid-template-columns: 1fr; } }
  .mini-card { background: var(--card3); border: 1px solid var(--border); border-radius: 10px; padding: 10px 12px; }
  .mini-card h3 { font-size: 12px; color: var(--muted); margin: 0 0 8px; }
  .sess-bar { display: grid; grid-template-columns: minmax(90px, 130px) 1fr 56px; align-items: center; gap: 8px; margin-bottom: 5px; font-size: 11.5px; }
  .sess-name { white-space: nowrap; overflow: hidden; text-overflow: ellipsis; color: #e2e8f0; }
  .sess-track { height: 6px; background: rgba(255,255,255,.06); border-radius: 999px; overflow: hidden; }
  .sess-fill { height: 100%; background: var(--accent); border-radius: 999px; }
  .sess-cnt { text-align: right; color: var(--muted); font-variant-numeric: tabular-nums; }

  pre {
    background: #060911; border: 1px solid var(--border); border-radius: 10px;
    padding: 11px 12px; overflow: auto; max-height: 300px; font-size: 11.5px;
    white-space: pre-wrap; word-break: break-word; color: #cbd5e1; margin: 6px 0 0;
    font-family: ui-monospace, "SF Mono", Menlo, Consolas, monospace;
  }
  .note { font-size: 11.8px; color: var(--muted); }
  table { width: 100%; border-collapse: collapse; font-size: 11.5px; }
  th, td { padding: 5px 7px; border-bottom: 1px solid var(--border); text-align: left; vertical-align: top; }
  th { color: var(--muted); font-weight: 600; }
  .before-cell { color: #fda4af; max-width: 240px; word-break: break-word; }
  .after-cell { color: #6ee7b7; max-width: 240px; word-break: break-word; }
  #toast {
    position: fixed; right: 20px; bottom: 20px; background: #1e293b;
    border: 1px solid var(--accent); color: #fff; padding: 9px 14px;
    border-radius: 10px; display: none; max-width: 400px; z-index: 99;
    box-shadow: 0 10px 28px rgba(0,0,0,.45); font-size: 12.5px;
  }
  .hide { display: none !important; }
</style>
</head>
<body>
<div class="wrap">
  <header>
    <div class="brand">
      <div class="brand-icon">🛰</div>
      <h1>微信云同步助手</h1>
      <span class="badge">离线只读</span>
    </div>
    <div class="header-right">
      <div id="live-pill" class="live-pill" onclick="switchTab('overview')" title="点击查看任务详情">
        <span class="dot pulse" id="live-dot"></span>
        <span id="live-pill-txt">同步中</span>
      </div>
      <div class="note" id="hdr-data-hint">应用数据目录（0600）</div>
    </div>
  </header>

  <div class="tabs">
    <button class="tab active" data-t="overview">同步</button>
    <button class="tab" data-t="decrypt">解密</button>
    <button class="tab" data-t="adv">服务器</button>
    <button class="tab" data-t="ai">AI 接入</button>
    <button class="tab" data-t="scope">范围与脱敏</button>
  </div>

  <!-- 1. 同步（极简主视图） -->
  <div id="p-overview" class="panel active">
    <div id="perm-banner" class="card hide" style="border-color:rgba(251,191,36,.5);background:rgba(120,53,15,.16);margin-bottom:14px;padding:12px 16px">
      <div style="display:flex;justify-content:space-between;align-items:center;gap:12px;flex-wrap:wrap">
        <div>
          <div style="font-weight:600;color:#fbbf24" id="perm-banner-title">需要授权本机访问权限</div>
          <div class="note" id="perm-banner-desc" style="margin-top:4px;color:#fde68a"></div>
        </div>
        <div class="btns" style="margin:0">
          <button class="btn sm pri" onclick="openPermSettings('files')">打开「文件与文件夹」</button>
          <button class="btn sm" onclick="openPermSettings('fda')">打开「完全磁盘访问」</button>
          <button class="btn sm" onclick="refreshPermissions()">重新检测</button>
        </div>
      </div>
    </div>
    <div class="kpis">
      <div class="kpi"><div class="v" id="k-dec">-</div><div class="l">本地解密库</div><div class="sub" id="k-dec-sub">-</div></div>
      <div class="kpi"><div class="v" id="k-srv">-</div><div class="l">云端连通性</div><div class="sub" id="k-srv-sub">-</div></div>
      <div class="kpi"><div class="v" id="k-msg">-</div><div class="l">云端消息</div><div class="sub" id="k-msg-sub">-</div></div>
      <div class="kpi"><div class="v" id="k-disk">-</div><div class="l">云端剩余空间</div><div class="sub" id="k-last-sub">上次同步：-</div></div>
    </div>

    <div class="card">
      <div class="prog-head" style="margin-bottom:12px">
        <div class="prog-title-row">
          <span class="prog-title" id="prog-title">准备就绪</span>
          <span class="status-tag" id="prog-badge">空闲</span>
        </div>
        <div class="elapsed" id="prog-elapsed">耗时 00:00</div>
      </div>

      <div class="btns" style="margin-top:0;margin-bottom:14px">
        <button class="btn" id="btn-dry" onclick="runSync(true, false)">预览脱敏</button>
        <button class="btn pri" id="btn-sync" onclick="runSync(false, false)">同步文字</button>
        <button class="btn ok" id="btn-stt" onclick="runSttSync()" title="仅读取本地 media_*.db 转写为文字并回传，绝不上传任何音频文件">语音转文字（仅传字）</button>
        <select id="quick-source" title="数据来源" onchange="applyQuickSource()" style="width:auto;padding:6px 10px;border-radius:9px;font-size:12px">
          <option value="wechat">仅微信</option>
          <option value="qq">仅 QQ</option>
          <option value="all">微信 + QQ</option>
        </select>
        <select id="quick-scope" title="同步范围" onchange="applyQuickScope()" style="width:auto;padding:6px 10px;border-radius:9px;font-size:12px">
          <option value="both">私聊 + 群聊</option>
          <option value="private">仅私聊</option>
          <option value="group">仅群聊</option>
        </select>
        <select id="quick-sync-mode" title="传输策略" onchange="syncQuickMode()" style="width:auto;padding:6px 10px;border-radius:9px;font-size:12px">
          <option value="auto">自动决策</option>
          <option value="archive">压缩打包</option>
          <option value="stream">流式直传</option>
        </select>
        <button class="btn danger hide" id="btn-cancel" onclick="cancelJob()">⏹ 停止</button>
        <button class="btn" id="btn-refresh" onclick="refreshStatus()" title="刷新状态">↻</button>
      </div>

      <!-- 主进度条 -->
      <div class="bar-block" style="margin-bottom:8px">
        <div class="bar-meta">
          <span class="bar-label" id="main-bar-label">点击「同步文字」增量推送，或「语音转文字（仅传字）」使用 SenseVoice 高速转写</span>
          <span class="bar-pct" id="main-bar-pct">0.0%</span>
        </div>
        <div class="bar-track">
          <div class="bar-fill" id="main-bar-fill"></div>
        </div>
      </div>

      <!-- 单行状态与精简统计 -->
      <div id="detail-banner" class="note" style="margin:6px 0 8px;color:#cbd5e1">
        <span id="detail-text">空闲 · 全程零注入、仅只读快照读取，语音任务绝不上传音频文件。</span>
      </div>
      <div class="stat-line">
        <span>已处理 <strong id="m-msgs">0 / -</strong></span>
        <span>写入/更新/跳过 <strong id="m-write">0 / 0 / 0</strong></span>
        <span>速率 <strong id="m-rate">-</strong></span>
        <span>剩余 <strong id="m-eta">-</strong></span>
        <span>转写/脱敏 <strong id="m-vt-red">0 / 0</strong></span>
        <span>批次/异常 <strong id="m-batch">0 / 0</strong></span>
      </div>
      <div id="decision-badge" class="note hide" style="margin-top:8px;color:#7dd3fc;font-variant-numeric:tabular-nums"></div>
      <div class="chips hide" id="red-chips" style="margin-top:8px;margin-bottom:0"></div>

      <!-- 折叠：执行日志与更多操作 -->
      <details class="fold" id="fold-logs">
        <summary><span>实时日志与进阶操作</span></summary>
        <div class="btns" style="margin:0 0 8px">
          <button class="btn sm" id="btn-full" onclick="runSync(false, true)">♻️ 全量重扫校验</button>
          <label class="chk" style="margin:0 0 0 6px;font-size:11.5px;color:var(--muted)"><input type="checkbox" id="log-auto" checked> 自动滚动</label>
          <button class="btn sm" onclick="copyLogs()">复制日志</button>
          <button class="btn sm" onclick="clearLogView()">清空</button>
          <button class="btn sm" onclick="toggleRawJson()">原始 JSON</button>
        </div>
        <div class="log-box" id="log-box">
          <div class="log-ln"><span class="log-ts">--:--:--</span><span class="log-msg info">控制台已就绪，等待任务启动…</span></div>
        </div>
        <pre id="raw-json" class="hide" style="margin-top:8px">{}</pre>
      </details>

      <!-- 折叠：汇总 Top 会话与脱敏抽样 -->
      <details class="fold hide" id="summary-fold">
        <summary><span>会话统计 (Top 10) 与脱敏抽样</span></summary>
        <div class="summary-grid" id="summary-grid" style="margin-top:2px">
          <div class="mini-card">
            <h3>消息最多的会话 (Top 10)</h3>
            <div id="top-sessions"></div>
          </div>
          <div class="mini-card">
            <h3>脱敏前后抽样（仅本地）</h3>
            <div id="red-samples" style="max-height:220px;overflow:auto"></div>
          </div>
        </div>
      </details>
    </div>
  </div>

  <!-- 1.5 AI 授权接入（参考轻敲记账：Key / MCP URL / MCP.json / OAuth 2.1） -->
  <div id="p-ai" class="panel">
    <div class="grid">
      <div class="card">
        <h2>🔑 生成只读 Key 并拼装接入配置</h2>
        <div class="note">参考轻敲记账方案：所有授权方式仅限<strong>只读查询</strong>，AI 无法修改或删除云端聊天记录。</div>
        <div style="display:grid;grid-template-columns:1.4fr 1fr;gap:8px;margin-top:8px">
          <div><label>Key 备注名</label><input type="text" id="ai-key-label" placeholder="例：Cursor-Mac / Claude" /></div>
          <div>
            <label>有效期</label>
            <select id="ai-key-ttl">
              <option value="0">永久有效</option>
              <option value="30">30 天</option>
              <option value="90">90 天</option>
              <option value="365">1 年</option>
            </select>
          </div>
        </div>
        <div class="btns">
          <button class="btn pri" onclick="aiCreateKey()">✨ 创建只读 Key</button>
          <button class="btn" onclick="openAdminPortal()">🌐 打开官网管理后台</button>
        </div>
        <label style="margin-top:12px">用于生成链接/JSON 的 Key（仅本机内存使用，不会回传）</label>
        <div style="display:flex;gap:8px">
          <input type="password" id="ai-key-input" placeholder="粘贴 sk-wx-r-... 或点击上方创建自动填入" oninput="renderAiSnippets()" />
          <button class="btn sm" type="button" onclick="toggleAiKeyVis()">显示</button>
          <button class="btn sm" type="button" onclick="clearAiKey()">清空</button>
        </div>
        <div class="note" id="ai-key-once" style="color:var(--warn);margin-top:6px"></div>

        <label style="margin-top:12px">方式 1 · 专属 MCP URL（带 <code>?key=</code>，适合仅支持单链接输入框的 AI）</label>
        <pre id="ai-out-url" style="max-height:70px">填入 Key 后自动生成…</pre>
        <div class="btns"><button class="btn sm" onclick="copyTextEl('ai-out-url', 'MCP URL 已复制')">复制 MCP URL</button></div>

        <label style="margin-top:12px">方式 2 · <code>MCP.json</code>（走 <code>Authorization: Bearer</code> 请求头，更安全）</label>
        <div style="display:flex;gap:8px;align-items:center;margin-bottom:4px">
          <select id="ai-json-fmt" onchange="renderAiSnippets()" style="max-width:240px">
            <option value="standard">通用 mcpServers (http)</option>
            <option value="cursor">Cursor / Windsurf (streamableHttp)</option>
            <option value="claude">Claude Desktop (mcp-remote 桥接)</option>
          </select>
          <button class="btn sm" onclick="copyTextEl('ai-out-json', 'MCP.json 已复制')">复制 JSON</button>
          <button class="btn sm" onclick="downloadMcpJson()">下载 mcp.json</button>
        </div>
        <pre id="ai-out-json" style="max-height:175px">填入 Key 后自动生成…</pre>

        <label style="margin-top:12px">方式 3 · 分离式服务地址 + Key</label>
        <pre id="ai-out-ep" style="max-height:48px">请先连接服务器…</pre>
        <div class="btns"><button class="btn sm" onclick="copyTextEl('ai-out-ep', '服务地址已复制')">复制服务地址</button></div>
      </div>

      <div class="card">
        <h2>🔐 方式 4 · OAuth 2.1 免暴露长期 Key 授权</h2>
        <div class="note">遵循 RFC 9728 / RFC 8414 / RFC 7591 + PKCE S256。支持在授权页面输入 <strong>6 位一次性配对码</strong>（5 分钟有效）完成绑定，不用把长期 Key 贴进浏览器。</div>
        <div class="btns">
          <button class="btn pri" onclick="genPairCode()">🎲 生成 6 位配对码</button>
          <button class="btn" onclick="refreshAuthCenter()">↻ 刷新授权列表</button>
        </div>
        <div id="pair-box" class="hide" style="margin-top:10px;background:var(--card3);border:1px solid var(--border2);border-radius:12px;padding:14px;text-align:center">
          <div class="note">在 OAuth 授权页面填入此配对码：</div>
          <div id="pair-code-val" style="font-size:32px;font-weight:800;letter-spacing:.22em;color:var(--accent);font-variant-numeric:tabular-nums;margin:4px 0">------</div>
          <div class="note" id="pair-countdown">有效期 300 秒</div>
        </div>
        <label style="margin-top:12px">OAuth 2.1 发现与端点信息</label>
        <pre id="ai-oauth-meta" style="max-height:135px">等待刷新…</pre>
        <label style="margin-top:12px">已授权的 OAuth 令牌（支持一键吊销）</label>
        <div id="ai-oauth-tokens" style="max-height:160px;overflow:auto"><span class="note">等待刷新…</span></div>
        <label style="margin-top:12px">已登记的 API Keys（吊销将级联失效对应 OAuth 令牌）</label>
        <div id="ai-keys-table" style="max-height:160px;overflow:auto"><span class="note">等待刷新…</span></div>
      </div>
    </div>
    <div class="card">
      <h2>🛡 云端通信密钥管理（<code>X-Comm-Key</code> / <code>wx_comm_...</code>）</h2>
      <div class="note">本地桌面助手与自建管理后台（<code>/wx-admin/</code>）均可管理通信密钥。明文仅创建时显示一次，服务端只存 SHA-256 哈希。</div>
      <label class="chk" style="margin:8px 0"><input type="checkbox" id="ai-req-comm" onchange="toggleClientCommPolicy()"> 强制服务端 <code>/ingest/*</code> 与 <code>/control/*</code> 同时校验通信密钥</label>
      <div style="display:grid;grid-template-columns:1.4fr 1fr 1fr auto;gap:8px;align-items:end">
        <div><label>备注名</label><input type="text" id="ai-ck-label" placeholder="例：MacBook-Air" /></div>
        <div><label>权限范围</label><select id="ai-ck-scope"><option value="all">all（同步+控制）</option><option value="ingest">ingest（仅上传）</option><option value="control">control（仅控制）</option></select></div>
        <div><label>有效期(天)</label><input type="number" id="ai-ck-ttl" value="0" min="0" /></div>
        <button class="btn pri" onclick="aiCreateCommKey()">➕ 生成通信密钥</button>
      </div>
      <div id="ai-ck-once" class="note hide" style="color:var(--warn);margin-top:8px;word-break:break-all"></div>
      <div id="ai-comm-table" style="max-height:160px;overflow:auto;margin-top:10px"><span class="note">等待刷新…</span></div>
    </div>
  </div>

  <!-- 3. 范围与脱敏 -->
  <div id="p-scope" class="panel">
    <div class="grid">
      <div class="card">
        <h2>同步范围</h2>
        <div style="display:grid;grid-template-columns:1fr 1fr;gap:4px 12px">
          <label class="chk"><input type="checkbox" id="s-priv"> 私聊</label>
          <label class="chk"><input type="checkbox" id="s-grp"> 群聊</label>
          <label class="chk"><input type="checkbox" id="s-off"> 公众号</label>
          <label class="chk"><input type="checkbox" id="s-sys"> 系统会话</label>
        </div>
        <label class="chk"><input type="checkbox" id="s-vt"> 包含语音转文字（微信内置 + 本地转写缓存）</label>
        <label>起始日期（留空为全量历史）</label>
        <input type="date" id="s-from" />
        <label>白名单（每行一个 wxid 或关键词）</label>
        <textarea id="s-wl" style="min-height:54px" placeholder="留空表示匹配上述类型的全部会话"></textarea>
        <label>黑名单（优先级高于白名单）</label>
        <textarea id="s-bl" style="min-height:54px"></textarea>

        <details class="fold">
          <summary><span>媒体对象同步（默认关闭）</span></summary>
          <label class="chk"><input type="checkbox" id="m-en"> 启用可选媒体对象上传（防爆盘建议保持关闭）</label>
          <div style="display:grid;grid-template-columns:1fr 1fr;gap:2px 10px">
            <label class="chk"><input type="checkbox" id="m-img"> 图片</label>
            <label class="chk"><input type="checkbox" id="m-file"> 文档</label>
            <label class="chk"><input type="checkbox" id="m-arc"> 压缩包</label>
            <label class="chk"><input type="checkbox" id="m-vid"> 视频</label>
            <label class="chk"><input type="checkbox" id="m-aud"> 音频</label>
          </div>
          <div style="display:grid;grid-template-columns:1fr 1fr;gap:8px">
            <div><label>单文件上限 (MB)</label><input type="number" id="m-max" min="1" max="100" /></div>
            <div><label>单次配额 (MB)</label><input type="number" id="m-quota" min="10" max="10240" /></div>
          </div>
        </details>
      </div>

      <div class="card">
        <h2>脱敏控制</h2>
        <label class="chk"><input type="checkbox" id="r-en"> 启用脱敏引擎</label>
        <label>预设档位</label>
        <select id="r-level">
          <option value="high_risk">high_risk（推荐：脱敏手机/身份证/银行卡/邮箱/密码/地址）</option>
          <option value="credentials_only">credentials_only（仅身份证/银行卡/密码密钥/URL参数）</option>
          <option value="strict_with_pseudonyms">strict_with_pseudonyms（全部高危 + IP + 伪名）</option>
          <option value="none">none（不脱敏，仅私密自用）</option>
        </select>
        <div style="display:grid;grid-template-columns:1fr 1fr;gap:6px 10px;margin-top:6px">
          <div>
            <label>本地存储敏感信息</label>
            <select id="r-local-mode">
              <option value="raw">raw（保留原文并标注）</option>
              <option value="redact">redact（本地脱敏存储）</option>
              <option value="drop">drop（本地丢弃敏感条）</option>
            </select>
          </div>
          <div>
            <label>云端同步敏感信息</label>
            <select id="r-cloud-mode">
              <option value="allow">allow（允许原样同步）</option>
              <option value="redact">redact（脱敏后同步，推荐）</option>
              <option value="drop">drop（跳过敏感条不上传）</option>
            </select>
          </div>
        </div>
        <div style="display:grid;grid-template-columns:1fr 1fr 1fr;gap:2px 8px;margin-top:4px">
          <label class="chk"><input type="checkbox" id="r-autotag"> 自动标注</label>
          <label class="chk"><input type="checkbox" id="r-ctx"> 上下文辨析</label>
          <label class="chk"><input type="checkbox" id="r-phone"> 手机号</label>
          <label class="chk"><input type="checkbox" id="r-id"> 身份证</label>
          <label class="chk"><input type="checkbox" id="r-bank"> 银行卡</label>
          <label class="chk"><input type="checkbox" id="r-email"> 邮箱</label>
          <label class="chk"><input type="checkbox" id="r-sec"> 密码/Key</label>
          <label class="chk"><input type="checkbox" id="r-url"> URL参数</label>
          <label class="chk"><input type="checkbox" id="r-addr"> 门牌地址</label>
          <label class="chk"><input type="checkbox" id="r-ip"> IPv4</label>
          <label class="chk"><input type="checkbox" id="r-pseudo"> 伪名映射</label>
        </div>
        <label>自定义敏感词（每行一个）</label>
        <textarea id="r-custom" style="min-height:48px"></textarea>
        <div class="btns">
          <button class="btn ok" onclick="saveCfg()">💾 保存范围与脱敏</button>
          <button class="btn pri" onclick="pushServerRedaction(false)">同步策略到云端</button>
          <button class="btn danger" onclick="pushServerRedaction(true)">云端存量重跑</button>
        </div>

        <details class="fold">
          <summary><span>脱敏测试沙箱</span></summary>
          <textarea id="r-test-in" style="min-height:56px">我的手机号13800138000，身份证11010519491231002X，密码：abc123456，链接 https://example.com/?token=secret999&a=1</textarea>
          <div class="btns"><button class="btn sm" onclick="testRedact()">🧪 测试脱敏效果</button></div>
          <pre id="r-test-out" style="max-height:110px"></pre>
        </details>
      </div>
    </div>
  </div>

  <!-- 4. 解密与语音 -->
  <div id="p-decrypt" class="panel">
    <div class="card" style="margin-bottom:14px">
      <div style="display:flex;justify-content:space-between;align-items:center;gap:10px;flex-wrap:wrap">
        <h2 style="margin:0">本机数据访问权限自检</h2>
        <div class="btns" style="margin:0">
          <button class="btn sm" onclick="refreshPermissions()">重新检测</button>
          <button class="btn sm pri" onclick="openPermSettings('files')">打开「文件与文件夹」</button>
          <button class="btn sm" onclick="openPermSettings('fda')">完全磁盘访问权限</button>
        </div>
      </div>
      <div id="perm-pills" style="display:flex;gap:8px;flex-wrap:wrap;margin-top:10px"></div>
      <div class="note" id="perm-guide" style="margin-top:8px"></div>
    </div>
    <div class="grid">
      <div class="card">
        <h2>微信本地解密与媒体落盘</h2>
        <label>WeChat 数据目录 (xwechat_files)</label>
        <input type="text" id="l-root" />
        <label>已解密目录 decrypted/&lt;account&gt;（留空自动探测）</label>
        <input type="text" id="l-dec" />
        <label style="margin-top:8px">解密模式</label>
        <select id="l-dec-mode">
          <option value="incremental">增量解密（仅补新变更）</option>
          <option value="full">全量重解并校验</option>
        </select>
        <label class="chk" style="margin-top:8px"><input type="checkbox" id="me-en"> 解密时可选提取本地媒体到 App 数据目录</label>
        <div style="display:grid;grid-template-columns:1fr 1fr 1fr;gap:2px 8px">
          <label class="chk"><input type="checkbox" id="me-img"> 照片</label>
          <label class="chk"><input type="checkbox" id="me-vid"> 视频</label>
          <label class="chk"><input type="checkbox" id="me-aud"> 音频</label>
          <label class="chk"><input type="checkbox" id="me-doc"> 文档</label>
          <label class="chk"><input type="checkbox" id="me-arc"> 压缩包</label>
          <label class="chk"><input type="checkbox" id="me-oth"> 其他文件</label>
        </div>
        <div class="btns">
          <button class="btn ok" onclick="saveCfg()">保存配置</button>
          <button class="btn" id="btn-dec" onclick="runDecrypt(false)">缓存密钥解密</button>
          <button class="btn pri" id="btn-dec-cap" onclick="runDecrypt(true)">提取密钥并解密</button>
        </div>
        <details class="fold">
          <summary><span>高级解密参数（工具目录 / 手动密钥）</span></summary>
          <label>WeChatExport 工具目录</label>
          <input type="text" id="l-home" />
          <label>账号目录名（可选）</label>
          <input type="text" id="l-acc" />
          <label>手动主密钥 Hex（可选，64 位）</label>
          <input type="password" id="l-key" placeholder="留空表示自动读取缓存密钥" />
          <label>外部自定义解密命令（可选）</label>
          <input type="text" id="l-cmd" placeholder="留空使用内置管线" />
        </details>
        <div id="dec-prog" class="hide" style="margin-top:10px">
          <div class="bar-meta"><span class="bar-label" id="dec-prog-lbl">正在执行解密…</span><span class="bar-pct" id="dec-prog-elapsed">00:00</span></div>
          <div class="bar-track sub"><div class="bar-fill running indet"></div></div>
        </div>
        <pre id="dec-out" style="margin-top:10px;max-height:150px">默认同步不触碰微信进程；仅手动点击按钮才执行解密。</pre>
        <div class="note" id="app-paths-hint" style="margin-top:8px;word-break:break-all"></div>
        <details class="fold">
          <summary><span>从微信备份文件还原（.xb 直解 / 4.x RMFH 扫描）</span></summary>
          <label>备份文件或目录路径（.xb 或 xwechat_backup/）</label>
          <input type="text" id="l-backup" placeholder="例：/Volumes/.../xwechat_backup 或 xxx.xb" />
          <div style="display:grid;grid-template-columns:1fr 1fr;gap:8px">
            <div><label>IMEI（仅 .xb 备用）</label><input type="text" id="bk-imei" placeholder="可选" /></div>
            <div><label>UIN（仅 .xb 备用）</label><input type="text" id="bk-uin" placeholder="可选" /></div>
          </div>
          <label>4.x RMFH 会话密钥 Hex（可选；无密钥时仅扫描与校验增量）</label>
          <input type="password" id="bk-rmfh-key" placeholder="32 或 64 位十六进制" />
          <div class="btns">
            <button class="btn sm" onclick="scanBackupUI()">扫描备份</button>
            <button class="btn pri sm" onclick="restoreBackupUI()">尝试还原文本/语音</button>
          </div>
          <pre id="bk-out" style="margin-top:8px;max-height:150px">支持 .xb 已知明文自动异或直解（wx-backup-decrypt），以及微信 4.x RMFH/RMFT 增量扫描与带密钥 AES-GCM 解包。</pre>
        </details>
      </div>

      <div class="card">
        <h2>离线语音转文字 & 每日提醒</h2>
        <label>语音识别引擎（全程本地运行，仅上传文字）</label>
        <select id="l-stt-engine">
          <option value="sensevoice">SenseVoice Small INT8 并行（推荐 · M4 约 64x 实时，带标点）</option>
          <option value="whisper">Whisper small (whisper.cpp 备选)</option>
        </select>
        <div class="dep-row" id="stt-dep-pills">
          <span class="dep-pill">依赖检测中…</span>
        </div>
        <details class="fold">
          <summary><span>Whisper 路径与缓存详情</span></summary>
          <label>whisper-cli 路径（留空自动查找）</label>
          <input type="text" id="l-wcli" />
          <label>ggml-small.bin 模型路径</label>
          <input type="text" id="l-wmodel" />
          <pre id="sch-out" style="margin-top:8px;max-height:150px">等待检测…</pre>
        </details>
        <label style="margin-top:12px">每日弹窗询问时间（绝不静默同步）</label>
        <input type="time" id="sch-time" value="21:30" />
        <div class="btns">
          <button class="btn ok" onclick="saveCfg()">保存设置</button>
          <button class="btn pri" onclick="installSched()">安装每日提醒</button>
          <button class="btn danger" onclick="removeSched()">取消提醒</button>
        </div>
        <hr style="border:none;border-top:1px solid var(--border);margin:14px 0">
        <h2>QQ NT 9.x 兼容（chatlog-keeper / JSON 导入）</h2>
        <label>QQ 数据目录（Windows Tencent Files / macOS QQ）</label>
        <input type="text" id="qq-root" />
        <label>导入已有 QQ JSON/JSONL 导出路径（推荐 macOS 使用）</label>
        <input type="text" id="qq-import-path" placeholder="例：/path/to/qq_export_folder 或 chat.json" />
        <div class="btns">
          <button class="btn sm" onclick="probeQQ()">探测 QQ</button>
          <button class="btn sm" onclick="decryptQQ()">QQ 直接解密</button>
          <button class="btn pri sm" onclick="importQQ()">导入 QQ 导出</button>
        </div>
        <pre id="qq-out" style="margin-top:8px;max-height:130px">支持 chatlog-keeper / qqnt-export-macos / qq-chat-exporter 导出的 JSON 统一导入到 AppData/decrypted/qq/ 并同步至 MCP。</pre>
      </div>
    </div>
  </div>

  <!-- 5. 服务器（方式 A：填写字段 / 方式 B：导入配置文件） -->
  <div id="p-adv" class="panel">
    <div class="grid">
      <div class="card">
        <h2>方式 A · 填写字段连接任意服务器</h2>
        <label>配置名称（用于保存与切换多台服务器）</label>
        <div style="display:flex;gap:8px">
          <input type="text" id="a-prof-name" placeholder="例：我的ECS / 本地MCP" />
          <select id="a-prof-select" onchange="selectServerProfile()" style="max-width:170px"><option value="">切换已存…</option></select>
        </div>
        <label>服务器 Base URL</label>
        <input type="text" id="a-url" placeholder="https://your-domain.example/wx-mcp 或 http://127.0.0.1:8788" />
        <label>管理员 / 写入 Key (sk-wx-a-...，留空保留已存密钥)</label>
        <input type="password" id="a-key" placeholder="sk-wx-a-..." />
        <div class="note" id="a-key-hint"></div>
        <label>通信密钥 X-Comm-Key (可选，留空保留已存密钥)</label>
        <input type="password" id="a-comm-key" placeholder="服务端开启强制校验时必填" />
        <div class="note" id="a-comm-hint"></div>
        <label class="chk"><input type="checkbox" id="a-tls"> 校验证书 TLS</label>
        <label class="chk"><input type="checkbox" id="a-sred"> 允许服务器兜底脱敏</label>
        <label class="chk"><input type="checkbox" id="a-snap"> 读取前复制只读快照（推荐）</label>
        <details class="fold">
          <summary><span>批次与打包阈值调优</span></summary>
          <div style="display:grid;grid-template-columns:1fr 1fr 1fr;gap:8px">
            <div><label>批大小</label><input type="number" id="a-batch" min="50" max="500" /></div>
            <div><label>节流 (ms)</label><input type="number" id="a-throttle" min="0" max="5000" /></div>
            <div><label>超时 (秒)</label><input type="number" id="a-timeout" min="5" max="180" /></div>
          </div>
          <label>传输模式</label>
          <select id="a-mode" onchange="document.getElementById('quick-sync-mode').value=this.value">
            <option value="auto">auto（自动决策）</option>
            <option value="archive">archive（分卷压缩打包）</option>
            <option value="stream">stream（流式直传）</option>
          </select>
          <div style="display:grid;grid-template-columns:1fr 1fr;gap:8px">
            <div><label>自动打包阈值 (条)</label><input type="number" id="a-arch-th" min="100" max="100000" /></div>
            <div><label>每包上限 (条)</label><input type="number" id="a-arch-chunk" min="1000" max="40000" /></div>
          </div>
        </details>
        <div class="btns">
          <button class="btn ok" onclick="saveServerProfileManual()">💾 保存并连接</button>
          <button class="btn" onclick="refreshStatus()">测试连接</button>
        </div>
      </div>

      <div class="card">
        <h2>方式 B · 导入 / 导出服务器配置文件</h2>
        <div class="note">直接上传 <code>.json</code> 配置文件或粘贴 JSON 即可一键连接任意自建或本地 MCP 服务器。</div>
        <div class="btns" style="margin-top:8px">
          <input type="file" id="prof-file" accept=".json,application/json" style="display:none" onchange="handleProfileFile(this)" />
          <button class="btn pri" onclick="document.getElementById('prof-file').click()">📂 选择 JSON 导入</button>
          <button class="btn" onclick="exportServerProfile(false)">导出模板(不含密钥)</button>
          <button class="btn" onclick="exportServerProfile(true)">导出完整配置</button>
        </div>
        <label>或直接粘贴配置文件 JSON</label>
        <textarea id="prof-json-in" style="min-height:92px" placeholder='{"name":"本地MCP","base_url":"http://127.0.0.1:8788","admin_key":"sk-wx-a-..."}'></textarea>
        <div class="btns"><button class="btn ok sm" onclick="importServerProfileText()">导入并连接</button></div>

        <hr style="border:none;border-top:1px solid var(--border);margin:14px 0">
        <h2>云端控制与只读 Key</h2>
        <label class="chk"><input type="checkbox" id="srv-media-en"> 允许服务器接收媒体上传</label>
        <div style="display:flex;gap:8px;align-items:end">
          <div style="flex:1"><label>媒体总配额 (MB)</label><input type="number" id="srv-media-quota" min="10" max="20480" value="1024" /></div>
          <button class="btn" onclick="saveSrvMedia()">更新配额</button>
        </div>
        <label style="margin-top:10px">快速新建只读 MCP Key</label>
        <div style="display:flex;gap:8px"><input type="text" id="new-key-label" placeholder="例：claude / cursor"><button class="btn pri" onclick="createKey()">创建</button></div>
        <pre id="key-out" style="margin-top:8px;max-height:90px">点击“刷新状态”查看 Key 列表</pre>

        <details class="fold danger-fold">
          <summary><span style="color:#fda4af">危险操作：删除云端数据</span></summary>
          <label>按会话 ID 删除</label>
          <div style="display:flex;gap:8px"><input type="text" id="del-sid" placeholder="session_id / wxid" /><button class="btn danger sm" onclick="delSession()">删除</button></div>
          <label>按日期区间删除</label>
          <div style="display:flex;gap:6px"><input type="date" id="del-d0"><input type="date" id="del-d1"><button class="btn danger sm" onclick="delRange()">删除</button></div>
          <div class="btns">
            <button class="btn danger sm" onclick="delMedia()">清空云端媒体</button>
            <button class="btn danger sm" onclick="wipeAll()">清空整个云端库</button>
          </div>
        </details>

        <details class="fold">
          <summary><span>服务器实时状态 JSON</span></summary>
          <pre id="srv-json" style="max-height:180px">等待刷新…</pre>
        </details>
      </div>
    </div>
  </div>
</div>
<div id="toast"></div>

<script>
const CSRF = "__CSRF__";
let CFG = null;
let _pollTimer = null;
let _lastJobId = "";
let _lastLogSeq = 0;
let _activeJobRunning = false;
let _logLinesCache = [];
let _lastJobResult = null;

const RED_LABELS = {
  phone: "手机号",
  id_card: "身份证",
  bank_card: "银行卡",
  email: "邮箱",
  password: "密码/口令",
  api_key: "API密钥",
  pem_key: "私钥",
  jwt: "JWT令牌",
  otp: "验证码",
  url_query: "URL参数",
  address: "门牌地址",
  ipv4: "IPv4",
  custom: "自定义词",
};

function esc(s) {
  return String(s == null ? "" : s).replace(/[&<>"']/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", "\"": "&quot;", "'": "&#39;" }[c]));
}

function fmtSec(sec) {
  if (sec == null || isNaN(sec) || sec < 0) return "-";
  const s = Math.floor(sec);
  const h = Math.floor(s / 3600), m = Math.floor((s % 3600) / 60), r = s % 60;
  const p = n => String(n).padStart(2, "0");
  return h > 0 ? (p(h) + ":" + p(m) + ":" + p(r)) : (p(m) + ":" + p(r));
}

function toast(msg) {
  const el = document.getElementById("toast");
  el.textContent = msg;
  el.style.display = "block";
  clearTimeout(window._t);
  window._t = setTimeout(() => { el.style.display = "none"; }, 3800);
}

async function api(path, body) {
  const res = await fetch(path, {
    method: body === undefined ? "GET" : "POST",
    headers: { "Content-Type": "application/json", "X-CSRF-Token": CSRF },
    body: body === undefined ? undefined : JSON.stringify(body),
  });
  return await res.json();
}

function switchTab(t) {
  document.querySelectorAll(".tab").forEach(b => b.classList.toggle("active", b.dataset.t === t));
  document.querySelectorAll(".panel").forEach(p => p.classList.toggle("active", p.id === "p-" + t));
}
document.querySelectorAll(".tab").forEach(btn => {
  btn.onclick = () => switchTab(btn.dataset.t);
});

function fillForm(cfg) {
  CFG = cfg;
  const s = cfg.scope, m = s.media_sync, r = cfg.redaction, l = cfg.local, sv = cfg.server;
  document.getElementById("s-priv").checked = !!s.include_private;
  document.getElementById("s-grp").checked = !!s.include_groups;
  document.getElementById("quick-source").value = s.sync_sources || "wechat";
  document.getElementById("quick-scope").value = (s.include_private && s.include_groups) ? "both" : (s.include_groups ? "group" : "private");
  document.getElementById("s-off").checked = !!s.include_official;
  document.getElementById("s-sys").checked = !!s.include_system;
  document.getElementById("s-vt").checked = !!s.include_voice_transcripts;
  document.getElementById("s-from").value = s.date_from || "";
  document.getElementById("s-wl").value = (s.whitelist || []).join("\n");
  document.getElementById("s-bl").value = (s.blacklist || []).join("\n");
  document.getElementById("m-en").checked = !!m.enabled;
  document.getElementById("m-img").checked = !!m.images;
  document.getElementById("m-file").checked = !!m.files;
  document.getElementById("m-arc").checked = !!m.archives;
  document.getElementById("m-vid").checked = !!m.video;
  document.getElementById("m-aud").checked = !!m.audio;
  document.getElementById("m-max").value = m.max_file_mb || 10;
  document.getElementById("m-quota").value = m.total_quota_mb || 500;
  document.getElementById("r-level").value = r.level || "high_risk";
  document.getElementById("r-en").checked = !!r.enabled;
  document.getElementById("r-local-mode").value = r.local_storage_mode || "raw";
  document.getElementById("r-cloud-mode").value = r.cloud_sync_mode || (r.enabled ? "redact" : "allow");
  document.getElementById("r-autotag").checked = r.auto_tag !== false;
  document.getElementById("r-ctx").checked = r.context_detect !== false;
  document.getElementById("r-phone").checked = !!r.redact_phone;
  document.getElementById("r-id").checked = !!r.redact_id_card;
  document.getElementById("r-bank").checked = !!r.redact_bank_card;
  document.getElementById("r-email").checked = !!r.redact_email;
  document.getElementById("r-sec").checked = !!r.redact_secrets;
  document.getElementById("r-url").checked = !!r.redact_url_queries;
  document.getElementById("r-addr").checked = !!r.redact_address;
  document.getElementById("r-ip").checked = !!r.redact_ipv4;
  document.getElementById("r-pseudo").checked = !!r.pseudonymize_contacts;
  document.getElementById("r-custom").value = (r.custom_terms || []).join("\n");
  document.getElementById("l-root").value = l.wechat_data_root || "";
  document.getElementById("qq-root").value = l.qq_data_root || "";
  document.getElementById("l-dec-mode").value = l.decrypt_mode || "incremental";
  const me = l.media_extract || {};
  document.getElementById("me-en").checked = !!me.enabled;
  document.getElementById("me-img").checked = !!me.images;
  document.getElementById("me-vid").checked = !!me.video;
  document.getElementById("me-aud").checked = !!me.audio;
  document.getElementById("me-doc").checked = !!me.documents;
  document.getElementById("me-arc").checked = !!me.archives;
  document.getElementById("me-oth").checked = !!me.other_files;
  document.getElementById("a-prof-name").value = cfg.active_profile || "";
  const pSel = document.getElementById("a-prof-select");
  const profs = cfg.server_profiles || [];
  pSel.innerHTML = `<option value="">切换已存 (${profs.length})…</option>` + profs.map(p => `<option value="${esc(p.name)}">${esc(p.name)}</option>`).join("");
  document.getElementById("l-home").value = l.export_home || "";
  document.getElementById("l-dec").value = l.decrypted_dir || "";
  document.getElementById("l-acc").value = l.account_name || "";
  document.getElementById("l-backup").value = l.backup_path || "";
  if (cfg.paths && cfg.paths.app_data_dir) {
    document.getElementById("hdr-data-hint").textContent = "标准数据目录 (0600)";
    document.getElementById("hdr-data-hint").title = cfg.paths.app_data_dir;
    document.getElementById("app-paths-hint").textContent = "应用数据目录：" + cfg.paths.app_data_dir + "（解密库默认：" + cfg.paths.decrypted_root + "）";
  }
  document.getElementById("l-cmd").value = l.custom_decrypt_cmd || "";
  document.getElementById("l-stt-engine").value = l.stt_engine || "sensevoice";
  document.getElementById("l-wcli").value = l.whisper_cli || "";
  document.getElementById("l-wmodel").value = l.whisper_model || "";
  document.getElementById("sch-time").value = (cfg.schedule && cfg.schedule.prompt_time) || "21:30";
  document.getElementById("a-url").value = sv.base_url || "";
  document.getElementById("a-key-hint").textContent = sv.has_admin_key ? ("已保存 Key: " + sv.admin_key_masked) : "尚未配置 Admin Key";
  document.getElementById("a-comm-hint").textContent = sv.has_comm_key ? ("已保存通信密钥: " + sv.comm_key_masked) : "未配置（若服务端未强制要求可留空）";
  document.getElementById("a-tls").checked = !!sv.verify_tls;
  document.getElementById("a-sred").checked = !!sv.enforce_server_redaction;
  document.getElementById("a-batch").value = sv.batch_size || 300;
  document.getElementById("a-throttle").value = sv.throttle_ms || 50;
  document.getElementById("a-timeout").value = sv.timeout_sec || 30;
  const sm = sv.sync_mode || "auto";
  document.getElementById("a-mode").value = sm;
  document.getElementById("quick-sync-mode").value = sm;
  document.getElementById("a-arch-th").value = sv.archive_threshold || 2000;
  document.getElementById("a-arch-chunk").value = sv.archive_chunk_messages || 25000;
  document.getElementById("a-snap").checked = !!l.snapshot_before_read;
}

function linesOf(id) { return document.getElementById(id).value.split(/\r?\n/).map(x => x.trim()).filter(Boolean); }

function collectCfg() {
  return {
    server: {
      base_url: document.getElementById("a-url").value.trim(),
      admin_key: document.getElementById("a-key").value.trim(),
      comm_key: document.getElementById("a-comm-key").value.trim(),
      verify_tls: document.getElementById("a-tls").checked,
      enforce_server_redaction: document.getElementById("a-sred").checked,
      batch_size: Number(document.getElementById("a-batch").value) || 300,
      throttle_ms: Number(document.getElementById("a-throttle").value) || 0,
      timeout_sec: Number(document.getElementById("a-timeout").value) || 30,
      sync_mode: document.getElementById("a-mode").value || "auto",
      archive_threshold: Number(document.getElementById("a-arch-th").value) || 2000,
      archive_chunk_messages: Number(document.getElementById("a-arch-chunk").value) || 25000,
    },
    local: {
      wechat_data_root: document.getElementById("l-root").value.trim(),
      qq_data_root: document.getElementById("qq-root").value.trim(),
      decrypt_mode: document.getElementById("l-dec-mode").value || "incremental",
      media_extract: {
        enabled: document.getElementById("me-en").checked,
        images: document.getElementById("me-img").checked,
        video: document.getElementById("me-vid").checked,
        audio: document.getElementById("me-aud").checked,
        documents: document.getElementById("me-doc").checked,
        archives: document.getElementById("me-arc").checked,
        other_files: document.getElementById("me-oth").checked,
      },
      export_home: document.getElementById("l-home").value.trim(),
      decrypted_dir: document.getElementById("l-dec").value.trim(),
      account_name: document.getElementById("l-acc").value.trim(),
      backup_path: document.getElementById("l-backup").value.trim(),
      key_hex: document.getElementById("l-key").value.trim(),
      custom_decrypt_cmd: document.getElementById("l-cmd").value.trim(),
      stt_engine: document.getElementById("l-stt-engine").value || "sensevoice",
      whisper_cli: document.getElementById("l-wcli").value.trim(),
      whisper_model: document.getElementById("l-wmodel").value.trim(),
      snapshot_before_read: document.getElementById("a-snap").checked,
    },
    scope: {
      sync_sources: document.getElementById("quick-source").value || "wechat",
      include_private: document.getElementById("s-priv").checked,
      include_groups: document.getElementById("s-grp").checked,
      include_official: document.getElementById("s-off").checked,
      include_system: document.getElementById("s-sys").checked,
      include_voice_transcripts: document.getElementById("s-vt").checked,
      date_from: document.getElementById("s-from").value,
      whitelist: linesOf("s-wl"),
      blacklist: linesOf("s-bl"),
      media_sync: {
        enabled: document.getElementById("m-en").checked,
        images: document.getElementById("m-img").checked,
        files: document.getElementById("m-file").checked,
        archives: document.getElementById("m-arc").checked,
        video: document.getElementById("m-vid").checked,
        audio: document.getElementById("m-aud").checked,
        max_file_mb: Number(document.getElementById("m-max").value) || 10,
        total_quota_mb: Number(document.getElementById("m-quota").value) || 500,
      },
    },
    redaction: {
      level: document.getElementById("r-level").value,
      enabled: document.getElementById("r-en").checked,
      local_storage_mode: document.getElementById("r-local-mode").value,
      cloud_sync_mode: document.getElementById("r-cloud-mode").value,
      auto_tag: document.getElementById("r-autotag").checked,
      context_detect: document.getElementById("r-ctx").checked,
      redact_phone: document.getElementById("r-phone").checked,
      redact_id_card: document.getElementById("r-id").checked,
      redact_bank_card: document.getElementById("r-bank").checked,
      redact_email: document.getElementById("r-email").checked,
      redact_secrets: document.getElementById("r-sec").checked,
      redact_url_queries: document.getElementById("r-url").checked,
      redact_address: document.getElementById("r-addr").checked,
      redact_ipv4: document.getElementById("r-ip").checked,
      pseudonymize_contacts: document.getElementById("r-pseudo").checked,
      custom_terms: linesOf("r-custom"),
    },
    schedule: { prompt_time: document.getElementById("sch-time").value || "21:30" },
  };
}

async function saveCfg() {
  const r = await api("/api/config", collectCfg());
  if (r.ok) { fillForm(r.config); document.getElementById("a-key").value = ""; document.getElementById("a-comm-key").value = ""; toast("配置已保存"); }
  else toast("保存失败: " + (r.error || ""));
}

function setBusyButtons(busy) {
  ["btn-dry", "btn-sync", "btn-full", "btn-stt", "btn-dec", "btn-dec-cap"].forEach(id => {
    const el = document.getElementById(id);
    if (el) el.disabled = busy;
  });
  document.getElementById("btn-cancel").classList.toggle("hide", !busy);
}

function renderSummary(res) {
  const fold = document.getElementById("summary-fold");
  if (!res || (!Array.isArray(res.top_sessions) && !Array.isArray(res.redaction_samples))) {
    fold.classList.add("hide");
    return;
  }
  const tops = res.top_sessions || [];
  const samples = res.redaction_samples || [];
  if (!tops.length && !samples.length) {
    fold.classList.add("hide");
    return;
  }
  fold.classList.remove("hide");
  const maxCnt = Math.max(1, ...tops.map(x => Number(x.count || 0)));
  document.getElementById("top-sessions").innerHTML = tops.length
    ? tops.slice(0, 10).map(x => {
        const pct = Math.max(2, Math.round((Number(x.count || 0) / maxCnt) * 100));
        return `<div class="sess-bar"><span class="sess-name" title="${esc(x.name)}">${esc(x.name)}</span><div class="sess-track"><div class="sess-fill" style="width:${pct}%"></div></div><span class="sess-cnt">${Number(x.count || 0).toLocaleString()}</span></div>`;
      }).join("")
    : `<div class="note">暂无会话统计</div>`;

  document.getElementById("red-samples").innerHTML = samples.length
    ? `<table><thead><tr><th>会话</th><th>脱敏前</th><th>脱敏后</th></tr></thead><tbody>` +
      samples.map(s => `<tr><td>${esc(s.session)}</td><td class="before-cell">${esc(s.before)}</td><td class="after-cell">${esc(s.after)}</td></tr>`).join("") +
      `</tbody></table>`
    : `<div class="note">未命中敏感信息，无需替换。</div>`;
}

function renderRedactionChips(hitsObj) {
  const el = document.getElementById("red-chips");
  const entries = Object.entries(hitsObj || {}).filter(([, v]) => Number(v) > 0);
  if (!entries.length) {
    el.classList.add("hide");
    el.innerHTML = "";
    return;
  }
  el.classList.remove("hide");
  el.innerHTML = `<span class="note" style="align-self:center">脱敏命中明细：</span>` +
    entries.map(([k, v]) => `<span class="chip">${esc(RED_LABELS[k] || k)} ${Number(v).toLocaleString()}</span>`).join("");
}

function renderJob(job) {
  if (!job) return;
  const isNew = job.job_id !== _lastJobId;
  if (isNew) {
    _lastJobId = job.job_id;
    _lastLogSeq = 0;
    _logLinesCache = [];
    document.getElementById("log-box").innerHTML = "";
  }

  const running = job.status === "running";
  const wasRunning = _activeJobRunning;
  _activeJobRunning = running;
  setBusyButtons(running);

  document.getElementById("prog-title").textContent = job.title || "任务";
  const badge = document.getElementById("prog-badge");
  const stMap = { running: "进行中", done: "已完成", cancelled: "已安全停止", error: "执行出错" };
  badge.className = "status-tag " + (job.status || "");
  badge.textContent = stMap[job.status] || "空闲";

  const m = job.metrics || {};
  document.getElementById("prog-elapsed").textContent = "耗时 " + fmtSec(m.elapsed_sec || 0);

  // Header live pill
  const pill = document.getElementById("live-pill");
  const pillDot = document.getElementById("live-dot");
  const pillTxt = document.getElementById("live-pill-txt");
  pill.classList.add("show");
  pill.classList.remove("ok", "warn", "err");
  pillDot.classList.toggle("pulse", running);
  if (running) {
    const pctTxt = job.indeterminate ? "执行中" : (Number(job.overall_pct || 0).toFixed(1) + "%");
    const rateTxt = m.rate_msg_per_sec > 0 ? (" · " + Math.round(m.rate_msg_per_sec).toLocaleString() + " 条/秒") : "";
    const etaTxt = m.eta_sec != null ? (" · 剩余 " + fmtSec(m.eta_sec)) : "";
    pillTxt.textContent = `${job.phase_label || "运行中"} ${pctTxt}${rateTxt}${etaTxt}`;
  } else if (job.status === "done") {
    pill.classList.add("ok");
    pillTxt.textContent = `${job.title} · 已完成`;
  } else if (job.status === "cancelled") {
    pill.classList.add("warn");
    pillTxt.textContent = `${job.title} · 已停止`;
  } else {
    pill.classList.add("err");
    pillTxt.textContent = `${job.title} · 有异常`;
  }

  // Stepper removed in simplified view (kept null-safe)
  const stepper = document.getElementById("stepper");
  const steps = job.steps || [];
  if (stepper && steps.length > 0) {
    stepper.style.gridTemplateColumns = `repeat(${Math.min(7, Math.max(2, steps.length))}, 1fr)`;
    stepper.innerHTML = steps.map((s, idx) => {
      let ico = String(idx + 1);
      if (s.status === "done") ico = "✓";
      else if (s.status === "skipped") ico = "–";
      else if (s.status === "error") ico = "!";
      else if (s.status === "running") ico = "●";
      return `<div class="step ${esc(s.status)}"><div class="s-top"><span class="s-ico">${ico}</span><span>${esc(s.label)}</span></div><div class="s-sub" title="${esc(s.detail || "")}">${esc(s.detail || (s.status === "pending" ? "待执行" : ""))}</div></div>`;
    }).join("");
  }

  // Primary bar
  const mainFill = document.getElementById("main-bar-fill");
  const pctNum = Number(job.overall_pct || 0);
  mainFill.className = "bar-fill";
  if (running) {
    mainFill.classList.add("running");
    if (job.indeterminate) mainFill.classList.add("indet");
  } else if (job.status === "done") mainFill.classList.add("done");
  else if (job.status === "error") mainFill.classList.add("err");
  else if (job.status === "cancelled") mainFill.classList.add("warn");
  mainFill.style.width = job.indeterminate ? "36%" : (Math.max(0, Math.min(100, pctNum)).toFixed(1) + "%");
  document.getElementById("main-bar-label").textContent = job.phase_label || "-";
  document.getElementById("main-bar-pct").textContent = job.indeterminate ? "处理中…" : (pctNum.toFixed(1) + "%");

  // Live detail text
  const detEl = document.getElementById("detail-text");
  detEl.style.color = job.status === "done" ? "#a7f3d0" : job.status === "cancelled" ? "#fde68a" : job.status === "error" ? "#fda4af" : "#cbd5e1";
  detEl.textContent = job.detail || "-";

  // Telemetry tiles
  const totMsgs = m.messages_total ? Number(m.messages_total).toLocaleString() : "-";
  document.getElementById("m-msgs").textContent = `${Number(m.messages_scanned || 0).toLocaleString()} / ${totMsgs}`;
  document.getElementById("m-write").textContent = `${Number(m.inserted || 0).toLocaleString()} / ${Number(m.updated || 0).toLocaleString()} / ${Number(m.skipped || 0).toLocaleString()}`;
  document.getElementById("m-rate").textContent = m.rate_msg_per_sec > 0 ? (`${Math.round(m.rate_msg_per_sec).toLocaleString()} 条/秒`) : "-";
  document.getElementById("m-eta").textContent = running ? (m.eta_sec != null ? fmtSec(m.eta_sec) : "计算中…") : (job.status === "done" ? "已完成" : "-");
  document.getElementById("m-vt-red").textContent = `${Number(m.voice_transcripts || 0).toLocaleString()} / ${Number(m.redaction_hits_total || 0).toLocaleString()}`;
  document.getElementById("m-batch").textContent = `${Number(m.batches_sent || 0).toLocaleString()} / ${Number(m.batches_failed || 0).toLocaleString()}`;

  const decBadge = document.getElementById("decision-badge");
  if (m.chosen_mode === "archive") {
    const rb = Number(m.raw_bytes || 0), gb = Number(m.archive_bytes || 0);
    const pctSave = rb > 0 ? ((1 - gb / rb) * 100).toFixed(1) : "0.0";
    const fmtB = n => n >= 1048576 ? (n / 1048576).toFixed(1) + " MB" : (n / 1024).toFixed(0) + " KB";
    const ratioTxt = rb > 0 ? ` · 压缩 ${fmtB(rb)} → ${fmtB(gb)}（省 ${pctSave}%）` : "";
    decBadge.classList.remove("hide");
    decBadge.textContent = `📦 分卷压缩打包模式：已完成 ${m.chunks_done || 0}/${m.chunks_total || 0} 包${ratioTxt}`;
  } else if (m.chosen_mode === "stream") {
    decBadge.classList.remove("hide");
    decBadge.textContent = `🔄 轻量流式直传模式：数据量低于打包阈值，直接逐批推送`;
  } else {
    decBadge.classList.add("hide");
  }

  renderRedactionChips(m.redaction_hits || {});

  // Append incremental log lines
  const newLogs = job.logs || [];
  if (newLogs.length > 0) {
    const box = document.getElementById("log-box");
    const frag = document.createDocumentFragment();
    for (const ln of newLogs) {
      if (ln.seq <= _lastLogSeq) continue;
      _lastLogSeq = ln.seq;
      _logLinesCache.push(`[${ln.ts}] ${ln.msg}`);
      const row = document.createElement("div");
      row.className = "log-ln";
      row.innerHTML = `<span class="log-ts">${esc(ln.ts)}</span><span class="log-msg ${esc(ln.level || "info")}">${esc(ln.msg)}</span>`;
      frag.appendChild(row);
    }
    box.appendChild(frag);
    if (document.getElementById("log-auto").checked) {
      box.scrollTop = box.scrollHeight;
    }
  }

  // Mirror decrypt output
  if (job.kind === "decrypt") {
    document.getElementById("dec-prog").classList.toggle("hide", !running);
    document.getElementById("dec-prog-lbl").textContent = job.detail || "正在执行解密…";
    document.getElementById("dec-prog-elapsed").textContent = fmtSec(m.elapsed_sec || 0);
    if (_logLinesCache.length) {
      document.getElementById("dec-out").textContent = _logLinesCache.slice(-60).join("\n");
    }
  } else {
    document.getElementById("dec-prog").classList.add("hide");
  }

  if (job.result) {
    _lastJobResult = job.result;
    document.getElementById("raw-json").textContent = JSON.stringify(job.result, null, 2);
    renderSummary(job.result);
  }

  if (wasRunning && !running) {
    if (job.status === "done") toast(`✅ ${job.title} 完成`);
    else if (job.status === "cancelled") toast(`⏹ ${job.title} 已安全停止`);
    else toast(`⚠️ ${job.title} 存在异常，请查看日志`);
    refreshStatus();
  }
}

function schedulePoll(ms) {
  clearTimeout(_pollTimer);
  _pollTimer = setTimeout(pollJob, ms);
}

async function pollJob() {
  try {
    const r = await api(`/api/jobs/current?since=${_lastLogSeq}`);
    if (r && r.job) {
      renderJob(r.job);
      schedulePoll(r.job.status === "running" ? 280 : 3000);
      return;
    }
  } catch (_) {}
  schedulePoll(3000);
}

async function refreshStatus() {
  const r = await api("/api/status");
  document.getElementById("k-dec").textContent = r.local_decrypted_ok ? "已就绪" : "未找到";
  document.getElementById("k-dec").className = "v " + (r.local_decrypted_ok ? "ok" : "warn");
  document.getElementById("k-dec-sub").textContent = r.local_decrypted_dir ? r.local_decrypted_dir.split(/[\\/]/).pop() : "请在解密页配置";
  document.getElementById("sch-out").textContent = JSON.stringify(r.stt, null, 2);
  const sttObj = r.stt || {};
  const depBox = document.getElementById("stt-dep-pills");
  if (depBox) {
    const pill = (label, ok) => `<span class="dep-pill ${ok ? "ok" : "miss"}">${ok ? "✓" : "○"} ${esc(label)}</span>`;
    depBox.innerHTML = [
      pill("pilk", !!sttObj.pilk_available),
      pill("sherpa-onnx", !!sttObj.sherpa_available),
      pill("SenseVoice 模型", !!sttObj.sensevoice_ready),
      pill("whisper-cli", !!sttObj.cli_available),
      `<span class="dep-pill">缓存 ${Number(sttObj.cached_entries || 0).toLocaleString()} 条</span>`,
    ].join("");
  }
  if (r.last_sync_at) {
    const d = new Date(r.last_sync_at * 1000);
    document.getElementById("k-last-sub").textContent = "上次同步：" + d.toLocaleString();
  }
  if (!_lastJobResult && r.last_run_summary && Object.keys(r.last_run_summary).length > 0) {
    renderSummary(r.last_run_summary);
    document.getElementById("raw-json").textContent = JSON.stringify(r.last_run_summary, null, 2);
  }
  if (r.server_status && !r.server_error) {
    document.getElementById("k-srv").textContent = "在线 ✓";
    document.getElementById("k-srv").className = "v ok";
    const rp = r.server_status.redaction_policy;
    const rpTxt = rp && typeof rp === "object" ? (rp.enabled ? (rp.level || "开启") : ("关闭 (" + (rp.level || "none") + ")")) : (rp || "-");
    document.getElementById("k-srv-sub").textContent = "策略: " + rpTxt;
    document.getElementById("k-msg").textContent = (r.server_status.messages || 0).toLocaleString();
    document.getElementById("k-msg-sub").textContent = (r.server_status.sessions || 0).toLocaleString() + " 个会话";
    document.getElementById("k-disk").textContent = (r.server_status.disk_free_bytes / 1073741824).toFixed(1) + " GB";
    document.getElementById("srv-media-en").checked = !!(r.server_status.media_settings || {}).media_enabled;
    document.getElementById("srv-media-quota").value = (r.server_status.media_settings || {}).media_quota_mb || 1024;
    document.getElementById("srv-json").textContent = JSON.stringify(r.server_status, null, 2);
    document.getElementById("key-out").textContent = JSON.stringify(r.keys || [], null, 2);
    refreshAuthCenter();
  } else {
    document.getElementById("k-srv").textContent = "未连接";
    document.getElementById("k-srv").className = "v warn";
    document.getElementById("k-srv-sub").textContent = r.server_error ? r.server_error.slice(0, 28) : "请配置地址与 Key";
    document.getElementById("srv-json").textContent = r.server_error || "尚未配置 Admin Key 或服务器不可达";
  }
}

function syncQuickMode() {
  document.getElementById("a-mode").value = document.getElementById("quick-sync-mode").value;
}

function applyQuickSource() {
  saveCfg();
}

function applyQuickScope() {
  const v = document.getElementById("quick-scope").value;
  document.getElementById("s-priv").checked = (v === "both" || v === "private");
  document.getElementById("s-grp").checked = (v === "both" || v === "group");
}

async function runSttSync() {
  await saveCfg();
  const v = document.getElementById("quick-scope").value;
  const r = await api("/api/stt-sync", { scope: v, push: true });
  if (!r.ok) return toast(r.error || "启动语音转写失败");
  if (r.job) renderJob(r.job);
  schedulePoll(250);
  toast("已启动离线语音转文字任务（仅回传文字，不上传音频）");
}

async function runSync(dry, full) {
  await saveCfg();
  const r = await api("/api/sync", { dry_run: dry, full_rescan: full, async: true });
  if (!r.ok) {
    toast(r.error || "启动失败");
    return;
  }
  if (r.job) renderJob(r.job);
  schedulePoll(200);
}

async function cancelJob() {
  const r = await api("/api/jobs/cancel", { job_id: _lastJobId });
  toast(r.ok ? "正在等待当前批次结束后安全停止…" : (r.error || "无法停止"));
}

function copyLogs() {
  const text = _logLinesCache.join("\n");
  if (!text) return toast("暂无日志");
  if (navigator.clipboard && navigator.clipboard.writeText) {
    navigator.clipboard.writeText(text).then(() => toast("日志已复制"));
  } else {
    toast("请手动选中日志复制");
  }
}

function clearLogView() {
  document.getElementById("log-box").innerHTML = "";
  _logLinesCache = [];
}

function toggleRawJson() {
  document.getElementById("fold-logs").open = true;
  document.getElementById("raw-json").classList.toggle("hide");
}

async function testRedact() {
  const r = await api("/api/redact-test", { text: document.getElementById("r-test-in").value, policy: collectCfg().redaction });
  document.getElementById("r-test-out").textContent = r.output + "\n\n命中: " + JSON.stringify(r.hits);
}

async function pushServerRedaction(applyNow) {
  const pol = collectCfg().redaction;
  if (applyNow) {
    const r = await api("/api/control", { action: "apply_redaction", policy: pol, async: true });
    if (r.ok && r.job) {
      renderJob(r.job);
      switchTab("overview");
      schedulePoll(250);
      toast("已启动云端存量重跑脱敏任务");
      return;
    }
    toast("失败: " + (r.error || ""));
    return;
  }
  const r = await api("/api/control", { action: "set_redaction", policy: pol });
  document.getElementById("srv-json").textContent = JSON.stringify(r, null, 2);
  toast(r.ok !== false ? "服务器脱敏策略已更新" : ("失败: " + (r.error || "")));
  refreshStatus();
}

async function saveSrvMedia() {
  await api("/api/control", { action: "media_settings", media_enabled: document.getElementById("srv-media-en").checked, media_quota_mb: Number(document.getElementById("srv-media-quota").value) });
  toast("已提交服务器媒体设置"); refreshStatus();
}

async function delSession() {
  const sid = document.getElementById("del-sid").value.trim();
  if (!sid || !confirm("确认从云端删除会话 " + sid + " ？")) return;
  const r = await api("/api/control", { action: "delete_session", session_id: sid });
  toast(JSON.stringify(r)); refreshStatus();
}

async function delRange() {
  const d0 = document.getElementById("del-d0").value, d1 = document.getElementById("del-d1").value;
  if (!d0 || !d1 || !confirm("确认删除 " + d0 + " 至 " + d1 + " 的云端记录？")) return;
  const r = await api("/api/control", { action: "delete_range", from_day: d0, to_day: d1 });
  toast(JSON.stringify(r)); refreshStatus();
}

async function delMedia() {
  if (!confirm("确认清空服务器全部已上传媒体？")) return;
  const r = await api("/api/control", { action: "delete_media" });
  toast(JSON.stringify(r)); refreshStatus();
}

async function wipeAll() {
  const c = prompt("危险操作！输入 DELETE 确认清空整个云端数据库：");
  if (c !== "DELETE") return;
  const r = await api("/api/control", { action: "wipe_all", confirm: "DELETE" });
  toast(JSON.stringify(r)); refreshStatus();
}

async function createKey() {
  const label = document.getElementById("new-key-label").value.trim() || "mcp-client";
  const r = await api("/api/control", { action: "create_key", label });
  document.getElementById("key-out").textContent = JSON.stringify(r, null, 2);
  toast("已创建只读 Key（请立即复制保存，之后不再显示明文）");
}

async function runDecrypt(capture) {
  await saveCfg();
  document.getElementById("dec-out").textContent = "正在启动解密任务…";
  const r = await api("/api/decrypt", { allow_key_capture: capture, async: true });
  if (r.ok && r.job) {
    renderJob(r.job);
    schedulePoll(250);
  } else {
    document.getElementById("dec-out").textContent = JSON.stringify(r, null, 2);
    toast(r.error || "解密启动失败");
  }
}

async function probeQQ() {
  document.getElementById("qq-out").textContent = "正在探测 QQ NT 环境…";
  const r = await api("/api/qq/probe", {});
  document.getElementById("qq-out").textContent = JSON.stringify(r, null, 2);
}

async function decryptQQ() {
  await saveCfg();
  document.getElementById("qq-out").textContent = "正在调用 chatlog-keeper 解密 QQ NT…";
  const r = await api("/api/qq/decrypt", { full: document.getElementById("l-dec-mode").value === "full" });
  document.getElementById("qq-out").textContent = JSON.stringify(r, null, 2);
  toast(r.ok ? "QQ 解密完成" : (r.error || "QQ 解密失败"));
}

async function importQQ() {
  const sp = document.getElementById("qq-import-path").value.trim();
  if (!sp) return toast("请先填入 QQ JSON/JSONL 导出路径");
  document.getElementById("qq-out").textContent = "正在导入 QQ 导出数据…";
  const r = await api("/api/qq/import", { path: sp });
  document.getElementById("qq-out").textContent = JSON.stringify(r, null, 2);
  toast(r.ok ? `已导入 QQ 消息 ${r.messages} 条` : (r.error || "导入失败"));
}

async function saveServerProfileManual() {
  const prof = {
    name: document.getElementById("a-prof-name").value.trim() || document.getElementById("a-url").value.trim(),
    base_url: document.getElementById("a-url").value.trim(),
    admin_key: document.getElementById("a-key").value.trim(),
    comm_key: document.getElementById("a-comm-key").value.trim(),
    verify_tls: document.getElementById("a-tls").checked,
    enforce_server_redaction: document.getElementById("a-sred").checked,
    sync_mode: document.getElementById("a-mode").value || "auto",
    archive_threshold: Number(document.getElementById("a-arch-th").value) || 2000,
    archive_chunk_messages: Number(document.getElementById("a-arch-chunk").value) || 25000,
    batch_size: Number(document.getElementById("a-batch").value) || 300,
    throttle_ms: Number(document.getElementById("a-throttle").value) || 50,
    timeout_sec: Number(document.getElementById("a-timeout").value) || 30,
  };
  await saveCfg();
  const r = await api("/api/server-profile/import", { profile: prof, keep_secrets: true });
  if (r.ok) { fillForm(r.config); toast("已保存服务器配置并连接"); refreshStatus(); }
  else toast("保存失败: " + (r.error || ""));
}

async function selectServerProfile() {
  const name = document.getElementById("a-prof-select").value;
  if (!name) return;
  const r = await api("/api/server-profile/select", { name });
  if (r.ok) { fillForm(r.config); toast("已切换服务器：" + name); refreshStatus(); }
  else toast("切换失败: " + (r.error || ""));
}

function handleProfileFile(inp) {
  const f = inp.files && inp.files[0];
  if (!f) return;
  const reader = new FileReader();
  reader.onload = async () => {
    document.getElementById("prof-json-in").value = String(reader.result || "");
    await importServerProfileText();
    inp.value = "";
  };
  reader.readAsText(f, "utf-8");
}

async function importServerProfileText() {
  const raw = document.getElementById("prof-json-in").value.trim();
  if (!raw) return toast("请先选择 JSON 文件或粘贴配置");
  let obj;
  try { obj = JSON.parse(raw); } catch (e) { return toast("JSON 格式无效: " + e.message); }
  const r = await api("/api/server-profile/import", { profile: obj, keep_secrets: false });
  if (r.ok) {
    fillForm(r.config);
    toast("已导入服务器配置：" + (r.active_profile || ""));
    refreshStatus();
  } else {
    toast("导入失败: " + (r.error || ""));
  }
}

async function exportServerProfile(withSecrets) {
  const r = await api("/api/server-profile/export", {
    name: document.getElementById("a-prof-name").value.trim() || "default",
    include_secrets: !!withSecrets,
  });
  if (!r.ok) return toast("导出失败");
  const txt = JSON.stringify(r.profile, null, 2);
  document.getElementById("prof-json-in").value = txt;
  const blob = new Blob([txt], { type: "application/json" });
  const a = document.createElement("a");
  a.href = URL.createObjectURL(blob);
  a.download = "wechat-sync-server-profile.json";
  a.click();
  setTimeout(() => URL.revokeObjectURL(a.href), 1000);
  toast(withSecrets ? "已导出完整配置（请妥善保管密钥）" : "已导出脱敏配置模板");
}

async function scanBackupUI() {
  const bp = document.getElementById("l-backup").value.trim();
  if (!bp) return toast("请先填入备份文件或目录路径");
  await saveCfg();
  document.getElementById("bk-out").textContent = "正在扫描备份结构…";
  const r = await api("/api/backup/scan", { path: bp });
  document.getElementById("bk-out").textContent = JSON.stringify(r, null, 2);
}

async function restoreBackupUI() {
  const bp = document.getElementById("l-backup").value.trim();
  if (!bp) return toast("请先填入备份文件或目录路径");
  await saveCfg();
  document.getElementById("bk-out").textContent = "正在尝试还原…";
  const r = await api("/api/backup/restore", {
    path: bp,
    imei: document.getElementById("bk-imei").value.trim(),
    uin: document.getElementById("bk-uin").value.trim(),
    rmfh_key_hex: document.getElementById("bk-rmfh-key").value.trim(),
  });
  document.getElementById("bk-out").textContent = JSON.stringify(r, null, 2);
  toast(r.ok ? "备份还原完成" : (r.status === "key_required" ? "4.x 备份需要会话密钥或先在微信恢复" : "还原失败，请查看详情"));
}

async function installSched() {
  const r = await api("/api/schedule", { action: "install", time: document.getElementById("sch-time").value });
  document.getElementById("sch-out").textContent = JSON.stringify(r, null, 2);
  toast(r.ok ? "每日询问提醒已安装" : "安装失败");
}

async function removeSched() {
  const r = await api("/api/schedule", { action: "remove" });
  document.getElementById("sch-out").textContent = JSON.stringify(r, null, 2);
  toast("已取消每日提醒");
}

let _authBundle = null;
let _pairTimer = null;

function _mcpEndpoint() {
  if (_authBundle && _authBundle.mcp_url) return _authBundle.mcp_url;
  const base = ((CFG && CFG.server && CFG.server.base_url) || "").replace(/\/+$/, "");
  return base ? (base + "/mcp") : "https://your-domain.example/wx-mcp/mcp";
}

function renderAiSnippets() {
  const ep = _mcpEndpoint();
  document.getElementById("ai-out-ep").textContent = ep;
  const key = (document.getElementById("ai-key-input").value || "").trim();
  if (!key) {
    document.getElementById("ai-out-url").textContent = "填入 Key 后自动生成专属链接…";
    document.getElementById("ai-out-json").textContent = "填入 Key 后自动生成 MCP.json…";
    return;
  }
  document.getElementById("ai-out-url").textContent = ep + "?key=" + encodeURIComponent(key);
  const fmt = document.getElementById("ai-json-fmt").value;
  let obj;
  if (fmt === "cursor") {
    obj = { mcpServers: { wechat: { type: "streamableHttp", url: ep, headers: { Authorization: "Bearer " + key } } } };
  } else if (fmt === "claude") {
    obj = { mcpServers: { wechat: { command: "npx", args: ["-y", "mcp-remote", ep, "--header", "Authorization:${AUTH_HEADER}"], env: { AUTH_HEADER: "Bearer " + key } } } };
  } else {
    obj = { mcpServers: { wechat: { type: "http", url: ep, headers: { Authorization: "Bearer " + key } } } };
  }
  document.getElementById("ai-out-json").textContent = JSON.stringify(obj, null, 2);
}

function toggleAiKeyVis() {
  const inp = document.getElementById("ai-key-input");
  inp.type = inp.type === "password" ? "text" : "password";
}

function clearAiKey() {
  document.getElementById("ai-key-input").value = "";
  document.getElementById("ai-key-once").textContent = "";
  renderAiSnippets();
}

function copyTextEl(id, msg) {
  const txt = (document.getElementById(id).textContent || "").trim();
  if (!txt || txt.startsWith("填入 Key")) return toast("请先生成或粘贴只读 Key");
  if (navigator.clipboard && navigator.clipboard.writeText) {
    navigator.clipboard.writeText(txt).then(() => toast(msg));
  } else toast("请手动选中文本复制");
}

function downloadMcpJson() {
  const txt = (document.getElementById("ai-out-json").textContent || "").trim();
  if (!txt || txt.startsWith("填入 Key")) return toast("请先生成或粘贴只读 Key");
  const blob = new Blob([txt], { type: "application/json" });
  const a = document.createElement("a");
  a.href = URL.createObjectURL(blob);
  a.download = "mcp.json";
  a.click();
  setTimeout(() => URL.revokeObjectURL(a.href), 1000);
}

function openAdminPortal() {
  const base = ((CFG && CFG.server && CFG.server.base_url) || "").replace(/\/+$/, "");
  if (!base) return toast("请先在「设置与云端」填写服务器地址");
  const target = base.includes("/wx-mcp") ? base.replace(/\/wx-mcp$/, "") + "/wx-admin/" : (base + "/");
  window.location.href = target;
}

async function aiCreateKey() {
  const label = (document.getElementById("ai-key-label").value || "").trim() || "ai-client";
  const ttl = Number(document.getElementById("ai-key-ttl").value) || 0;
  const r = await api("/api/control", { action: "create_key", label, ttl_days: ttl });
  if (r && r.key && r.key.secret) {
    document.getElementById("ai-key-input").value = r.key.secret;
    document.getElementById("ai-key-once").textContent = "⚠️ 新 Key 仅显示本次，已自动填入下方生成器，请立即复制保存。";
    renderAiSnippets();
    refreshAuthCenter();
    toast("只读 Key 已创建并填入");
  } else {
    toast("创建失败: " + (r.error || ""));
  }
}

async function genPairCode() {
  const r = await api("/api/control", { action: "create_pair_code", label: "桌面助手配对" });
  if (!r || !r.pair_code) return toast("生成配对码失败: " + (r && r.error || ""));
  document.getElementById("pair-box").classList.remove("hide");
  document.getElementById("pair-code-val").textContent = r.pair_code;
  let left = Number(r.expires_in || 300);
  clearInterval(_pairTimer);
  const tick = () => {
    document.getElementById("pair-countdown").textContent = left > 0 ? (`剩余 ${left} 秒有效`) : "已过期，请重新生成";
    if (left <= 0) clearInterval(_pairTimer);
    left -= 1;
  };
  tick();
  _pairTimer = setInterval(tick, 1000);
  toast("6 位 OAuth 配对码已生成");
}

async function revokeKey(kid) {
  if (!confirm("确认吊销该 Key？关联的 OAuth 令牌也会一并失效。")) return;
  const r = await api("/api/control", { action: "revoke_key", key_id: kid });
  toast(r.revoked ? "已吊销" : ("失败: " + (r.error || "")));
  refreshAuthCenter();
}

async function revokeOAuthToken(tid) {
  if (!confirm("确认吊销此 OAuth 授权令牌？")) return;
  const r = await api("/api/control", { action: "revoke_oauth_token", token_id: tid });
  toast(r.revoked ? "OAuth 令牌已吊销" : ("失败: " + (r.error || "")));
  refreshAuthCenter();
}

async function aiCreateCommKey() {
  const r = await api("/api/control", {
    action: "create_comm_key",
    label: (document.getElementById("ai-ck-label").value || "").trim() || "desktop-comm",
    scope: document.getElementById("ai-ck-scope").value,
    ttl_days: Number(document.getElementById("ai-ck-ttl").value) || 0,
  });
  if (r && r.key && r.key.secret) {
    const once = document.getElementById("ai-ck-once");
    once.classList.remove("hide");
    once.textContent = "⚠️ 新通信密钥（仅显示一次）：" + r.key.secret + "（已自动填入本机高级设置并保存）";
    document.getElementById("a-comm-key").value = r.key.secret;
    await saveCfg();
    refreshAuthCenter();
    toast("通信密钥已创建并写入本机配置");
  } else {
    toast("创建失败: " + ((r && r.error) || ""));
  }
}

async function revokeCommKey(kid) {
  if (!confirm("确认吊销该通信密钥？")) return;
  const r = await api("/api/control", { action: "revoke_comm_key", key_id: kid });
  toast(r.revoked ? "通信密钥已吊销" : ("失败: " + (r.error || "")));
  refreshAuthCenter();
}

async function toggleClientCommPolicy() {
  const req = document.getElementById("ai-req-comm").checked;
  if (req && !confirm("开启后，服务端 /ingest/* 与 /control/* 必须附带有效 X-Comm-Key。\n请先确保本机已配置通信密钥！")) {
    document.getElementById("ai-req-comm").checked = false;
    return;
  }
  await api("/api/control", { action: "comm_key_policy", require_comm_key: req });
  toast(req ? "已开启强制通信密钥校验" : "已关闭强制通信密钥校验");
  refreshAuthCenter();
}

async function refreshAuthCenter() {
  try {
    const r = await api("/api/auth-center");
    if (!r || !r.ok) return;
    _authBundle = r.bundle || null;
    renderAiSnippets();
    if (_authBundle) {
      document.getElementById("ai-oauth-meta").textContent = JSON.stringify({
        mcp_url: _authBundle.mcp_url,
        protected_resource_metadata: _authBundle.protected_resource_metadata,
        authorization_server_metadata: _authBundle.authorization_server_metadata,
        authorization_endpoint: _authBundle.authorization_endpoint,
        token_endpoint: _authBundle.token_endpoint,
        registration_endpoint: _authBundle.registration_endpoint,
        require_comm_key: _authBundle.require_comm_key,
      }, null, 2);
    }
    const toks = r.oauth_tokens || [];
    document.getElementById("ai-oauth-tokens").innerHTML = toks.length
      ? `<table><thead><tr><th>客户端</th><th>调用</th><th>状态</th><th></th></tr></thead><tbody>` +
        toks.map(t => `<tr><td>${esc(t.client_name)}</td><td>${Number(t.use_count || 0)}</td><td>${t.revoked_at ? "已吊销" : "有效"}</td><td>${t.revoked_at ? "" : `<button class="btn sm danger" onclick="revokeOAuthToken('${esc(t.token_id)}')">吊销</button>`}</td></tr>`).join("") +
        `</tbody></table>`
      : `<span class="note">暂无已授权 OAuth 令牌</span>`;
    const ks = r.keys || [];
    document.getElementById("ai-keys-table").innerHTML = ks.length
      ? `<table><thead><tr><th>备注</th><th>末4位</th><th>权限</th><th>调用</th><th></th></tr></thead><tbody>` +
        ks.map(k => `<tr><td>${esc(k.label)}</td><td><code>${esc(k.last4)}</code></td><td>${esc((k.scopes || []).join(","))}</td><td>${Number(k.use_count || 0)}</td><td>${k.revoked_at ? "已吊销" : `<button class="btn sm danger" onclick="revokeKey('${esc(k.key_id)}')">吊销</button>`}</td></tr>`).join("") +
        `</tbody></table>`
      : `<span class="note">暂无 Key</span>`;
    const ckObj = r.comm_keys || { keys: [], require_comm_key: false };
    document.getElementById("ai-req-comm").checked = !!ckObj.require_comm_key;
    const cks = ckObj.keys || [];
    document.getElementById("ai-comm-table").innerHTML = cks.length
      ? `<table><thead><tr><th>备注</th><th>末4位</th><th>范围</th><th>调用</th><th>状态</th><th></th></tr></thead><tbody>` +
        cks.map(k => `<tr><td>${esc(k.label)}</td><td><code>${esc(k.last4)}</code></td><td>${esc(k.scope)}</td><td>${Number(k.use_count || 0)}</td><td>${k.revoked_at ? "已吊销" : "有效"}</td><td>${k.revoked_at ? "" : `<button class="btn sm danger" onclick="revokeCommKey('${esc(k.key_id)}')">吊销</button>`}</td></tr>`).join("") +
        `</tbody></table>`
      : `<span class="note">暂无通信密钥</span>`;
  } catch (_) {}
}

async function refreshPermissions() {
  try {
    const r = await api("/api/permissions");
    if (!r || !r.items) return;
    const labels = { wechat: "微信容器", qq: "QQ 容器", removable_volumes: "可移除宗卷", app_data: "应用数据目录" };
    const statusTxt = { ok: "可读", denied: "无权限", missing: "未检测到", not_applicable: "不适用", error: "异常" };
    const pills = Object.entries(r.items).map(([k, v]) => {
      const ok = v.status === "ok" || v.status === "not_applicable";
      const cls = v.status === "denied" ? "color:#fbbf24;border-color:rgba(251,191,36,.45)" : (ok ? "color:#34d399;border-color:rgba(52,211,153,.4)" : "color:#94a3b8");
      return `<span class="badge" style="${cls}">${esc(labels[k] || k)}：${esc(statusTxt[v.status] || v.status)}</span>`;
    }).join("");
    document.getElementById("perm-pills").innerHTML = pills;
    document.getElementById("perm-guide").textContent = r.guidance || r.summary || "";
    const banner = document.getElementById("perm-banner");
    if (!r.ok) {
      banner.classList.remove("hide");
      document.getElementById("perm-banner-title").textContent = "⚠️ " + (r.summary || "缺少本机数据访问权限");
      document.getElementById("perm-banner-desc").textContent = r.guidance || "";
    } else {
      banner.classList.add("hide");
    }
  } catch (_) {}
}

async function openPermSettings(pane) {
  const r = await api("/api/open-settings", { pane });
  if (r && r.ok) toast("已打开系统设置，请开启对应开关后重启助手");
  else toast("当前平台不支持自动打开或失败: " + ((r && r.error) || ""));
}

(async () => {
  const r = await api("/api/config");
  fillForm(r.config);
  refreshPermissions();
  refreshStatus();
  pollJob();
})();
</script>
</body>
</html>
"""


def _merge_keep_secrets(old_cfg: dict[str, Any], incoming: dict[str, Any]) -> dict[str, Any]:
    merged = json.loads(json.dumps(old_cfg))
    for section in ("server", "local", "scope", "redaction", "schedule"):
        if section in incoming and isinstance(incoming[section], dict):
            if section == "scope" and isinstance(incoming[section].get("media_sync"), dict):
                merged["scope"]["media_sync"].update(incoming[section]["media_sync"])
                copy_s = {k: v for k, v in incoming[section].items() if k != "media_sync"}
                merged["scope"].update(copy_s)
            elif section == "local" and isinstance(incoming[section].get("media_extract"), dict):
                merged["local"].setdefault("media_extract", {}).update(incoming[section]["media_extract"])
                copy_l = {k: v for k, v in incoming[section].items() if k != "media_extract"}
                for k, v in copy_l.items():
                    if k == "key_hex" and not str(v or "").strip():
                        continue
                    merged["local"][k] = v
            else:
                for k, v in incoming[section].items():
                    if section == "server" and k in ("admin_key", "comm_key") and not str(v or "").strip():
                        continue
                    if section == "local" and k == "key_hex" and not str(v or "").strip():
                        continue
                    merged[section][k] = v
    return merged


def _find_app_browser() -> str | None:
    """Locate a Chromium-based browser capable of frameless standalone `--app=` windows."""
    candidates: list[str] = []
    if os.name == "nt":
        for root in (
            os.environ.get("ProgramFiles(x86)", ""),
            os.environ.get("ProgramFiles", ""),
            os.environ.get("LOCALAPPDATA", ""),
        ):
            if root:
                candidates.extend([
                    os.path.join(root, "Microsoft", "Edge", "Application", "msedge.exe"),
                    os.path.join(root, "Google", "Chrome", "Application", "chrome.exe"),
                    os.path.join(root, "BraveSoftware", "Brave-Browser", "Application", "brave.exe"),
                ])
    elif sys.platform == "darwin":
        candidates.extend([
            "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
            "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
            "/Applications/Chromium.app/Contents/MacOS/Chromium",
            "/Applications/Brave Browser.app/Contents/MacOS/Brave Browser",
        ])
    else:
        for name in ("microsoft-edge", "google-chrome", "chromium", "chromium-browser", "brave-browser"):
            hit = shutil.which(name)
            if hit:
                return hit
    for cand in candidates:
        if cand and os.path.isfile(cand):
            return cand
    return None


def _launch_app_mode_browser(url: str) -> subprocess.Popen[Any] | None:
    exe = _find_app_browser()
    if not exe:
        return None
    profile_dir = config.default_config_dir() / "window-profile"
    profile_dir.mkdir(parents=True, exist_ok=True)
    cmd = [
        exe,
        f"--app={url}",
        "--window-size=1180,840",
        "--new-window",
        f"--user-data-dir={profile_dir}",
        "--no-first-run",
        "--no-default-browser-check",
    ]
    kw: dict[str, Any] = {"stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL}
    if os.name == "nt":
        kw["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        return subprocess.Popen(cmd, **kw)
    except OSError:
        return None


def _try_run_pywebview(url: str, srv: ThreadingHTTPServer) -> bool:
    """Use native WebView2/Cocoa/GTK window when pywebview is installed."""
    try:
        import webview  # type: ignore
    except Exception:
        return False

    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        webview.create_window(
            "微信云同步助手",
            url=url,
            width=1180,
            height=840,
            min_size=(920, 640),
            background_color="#0b0f19",
        )
        webview.start()
        return True
    finally:
        srv.shutdown()
        srv.server_close()


def serve_ui(*, host: str = "127.0.0.1", port: int = 8799, open_browser: bool = True, window_mode: str = "auto") -> int:
    csrf = secrets.token_urlsafe(24)
    job_mgr = jobs.JobManager()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args: Any) -> None:
            return

        def _check_local(self) -> bool:
            host_hdr = (self.headers.get("Host") or "").split(":")[0]
            if host_hdr not in ("127.0.0.1", "localhost", ""):
                return False
            origin = self.headers.get("Origin") or ""
            if origin and not (origin.startswith("http://127.0.0.1") or origin.startswith("http://localhost")):
                return False
            return True

        def _reply_json(self, code: int, payload: dict[str, Any]) -> None:
            raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(raw)

        def _read_json(self) -> dict[str, Any]:
            ln = int(self.headers.get("Content-Length", "0") or 0)
            if ln <= 0 or ln > 4 * 1024 * 1024:
                return {}
            return json.loads(self.rfile.read(ln).decode("utf-8"))

        def do_GET(self) -> None:
            if not self._check_local():
                self._reply_json(403, {"error": "forbidden_host"})
                return
            parsed = urlsplit(self.path)
            path = parsed.path
            if path == "/":
                raw = HTML_PAGE.replace("__CSRF__", csrf).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
                return
            if path == "/api/config":
                self._reply_json(200, {"ok": True, "config": config.public_config_view(config.load_config())})
                return
            if path == "/api/permissions":
                self._reply_json(200, permissions.check_permissions(config.load_config()))
                return
            if path == "/api/jobs/current":
                qs = parse_qs(parsed.query)
                try:
                    since = int((qs.get("since") or ["0"])[0])
                except ValueError:
                    since = 0
                self._reply_json(200, {"ok": True, "job": job_mgr.snapshot(since_seq=since)})
                return
            if path == "/api/auth-center":
                cfg = config.load_config()
                if not (cfg["server"].get("base_url") and cfg["server"].get("admin_key")):
                    self._reply_json(200, {"ok": False, "error": "server_not_configured"})
                    return
                try:
                    cli = server_control.ServerClient(cfg)
                    self._reply_json(200, {
                        "ok": True,
                        "bundle": cli.auth_bundle(),
                        "keys": cli.list_keys().get("keys", []),
                        "oauth_clients": cli.list_oauth_clients().get("clients", []),
                        "oauth_tokens": cli.list_oauth_tokens().get("tokens", []),
                        "comm_keys": cli.list_comm_keys(),
                    })
                except Exception as exc:
                    self._reply_json(200, {"ok": False, "error": str(exc)})
                return
            if path == "/api/status":
                cfg = config.load_config()
                st = config.load_state()
                dec = wechat_local.find_decrypted_dir(cfg)
                out: dict[str, Any] = {
                    "ok": True,
                    "local_decrypted_ok": dec is not None,
                    "local_decrypted_dir": str(dec) if dec else "",
                    "stt": voice_stt.stt_status(cfg),
                    "last_sync_at": int(st.get("last_sync_at") or 0),
                    "last_run_summary": st.get("last_run_summary") or {},
                    "server_status": None,
                    "keys": [],
                    "server_error": "",
                }
                if cfg["server"].get("base_url") and cfg["server"].get("admin_key"):
                    try:
                        cli = server_control.ServerClient(cfg)
                        out["server_status"] = cli.status()
                        out["keys"] = cli.list_keys().get("keys", [])
                    except Exception as exc:
                        out["server_error"] = str(exc)
                self._reply_json(200, out)
                return
            self._reply_json(404, {"error": "not_found"})

        def do_POST(self) -> None:
            if not self._check_local() or self.headers.get("X-CSRF-Token") != csrf:
                self._reply_json(403, {"error": "csrf_or_host_denied"})
                return
            path = urlsplit(self.path).path
            body = self._read_json()
            if path == "/api/config":
                merged = _merge_keep_secrets(config.load_config(), body)
                config.save_config(merged)
                self._reply_json(200, {"ok": True, "config": config.public_config_view(config.load_config())})
                return
            if path == "/api/redact-test":
                det = redaction.detect_sensitive(str(body.get("text") or ""), None, body.get("policy"), apply_redact=True)
                self._reply_json(200, {"output": det["text"], "hits": det["hits"], "tags": det["tags"], "risk": det["risk"]})
                return
            if path == "/api/jobs/cancel":
                self._reply_json(200, job_mgr.cancel(str(body.get("job_id") or "")))
                return
            if path == "/api/stt-sync":
                cfg = config.load_config()
                sc = str(body.get("scope") or "both")
                kinds = ("私聊",) if sc == "private" else (("群聊",) if sc == "group" else ("私聊", "群聊"))
                push = bool(body.get("push", True))
                steps = [
                    {"key": "scan", "label": "扫描语音库"},
                    {"key": "stt", "label": "离线转文字"},
                    {"key": "upload", "label": "仅回传文字"},
                ]
                ok, payload = job_mgr.start(
                    kind="stt",
                    title=f"离线语音转文字（{' → '.join(kinds)} · 不上传音频）",
                    steps=steps,
                    worker=lambda h: voice_stt.transcribe_from_media_dbs(cfg, kinds=kinds, push_to_cloud=push, job=h),
                )
                self._reply_json(200 if ok else 409, payload)
                return
            if path == "/api/sync":
                cfg = config.load_config()
                dry = bool(body.get("dry_run", True))
                full = bool(body.get("full_rescan", False))
                if not body.get("async", False):
                    res = sync_engine.run_sync(cfg, dry_run=dry, full_rescan=full)
                    self._reply_json(200, res)
                    return
                use_snap = bool((cfg.get("local") or {}).get("snapshot_before_read", True))
                media_en = bool(((cfg.get("scope") or {}).get("media_sync") or {}).get("enabled"))
                title = "脱敏预演 (Dry-Run)" if dry else ("全量重扫校验同步" if full else "增量同步到云端")
                steps = sync_engine.sync_steps_definition(dry_run=dry, use_snapshot=use_snap, media_enabled=media_en)
                ok, payload = job_mgr.start(
                    kind="preview" if dry else "sync",
                    title=title,
                    steps=steps,
                    worker=lambda h: sync_engine.run_sync(cfg, dry_run=dry, full_rescan=full, job=h),
                )
                self._reply_json(200 if ok else 409, payload)
                return
            if path == "/api/decrypt":
                cfg = config.load_config()
                allow_cap = bool(body.get("allow_key_capture", False))
                if not body.get("async", False):
                    res = wechat_local.run_decrypt_pipeline(cfg, allow_key_capture=allow_cap)
                    self._reply_json(200, res)
                    return
                steps = [
                    {"key": "key_capture", "label": "提取密钥" if allow_cap else "跳过取钥"},
                    {"key": "decrypt", "label": "解密数据库"},
                    {"key": "verify", "label": "校验结果"},
                ]

                def _dec_worker(h: jobs.JobHandle) -> dict[str, Any]:
                    h.update(indeterminate=True, overall_pct=20.0, phase_label="密钥与解密准备")
                    if allow_cap:
                        h.set_step("key_capture", "running", "请留意系统权限/微信提示")
                    else:
                        h.set_step("key_capture", "skipped", "使用缓存密钥")
                    res = wechat_local.run_decrypt_pipeline(
                        cfg,
                        allow_key_capture=allow_cap,
                        log_cb=lambda ln: h.log(ln, "info"),
                        phase_cb=lambda ph, desc: (
                            h.set_step("key_capture", "done", "密钥步骤完成") if ph == "decrypt" and allow_cap else None,
                            h.set_step(ph if ph in ("key_capture", "decrypt") else "decrypt", "running", desc),
                            h.update(phase=ph, phase_label=desc, detail=desc, indeterminate=True),
                        ),
                        cancel_event=h.cancel_event,
                    )
                    if res.get("ok"):
                        h.set_step("decrypt", "done", "解密成功", 100.0)
                        h.set_step("verify", "done", "已完成校验", 100.0)
                        h.update(detail="解密完成，已可回到「总览与同步」刷新状态并开始同步。")
                    elif res.get("cancelled"):
                        h.set_step("decrypt", "skipped", "已停止")
                    else:
                        h.set_step("decrypt", "error", "存在错误")
                    return res

                ok, payload = job_mgr.start(
                    kind="decrypt",
                    title="提取密钥并解密数据库" if allow_cap else "使用缓存密钥解密刷新",
                    steps=steps,
                    worker=_dec_worker,
                )
                self._reply_json(200 if ok else 409, payload)
                return
            if path == "/api/server-profile/import":
                cfg = config.load_config()
                try:
                    config.apply_server_profile(cfg, body.get("profile") or {}, keep_existing_secrets=bool(body.get("keep_secrets", True)))
                    config.save_config(cfg)
                    self._reply_json(200, {"ok": True, "active_profile": cfg["active_profile"], "config": config.public_config_view(config.load_config())})
                except Exception as exc:
                    self._reply_json(400, {"ok": False, "error": str(exc)})
                return
            if path == "/api/server-profile/export":
                cfg = config.load_config()
                prof = config.export_server_profile(cfg, name=str(body.get("name") or "default"), include_secrets=bool(body.get("include_secrets", False)))
                self._reply_json(200, {"ok": True, "profile": prof})
                return
            if path == "/api/server-profile/select":
                cfg = config.load_config()
                name = str(body.get("name") or "")
                hit = next((p for p in (cfg.get("server_profiles") or []) if isinstance(p, dict) and p.get("name") == name), None)
                if hit is None:
                    self._reply_json(404, {"ok": False, "error": "未找到该服务器配置"})
                    return
                config.apply_server_profile(cfg, hit, keep_existing_secrets=True)
                config.save_config(cfg)
                self._reply_json(200, {"ok": True, "config": config.public_config_view(config.load_config())})
                return
            if path == "/api/qq/probe":
                self._reply_json(200, qq_local.probe_qq(config.load_config()))
                return
            if path == "/api/open-settings":
                self._reply_json(200, permissions.open_settings_pane(str(body.get("pane") or "files")))
                return
            if path == "/api/qq/import":
                self._reply_json(200, qq_local.import_qq_export(str(body.get("path") or "")))
                return
            if path == "/api/qq/decrypt":
                cfg = config.load_config()
                self._reply_json(200, qq_local.run_qq_decrypt(cfg, full=bool(body.get("full", False)), media_opts=cfg["local"].get("media_extract")))
                return
            if path == "/api/backup/scan":
                p = str(body.get("path") or "").strip()
                self._reply_json(200, backup_restore.scan_backup(p, after_ts=int(body.get("after_ts") or 0)))
                return
            if path == "/api/backup/restore":
                p = str(body.get("path") or "").strip()
                kind = backup_restore.detect_backup(Path(p)) if p else "unknown"
                if kind == "xb_sqlite":
                    res = backup_restore.restore_xb_backup(p, imei=str(body.get("imei") or ""), uin=str(body.get("uin") or ""))
                else:
                    res = backup_restore.restore_rmfh_backup(
                        p,
                        key_hex=str(body.get("rmfh_key_hex") or ""),
                        after_ts=int(body.get("after_ts") or 0),
                    )
                self._reply_json(200, res)
                return
            if path == "/api/schedule":
                act = body.get("action")
                if act == "install":
                    res = scheduler.install_daily_prompt(str(body.get("time") or "21:30"))
                else:
                    res = scheduler.remove_daily_prompt()
                self._reply_json(200, res)
                return
            if path == "/api/control":
                cfg = config.load_config()
                cli = server_control.ServerClient(cfg)
                act = body.get("action")
                try:
                    if act == "set_redaction":
                        res = cli.set_redaction(body.get("policy") or {})
                    elif act == "apply_redaction":
                        pol = body.get("policy")
                        if body.get("async", False):
                            steps = [
                                {"key": "submit", "label": "提交策略"},
                                {"key": "rewrite", "label": "云端重跑脱敏"},
                                {"key": "verify", "label": "完成确认"},
                            ]

                            def _red_worker(h: jobs.JobHandle) -> dict[str, Any]:
                                h.set_step("submit", "done", "已发送策略", 100.0)
                                h.set_step("rewrite", "running", "服务器正在重跑存量消息…")
                                h.update(phase="rewrite", phase_label="云端存量重跑脱敏", indeterminate=True, detail="正在请求服务器对全部已存消息重新应用脱敏规则，请稍候…")
                                h.log("向服务器发送存量重跑脱敏指令…", "info")
                                out_r = cli.apply_redaction(pol)
                                h.set_step("rewrite", "done", "服务器处理完成", 100.0)
                                h.set_step("verify", "done", "已完成", 100.0)
                                changed = out_r.get("updated") or out_r.get("changed") or 0
                                h.update(detail=f"服务器存量重跑脱敏完成（处理更新 {changed} 条）。")
                                h.log(f"服务器返回：{json.dumps(out_r, ensure_ascii=False)}", "ok")
                                return out_r

                            ok, payload = job_mgr.start(
                                kind="apply_redaction",
                                title="云端存量重跑脱敏",
                                steps=steps,
                                worker=_red_worker,
                            )
                            self._reply_json(200 if ok else 409, payload)
                            return
                        res = cli.apply_redaction(pol)
                    elif act == "media_settings":
                        res = cli.set_media_settings(body)
                    elif act == "delete_session":
                        res = cli.delete_session(str(body.get("session_id") or ""))
                    elif act == "delete_range":
                        res = cli.delete_range(str(body.get("from_day") or ""), str(body.get("to_day") or ""))
                    elif act == "delete_media":
                        res = cli.delete_media()
                    elif act == "wipe_all":
                        res = cli.wipe_all(str(body.get("confirm") or ""))
                    elif act == "create_key":
                        res = cli.create_key(str(body.get("label") or "mcp-client"), ["read"], ttl_days=int(body.get("ttl_days") or 0))
                    elif act == "revoke_key":
                        res = cli.revoke_key(str(body.get("key_id") or ""))
                    elif act == "create_pair_code":
                        res = cli.create_pair_code(str(body.get("label") or "桌面助手配对"))
                    elif act == "revoke_oauth_token":
                        res = cli.revoke_oauth_token(str(body.get("token_id") or ""))
                    elif act == "create_comm_key":
                        res = cli.create_comm_key(str(body.get("label") or "comm-key"), str(body.get("scope") or "all"), int(body.get("ttl_days") or 0))
                    elif act == "revoke_comm_key":
                        res = cli.revoke_comm_key(str(body.get("key_id") or ""))
                    elif act == "comm_key_policy":
                        res = cli.set_comm_key_policy(bool(body.get("require_comm_key", False)))
                    else:
                        self._reply_json(400, {"error": "unknown_action"})
                        return
                    self._reply_json(200, res)
                except Exception as exc:
                    self._reply_json(400, {"ok": False, "error": str(exc)})
                return
            self._reply_json(404, {"error": "not_found"})

    srv = None
    for candidate in range(port, port + 20):
        try:
            srv = ThreadingHTTPServer((host, candidate), Handler)
            port = candidate
            break
        except OSError:
            continue
    if srv is None:
        print("无法绑定本地端口", flush=True)
        return 1

    url = f"http://{host}:{port}"
    print(f"微信云同步助手控制台已启动: {url}", flush=True)

    mode = "none" if (not open_browser or window_mode == "none") else window_mode
    if mode in ("auto", "native"):
        if _try_run_pywebview(url, srv):
            return 0
        if mode == "native":
            mode = "app"

    win_proc = None
    if mode in ("auto", "app"):
        win_proc = _launch_app_mode_browser(url)
        if win_proc is None:
            threading.Timer(0.5, lambda: webbrowser.open(url)).start()
    elif mode == "browser":
        threading.Timer(0.5, lambda: webbrowser.open(url)).start()

    try:
        if win_proc is not None:
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            while win_proc.poll() is None:
                time.sleep(0.4)
            srv.shutdown()
        else:
            srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()
    return 0
