"""Local desktop Web Console for WeChat Cloud Sync Assistant (127.0.0.1 only, CSRF-protected)."""

from __future__ import annotations

import json
import secrets
import threading
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import config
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
<title>微信云同步助手 · 本地控制台</title>
<style>
  :root {
    --bg: #0b0f19; --card: #121826; --card2: #182032; --border: rgba(255,255,255,.09);
    --txt: #f1f5f9; --muted: #94a3b8; --accent: #38bdf8; --ok: #34d399; --warn: #fbbf24; --danger: #f43f5e;
  }
  * { box-sizing: border-box; }
  body { margin: 0; background: var(--bg); color: var(--txt); font-family: -apple-system, BlinkMacSystemFont, "PingFang SC", "Microsoft YaHei", sans-serif; font-size: 13.5px; line-height: 1.55; }
  .wrap { max-width: 1080px; margin: 0 auto; padding: 22px 20px 60px; }
  header { display: flex; justify-content: space-between; align-items: center; flex-wrap: wrap; gap: 12px; margin-bottom: 18px; }
  h1 { font-size: 20px; margin: 0; display: flex; align-items: center; gap: 10px; }
  .badge { font-size: 11px; padding: 3px 9px; border-radius: 999px; background: rgba(52,211,153,.14); color: var(--ok); border: 1px solid rgba(52,211,153,.3); }
  .tabs { display: flex; gap: 6px; flex-wrap: wrap; margin-bottom: 16px; border-bottom: 1px solid var(--border); padding-bottom: 10px; }
  .tab { border: 1px solid var(--border); background: var(--card); color: var(--muted); padding: 7px 14px; border-radius: 999px; cursor: pointer; font-size: 12.5px; }
  .tab.active { background: var(--accent); color: #06101b; border-color: var(--accent); font-weight: 700; }
  .panel { display: none; }
  .panel.active { display: block; }
  .grid { display: grid; grid-template-columns: repeat(2, 1fr); gap: 14px; }
  @media (max-width: 780px) { .grid { grid-template-columns: 1fr; } }
  .card { background: var(--card); border: 1px solid var(--border); border-radius: 14px; padding: 18px; margin-bottom: 14px; }
  .card h2 { font-size: 14.5px; margin: 0 0 12px; color: #e2e8f0; }
  .kpis { display: grid; grid-template-columns: repeat(4, 1fr); gap: 10px; margin-bottom: 14px; }
  @media (max-width: 700px) { .kpis { grid-template-columns: repeat(2, 1fr); } }
  .kpi { background: var(--card2); border: 1px solid var(--border); border-radius: 12px; padding: 12px; }
  .kpi .v { font-size: 19px; font-weight: 800; }
  .kpi .l { font-size: 11px; color: var(--muted); }
  label { display: block; color: var(--muted); font-size: 12px; margin: 9px 0 4px; }
  input[type=text], input[type=password], input[type=number], input[type=date], input[type=time], select, textarea {
    width: 100%; background: var(--bg); color: var(--txt); border: 1px solid var(--border);
    border-radius: 9px; padding: 8px 10px; font-size: 13px; font-family: inherit;
  }
  textarea { min-height: 70px; resize: vertical; }
  .chk { display: flex; align-items: center; gap: 8px; margin: 6px 0; color: var(--txt); cursor: pointer; }
  .chk input { width: auto; }
  .btns { display: flex; gap: 8px; flex-wrap: wrap; margin-top: 12px; }
  button.btn { border: 1px solid var(--border); background: var(--card2); color: var(--txt); padding: 8px 14px; border-radius: 9px; cursor: pointer; font-size: 13px; font-weight: 600; }
  button.btn.pri { background: var(--accent); color: #06101b; border-color: var(--accent); }
  button.btn.ok { background: var(--ok); color: #052e16; border-color: var(--ok); }
  button.btn.danger { background: rgba(244,63,94,.16); color: #fda4af; border-color: rgba(244,63,94,.4); }
  pre { background: #070a12; border: 1px solid var(--border); border-radius: 10px; padding: 12px; overflow: auto; max-height: 320px; font-size: 12px; white-space: pre-wrap; word-break: break-word; color: #cbd5e1; }
  .note { font-size: 12px; color: var(--muted); }
  table { width: 100%; border-collapse: collapse; font-size: 12.2px; }
  th, td { padding: 6px 8px; border-bottom: 1px solid var(--border); text-align: left; }
  th { color: var(--muted); }
  #toast { position: fixed; right: 18px; bottom: 18px; background: #1e293b; border: 1px solid var(--accent); color: #fff; padding: 10px 14px; border-radius: 10px; display: none; max-width: 380px; z-index: 99; }
</style>
</head>
<body>
<div class="wrap">
  <header>
    <h1>🛰 微信云同步助手 <span class="badge">反封号 · 仅离线只读快照</span></h1>
    <div class="note">配置保存于本地 ~/.wechat-cloud-sync/config.json（0600 权限）</div>
  </header>

  <div class="tabs">
    <button class="tab active" data-t="overview">总览与同步</button>
    <button class="tab" data-t="scope">范围与媒体</button>
    <button class="tab" data-t="redact">脱敏控制</button>
    <button class="tab" data-t="server">服务器远程控制</button>
    <button class="tab" data-t="decrypt">解密 · 语音 · 提醒</button>
    <button class="tab" data-t="adv">高级设置</button>
  </div>

  <!-- 1. 总览与同步 -->
  <div id="p-overview" class="panel active">
    <div class="kpis">
      <div class="kpi"><div class="v" id="k-dec">-</div><div class="l">本地解密库</div></div>
      <div class="kpi"><div class="v" id="k-srv">-</div><div class="l">云端连通性</div></div>
      <div class="kpi"><div class="v" id="k-msg">-</div><div class="l">云端消息总量</div></div>
      <div class="kpi"><div class="v" id="k-disk">-</div><div class="l">服务器可用磁盘</div></div>
    </div>
    <div class="card">
      <h2>标准同步流程（零注入 · 不触碰运行中的微信）</h2>
      <p class="note">① 复制本地已解密数据库到临时只读快照 → ② 按白/黑名单与游标增量抽取 → ③ 本地高危脱敏 & 预分词 → ④ 批量 HTTPS 推送到独立 <code>wechat-mcp</code> 服务。</p>
      <div class="btns">
        <button class="btn" onclick="runSync(true, false)">🔍 预览脱敏 (Dry-Run)</button>
        <button class="btn pri" onclick="runSync(false, false)">🚀 立即增量同步</button>
        <button class="btn" onclick="runSync(false, true)">♻️ 全量重扫校验</button>
        <button class="btn" onclick="refreshStatus()">↻ 刷新状态</button>
      </div>
      <label>执行日志 / 脱敏抽样结果</label>
      <pre id="sync-out">等待操作…</pre>
    </div>
  </div>

  <!-- 2. 范围与媒体 -->
  <div id="p-scope" class="panel">
    <div class="grid">
      <div class="card">
        <h2>同步范围控制</h2>
        <label class="chk"><input type="checkbox" id="s-priv"> 包含私聊</label>
        <label class="chk"><input type="checkbox" id="s-grp"> 包含群聊</label>
        <label class="chk"><input type="checkbox" id="s-off"> 包含公众号</label>
        <label class="chk"><input type="checkbox" id="s-sys"> 包含系统会话</label>
        <label class="chk"><input type="checkbox" id="s-vt"> 包含语音转文字（微信内置 + Whisper 缓存）</label>
        <label>起始日期（留空为全量历史）</label>
        <input type="date" id="s-from" />
        <label>白名单（每行一个 wxid 或备注关键词；留空表示匹配上述类型的全部会话）</label>
        <textarea id="s-wl" placeholder="例：wxid_xxx 或 老爸"></textarea>
        <label>黑名单（每行一个关键词，优先级高于白名单）</label>
        <textarea id="s-bl"></textarea>
      </div>
      <div class="card">
        <h2>媒体对象同步（默认关闭，防服务器爆盘）</h2>
        <label class="chk"><input type="checkbox" id="m-en"> 启用可选媒体对象上传</label>
        <label class="chk"><input type="checkbox" id="m-img"> 图片 (.jpg/.png/.webp)</label>
        <label class="chk"><input type="checkbox" id="m-file"> 文档 (.pdf/.docx/.xlsx/.txt)</label>
        <label class="chk"><input type="checkbox" id="m-arc"> 压缩包 (.zip/.7z/.tar.gz)</label>
        <label class="chk"><input type="checkbox" id="m-vid"> 视频 (.mp4/.mov)</label>
        <label class="chk"><input type="checkbox" id="m-aud"> 音频 (.wav/.mp3/.m4a)</label>
        <label>单文件上限 (MB)</label>
        <input type="number" id="m-max" min="1" max="100" />
        <label>本机单次上传配额上限 (MB)</label>
        <input type="number" id="m-quota" min="10" max="10240" />
      </div>
    </div>
    <button class="btn ok" onclick="saveCfg()">💾 保存范围与媒体配置</button>
  </div>

  <!-- 3. 脱敏控制 -->
  <div id="p-redact" class="panel">
    <div class="grid">
      <div class="card">
        <h2>脱敏档位与粒度开关</h2>
        <label>预设档位</label>
        <select id="r-level">
          <option value="high_risk">high_risk（推荐：保留联系人名，脱敏手机/身份证/银行卡/邮箱/密码/地址/URL参数）</option>
          <option value="credentials_only">credentials_only（仅身份证/银行卡/密码密钥/URL参数）</option>
          <option value="strict_with_pseudonyms">strict_with_pseudonyms（全部高危 + IP + 联系人伪名映射）</option>
          <option value="none">none（不脱敏，仅用于完全私密自用）</option>
        </select>
        <label class="chk"><input type="checkbox" id="r-en"> 启用脱敏引擎</label>
        <label class="chk"><input type="checkbox" id="r-phone"> 手机号</label>
        <label class="chk"><input type="checkbox" id="r-id"> 身份证号</label>
        <label class="chk"><input type="checkbox" id="r-bank"> 银行卡号（Luhn 校验）</label>
        <label class="chk"><input type="checkbox" id="r-email"> 邮箱地址</label>
        <label class="chk"><input type="checkbox" id="r-sec"> 密码 / 私钥 / API Key / JWT / 验证码</label>
        <label class="chk"><input type="checkbox" id="r-url"> URL 敏感查询参数</label>
        <label class="chk"><input type="checkbox" id="r-addr"> 详细门牌地址</label>
        <label class="chk"><input type="checkbox" id="r-ip"> IPv4 地址</label>
        <label class="chk"><input type="checkbox" id="r-pseudo"> 联系人伪名映射（wxid/备注 → P0001）</label>
        <label>自定义敏感词（每行一个）</label>
        <textarea id="r-custom"></textarea>
        <div class="btns">
          <button class="btn ok" onclick="saveCfg()">💾 保存本地脱敏策略</button>
          <button class="btn pri" onclick="pushServerRedaction(false)">⬆️ 同步策略到服务器</button>
          <button class="btn danger" onclick="pushServerRedaction(true)">♻️ 对服务器存量重跑脱敏</button>
        </div>
      </div>
      <div class="card">
        <h2>实时脱敏测试沙箱</h2>
        <label>输入样例文本</label>
        <textarea id="r-test-in">我的手机号13800138000，身份证11010519491231002X，密码：abc123456，链接 https://example.com/?token=secret999&a=1</textarea>
        <div class="btns"><button class="btn" onclick="testRedact()">🧪 测试脱敏效果</button></div>
        <label>输出预览</label>
        <pre id="r-test-out"></pre>
      </div>
    </div>
  </div>

  <!-- 4. 服务器远程控制 -->
  <div id="p-server" class="panel">
    <div class="grid">
      <div class="card">
        <h2>云端数据删除控制</h2>
        <label>按会话 ID 删除</label>
        <input type="text" id="del-sid" placeholder="输入 session_id / wxid" />
        <div class="btns"><button class="btn danger" onclick="delSession()">🗑 删除该会话</button></div>
        <label>按日期区间删除</label>
        <div style="display:flex;gap:8px"><input type="date" id="del-d0"><input type="date" id="del-d1"></div>
        <div class="btns"><button class="btn danger" onclick="delRange()">🗑 删除该日期区间</button></div>
        <div class="btns">
          <button class="btn danger" onclick="delMedia()">🧹 清空服务器所有媒体</button>
          <button class="btn danger" onclick="wipeAll()">💣 清空整个云端库</button>
        </div>
      </div>
      <div class="card">
        <h2>服务器媒体开关与 MCP 只读 Key 管理</h2>
        <label class="chk"><input type="checkbox" id="srv-media-en"> 允许服务器接收媒体对象上传</label>
        <label>服务器媒体总配额 (MB)</label>
        <input type="number" id="srv-media-quota" min="10" max="20480" value="1024" />
        <div class="btns"><button class="btn" onclick="saveSrvMedia()">更新服务器媒体设置</button></div>
        <hr style="border:none;border-top:1px solid var(--border);margin:14px 0">
        <label>新建只读 MCP Key（哈希落库，明文仅显示一次）</label>
        <div style="display:flex;gap:8px"><input type="text" id="new-key-label" placeholder="例：doubao-pc / claude"><button class="btn pri" onclick="createKey()">创建</button></div>
        <pre id="key-out" style="margin-top:8px;max-height:140px">点击“刷新状态”查看 Key 列表</pre>
      </div>
    </div>
    <div class="card">
      <h2>服务器实时状态 JSON</h2>
      <pre id="srv-json">等待刷新…</pre>
    </div>
  </div>

  <!-- 5. 解密 · 语音 · 提醒 -->
  <div id="p-decrypt" class="panel">
    <div class="grid">
      <div class="card">
        <h2>微信本地数据库解密（参考 wechat-chat-export Skill）</h2>
        <label>WeChat 数据目录 (xwechat_files)</label>
        <input type="text" id="l-root" />
        <label>WeChatExport 工具目录（含 SIWX / chatlog-keeper / models）</label>
        <input type="text" id="l-home" />
        <label>已解密目录 decrypted/&lt;account&gt;（留空则自动探测）</label>
        <input type="text" id="l-dec" />
        <label>账号目录名（可选）</label>
        <input type="text" id="l-acc" />
        <label>手动主密钥 Hex（可选，64 位）</label>
        <input type="password" id="l-key" placeholder="留空表示自动读取缓存密钥" />
        <label>外部自定义解密命令（可选，支持 PyWxDump/chatlog）</label>
        <input type="text" id="l-cmd" placeholder="留空则使用 wechat-chat-export 管线" />
        <div class="btns">
          <button class="btn ok" onclick="saveCfg()">💾 保存路径</button>
          <button class="btn" onclick="runDecrypt(false)">🔓 用缓存密钥解密刷新</button>
          <button class="btn pri" onclick="runDecrypt(true)">🔑 提取密钥并解密（需退出微信）</button>
        </div>
        <pre id="dec-out" style="margin-top:10px">默认同步不触碰微信进程；仅手动点击上方按钮才会调用解密。</pre>
      </div>
      <div class="card">
        <h2>Whisper 离线语音转文字 & 每日询问提醒</h2>
        <label>whisper-cli 路径（留空自动查找 PATH / Homebrew）</label>
        <input type="text" id="l-wcli" />
        <label>ggml-small.bin 模型路径</label>
        <input type="text" id="l-wmodel" />
        <label>每日询问时间（HH:MM，仅弹窗询问，绝不静默同步）</label>
        <input type="time" id="sch-time" value="21:30" />
        <div class="btns">
          <button class="btn ok" onclick="saveCfg()">💾 保存</button>
          <button class="btn pri" onclick="installSched()">⏰ 安装每日提醒</button>
          <button class="btn danger" onclick="removeSched()">取消每日提醒</button>
        </div>
        <pre id="sch-out" style="margin-top:10px">等待检测…</pre>
      </div>
    </div>
  </div>

  <!-- 6. 高级设置 -->
  <div id="p-adv" class="panel">
    <div class="card">
      <h2>服务器地址、认证与传输调优</h2>
      <div class="grid">
        <div>
          <label>服务器 Base URL（域名或自定义 IP:端口）</label>
          <input type="text" id="a-url" placeholder="https://your-domain.example/wx-mcp" />
          <label>管理员 / 写入 Key (sk-wx-a-...，留空保留已存密钥)</label>
          <input type="password" id="a-key" placeholder="sk-wx-a-..." />
          <div class="note" id="a-key-hint"></div>
          <label class="chk"><input type="checkbox" id="a-tls"> 校验证书 TLS（自签 IP 调试时可临时关闭）</label>
          <label class="chk"><input type="checkbox" id="a-sred"> 上传时允许服务器再次按策略兜底脱敏</label>
        </div>
        <div>
          <label>批大小 (50–500)</label>
          <input type="number" id="a-batch" min="50" max="500" />
          <label>批次节流间隔 (ms)</label>
          <input type="number" id="a-throttle" min="0" max="5000" />
          <label>超时时间 (秒)</label>
          <input type="number" id="a-timeout" min="5" max="180" />
          <label class="chk"><input type="checkbox" id="a-snap"> 读取前复制只读快照（推荐，防锁定冲突）</label>
        </div>
      </div>
      <div class="btns">
        <button class="btn ok" onclick="saveCfg()">💾 保存高级设置</button>
        <button class="btn" onclick="refreshStatus()">🩺 测试服务器连接</button>
      </div>
    </div>
  </div>
</div>
<div id="toast"></div>

<script>
const CSRF = "__CSRF__";
let CFG = null;

function toast(msg) {
  const el = document.getElementById("toast");
  el.textContent = msg;
  el.style.display = "block";
  clearTimeout(window._t);
  window._t = setTimeout(() => el.style.display = "none", 3600);
}

async function api(path, body) {
  const res = await fetch(path, {
    method: body === undefined ? "GET" : "POST",
    headers: { "Content-Type": "application/json", "X-CSRF-Token": CSRF },
    body: body === undefined ? undefined : JSON.stringify(body),
  });
  return await res.json();
}

document.querySelectorAll(".tab").forEach(btn => {
  btn.onclick = () => {
    document.querySelectorAll(".tab").forEach(b => b.classList.remove("active"));
    document.querySelectorAll(".panel").forEach(p => p.classList.remove("active"));
    btn.classList.add("active");
    document.getElementById("p-" + btn.dataset.t).classList.add("active");
  };
});

function fillForm(cfg) {
  CFG = cfg;
  const s = cfg.scope, m = s.media_sync, r = cfg.redaction, l = cfg.local, sv = cfg.server;
  document.getElementById("s-priv").checked = !!s.include_private;
  document.getElementById("s-grp").checked = !!s.include_groups;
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
  document.getElementById("l-home").value = l.export_home || "";
  document.getElementById("l-dec").value = l.decrypted_dir || "";
  document.getElementById("l-acc").value = l.account_name || "";
  document.getElementById("l-cmd").value = l.custom_decrypt_cmd || "";
  document.getElementById("l-wcli").value = l.whisper_cli || "";
  document.getElementById("l-wmodel").value = l.whisper_model || "";
  document.getElementById("sch-time").value = (cfg.schedule && cfg.schedule.prompt_time) || "21:30";
  document.getElementById("a-url").value = sv.base_url || "";
  document.getElementById("a-key-hint").textContent = sv.has_admin_key ? ("已保存 Key: " + sv.admin_key_masked) : "尚未配置 Admin Key";
  document.getElementById("a-tls").checked = !!sv.verify_tls;
  document.getElementById("a-sred").checked = !!sv.enforce_server_redaction;
  document.getElementById("a-batch").value = sv.batch_size || 300;
  document.getElementById("a-throttle").value = sv.throttle_ms || 50;
  document.getElementById("a-timeout").value = sv.timeout_sec || 30;
  document.getElementById("a-snap").checked = !!l.snapshot_before_read;
}

function linesOf(id) { return document.getElementById(id).value.split(/\r?\n/).map(x => x.trim()).filter(Boolean); }

function collectCfg() {
  return {
    server: {
      base_url: document.getElementById("a-url").value.trim(),
      admin_key: document.getElementById("a-key").value.trim(),
      verify_tls: document.getElementById("a-tls").checked,
      enforce_server_redaction: document.getElementById("a-sred").checked,
      batch_size: Number(document.getElementById("a-batch").value) || 300,
      throttle_ms: Number(document.getElementById("a-throttle").value) || 0,
      timeout_sec: Number(document.getElementById("a-timeout").value) || 30,
    },
    local: {
      wechat_data_root: document.getElementById("l-root").value.trim(),
      export_home: document.getElementById("l-home").value.trim(),
      decrypted_dir: document.getElementById("l-dec").value.trim(),
      account_name: document.getElementById("l-acc").value.trim(),
      key_hex: document.getElementById("l-key").value.trim(),
      custom_decrypt_cmd: document.getElementById("l-cmd").value.trim(),
      whisper_cli: document.getElementById("l-wcli").value.trim(),
      whisper_model: document.getElementById("l-wmodel").value.trim(),
      snapshot_before_read: document.getElementById("a-snap").checked,
    },
    scope: {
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
  if (r.ok) { fillForm(r.config); document.getElementById("a-key").value = ""; toast("配置已保存"); }
  else toast("保存失败: " + (r.error || ""));
}

async function refreshStatus() {
  const r = await api("/api/status");
  document.getElementById("k-dec").textContent = r.local_decrypted_ok ? "已就绪" : "未找到";
  document.getElementById("sch-out").textContent = JSON.stringify(r.stt, null, 2);
  if (r.server_status && !r.server_error) {
    document.getElementById("k-srv").textContent = "在线 ✓";
    document.getElementById("k-msg").textContent = (r.server_status.messages || 0).toLocaleString();
    document.getElementById("k-disk").textContent = (r.server_status.disk_free_bytes / 1073741824).toFixed(1) + " GB";
    document.getElementById("srv-media-en").checked = !!(r.server_status.media_settings || {}).media_enabled;
    document.getElementById("srv-media-quota").value = (r.server_status.media_settings || {}).media_quota_mb || 1024;
    document.getElementById("srv-json").textContent = JSON.stringify(r.server_status, null, 2);
    document.getElementById("key-out").textContent = JSON.stringify(r.keys || [], null, 2);
  } else {
    document.getElementById("k-srv").textContent = "未连接";
    document.getElementById("srv-json").textContent = r.server_error || "尚未配置 Admin Key 或服务器不可达";
  }
}

async function runSync(dry, full) {
  await saveCfg();
  document.getElementById("sync-out").textContent = dry ? "正在离线扫描并预演脱敏…" : "正在执行同步，请稍候…";
  const r = await api("/api/sync", { dry_run: dry, full_rescan: full });
  document.getElementById("sync-out").textContent = JSON.stringify(r, null, 2);
  toast(r.ok ? (dry ? "预览完成" : "同步完成") : "存在错误，请查看日志");
  refreshStatus();
}

async function testRedact() {
  const r = await api("/api/redact-test", { text: document.getElementById("r-test-in").value, policy: collectCfg().redaction });
  document.getElementById("r-test-out").textContent = r.output + "\n\n命中: " + JSON.stringify(r.hits);
}

async function pushServerRedaction(applyNow) {
  const pol = collectCfg().redaction;
  const r = await api("/api/control", { action: applyNow ? "apply_redaction" : "set_redaction", policy: pol });
  document.getElementById("srv-json").textContent = JSON.stringify(r, null, 2);
  toast(r.ok !== false ? "服务器脱敏策略已更新" : ("失败: " + (r.error || "")));
  refreshStatus();
}

async function saveSrvMedia() {
  const r = await api("/api/control", { action: "media_settings", media_enabled: document.getElementById("srv-media-en").checked, media_quota_mb: Number(document.getElementById("srv-media-quota").value) });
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
  document.getElementById("dec-out").textContent = "正在调用解密流程…";
  const r = await api("/api/decrypt", { allow_key_capture: capture });
  document.getElementById("dec-out").textContent = JSON.stringify(r, null, 2);
  refreshStatus();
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

(async () => {
  const r = await api("/api/config");
  fillForm(r.config);
  refreshStatus();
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
            else:
                for k, v in incoming[section].items():
                    if section == "server" and k == "admin_key" and not str(v or "").strip():
                        continue
                    if section == "local" and k == "key_hex" and not str(v or "").strip():
                        continue
                    merged[section][k] = v
    return merged


def serve_ui(*, host: str = "127.0.0.1", port: int = 8799, open_browser: bool = True) -> int:
    csrf = secrets.token_urlsafe(24)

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
            path = urlsplit(self.path).path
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
            if path == "/api/status":
                cfg = config.load_config()
                dec = wechat_local.find_decrypted_dir(cfg)
                out: dict[str, Any] = {
                    "ok": True,
                    "local_decrypted_ok": dec is not None,
                    "local_decrypted_dir": str(dec) if dec else "",
                    "stt": voice_stt.stt_status(cfg),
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
                out, hits = redaction.redact_text(str(body.get("text") or ""), body.get("policy"))
                self._reply_json(200, {"output": out, "hits": hits})
                return
            if path == "/api/sync":
                res = sync_engine.run_sync(
                    config.load_config(),
                    dry_run=bool(body.get("dry_run", True)),
                    full_rescan=bool(body.get("full_rescan", False)),
                )
                self._reply_json(200, res)
                return
            if path == "/api/decrypt":
                res = wechat_local.run_decrypt_pipeline(
                    config.load_config(), allow_key_capture=bool(body.get("allow_key_capture", False))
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
                cli = server_control.ServerClient(config.load_config())
                act = body.get("action")
                try:
                    if act == "set_redaction":
                        res = cli.set_redaction(body.get("policy") or {})
                    elif act == "apply_redaction":
                        res = cli.apply_redaction(body.get("policy"))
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
                        res = cli.create_key(str(body.get("label") or "mcp-client"), ["read"])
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
    if open_browser:
        threading.Timer(0.6, lambda: webbrowser.open(url)).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()
    return 0
