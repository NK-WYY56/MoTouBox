"""Minimalist mobile Web Console for 摩投盒子 (http://192.168.50.1:8080).

Includes:
  - Guided cluster / home Wi-Fi setup (`wlan_bike`)
  - Removable live cluster idle UI preview with virtual handlebar keys
  - Minimalist connection status & settings
  - Phone-only offline OTA firmware upgrade & rollback
"""

from __future__ import annotations

import errno
import json
import logging
import socket
import subprocess
import sys
import threading
import time
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, Optional
from urllib.parse import parse_qs, unquote, urlparse

from .config import BIKE_PROFILES, WebPortalConfig
from .hotspot_manager import HotspotManager
from .ota_manager import MAX_OTA_BYTES, OtaManager
from .state_store import (
    VALID_ACTIVE_MODES,
    VALID_CLUSTER_PROTOCOLS,
    VALID_NIGHT_MODES,
    VALID_VIDEO_MODES,
    StateStore,
    sanitize_hhmm,
)
from .wifi_manager import BikeWifiManager

logger = logging.getLogger("siqi.web")

_HTML_PAGE = """<!DOCTYPE html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width,initial-scale=1,maximum-scale=1,viewport-fit=cover" />
  <title>摩投盒子</title>
  <style>
    :root {
      color-scheme: dark;
      --bg:#090c12; --card:#121722; --card2:#0c1018; --border:#232b3c; --border-soft:#1a2130;
      --accent:#3b82f6; --accent-hover:#2563eb; --text:#f8fafc; --muted:#94a3b8;
      --ok:#22c55e; --warn:#f59e0b; --danger:#ef4444;
    }
    * { box-sizing:border-box; }
    html, body { max-width:100%; overflow-x:hidden; -webkit-text-size-adjust:100%; }
    body {
      margin:0;
      font-family:-apple-system,BlinkMacSystemFont,"PingFang SC","Helvetica Neue",sans-serif;
      background:var(--bg); color:var(--text);
      padding:16px 14px calc(36px + env(safe-area-inset-bottom, 0px));
    }
    .wrap { max-width:560px; margin:0 auto; }
    header {
      display:flex; justify-content:space-between; align-items:center; gap:10px;
      margin:2px 2px 14px;
    }
    .brand { display:flex; flex-direction:column; gap:2px; min-width:0; }
    h1 { font-size:21px; font-weight:700; margin:0; letter-spacing:.4px; }
    .brand-sub { font-size:12px; color:var(--muted); }
    .hd-right { display:flex; align-items:center; gap:8px; flex-shrink:0; }
    .ver {
      font-size:12px; font-weight:600; color:var(--muted);
      background:#161d2b; border:1px solid var(--border);
      padding:4px 10px; border-radius:999px; white-space:nowrap;
    }
    .icon-btn {
      background:#161d2b; color:#e2e8f0; border:1px solid var(--border);
      border-radius:999px; padding:4px 11px; font-size:12px; font-weight:600;
      cursor:pointer; white-space:nowrap;
    }
    .icon-btn:active { opacity:.8; }

    .card {
      background:var(--card); border:1px solid var(--border);
      border-radius:16px; padding:15px; margin-bottom:13px;
      overflow:hidden;
      box-shadow:0 1px 0 rgba(255,255,255,.03) inset;
    }
    .card-hd {
      display:flex; justify-content:space-between; align-items:center; gap:10px;
      margin-bottom:12px;
    }
    .card-title { font-size:15px; font-weight:600; margin:0; min-width:0; }
    .hd-actions { display:flex; align-items:center; gap:6px; flex-shrink:0; }
    .sub { color:var(--muted); font-size:12.5px; line-height:1.55; margin:0 0 11px; }
    .sub-tight { margin:0 0 8px; }

    /* 2x2 status overview */
    .status-grid {
      display:grid; grid-template-columns:repeat(2, minmax(0, 1fr));
      gap:9px;
    }
    .stat-tile {
      min-width:0; overflow:hidden;
      background:var(--card2); border:1px solid var(--border-soft);
      border-radius:12px; padding:10px 11px;
      display:flex; flex-direction:column; gap:5px;
    }
    .stat-k { font-size:11.5px; color:var(--muted); }
    .stat-v {
      font-size:13.5px; font-weight:600; color:#e2e8f0;
      display:flex; align-items:center; gap:6px;
      min-width:0;
    }
    .stat-v > span:last-child {
      overflow:hidden; text-overflow:ellipsis; white-space:nowrap; min-width:0;
    }
    .stat-v.ok { color:var(--ok); }
    .stat-v.warn { color:var(--warn); }
    .dot {
      width:7px; height:7px; border-radius:50%; background:#475569; flex-shrink:0;
    }
    .stat-v.ok .dot { background:var(--ok); box-shadow:0 0 0 3px rgba(34,197,94,.16); }
    .stat-v.warn .dot { background:var(--warn); box-shadow:0 0 0 3px rgba(245,158,11,.16); }
    .stat-sub {
      font-size:11px; color:var(--muted);
      overflow:hidden; text-overflow:ellipsis; white-space:nowrap;
    }

    /* Wi-Fi & Bluetooth signal strip */
    .signal-strip {
      display:grid; grid-template-columns:repeat(2, minmax(0, 1fr));
      gap:8px; margin-top:9px; padding-top:9px;
      border-top:1px solid var(--border-soft);
    }
    .sig-item {
      display:flex; align-items:center; justify-content:space-between; gap:8px;
      background:var(--card2); border:1px solid var(--border-soft);
      border-radius:10px; padding:7px 10px; min-width:0;
    }
    .sig-label { font-size:11.5px; color:var(--muted); white-space:nowrap; }
    .sig-val { display:flex; align-items:center; gap:6px; min-width:0; }
    .sig-txt {
      font-size:11.5px; font-weight:600; color:#cbd5e1;
      white-space:nowrap; overflow:hidden; text-overflow:ellipsis;
    }
    .sig-item.ok .sig-txt { color:var(--ok); }
    .sig-item.warn .sig-txt { color:var(--warn); }
    .sig-item.bad .sig-txt { color:var(--danger); }
    .sig-bars {
      display:inline-flex; align-items:flex-end; gap:2px; height:12px; flex-shrink:0;
    }
    .sig-bars i {
      display:block; width:3px; border-radius:1.5px; background:#334155;
    }
    .sig-bars i:nth-child(1) { height:3px; }
    .sig-bars i:nth-child(2) { height:6px; }
    .sig-bars i:nth-child(3) { height:9px; }
    .sig-bars i:nth-child(4) { height:12px; }
    .sig-item.ok .sig-bars i.on { background:var(--ok); }
    .sig-item.warn .sig-bars i.on { background:var(--warn); }
    .sig-item.bad .sig-bars i.on { background:var(--danger); }
    .sig-item:not(.ok):not(.warn):not(.bad) .sig-bars i.on { background:#64748b; }

    /* Rows & stacked fields */
    .row {
      display:flex; justify-content:space-between; align-items:center; gap:12px;
      padding:10px 0; border-bottom:1px solid var(--border-soft);
    }
    .row:last-child { border-bottom:none; padding-bottom:2px; }
    .row-main { min-width:0; flex:1; }
    .field-row {
      display:flex; flex-direction:column; gap:6px;
      padding:9px 0; border-bottom:1px solid var(--border-soft);
    }
    .field-row:last-child { border-bottom:none; padding-bottom:2px; }
    .field-row-hd {
      display:flex; justify-content:space-between; align-items:center; gap:8px;
    }
    label { font-size:13.5px; color:#e2e8f0; }

    select, input[type=text], input[type=password], input[type=number], input[type=time], input[type=file] {
      background:var(--card2); color:var(--text); border:1px solid var(--border);
      border-radius:10px; padding:9px 11px; font-size:14px; outline:none;
      max-width:100%; font-family:inherit;
    }
    select { width:100%; }
    select:focus, input:focus { border-color:var(--accent); }
    .field { width:100%; margin-bottom:9px; }
    .input-inline { display:flex; gap:8px; align-items:center; width:100%; }
    .input-inline input { flex:1; min-width:0; }
    .time-range { display:flex; align-items:center; gap:8px; width:100%; }
    .time-range input[type=time] { flex:1; min-width:0; padding:8px 10px; }
    .form-grid-2 { display:grid; grid-template-columns:repeat(2, minmax(0, 1fr)); gap:9px; padding:6px 0; }
    .form-grid-3 { display:grid; grid-template-columns:repeat(3, minmax(0, 1fr)); gap:8px; padding:6px 0; }
    .mini-field { display:flex; flex-direction:column; gap:5px; min-width:0; }
    .mini-field label { font-size:12px; color:var(--muted); }
    .mini-field input { width:100%; padding:8px 9px; }

    /* iOS-style toggle switch */
    input.switch {
      appearance:none; -webkit-appearance:none;
      width:46px; height:26px; border-radius:999px;
      background:#263044; border:1px solid #334155;
      position:relative; cursor:pointer; flex-shrink:0;
      transition:background .18s, border-color .18s; margin:0;
    }
    input.switch::after {
      content:""; position:absolute; top:2px; left:2px;
      width:20px; height:20px; border-radius:50%;
      background:#f8fafc; box-shadow:0 1px 3px rgba(0,0,0,.35);
      transition:transform .18s;
    }
    input.switch:checked { background:var(--ok); border-color:var(--ok); }
    input.switch:checked::after { transform:translateX(20px); }

    /* Buttons & grids */
    .btn {
      background:var(--accent); color:#fff; border:none; border-radius:11px;
      padding:10px 14px; font-size:14px; font-weight:600; cursor:pointer;
      width:100%; text-align:center; text-decoration:none;
      display:inline-flex; align-items:center; justify-content:center;
      line-height:1.2;
    }
    .btn:active { opacity:.85; }
    .btn:disabled { opacity:.5; cursor:not-allowed; }
    .btn-sec { background:#1a2232; color:var(--text); border:1px solid var(--border); }
    .btn-sm { width:auto; padding:7px 12px; font-size:12.5px; border-radius:9px; white-space:nowrap; }
    .btn-danger { background:rgba(239,68,68,.15); color:#fca5a5; border:1px solid rgba(239,68,68,.35); }
    .btn-row { display:flex; gap:8px; margin-top:8px; }
    .btn-row > button, .btn-row > a { flex:1; min-width:0; }
    .btn-grid { display:grid; grid-template-columns:repeat(2, minmax(0, 1fr)); gap:8px; margin-top:10px; }
    .btn-grid > button, .btn-grid > a { width:100%; min-width:0; }

    /* Segmented switcher */
    .seg {
      display:grid; grid-template-columns:1fr 1fr; gap:6px;
      background:var(--card2); border:1px solid var(--border-soft);
      border-radius:12px; padding:4px;
    }
    .seg .btn { border-radius:9px; padding:9px 10px; font-size:13.5px; width:100%; }
    .seg .btn-sec { background:transparent; border-color:transparent; color:var(--muted); }

    .badge {
      padding:3px 9px; border-radius:999px; font-size:11.5px; font-weight:600;
      background:#1b2232; color:var(--muted);
      white-space:nowrap; max-width:100%; overflow:hidden; text-overflow:ellipsis;
    }
    .badge.ok { background:rgba(34,197,94,.16); color:var(--ok); }
    .badge.warn { background:rgba(245,158,11,.16); color:var(--warn); }

    /* Live nav & diagnostic blocks */
    .live-banner {
      background:var(--card2); border:1px solid var(--border-soft);
      border-radius:11px; padding:10px 12px;
      font-size:13px; color:#e2e8f0; line-height:1.5;
      overflow-wrap:anywhere; word-break:break-word;
      margin-bottom:4px;
    }
    .live-banner.active {
      border-color:rgba(34,197,94,.35);
      background:rgba(34,197,94,.08);
      color:#dcfce7;
    }
    .diag-box {
      background:var(--card2); border:1px solid var(--border-soft);
      border-radius:10px; padding:9px 11px; margin:8px 0;
      font-size:11.5px; color:var(--muted); line-height:1.55;
      overflow-wrap:anywhere; word-break:break-word;
    }
    .sec-label {
      font-size:12px; font-weight:600; color:var(--muted);
      margin:12px 0 6px; padding-top:10px; border-top:1px solid var(--border-soft);
    }

    /* Wi-Fi list & chips */
    .wifi-list { display:flex; flex-direction:column; gap:6px; margin:10px 0 11px; max-height:190px; overflow-y:auto; }
    .wifi-item {
      display:flex; justify-content:space-between; align-items:center; gap:8px;
      background:var(--card2); border:1px solid var(--border);
      border-radius:10px; padding:9px 12px; cursor:pointer;
    }
    .wifi-item:hover { border-color:var(--accent); }
    .wifi-item > span:first-child { overflow:hidden; text-overflow:ellipsis; white-space:nowrap; min-width:0; }
    .wifi-meta { font-size:12px; color:var(--muted); overflow-wrap:anywhere; word-break:break-word; }
    .chips { display:flex; flex-wrap:wrap; gap:6px; margin-top:4px; }
    .chip {
      display:inline-flex; align-items:center; gap:6px; max-width:100%;
      background:var(--card2); border:1px solid var(--border);
      border-radius:999px; padding:5px 11px; font-size:12.5px;
    }
    .chip button { background:none; border:none; color:var(--muted); cursor:pointer; padding:0 2px; font-size:14px; }
    .chip .name { color:#e2e8f0; cursor:pointer; overflow:hidden; text-overflow:ellipsis; white-space:nowrap; }
    .chip.current { border-color:rgba(34,197,94,.45); background:rgba(34,197,94,.1); }
    .chip.current .name { color:#86efac; }

    /* Nearby BLE rows */
    .ble-nearby-row {
      display:flex; align-items:center; justify-content:space-between; gap:8px;
      padding:6px 0; border-bottom:1px solid var(--border-soft);
    }
    .ble-nearby-row:last-child { border-bottom:none; }
    .ble-nearby-info { min-width:0; flex:1; font-size:12px; color:#cbd5e1; overflow-wrap:anywhere; word-break:break-word; }
    .ble-nearby-info code { font-size:11.5px; color:#93c5fd; }

    /* Phones */
    .phone-list { display:flex; flex-direction:column; gap:8px; margin-top:10px; }
    .phone-item {
      display:flex; justify-content:space-between; align-items:center; gap:10px;
      background:var(--card2); border:1px solid var(--border-soft);
      border-radius:12px; padding:10px 12px;
    }
    .phone-info { min-width:0; flex:1; }
    .phone-name {
      font-size:14px; font-weight:600; color:#f8fafc;
      display:flex; align-items:center; gap:6px; flex-wrap:wrap;
      overflow-wrap:anywhere;
    }
    .phone-sub { font-size:11.5px; color:var(--muted); margin-top:3px; overflow-wrap:anywhere; }
    .phone-acts { display:flex; gap:6px; flex-shrink:0; }
    .tag-cp { background:rgba(34,197,94,.16); color:#4ade80; font-size:11px; padding:1px 7px; border-radius:999px; font-weight:600; }
    .tag-cl { background:rgba(56,189,248,.16); color:#38bdf8; font-size:11px; padding:1px 7px; border-radius:999px; font-weight:600; }

    /* Collapsible details */
    details { margin-top:10px; border-top:1px solid var(--border-soft); padding-top:10px; }
    details.card-details { margin-top:0; border-top:none; padding-top:0; }
    summary {
      font-size:13px; font-weight:500; color:#cbd5e1;
      cursor:pointer; user-select:none; list-style:none;
      display:flex; align-items:center; justify-content:space-between; gap:8px;
      padding:2px 0;
    }
    summary::-webkit-details-marker { display:none; }
    summary::after { content:"▸"; color:var(--muted); font-size:12px; transition:transform .16s; }
    details[open] > summary::after { transform:rotate(90deg); }
    .details-body { margin-top:10px; }

    /* Preview & OTA */
    .preview-frame { width:100%; aspect-ratio:2/1; background:#000; border:1px solid var(--border); border-radius:12px; overflow:hidden; }
    .preview-frame img { width:100%; height:100%; object-fit:contain; display:block; }
    .keybar { display:grid; grid-template-columns:repeat(4, minmax(0, 1fr)); gap:8px; margin-top:10px; }
    .keybar button { padding:9px 4px; font-size:13px; }
    .progress { height:8px; background:#1b2232; border-radius:999px; overflow:hidden; margin-top:10px; display:none; }
    .progress > div { height:100%; width:0%; background:var(--accent); transition:width .15s; }
    .ota-foot { margin-top:10px; display:flex; justify-content:space-between; align-items:center; gap:8px; flex-wrap:wrap; }

    .toast {
      position:fixed; left:50%; bottom:22px; transform:translateX(-50%);
      max-width:calc(100vw - 32px); text-align:center;
      background:#1e293b; color:#fff; border:1px solid #334155;
      padding:9px 16px; border-radius:999px; font-size:13px;
      opacity:0; pointer-events:none; transition:opacity .2s; z-index:99;
      box-shadow:0 8px 24px rgba(0,0,0,.45);
    }
    .toast.show { opacity:1; }
  </style>
</head>
<body>
<div class="wrap">
  <header>
    <div class="brand">
      <h1>摩投盒子</h1>
      <span class="brand-sub">无线 CarPlay / CarLife 控制台</span>
    </div>
    <div class="hd-right">
      <span class="ver" id="fwVer">v--</span>
      <button class="icon-btn" type="button" onclick="refreshAll(true)">刷新</button>
    </div>
  </header>

  <!-- 1. 运行状态总览 -->
  <div class="card">
    <div class="card-hd">
      <div class="card-title">运行状态</div>
      <span class="badge" id="stCarPlay">无线服务启动中</span>
    </div>
    <div class="status-grid">
      <div class="stat-tile">
        <span class="stat-k">仪表 Wi-Fi</span>
        <div class="stat-v" id="stBikeWifi"><span class="dot"></span><span>检测中...</span></div>
        <span class="stat-sub" id="stBikeWifiSub">等待连接仪表热点</span>
      </div>
      <div class="stat-tile">
        <span class="stat-k">仪表投屏</span>
        <div class="stat-v" id="stCluster"><span class="dot"></span><span>读取中...</span></div>
        <span class="stat-sub" id="stClusterSub">等待连接仪表</span>
      </div>
      <div class="stat-tile">
        <span class="stat-k">手机互联</span>
        <div class="stat-v" id="stPhone"><span class="dot"></span><span>等待连接</span></div>
        <span class="stat-sub" id="stPhoneSub">支持无线 CarPlay / CarLife</span>
      </div>
      <div class="stat-tile">
        <span class="stat-k">仪表蓝牙</span>
        <div class="stat-v" id="stRgBle"><span class="dot"></span><span>未连接</span></div>
        <span class="stat-sub" id="stRgBleSub">简图导航与蓝牙图标</span>
      </div>
    </div>
    <div class="signal-strip" id="signalStrip">
      <div class="sig-item" id="sigBikeWifi">
        <span class="sig-label">仪表 Wi-Fi</span>
        <div class="sig-val">
          <span class="sig-bars"><i></i><i></i><i></i><i></i></span>
          <span class="sig-txt">--</span>
        </div>
      </div>
      <div class="sig-item" id="sigPhoneWifi">
        <span class="sig-label">手机 5G</span>
        <div class="sig-val">
          <span class="sig-bars"><i></i><i></i><i></i><i></i></span>
          <span class="sig-txt">--</span>
        </div>
      </div>
      <div class="sig-item" id="sigBle">
        <span class="sig-label">仪表 BLE</span>
        <div class="sig-val">
          <span class="sig-bars"><i></i><i></i><i></i><i></i></span>
          <span class="sig-txt">--</span>
        </div>
      </div>
      <div class="sig-item" id="sigPhoneBt">
        <span class="sig-label">手机蓝牙</span>
        <div class="sig-val">
          <span class="sig-bars"><i></i><i></i><i></i><i></i></span>
          <span class="sig-txt">--</span>
        </div>
      </div>
      <div class="sig-item" id="sigSysCpu">
        <span class="sig-label">CPU 占用</span>
        <div class="sig-val">
          <span class="sig-bars"><i></i><i></i><i></i><i></i></span>
          <span class="sig-txt">--</span>
        </div>
      </div>
      <div class="sig-item" id="sigSysTemp">
        <span class="sig-label">芯片温度</span>
        <div class="sig-val">
          <span class="sig-bars"><i></i><i></i><i></i><i></i></span>
          <span class="sig-txt">--</span>
        </div>
      </div>
    </div>
  </div>

  <!-- 2. 已配对手机与一键切换 -->
  <div class="card">
    <div class="card-hd">
      <div class="card-title">已配对手机与一键切换</div>
      <div class="hd-actions">
        <span class="badge" id="stActiveMode">当前：--</span>
        <button class="btn btn-sec btn-sm" type="button" onclick="refreshPhones()">刷新</button>
      </div>
    </div>
    <p class="sub">切换模式后会自动呼叫对应的已配对手机，也可以在下方对单台手机进行切换或删除。</p>
    <div class="seg">
      <button class="btn btn-sec" type="button" id="btnModeCp" onclick="switchPhone('carplay', '')">切到 CarPlay</button>
      <button class="btn btn-sec" type="button" id="btnModeCl" onclick="switchPhone('carlife', '')">切到 CarLife</button>
    </div>
    <div class="phone-list" id="pairedPhoneList"></div>
  </div>

  <!-- 3. 原车仪表简图导航 -->
  <div class="card">
    <div class="card-hd">
      <div class="card-title">原车仪表简图导航</div>
      <span class="badge" id="stRgTunnel">未连接</span>
    </div>
    <div class="row" style="padding-top:2px;">
      <div class="row-main">
        <label for="rgBleEnabled">启用仪表蓝牙简图推送</label>
        <div class="wifi-meta" style="margin-top:2px;">同步 CarPlay 导航箭头、距离与仪表蓝牙图标</div>
      </div>
      <input class="switch" type="checkbox" id="rgBleEnabled" checked onchange="saveBleNaviCfg()" />
    </div>
    <div class="live-banner" id="rgLiveMeta" style="margin-top:10px;">等待 CarPlay 导航数据...</div>

    <details>
      <summary>蓝牙详情、MAC 绑定与推送测试</summary>
      <div class="details-body">
        <div class="diag-box" id="rgBleMeta">仪表 BLE：等待 CarPlay 释放蓝牙...</div>
        <div class="field-row">
          <label for="rgBleProto">简图协议格式</label>
          <select id="rgBleProto" onchange="saveBleNaviCfg()">
            <option value="auto">自动识别（按仪表版本自动匹配）</option>
            <option value="new">新版协议 (msg_id=27)</option>
            <option value="old">旧版协议 (msg_id=1)</option>
          </select>
        </div>
        <div class="field-row">
          <label for="rgBleSavedMac">目标仪表 MAC（留空自动扫描）</label>
          <div class="input-inline">
            <input type="text" id="rgBleSavedMac" placeholder="如 F4:C1:DC:DB:46:02" maxlength="20" />
            <button class="btn btn-sec btn-sm" type="button" onclick="saveBleMac()">保存 MAC</button>
          </div>
        </div>
        <div class="wifi-meta" id="rgBleNearby" style="margin-top:6px;"></div>

        <div class="sec-label">手动推送测试</div>
        <div class="form-grid-2">
          <div class="mini-field">
            <label for="rgTestIcon">图标编号</label>
            <input type="number" id="rgTestIcon" value="2" min="0" max="99" />
          </div>
          <div class="mini-field">
            <label for="rgTestDist">距离 (m)</label>
            <input type="number" id="rgTestDist" value="200" min="0" max="999999" />
          </div>
        </div>
        <div class="field-row" style="border-bottom:none;padding-bottom:4px;">
          <label for="rgTestRoad">测试路名</label>
          <input type="text" id="rgTestRoad" value="测试路口" maxlength="60" style="width:100%;" />
        </div>
        <div class="btn-grid">
          <button class="btn btn-sm" type="button" onclick="pushNaviTest(false)">推送测试</button>
          <button class="btn btn-sec btn-sm" type="button" onclick="pushNaviTest(true)">图标 +1</button>
          <button class="btn btn-sec btn-sm" type="button" onclick="clearNaviTest()">清除测试</button>
          <button class="btn btn-sec btn-sm" type="button" onclick="reconnectBleNavi()">重连仪表 BLE</button>
        </div>
      </div>
    </details>
  </div>

  <!-- 4. 仪表 Wi-Fi 连接 -->
  <div class="card">
    <div class="card-hd">
      <div class="card-title">仪表 Wi-Fi 连接</div>
      <span class="badge" id="stBikeWifiBadge">检测中...</span>
    </div>
    <p class="sub sub-tight" id="wifiGuide">请扫描并连接您的摩托车仪表 Wi-Fi（也可保存家里 Wi-Fi，盒子会自动记住并按环境切换）。</p>
    <div class="chips" id="savedWifiChips"></div>

    <details id="wifiAddDetails">
      <summary>扫描或添加新 Wi-Fi</summary>
      <div class="details-body">
        <div class="btn-grid" style="margin-top:0;margin-bottom:10px;">
          <button class="btn btn-sec btn-sm" type="button" id="btnScan" onclick="scanWifi()">扫描附近 Wi-Fi</button>
          <button class="btn btn-sec btn-sm" type="button" onclick="refreshWifi()">刷新状态</button>
        </div>
        <div class="wifi-list" id="wifiScanList" style="display:none;"></div>
        <input class="field" type="text" id="wifiSsid" placeholder="输入或点选仪表 Wi-Fi 名称" autocomplete="off" />
        <input class="field" type="password" id="wifiPwd" placeholder="Wi-Fi 密码（无密码请留空）" autocomplete="off" />
        <button class="btn" type="button" id="btnConnectWifi" onclick="connectWifi()">连接并保存</button>
      </div>
    </details>
  </div>

  <!-- 5. 常用设置 -->
  <div class="card">
    <div class="card-hd"><div class="card-title">常用设置</div></div>
    <div class="field-row">
      <label for="video_mode">画面传输模式</label>
      <select id="video_mode">
        <option value="transcode">1:1 比例矫正（低延迟转码）</option>
        <option value="passthrough">H.264 极速直传（零转码最低延迟，重连生效）</option>
      </select>
    </div>
    <div class="field-row">
      <label for="bike_profile">车型与仪表预设</label>
      <select id="bike_profile" onchange="onBikeProfileChange()">
        <option value="kove_450rr">凯越450RR 思骑仪表</option>
        <option value="kove_450rr_perf">凯越450RR 性能版 亿连仪表（默认黑边 65/65）</option>
        <option value="kove_450rr_iom1">凯越450RR 曼岛一代 亿连仪表</option>
        <option value="kove_450rr_kove">凯越450RR 凯越机车</option>
      </select>
    </div>
    <div class="field-row">
      <label for="cluster_protocol">仪表输出协议</label>
      <select id="cluster_protocol" onchange="onClusterProtocolChange()">
        <option value="thinkerride">凯越450RR 思骑仪表</option>
        <option value="easyconn">亿联仪表（性能版 / 曼岛一代）</option>
        <option value="erya">凯越450RR 凯越机车（尔雅协议待适配）</option>
      </select>
    </div>
    <div class="field-row" id="easyconnBorderRow" style="display:none;">
      <div class="field-row-hd">
        <div>
          <label>亿联上下黑边调整 (px)</label>
          <div class="wifi-meta" id="easyconnBorderMeta" style="margin-top:2px;">有效画面：1280×510</div>
        </div>
        <div style="display:flex;gap:6px;flex-shrink:0;">
          <button type="button" class="btn btn-sec btn-sm" onclick="setBorderPreset(65,65)">65/65</button>
          <button type="button" class="btn btn-sec btn-sm" onclick="setBorderPreset(0,0)">0/0</button>
        </div>
      </div>
      <div class="form-grid-3" style="grid-template-columns:1fr 1fr;gap:8px;margin-top:6px;">
        <div class="mini-field">
          <label for="border_top">顶部黑边 px</label>
          <div style="display:flex;gap:4px;align-items:center;">
            <button type="button" class="btn btn-sec btn-sm" style="padding:6px 8px;" onclick="adjustBorder('top',-5)">-5</button>
            <input type="number" id="border_top" min="0" max="200" step="1" style="flex:1;min-width:0;text-align:center;" oninput="onBorderInput()" />
            <button type="button" class="btn btn-sec btn-sm" style="padding:6px 8px;" onclick="adjustBorder('top',5)">+5</button>
          </div>
        </div>
        <div class="mini-field">
          <label for="border_bottom">底部黑边 px</label>
          <div style="display:flex;gap:4px;align-items:center;">
            <button type="button" class="btn btn-sec btn-sm" style="padding:6px 8px;" onclick="adjustBorder('bottom',-5)">-5</button>
            <input type="number" id="border_bottom" min="0" max="200" step="1" style="flex:1;min-width:0;text-align:center;" oninput="onBorderInput()" />
            <button type="button" class="btn btn-sec btn-sm" style="padding:6px 8px;" onclick="adjustBorder('bottom',5)">+5</button>
          </div>
        </div>
      </div>
    </div>
    <div class="field-row">
      <label for="night_mode">地图深色模式</label>
      <select id="night_mode" onchange="updateNightScheduleRow()">
        <option value="auto">自动日夜（按下方自定义时段）</option>
        <option value="night">始终夜间深色（夜骑护眼）</option>
        <option value="day">始终白天浅色</option>
      </select>
    </div>
    <div class="field-row" id="nightScheduleRow">
      <div class="field-row-hd">
        <div>
          <label>夜间时段</label>
          <div class="wifi-meta" id="boxClockMeta" style="margin-top:2px;">盒子时间：--:--</div>
        </div>
        <button type="button" class="btn btn-sec btn-sm" onclick="syncPhoneTime(true)">校时</button>
      </div>
      <div class="time-range">
        <input type="time" id="night_start" value="18:30" />
        <span style="color:var(--muted);font-size:13px;flex-shrink:0;">至</span>
        <input type="time" id="night_end" value="06:30" />
      </div>
    </div>
    <div class="row">
      <label for="auto_fullscreen_enabled">连上手机自动进全屏</label>
      <input class="switch" type="checkbox" id="auto_fullscreen_enabled" />
    </div>
    <div class="row">
      <label for="headset_audio_default">声音走头盔蓝牙耳机</label>
      <input class="switch" type="checkbox" id="headset_audio_default" />
    </div>

    <details>
      <summary>高级设置、设备名称与校准</summary>
      <div class="details-body">
        <div class="field-row">
          <label for="box_name">本机蓝牙 / Wi-Fi 名称</label>
          <input type="text" id="box_name" maxlength="24" style="width:100%;" />
        </div>
        <div class="field-row">
          <label for="box_wifi_pwd">本机 5G 热点密码（至少 8 位）</label>
          <input type="text" id="box_wifi_pwd" maxlength="63" style="width:100%;" />
        </div>
        <button class="btn btn-sec btn-sm" type="button" style="width:100%;margin:8px 0 4px;" onclick="saveHotspot()">修改本机蓝牙与热点名称（需重连）</button>

        <div class="form-grid-3" style="margin-top:6px;">
          <div class="mini-field">
            <label for="sim_trigger_duration_ms">长按上键(ms)</label>
            <input type="number" id="sim_trigger_duration_ms" min="200" max="4000" step="50" />
          </div>
          <div class="mini-field">
            <label for="viewport_top">视口 Top</label>
            <input type="number" id="viewport_top" min="0" max="200" oninput="syncBordersFromViewport()" />
          </div>
          <div class="mini-field">
            <label for="viewport_height">视口 Height</label>
            <input type="number" id="viewport_height" min="240" max="640" oninput="syncBordersFromViewport()" />
          </div>
        </div>

        <div class="btn-grid">
          <button class="btn btn-sec btn-sm" type="button" onclick="testTrigger()">测试自动进全屏</button>
          <button class="btn btn-danger btn-sm" type="button" onclick="forgetPhone()">清除已配对手机</button>
        </div>
        <p class="sub" style="margin:10px 0 0;">小贴士：CarPlay 桌面点击 KOVE 图标可随时回到盒子主页；同时长按 ▲+确认 键 3 秒可重置蓝牙配对。</p>
      </div>
    </details>
    <button class="btn" type="button" style="margin-top:12px;" onclick="saveCfg()">保存设置</button>
  </div>

  <!-- 6. 手机直连离线 OTA 固件升级与诊断 -->
  <div class="card">
    <div class="card-hd">
      <div class="card-title">固件升级与诊断</div>
      <span class="badge" id="otaVerBadge">v--</span>
    </div>
    <p class="sub">手机连上本机 Wi-Fi 后选择升级包（<code>.ota.zip</code> / <code>.tar.gz</code>）即可离线更新，自动校验并保留上一版本备份。</p>
    <input class="field" type="file" id="otaFile" style="padding:8px;" />
    <div class="btn-grid" style="margin-top:4px;">
      <button class="btn" type="button" id="btnOta" onclick="uploadOta()">上传并升级</button>
      <a class="btn btn-sec" id="btnExportLogs" href="/api/logs">导出诊断日志</a>
    </div>
    <div class="progress" id="otaProgress"><div id="otaBar"></div></div>
    <div class="ota-foot">
      <span class="wifi-meta" id="otaMsg"></span>
      <a href="javascript:void(0)" id="btnRollback" onclick="rollbackOta()" style="display:none;font-size:12px;color:var(--muted);text-decoration:none;">回滚上一版 ↩</a>
    </div>
  </div>

  <!-- LAUNCHER_PREVIEW_BEGIN (待机界面调试预览，日常默认折叠) -->
  <div class="card" id="previewCard">
    <details class="card-details" id="previewDetails" ontoggle="if(this.open) refreshPreview()">
      <summary>
        <span class="card-title">待机界面调试预览</span>
      </summary>
      <div class="details-body">
        <div class="card-hd" style="margin-bottom:8px;">
          <span class="wifi-meta">用于查看未投屏时的待机界面与虚拟按键</span>
          <label style="font-size:12px;color:var(--muted);display:flex;align-items:center;gap:5px;flex-shrink:0;">
            <input type="checkbox" id="showBounds" checked onchange="refreshPreview()" />显示裁剪线
          </label>
        </div>
        <p class="sub" id="previewNote" style="margin:0 0 10px;display:none;"></p>
        <div class="preview-frame">
          <img id="previewImg" alt="仪表界面预览" />
        </div>
        <div class="keybar">
          <button class="btn btn-sec" type="button" onclick="sendLauncherKey('up')">▲ 上</button>
          <button class="btn btn-sec" type="button" onclick="sendLauncherKey('down')">▼ 下</button>
          <button class="btn" type="button" onclick="sendLauncherKey('ok')">● 确认</button>
          <button class="btn btn-sec" type="button" onclick="sendLauncherKey('back')">◀ 返回</button>
        </div>
      </div>
    </details>
  </div>
  <!-- LAUNCHER_PREVIEW_END -->
</div>
<div class="toast" id="toast"></div>
<script>
const BIKE_PRESETS = {
  kove_450rr:      { cluster_protocol:'thinkerride', viewport_top:78, viewport_height:484 },
  kove_450rr_perf: { cluster_protocol:'easyconn',    viewport_top:65, viewport_height:510 },
  kove_450rr_iom1: { cluster_protocol:'easyconn',    viewport_top:0,  viewport_height:640 },
  kove_450rr_kove: { cluster_protocol:'erya',        viewport_top:0,  viewport_height:640 }
};
function clampBorderPair(top, bottom) {
  let t = Math.max(0, Math.min(200, Math.round(Number(top) || 0)));
  let b = Math.max(0, Math.min(200, Math.round(Number(bottom) || 0)));
  if (t + b > 400) b = 400 - t;
  return { top: t, bottom: b, height: 640 - t - b };
}
function updateBorderMeta(top, bottom, height) {
  const meta = document.getElementById('easyconnBorderMeta');
  if (!meta) return;
  const pt = (top === 0 && bottom === 0) ? 0 : Math.floor(top / 2) * 2;
  const pb = (top === 0 && bottom === 0) ? 0 : Math.floor(bottom / 2) * 2;
  const eh = 640 - pt - pb;
  meta.textContent = (pt !== top || pb !== bottom)
    ? ('有效画面：1280×' + height + '（编码对齐 ' + pt + '/' + pb + 'px → ' + eh + '）')
    : ('有效画面：1280×' + height + '（上下黑边 ' + top + '/' + bottom + 'px）');
}
function onClusterProtocolChange() {
  const row = document.getElementById('easyconnBorderRow');
  const proto = document.getElementById('cluster_protocol').value;
  if (row) row.style.display = (proto === 'easyconn') ? '' : 'none';
  syncBordersFromViewport();
}
function syncBordersFromViewport() {
  const topEl = document.getElementById('viewport_top');
  const hEl = document.getElementById('viewport_height');
  const btEl = document.getElementById('border_top');
  const bbEl = document.getElementById('border_bottom');
  if (!topEl || !hEl) return;
  const top = Math.max(0, Math.min(200, Math.round(Number(topEl.value) || 0)));
  const h = Math.max(240, Math.min(640 - top, Math.round(Number(hEl.value) || 640)));
  const bot = Math.max(0, 640 - top - h);
  if (btEl && document.activeElement !== btEl) btEl.value = top;
  if (bbEl && document.activeElement !== bbEl) bbEl.value = bot;
  updateBorderMeta(top, bot, h);
}
function applyBorders(top, bottom) {
  const p = clampBorderPair(top, bottom);
  document.getElementById('border_top').value = p.top;
  document.getElementById('border_bottom').value = p.bottom;
  document.getElementById('viewport_top').value = p.top;
  document.getElementById('viewport_height').value = p.height;
  updateBorderMeta(p.top, p.bottom, p.height);
}
function onBorderInput() {
  applyBorders(document.getElementById('border_top').value, document.getElementById('border_bottom').value);
}
function adjustBorder(which, delta) {
  const t = Number(document.getElementById('border_top').value) || 0;
  const b = Number(document.getElementById('border_bottom').value) || 0;
  if (which === 'top') applyBorders(t + delta, b);
  else applyBorders(t, b + delta);
}
function setBorderPreset(top, bottom) {
  applyBorders(top, bottom);
  toast('已填入上下黑边 ' + top + '/' + bottom + 'px，点击「保存设置」生效');
}
function onBikeProfileChange() {
  const p = BIKE_PRESETS[document.getElementById('bike_profile').value];
  if (!p) return;
  document.getElementById('cluster_protocol').value = p.cluster_protocol;
  document.getElementById('viewport_top').value = p.viewport_top;
  document.getElementById('viewport_height').value = p.viewport_height;
  onClusterProtocolChange();
}
function toast(msg) {
  const el = document.getElementById('toast');
  el.textContent = msg;
  el.classList.add('show');
  clearTimeout(window._tt);
  window._tt = setTimeout(() => el.classList.remove('show'), 2600);
}
function setStat(id, text, level, subId, subText) {
  const el = document.getElementById(id);
  if (el) {
    el.className = 'stat-v' + (level ? (' ' + level) : '');
    const spans = el.querySelectorAll('span');
    if (spans.length >= 2) spans[1].textContent = text;
    else el.textContent = text;
  }
  if (subId) {
    const sub = document.getElementById(subId);
    if (sub && subText !== undefined) sub.textContent = subText;
  }
}
function refreshPreview() {
  const det = document.getElementById('previewDetails');
  if (det && !det.open) return;
  const img = document.getElementById('previewImg');
  if (!img) return;
  const bounds = document.getElementById('showBounds')?.checked ? '1' : '0';
  img.src = '/api/launcher-preview.png?bounds=' + bounds + '&t=' + Date.now();
}
async function sendLauncherKey(action) {
  await fetch('/api/launcher-key', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({action})
  });
  await refresh();
  refreshPreview();
}
async function refreshAll(showHint) {
  await Promise.all([refresh(), refreshWifi(), refreshPhones()]);
  refreshPreview();
  if (showHint) toast('状态已刷新');
}
function setSigItem(id, level, text, cls) {
  const el = document.getElementById(id);
  if (!el) return;
  el.className = 'sig-item' + (cls ? (' ' + cls) : '');
  const bars = el.querySelectorAll('.sig-bars i');
  bars.forEach((b, idx) => { b.className = idx < level ? 'on' : ''; });
  const txt = el.querySelector('.sig-txt');
  if (txt) txt.textContent = text;
}
function dbmToBars(dbm) {
  if (dbm === null || dbm === undefined || dbm <= -120) return 0;
  if (dbm >= -60) return 4;
  if (dbm >= -72) return 3;
  if (dbm >= -84) return 2;
  return 1;
}
function dbmToCls(dbm) {
  if (dbm === null || dbm === undefined || dbm <= -120) return '';
  if (dbm >= -72) return 'ok';
  if (dbm >= -84) return 'warn';
  return 'bad';
}
function updateSignalStrip() {
  const w = window._lastWifiStatus || {};
  const rt = window._lastRuntimeStatus || {};
  const sys = window._lastSystemStatus || {};
  const ble = rt.cluster_ble_navi || {};
  const cp = rt.carplay_engine || {};
  const vp = rt.video_pipeline || {};
  const ap = w.phone_ap || {};

  if (w.connected && w.signal_dbm !== null && w.signal_dbm !== undefined) {
    const pct = (w.signal_pct !== null && w.signal_pct !== undefined) ? (w.signal_pct + '% ') : '';
    setSigItem('sigBikeWifi', dbmToBars(w.signal_dbm), pct + w.signal_dbm + 'dBm', dbmToCls(w.signal_dbm));
  } else if (w.connected) {
    setSigItem('sigBikeWifi', 3, '已连接', 'ok');
  } else {
    setSigItem('sigBikeWifi', 0, '未连接', 'warn');
  }

  if (ap.connected && ap.signal_dbm !== null && ap.signal_dbm !== undefined) {
    const pct = (ap.signal_pct !== null && ap.signal_pct !== undefined) ? (ap.signal_pct + '% ') : '';
    setSigItem('sigPhoneWifi', dbmToBars(ap.signal_dbm), pct + ap.signal_dbm + 'dBm', dbmToCls(ap.signal_dbm));
  } else if (rt.phone_channel || cp.video_connected) {
    setSigItem('sigPhoneWifi', 4, '5G 在线', 'ok');
  } else {
    setSigItem('sigPhoneWifi', 0, '待机', '');
  }

  if (ble.rssi_dbm !== null && ble.rssi_dbm !== undefined && ble.rssi_dbm > -120) {
    const pct = (ble.signal_pct !== null && ble.signal_pct !== undefined) ? (ble.signal_pct + '% ') : '';
    setSigItem('sigBle', dbmToBars(ble.rssi_dbm), pct + ble.rssi_dbm + 'dBm', ble.connected ? dbmToCls(ble.rssi_dbm) : 'warn');
  } else if (ble.connected) {
    setSigItem('sigBle', 3, '已连接', 'ok');
  } else {
    setSigItem('sigBle', 0, ble.enabled ? '未连接' : '已关闭', '');
  }

  if (cp.hfp_connected) {
    setSigItem('sigPhoneBt', 4, 'HFP 已连', 'ok');
  } else if (cp.video_connected || cp.control_connected || rt.phone_channel) {
    setSigItem('sigPhoneBt', 4, '已切 5GHz', 'ok');
  } else if (cp.bluetooth_ready) {
    setSigItem('sigPhoneBt', 2, '广播就绪', '');
  } else {
    setSigItem('sigPhoneBt', 0, cp.bluetooth_error ? '异常' : '启动中', cp.bluetooth_error ? 'warn' : '');
  }

  const backendTags = {
    gstreamer: 'gst',
    ffmpeg_rkmpp: 'mpp',
    ffmpeg_x264: 'x264',
    passthrough: '直传'
  };
  const bTag = backendTags[vp.backend] || '';
  if (typeof sys.cpu_pct === 'number' && !isNaN(sys.cpu_pct)) {
    const cpu = Math.max(0, Math.min(100, sys.cpu_pct));
    const cpuBars = cpu >= 85 ? 4 : (cpu >= 60 ? 3 : (cpu >= 30 ? 2 : 1));
    const cpuCls = cpu >= 85 ? 'bad' : (cpu >= 60 ? 'warn' : 'ok');
    setSigItem('sigSysCpu', cpuBars, Math.round(cpu) + '%' + (bTag ? (' · ' + bTag) : ''), cpuCls);
  } else {
    setSigItem('sigSysCpu', 0, bTag || '--', '');
  }

  if (typeof sys.temp_c === 'number' && !isNaN(sys.temp_c)) {
    const t = sys.temp_c;
    const tBars = t >= 80 ? 4 : (t >= 65 ? 3 : (t >= 50 ? 2 : 1));
    const tCls = t >= 80 ? 'bad' : (t >= 65 ? 'warn' : 'ok');
    setSigItem('sigSysTemp', tBars, t.toFixed(1) + '°C', tCls);
  } else {
    setSigItem('sigSysTemp', 0, '--', '');
  }
}
async function pollSystem() {
  if (document.hidden) return;
  try {
    const r = await fetch('/api/status');
    const d = await r.json();
    window._lastRuntimeStatus = d.runtime || {};
    window._lastSystemStatus = d.system || {};
    updateSignalStrip();
  } catch (e) {}
}
async function refresh() {
  try {
    const r = await fetch('/api/status');
    const d = await r.json();
    window._lastRuntimeStatus = d.runtime || {};
    window._lastSystemStatus = d.system || {};

    if (d.runtime.cluster_video) {
      setStat('stCluster', '全屏投屏中', 'ok', 'stClusterSub', '仪表画面已接管');
    } else if (d.runtime.cluster_control) {
      setStat('stCluster', '已连接待机', 'ok', 'stClusterSub', '控制通道在线');
    } else {
      setStat('stCluster', '未连接', '', 'stClusterSub', '等待仪表接入');
    }

    const ap = (window._lastWifiStatus && window._lastWifiStatus.phone_ap) || {};
    const apSigTxt = (ap.connected && ap.signal_dbm !== null && ap.signal_dbm !== undefined)
      ? (' · ' + (ap.signal_pct !== null && ap.signal_pct !== undefined ? ap.signal_pct + '% ' : '') + ap.signal_dbm + 'dBm')
      : '';
    if (d.runtime.phone_channel === 'carplay') {
      setStat('stPhone', 'CarPlay 投屏中', 'ok', 'stPhoneSub', '5GHz 无线连接' + apSigTxt);
    } else if (d.runtime.phone_channel === 'carlife') {
      setStat('stPhone', 'CarLife 投屏中', 'ok', 'stPhoneSub', '5GHz 无线连接' + apSigTxt);
    } else {
      setStat('stPhone', '等待连接', '', 'stPhoneSub', '自动搜索已配对手机');
    }

    const pNote = document.getElementById('previewNote');
    if (pNote) {
      if (d.runtime.phone_channel && !d.runtime.launcher_overlay_active) {
        pNote.textContent = '当前仪表正在显示 ' + (d.runtime.phone_channel === 'carplay' ? 'CarPlay' : 'CarLife') + ' 实时画面（此处仅用于调试未连接时的待机 UI）';
        pNote.style.display = 'block';
      } else {
        pNote.style.display = 'none';
      }
    }

    const cp = d.runtime.carplay_engine || {};
    const cpEl = document.getElementById('stCarPlay');
    if (cpEl) {
      cpEl.textContent = cp.video_connected ? '无线投屏中' : (cp.control_connected ? '手机已握手' : (cp.bluetooth_ready ? '蓝牙与热点就绪' : (cp.bluetooth_error ? '蓝牙重试中' : '服务启动中')));
      cpEl.className = 'badge ' + ((cp.running && (cp.bluetooth_ready || cp.control_connected)) ? 'ok' : (cp.bluetooth_error ? 'warn' : ''));
    }

    const curMode = cp.bt_reconnect_mode || (d.state.active_mode === 'carlife' ? 'carlife' : 'carplay');
    const modeBadge = document.getElementById('stActiveMode');
    if (modeBadge) {
      modeBadge.textContent = '当前：' + (curMode === 'carlife' ? 'CarLife' : 'CarPlay');
      modeBadge.className = 'badge ok';
    }
    const btnCp = document.getElementById('btnModeCp');
    const btnCl = document.getElementById('btnModeCl');
    if (btnCp && btnCl) {
      btnCp.className = 'btn ' + (curMode === 'carplay' ? '' : 'btn-sec');
      btnCl.className = 'btn ' + (curMode === 'carlife' ? '' : 'btn-sec');
    }

    for (const k of ['video_mode','bike_profile','cluster_protocol','night_mode','night_start','night_end','sim_trigger_duration_ms','viewport_top','viewport_height']) {
      const el = document.getElementById(k);
      if (el && d.state[k] !== undefined && document.activeElement !== el) el.value = d.state[k];
    }
    onClusterProtocolChange();
    updateNightScheduleRow();
    const clkMeta = document.getElementById('boxClockMeta');
    if (clkMeta) {
      const bt = d.runtime.box_time || '--:--';
      const synced = !!d.runtime.clock_synced;
      const modeNow = d.runtime.night_mode_active ? '夜间' : '白天';
      clkMeta.textContent = synced
        ? ('盒子时间：' + bt + '（已校时 · 当前' + modeNow + '）')
        : ('盒子时间：未校时（自动模式默认白天）');
      clkMeta.style.color = synced ? 'var(--ok)' : 'var(--warn)';
      if (!synced && (!window._lastAutoSyncMs || (Date.now() - window._lastAutoSyncMs) > 10000)) {
        window._lastAutoSyncMs = Date.now();
        syncPhoneTime(false);
      }
    }
    const nameEl = document.getElementById('box_name');
    if (nameEl && d.state.box_name && document.activeElement !== nameEl) nameEl.value = d.state.box_name;
    const pwdEl = document.getElementById('box_wifi_pwd');
    if (pwdEl && d.state.wifi_password && document.activeElement !== pwdEl) pwdEl.value = d.state.wifi_password;

    const rg = (d.runtime.carplay_engine && d.runtime.carplay_engine.route_guidance) || {};
    const cn = d.runtime.cluster_navi || {};
    const ble = d.runtime.cluster_ble_navi || {};

    const rgBadge = document.getElementById('stRgTunnel');
    if (rgBadge) {
      if (rg.snapshot && rg.snapshot.active) {
        rgBadge.textContent = '导航推送中';
        rgBadge.className = 'badge ok';
      } else if (rg.subscribed) {
        rgBadge.textContent = '已就绪';
        rgBadge.className = 'badge ok';
      } else if (rg.tunnel_connected) {
        rgBadge.textContent = '握手中';
        rgBadge.className = 'badge warn';
      } else if (cn.active && cn.source === 'web_test') {
        rgBadge.textContent = '测试推送中';
        rgBadge.className = 'badge warn';
      } else {
        rgBadge.textContent = '等待导航';
        rgBadge.className = 'badge';
      }
    }

    if (!ble.enabled) {
      setStat('stRgBle', '已关闭', '', 'stRgBleSub', '简图推送已停用');
    } else if (ble.connected) {
      const verLabel = ble.effective_proto === 'old' ? '旧版' : '新版';
      const encShort = ble.encrypted ? '已加密' : (ble.bonded ? '已绑定' : '未加密');
      const sigPart = (ble.rssi_dbm !== null && ble.rssi_dbm !== undefined && ble.rssi_dbm > -120)
        ? (ble.rssi_dbm + 'dBm')
        : (ble.mtu ? ('MTU ' + ble.mtu) : '已连接');
      setStat('stRgBle', '已连接 · ' + encShort, 'ok', 'stRgBleSub', (ble.device_name || 'CQKY') + ' · ' + sigPart + ' · ' + verLabel);
    } else if (ble.connecting) {
      setStat('stRgBle', '连接中...', 'warn', 'stRgBleSub', ble.saved_mac || '正在建立加密通道');
    } else if (ble.scanning) {
      setStat('stRgBle', '扫描中...', 'warn', 'stRgBleSub', '搜索仪表蓝牙 CQKY');
    } else if (ble.allowed) {
      setStat('stRgBle', '准备重连', 'warn', 'stRgBleSub', ble.saved_mac || '等待仪表广播');
    } else {
      setStat('stRgBle', '等待释放蓝牙', '', 'stRgBleSub', '待手机切入 5GHz 后连接');
    }

    const rgMeta = document.getElementById('rgLiveMeta');
    if (rgMeta) {
      const snap = rg.snapshot || {};
      if (snap.active) {
        const desc = snap.maneuver_desc ? (snap.maneuver_desc + ' ') : '';
        const distTxt = (typeof snap.turn_dist_m === 'number') ? (snap.turn_dist_m + 'm') : '';
        const roadTxt = snap.next_road ? (' · ' + snap.next_road) : '';
        rgMeta.textContent = (snap.source_name || 'CarPlay 导航') + '：' + desc + distTxt + roadTxt;
        rgMeta.className = 'live-banner active';
      } else if (cn.active) {
        rgMeta.textContent = '手动测试推送：图标 #' + cn.turn_icon + ' · ' + cn.turn_dist + 'm · ' + (cn.next_road || '');
        rgMeta.className = 'live-banner active';
      } else if (rg.subscribed) {
        rgMeta.textContent = 'CarPlay 导航通道已就绪，手机开启地图导航后将自动同步至仪表。';
        rgMeta.className = 'live-banner';
      } else {
        rgMeta.textContent = rg.tunnel_error
          ? ('CarPlay 导航通道待机（' + rg.tunnel_error + '）')
          : '等待 CarPlay 连接并开启地图导航...';
        rgMeta.className = 'live-banner';
      }
    }

    const bleMeta = document.getElementById('rgBleMeta');
    if (bleMeta) {
      const parts = [];
      if (ble.device_mac) parts.push('MAC=' + ble.device_mac);
      else if (ble.saved_mac) parts.push('已记住=' + ble.saved_mac);
      if (ble.transport) parts.push('通道=' + (ble.transport === 'l2cap_att' ? 'L2CAP直连' : 'BlueZ') + (ble.addr_type ? ('(' + ble.addr_type + ')') : ''));
      if (ble.connected) parts.push('安全=' + (ble.encrypted ? ('已配对加密(L' + (ble.security_level || 2) + ')') : ('未加密(L' + (ble.security_level || 1) + ')')));
      if (ble.mtu) parts.push('MTU=' + ble.mtu);
      if (ble.rssi_dbm !== null && ble.rssi_dbm !== undefined && ble.rssi_dbm > -120) {
        parts.push('信号=' + ble.rssi_dbm + 'dBm' + (ble.signal_pct ? ('(' + ble.signal_pct + '%)') : ''));
      }
      if (ble.cluster_version) parts.push('固件=' + ble.cluster_version);
      else if (ble.cluster_cv) parts.push('CV=' + ble.cluster_cv);
      parts.push('隧道 0x5201:' + (rg.count_5201 || 0) + ' / 0x5202:' + (rg.count_5202 || 0) + ' / 0x5204:' + (rg.count_5204 || 0));
      parts.push('TX:' + (ble.tx_messages || 0) + ' (' + (ble.tx_packets || 0) + '包) / RX:' + (ble.rx_messages || 0));
      if (ble.last_tx_summary) parts.push('最近: ' + ble.last_tx_summary);
      if (ble.detected_proto && ble.proto_mode && ble.proto_mode !== 'auto' && ble.proto_mode !== ble.detected_proto) {
        parts.push('建议切回「自动识别」(当前仪表识别为' + (ble.detected_proto === 'new' ? '新版' : '旧版') + ')');
      }
      if (ble.last_error) parts.push('提示: ' + ble.last_error);
      bleMeta.textContent = parts.join(' | ');
    }

    const bleEnEl = document.getElementById('rgBleEnabled');
    if (bleEnEl && typeof ble.enabled === 'boolean') bleEnEl.checked = ble.enabled;
    const bleProtoEl = document.getElementById('rgBleProto');
    if (bleProtoEl && ble.proto_mode && document.activeElement !== bleProtoEl) {
      bleProtoEl.value = ble.proto_mode;
    }
    const bleMacEl = document.getElementById('rgBleSavedMac');
    if (bleMacEl && document.activeElement !== bleMacEl && typeof ble.saved_mac === 'string') {
      bleMacEl.value = ble.saved_mac;
    }
    const bleNearbyEl = document.getElementById('rgBleNearby');
    if (bleNearbyEl) {
      const nearby = Array.isArray(ble.nearby_devices) ? ble.nearby_devices : [];
      if (!nearby.length) {
        bleNearbyEl.textContent = '';
      } else {
        bleNearbyEl.innerHTML = '';
        const hdr = document.createElement('div');
        hdr.style.marginBottom = '4px';
        hdr.textContent = '最近扫到的附近 BLE 设备（若未自动连上，可直接点「设为目标」）：';
        bleNearbyEl.appendChild(hdr);
        nearby.slice(0, 8).forEach(dev => {
          const row = document.createElement('div');
          row.className = 'ble-nearby-row';
          const txt = document.createElement('div');
          txt.className = 'ble-nearby-info';
          const dName = escapeHtml(dev.name || '(无广播名)');
          const dMac = escapeHtml(dev.address || '');
          const dExtra = [
            (dev.rssi !== undefined && dev.rssi !== null) ? (dev.rssi + 'dBm') : '',
            dev.addr_type ? escapeHtml(dev.addr_type) : ''
          ].filter(Boolean).join(' · ');
          txt.innerHTML = dName + ' <code>' + dMac + '</code>' + (dExtra ? (' · ' + dExtra) : '');
          const btn = document.createElement('button');
          btn.className = 'btn btn-sec btn-sm';
          btn.type = 'button';
          btn.textContent = (ble.saved_mac && dev.address && ble.saved_mac.toUpperCase() === String(dev.address).toUpperCase()) ? '当前目标' : '设为目标';
          btn.onclick = () => pickBleMac(dev.address || '');
          row.appendChild(txt);
          row.appendChild(btn);
          bleNearbyEl.appendChild(row);
        });
      }
    }
    document.getElementById('auto_fullscreen_enabled').checked = !!d.state.auto_fullscreen_enabled;
    document.getElementById('headset_audio_default').checked = !!d.state.headset_audio_default;

    if (d.ota) {
      document.getElementById('fwVer').textContent = 'v' + d.ota.version;
      document.getElementById('otaVerBadge').textContent = '当前 v' + d.ota.version;
      const rb = document.getElementById('btnRollback');
      if (d.ota.has_backup) {
        rb.style.display = '';
        rb.textContent = '回滚 v' + (d.ota.backup_version || '旧版') + ' ↩';
      } else {
        rb.style.display = 'none';
      }
    }
    updateSignalStrip();
  } catch (e) {}
}
async function refreshWifi() {
  try {
    const r = await fetch('/api/wifi/status');
    const w = await r.json();
    window._lastWifiStatus = w;
    const cardBadge = document.getElementById('stBikeWifiBadge');
    const addDet = document.getElementById('wifiAddDetails');
    if (w.connected && w.ssid) {
      const sigTxt = (w.signal_dbm !== null && w.signal_dbm !== undefined)
        ? ('信号 ' + (w.signal_pct !== null && w.signal_pct !== undefined ? w.signal_pct + '% ' : '') + '(' + w.signal_dbm + 'dBm)')
        : '';
      const subParts = [sigTxt, w.ip ? ('IP ' + w.ip) : ''].filter(Boolean);
      setStat('stBikeWifi', '已连 ' + w.ssid, 'ok', 'stBikeWifiSub', subParts.join(' · ') || '仪表热点在线');
      if (cardBadge) {
        cardBadge.textContent = '已连 ' + w.ssid + (w.signal_pct ? (' · ' + w.signal_pct + '%') : '');
        cardBadge.className = 'badge ok';
      }
      document.getElementById('wifiGuide').textContent = '当前已连接到「' + w.ssid + '」' + (w.ip ? ('（' + w.ip + (sigTxt ? ('，' + sigTxt) : '') + '）') : '') + '，点下方标签可快速切换已保存网络。';
      if (addDet && !window._wifiDetailsInit) {
        addDet.open = false;
        window._wifiDetailsInit = true;
      }
    } else {
      setStat('stBikeWifi', '未连接', 'warn', 'stBikeWifiSub', '请连接仪表或家用 Wi-Fi');
      if (cardBadge) {
        cardBadge.textContent = '未连接';
        cardBadge.className = 'badge warn';
      }
      document.getElementById('wifiGuide').textContent = '首次使用请先点击「扫描附近 Wi-Fi」连接您的摩托车仪表热点。';
      if (addDet && !window._wifiDetailsInit) {
        addDet.open = true;
        window._wifiDetailsInit = true;
      }
    }
    updateSignalStrip();
    const chips = document.getElementById('savedWifiChips');
    chips.innerHTML = '';
    (w.saved_networks || []).forEach(net => {
      const isCur = net.ssid === w.ssid;
      const div = document.createElement('div');
      div.className = 'chip' + (isCur ? ' current' : '');
      const span = document.createElement('span');
      span.className = 'name';
      span.textContent = (isCur ? '● ' : '') + net.ssid;
      span.onclick = () => selectSavedWifi(net.ssid);
      const del = document.createElement('button');
      del.type = 'button';
      del.textContent = '×';
      del.title = '删除';
      del.onclick = () => forgetWifi(net.ssid);
      div.appendChild(span);
      div.appendChild(del);
      chips.appendChild(div);
    });
  } catch (e) {}
}
async function scanWifi() {
  const btn = document.getElementById('btnScan');
  btn.disabled = true;
  btn.textContent = '正在扫描...';
  try {
    const r = await fetch('/api/wifi/scan');
    const d = await r.json();
    const list = document.getElementById('wifiScanList');
    list.innerHTML = '';
    const nets = d.networks || [];
    if (!nets.length) {
      list.style.display = 'none';
      toast('未扫描到附近 Wi-Fi，可手动输入名称');
    } else {
      nets.forEach(n => {
        const item = document.createElement('div');
        item.className = 'wifi-item';
        item.innerHTML = '<span>' + escapeHtml(n.ssid) + '</span><span class="wifi-meta">' + (n.secure ? '🔒 ' : '') + n.signal_pct + '%</span>';
        item.onclick = () => {
          document.getElementById('wifiSsid').value = n.ssid;
          document.getElementById('wifiPwd').focus();
          toast('已选择 ' + n.ssid);
        };
        list.appendChild(item);
      });
      list.style.display = 'flex';
    }
  } catch (e) {
    toast('扫描失败');
  } finally {
    btn.disabled = false;
    btn.textContent = '扫描附近 Wi-Fi';
  }
}
function escapeHtml(s) {
  return String(s).replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
}
async function connectWifi() {
  const ssid = document.getElementById('wifiSsid').value.trim();
  const password = document.getElementById('wifiPwd').value;
  if (!ssid) { toast('请先输入或点选 Wi-Fi 名称'); return; }
  const btn = document.getElementById('btnConnectWifi');
  btn.disabled = true;
  try {
    const r = await fetch('/api/wifi/connect', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({ssid, password})
    });
    const d = await r.json();
    if (!d.ok) { toast(d.error || '连接失败'); return; }
    toast('正在连接 ' + ssid + '...');
    document.getElementById('wifiPwd').value = '';
    setTimeout(refreshWifi, 3500);
    setTimeout(refreshWifi, 7500);
  } finally {
    btn.disabled = false;
  }
}
async function selectSavedWifi(ssid) {
  const r = await fetch('/api/wifi/select', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({ssid})
  });
  const d = await r.json();
  toast(d.ok ? ('正在切换到 ' + ssid + '...') : (d.error || '切换失败'));
  setTimeout(refreshWifi, 3500);
}
async function forgetWifi(ssid) {
  if (!confirm('删除已保存的 Wi-Fi「' + ssid + '」？')) return;
  await fetch('/api/wifi/forget', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({ssid})
  });
  toast('已删除 ' + ssid);
  refreshWifi();
}
function updateNightScheduleRow() {
  const row = document.getElementById('nightScheduleRow');
  const sel = document.getElementById('night_mode');
  if (!row || !sel) return;
  row.style.opacity = sel.value === 'auto' ? '1' : '0.52';
}
async function syncPhoneTime(showToast) {
  try {
    const r = await fetch('/api/time', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({
        epoch_ms: Date.now(),
        tz_offset_min: -new Date().getTimezoneOffset()
      })
    });
    const d = await r.json();
    if (d.ok) {
      if (showToast) toast('已同步手机时间：' + (d.box_time || ''));
      await refresh();
    } else if (showToast) {
      toast(d.error || '校时失败');
    }
  } catch (e) {
    if (showToast) toast('校时失败');
  }
}
async function saveCfg() {
  const body = {
    video_mode: document.getElementById('video_mode').value,
    bike_profile: document.getElementById('bike_profile').value,
    cluster_protocol: document.getElementById('cluster_protocol').value,
    night_mode: document.getElementById('night_mode').value,
    night_start: document.getElementById('night_start').value || '18:30',
    night_end: document.getElementById('night_end').value || '06:30',
    tz_offset_min: -new Date().getTimezoneOffset(),
    auto_fullscreen_enabled: document.getElementById('auto_fullscreen_enabled').checked,
    headset_audio_default: document.getElementById('headset_audio_default').checked,
    sim_trigger_duration_ms: Number(document.getElementById('sim_trigger_duration_ms').value),
    viewport_top: Number(document.getElementById('viewport_top').value),
    viewport_height: Number(document.getElementById('viewport_height').value)
  };
  await fetch('/api/config', {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify(body)});
  await refresh();
  refreshPreview();
  toast('设置已保存');
}
async function saveHotspot() {
  const box_name = document.getElementById('box_name').value.trim();
  const wifi_password = document.getElementById('box_wifi_pwd').value.trim();
  if (!box_name || wifi_password.length < 8) { toast('名称不能为空，密码至少 8 位'); return; }
  if (!confirm('修改后热点和蓝牙将重启为「' + box_name + '」，手机需重新连接，继续？')) return;
  const r = await fetch('/api/hotspot', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({box_name, wifi_password})
  });
  const d = await r.json();
  toast(d.ok ? ('已更新为 ' + d.box_name + '，热点重启中...') : (d.error || '修改失败'));
}
async function testTrigger() { await fetch('/api/test-trigger', {method:'POST'}); toast('已触发自动进全屏测试'); }
async function pushNaviTest(stepIcon) {
  const iconEl = document.getElementById('rgTestIcon');
  const distEl = document.getElementById('rgTestDist');
  const roadEl = document.getElementById('rgTestRoad');
  let iconVal = parseInt(iconEl.value || '2', 10);
  if (isNaN(iconVal)) iconVal = 2;
  if (stepIcon) {
    iconVal = iconVal >= 20 ? 1 : (iconVal + 1);
    iconEl.value = String(iconVal);
  }
  const distVal = Math.max(0, parseInt(distEl.value || '200', 10) || 200);
  const roadVal = (roadEl.value || '测试路口').trim();
  const r = await fetch('/api/navi/test', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({action: 'push', turn_icon: iconVal, turn_dist: distVal, total_dist: 3200, remain_time: 600, next_road: roadVal})
  });
  const d = await r.json();
  if (d.ok) {
    toast(d.ble_sent ? ('已通过仪表 BLE 推送: icon=' + iconVal + ' ' + distVal + 'm') : ('已缓存测试包 (等待仪表 BLE 连上): icon=' + iconVal + ' ' + distVal + 'm'));
  } else {
    toast(d.error || '下发失败');
  }
  await refresh();
}
async function clearNaviTest() {
  const r = await fetch('/api/navi/test', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({action: 'clear'})
  });
  const d = await r.json();
  toast(d.ok ? '已清除仪表简图导航' : (d.error || '清除失败'));
  await refresh();
}
async function saveBleNaviCfg() {
  const enabled = document.getElementById('rgBleEnabled').checked;
  const proto = document.getElementById('rgBleProto').value;
  const r = await fetch('/api/navi/test', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({action: 'config', enabled, proto})
  });
  const d = await r.json();
  toast(d.ok ? '已更新仪表简图配置' : (d.error || '保存失败'));
  await refresh();
}
async function saveBleMac() {
  const macEl = document.getElementById('rgBleSavedMac');
  const mac = macEl ? macEl.value.trim() : '';
  await pickBleMac(mac);
}
async function pickBleMac(mac) {
  const r = await fetch('/api/navi/test', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({action: 'config', saved_mac: (mac || '').trim(), reconnect: true})
  });
  const d = await r.json();
  if (d.ok) {
    toast(mac ? ('已锁定仪表 MAC ' + mac + ' 并发起直连') : '已清空锁定 MAC，恢复自动扫描 CQKY');
  } else {
    toast(d.error || '保存 MAC 失败');
  }
  await refresh();
}
async function reconnectBleNavi() {
  const r = await fetch('/api/navi/test', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({action: 'reconnect'})
  });
  const d = await r.json();
  toast(d.ok ? '已触发仪表 BLE 重连' : (d.error || '操作失败'));
  await refresh();
}
async function forgetPhone() {
  if (!confirm('确认清除全部已配对的手机蓝牙与连接记录？')) return;
  await fetch('/api/forget-phone', {method:'POST'});
  await refresh();
  await refreshPhones();
  refreshPreview();
  toast('已清除全部配对记录');
}
async function refreshPhones() {
  try {
    const r = await fetch('/api/phones');
    const d = await r.json();
    const box = document.getElementById('pairedPhoneList');
    if (!box) return;
    box.innerHTML = '';
    const list = d.phones || [];
    if (!list.length) {
      box.innerHTML = '<div class="wifi-meta" style="padding:4px 2px;line-height:1.5;">盒子里暂无已配对蓝牙手机。请在手机蓝牙里配对一次「KOVE」（若手机之前保存过 KOVE，请先点击「忽略此设备 / 取消配对」再重新搜索配对，盒端即会自动永久保存）。</div>';
      return;
    }
    list.forEach(p => {
      const item = document.createElement('div');
      item.className = 'phone-item';
      const isCp = p.type === 'carplay';
      const statusTxt = p.streaming ? '投屏中' : (p.connected ? '蓝牙已连' : '已配对');
      const info = document.createElement('div');
      info.className = 'phone-info';
      info.innerHTML =
        '<div class="phone-name">' + escapeHtml(p.alias || p.address) +
        '<span class="' + (isCp ? 'tag-cp' : 'tag-cl') + '">' + (isCp ? 'CarPlay' : 'CarLife') + '</span></div>' +
        '<div class="phone-sub">' + escapeHtml(p.address) + ' · ' + statusTxt + '</div>';
      const acts = document.createElement('div');
      acts.className = 'phone-acts';
      const btnSw = document.createElement('button');
      btnSw.type = 'button';
      btnSw.className = 'btn btn-sm';
      btnSw.textContent = p.streaming ? '当前连接' : '切换';
      btnSw.disabled = !!p.streaming;
      btnSw.onclick = () => switchPhone(p.type, p.address, p.alias || p.address);
      const btnDel = document.createElement('button');
      btnDel.type = 'button';
      btnDel.className = 'btn btn-danger btn-sm';
      btnDel.textContent = '删除';
      btnDel.onclick = () => removeSinglePhone(p.address, p.alias || p.address);
      acts.appendChild(btnSw);
      acts.appendChild(btnDel);
      item.appendChild(info);
      item.appendChild(acts);
      box.appendChild(item);
    });
  } catch (e) {}
}
async function switchPhone(mode, address, label) {
  const modeLabel = mode === 'carplay' ? 'CarPlay' : 'CarLife';
  const msg = label ? ('确认断开当前连接并切换至「' + label + '」(' + modeLabel + ')？') : ('确认断开当前连接并切换至 ' + modeLabel + '？');
  if (!confirm(msg)) return;
  const r = await fetch('/api/phones/switch', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({mode, address: address || ''})
  });
  const d = await r.json();
  toast(d.ok ? ('已切换并正在呼叫 ' + (label || modeLabel) + '...') : (d.error || '切换失败'));
  await refresh();
  await refreshPhones();
  refreshPreview();
}
async function removeSinglePhone(address, label) {
  if (!confirm('确认仅删除已配对设备「' + label + '」？不会影响其他已配对手机。')) return;
  const r = await fetch('/api/phones/forget', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({address})
  });
  const d = await r.json();
  toast(d.ok ? ('已删除 ' + label) : (d.error || '删除失败'));
  await refresh();
  await refreshPhones();
  refreshPreview();
}
function uploadOta() {
  const input = document.getElementById('otaFile');
  const file = input.files && input.files[0];
  if (!file) { toast('请先选择升级包文件'); return; }
  const btn = document.getElementById('btnOta');
  const prog = document.getElementById('otaProgress');
  const bar = document.getElementById('otaBar');
  const msg = document.getElementById('otaMsg');
  btn.disabled = true;
  prog.style.display = 'block';
  bar.style.width = '0%';
  msg.textContent = '正在上传并校验固件...';

  const xhr = new XMLHttpRequest();
  xhr.open('POST', '/api/ota/upload');
  xhr.setRequestHeader('Content-Type', 'application/octet-stream');
  xhr.setRequestHeader('X-Filename', encodeURIComponent(file.name));
  xhr.upload.onprogress = e => {
    if (e.lengthComputable) {
      const pct = Math.round(e.loaded * 100 / e.total);
      bar.style.width = pct + '%';
      msg.textContent = pct < 100 ? ('上传中 ' + pct + '%') : '校验与写入中，请勿断电...';
    }
  };
  xhr.onload = () => {
    btn.disabled = false;
    try {
      const d = JSON.parse(xhr.responseText);
      if (xhr.status === 200 && d.ok) {
        bar.style.width = '100%';
        msg.textContent = '已升级到 v' + d.version + '，服务重启中（约 5 秒）...';
        toast('升级成功，正在重启服务');
        setTimeout(() => { refreshAll(false); msg.textContent = '升级完成'; }, 5500);
      } else {
        msg.textContent = '升级失败：' + (d.error || xhr.statusText);
        toast('升级失败');
      }
    } catch (e) {
      msg.textContent = '升级响应异常';
    }
  };
  xhr.onerror = () => {
    btn.disabled = false;
    msg.textContent = '上传中断，请确认手机仍连在本机 Wi-Fi';
  };
  xhr.send(file);
}
async function rollbackOta() {
  if (!confirm('确认回滚到上一版本固件？')) return;
  const r = await fetch('/api/ota/rollback', {method:'POST'});
  const d = await r.json();
  if (d.ok) {
    toast('正在回滚至 v' + d.version + '...');
    setTimeout(() => { refreshAll(false); }, 5500);
  } else {
    toast(d.error || '回滚失败');
  }
}
syncPhoneTime(false);
refreshAll(false);
setInterval(pollSystem, 5000);
</script>
</body>
</html>
"""


class _SystemMetricsSampler:
    """Zero-subprocess CPU utilization, SoC temperature, and 1-minute loadavg sampler."""

    def __init__(
        self,
        *,
        stat_path: str | Path = "/proc/stat",
        thermal_dir: str | Path = "/sys/class/thermal",
        loadavg_path: str | Path = "/proc/loadavg",
        clock: Callable[[], float] = time.monotonic,
        min_interval_s: float = 0.25,
    ) -> None:
        self._stat_path = Path(stat_path)
        self._thermal_dir = Path(thermal_dir)
        self._loadavg_path = Path(loadavg_path)
        self._clock = clock
        self._min_interval_s = float(min_interval_s)
        self._lock = threading.Lock()
        self._prev_cpu: Optional[tuple[int, int]] = None
        self._last_sample_s: Optional[float] = None
        self._last_cpu_pct: Optional[float] = None

    def _read_cpu_totals(self) -> Optional[tuple[int, int]]:
        try:
            first_line = self._stat_path.read_text(encoding="utf-8", errors="ignore").splitlines()[0]
        except (OSError, IndexError):
            return None
        parts = first_line.split()
        if len(parts) < 5 or parts[0] != "cpu":
            return None
        try:
            vals = [int(p) for p in parts[1:]]
        except ValueError:
            return None
        idle = vals[3] + (vals[4] if len(vals) > 4 else 0)
        total = sum(vals)
        return total, idle

    def _read_temp_c(self) -> Optional[float]:
        if not self._thermal_dir.is_dir():
            return None
        best: Optional[float] = None
        try:
            zones = sorted(self._thermal_dir.glob("thermal_zone*/temp"))
        except OSError:
            return None
        for z in zones:
            try:
                raw = z.read_text(encoding="utf-8", errors="ignore").strip()
                val = float(raw)
            except (OSError, ValueError):
                continue
            temp_c = val / 1000.0 if abs(val) >= 1000.0 else val
            if -20.0 <= temp_c <= 130.0:
                if best is None or temp_c > best:
                    best = temp_c
        return round(best, 1) if best is not None else None

    def _read_load_1m(self) -> Optional[float]:
        try:
            tok = self._loadavg_path.read_text(encoding="utf-8", errors="ignore").split()[0]
            return round(float(tok), 2)
        except (OSError, IndexError, ValueError):
            return None

    def prime(self) -> None:
        with self._lock:
            cur = self._read_cpu_totals()
            if cur is not None:
                self._prev_cpu = cur
                self._last_sample_s = self._clock()

    def sample(self) -> dict[str, Optional[float]]:
        with self._lock:
            now_s = self._clock()
            cur = self._read_cpu_totals()
            if cur is not None:
                if self._prev_cpu is None:
                    self._prev_cpu = cur
                    self._last_sample_s = now_s
                else:
                    elapsed = now_s - (self._last_sample_s if self._last_sample_s is not None else now_s)
                    if self._last_cpu_pct is None or elapsed >= self._min_interval_s:
                        d_total = cur[0] - self._prev_cpu[0]
                        d_idle = cur[1] - self._prev_cpu[1]
                        if d_total > 0:
                            busy = max(0, min(d_total, d_total - d_idle))
                            self._last_cpu_pct = round(100.0 * busy / d_total, 1)
                            self._prev_cpu = cur
                            self._last_sample_s = now_s
            cpu_pct = self._last_cpu_pct
        return {
            "cpu_pct": cpu_pct,
            "temp_c": self._read_temp_c(),
            "load_1m": self._read_load_1m(),
        }


class _FreeBindThreadingHTTPServer(ThreadingHTTPServer):
    """ThreadingHTTPServer with Linux IP_FREEBIND so binding 192.168.50.1 succeeds before wlan_phone is up."""

    allow_reuse_address = True

    def server_bind(self) -> None:
        if sys.platform == "linux" and self.server_address[0] not in ("", "0.0.0.0", "127.0.0.1"):
            ip_freebind = getattr(socket, "IP_FREEBIND", 15)
            try:
                self.socket.setsockopt(socket.IPPROTO_IP, ip_freebind, 1)
            except OSError as exc:
                logger.debug("IP_FREEBIND skipped for %s: %s", self.server_address[0], exc)
        super().server_bind()


class WebPortalServer:
    """Thread-safe HTTP console for 摩投盒子 (Wi-Fi setup, UI preview, status, settings, OTA)."""

    def __init__(
        self,
        config: WebPortalConfig,
        state_store: StateStore,
        get_runtime_status: Callable[[], dict[str, Any]],
        on_config_updated: Optional[Callable[[Any], None]] = None,
        on_test_trigger: Optional[Callable[[], bool]] = None,
        on_forget_phone: Optional[Callable[[], None]] = None,
        on_launcher_preview: Optional[Callable[[bool], bytes]] = None,
        on_launcher_key: Optional[Callable[[str], bool]] = None,
        get_paired_devices: Optional[Callable[[], list[dict[str, Any]]]] = None,
        on_switch_phone: Optional[Callable[[str, Optional[str]], dict[str, Any]]] = None,
        on_remove_paired_device: Optional[Callable[[str], dict[str, Any]]] = None,
        on_sync_time: Optional[Callable[[float, Optional[int]], dict[str, Any]]] = None,
        on_navi_test: Optional[Callable[[dict[str, Any]], dict[str, Any]]] = None,
        wifi_manager: Optional[BikeWifiManager] = None,
        hotspot_manager: Optional[HotspotManager] = None,
        ota_manager: Optional[OtaManager] = None,
        system_sampler: Optional[_SystemMetricsSampler] = None,
    ) -> None:
        self.config = config
        self.state_store = state_store
        self.get_runtime_status = get_runtime_status
        self.on_config_updated = on_config_updated
        self.on_test_trigger = on_test_trigger
        self.on_forget_phone = on_forget_phone
        self.on_launcher_preview = on_launcher_preview
        self.on_launcher_key = on_launcher_key
        self.get_paired_devices = get_paired_devices
        self.on_switch_phone = on_switch_phone
        self.on_remove_paired_device = on_remove_paired_device
        self.on_sync_time = on_sync_time
        self.on_navi_test = on_navi_test
        self.wifi_manager = wifi_manager
        self.hotspot_manager = hotspot_manager
        self.ota_manager = ota_manager
        self._sys_sampler = system_sampler or _SystemMetricsSampler()
        self._server: Optional[ThreadingHTTPServer] = None
        self._thread: Optional[threading.Thread] = None

    @property
    def port(self) -> int:
        if self._server is not None:
            return int(self._server.server_address[1])
        return self.config.port

    def start(self) -> None:
        if not self.config.enabled or self._server is not None:
            return
        self._sys_sampler.prime()
        portal = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: object) -> None:
                logger.debug(format, *args)

            def _send_json(self, code: int, data: dict[str, Any]) -> None:
                body = json.dumps(data, ensure_ascii=False).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def _read_exact(self, length: int) -> bytes:
                chunks = bytearray()
                remaining = length
                while remaining > 0:
                    part = self.rfile.read(min(remaining, 65536))
                    if not part:
                        break
                    chunks.extend(part)
                    remaining -= len(part)
                return bytes(chunks)

            def do_GET(self) -> None:  # noqa: N802
                parsed = urlparse(self.path)
                route = parsed.path

                if route == "/api/status":
                    st = portal.state_store.snapshot()
                    payload: dict[str, Any] = {
                        "state": {
                            "active_mode": st.active_mode,
                            "last_connected_mode": st.last_connected_mode,
                            "has_paired_phone": st.has_paired_phone,
                            "auto_fullscreen_enabled": st.auto_fullscreen_enabled,
                            "headset_audio_default": st.headset_audio_default,
                            "night_mode": st.night_mode,
                            "night_start": st.night_start,
                            "night_end": st.night_end,
                            "tz_offset_min": st.tz_offset_min,
                            "video_mode": st.video_mode,
                            "bike_profile": st.bike_profile,
                            "cluster_protocol": st.cluster_protocol,
                            "box_name": st.box_name,
                            "wifi_password": st.wifi_password,
                            "viewport_top": st.viewport_top,
                            "viewport_height": st.viewport_height,
                            "sim_trigger_duration_ms": st.sim_trigger_duration_ms,
                        },
                        "runtime": portal.get_runtime_status(),
                        "system": portal._sys_sampler.sample(),
                    }
                    if portal.ota_manager is not None:
                        payload["ota"] = portal.ota_manager.get_status()
                    self._send_json(HTTPStatus.OK, payload)
                    return

                if route == "/api/phones":
                    phones = portal.get_paired_devices() if portal.get_paired_devices is not None else []
                    rt = portal.get_runtime_status()
                    self._send_json(
                        HTTPStatus.OK,
                        {
                            "ok": True,
                            "phones": phones,
                            "active_channel": rt.get("phone_channel"),
                        },
                    )
                    return

                if route == "/api/wifi/status":
                    if portal.wifi_manager is None:
                        self._send_json(
                            HTTPStatus.OK,
                            {
                                "connected": False,
                                "ssid": "",
                                "ip": "",
                                "signal_dbm": None,
                                "signal_pct": None,
                                "phone_ap": {"connected": False, "station_count": 0, "signal_dbm": None, "signal_pct": None},
                                "saved_networks": [],
                            },
                        )
                    else:
                        st_wifi = dict(portal.wifi_manager.get_status())
                        if hasattr(portal.wifi_manager, "get_ap_signal"):
                            st_wifi["phone_ap"] = portal.wifi_manager.get_ap_signal()
                        self._send_json(HTTPStatus.OK, st_wifi)
                    return

                if route == "/api/wifi/scan":
                    nets = portal.wifi_manager.scan() if portal.wifi_manager is not None else []
                    self._send_json(HTTPStatus.OK, {"ok": True, "networks": nets})
                    return

                if route == "/api/ota/status":
                    st_ota = portal.ota_manager.get_status() if portal.ota_manager is not None else {"version": "1.0.0", "has_backup": False}
                    self._send_json(HTTPStatus.OK, st_ota)
                    return

                if route == "/api/logs":
                    sections: list[str] = ["=== Motou Box Diagnostic Snapshot ==="]
                    if portal.ota_manager is not None:
                        sections.append(f"OTA: {json.dumps(portal.ota_manager.get_status(), ensure_ascii=False)}")
                    rt_snap = portal.get_runtime_status()
                    if "reconnect_metrics" in rt_snap:
                        sections.append(
                            f"Reconnect Metrics: {json.dumps(rt_snap['reconnect_metrics'], ensure_ascii=False)}"
                        )
                    sections.append(f"Runtime: {json.dumps(rt_snap, ensure_ascii=False)}")
                    for title, cmd in (
                        ("Interfaces", ["ip", "-br", "a"]),
                        ("Bluetooth", ["hciconfig", "-a"]),
                        ("Bluetooth Devices", ["bluetoothctl", "devices"]),
                        ("Bluetooth MGMT Info", ["sh", "-c", "btmgmt info 2>&1 || true"]),
                        (
                            "BT Storage",
                            [
                                "sh",
                                "-c",
                                "ls -la /var/lib/bluetooth /var/lib/bluetooth/* 2>&1 || true; "
                                "for f in /var/lib/bluetooth/*/*/info; do [ -f \"$f\" ] || continue; "
                                "echo \"=== $f ===\"; "
                                "grep -E '^(Name|Trusted|Services)=' \"$f\" 2>/dev/null || true; "
                                "grep -q '\\[LinkKey\\]' \"$f\" && echo 'LinkKey=PRESENT' || echo 'LinkKey=MISSING'; "
                                "grep -q '\\[LongTermKey\\]' \"$f\" && echo 'LongTermKey=PRESENT' || echo 'LongTermKey=MISSING'; "
                                "done",
                            ],
                        ),
                        (
                            "BlueZ Boot & Errors",
                            [
                                "sh",
                                "-c",
                                "journalctl -u siqi-relay -u siqi-bt-hci -u bluetooth -b --no-pager 2>&1 | grep -iE 'bluez|bluetooth|hci|iap2|hfp|auto-reconnect|error|traceback' | tail -n 120 || true",
                            ],
                        ),
                        (
                            "Journal (last 500)",
                            ["journalctl", "-u", "siqi-relay", "-u", "bluetooth", "-u", "hostapd", "-n", "500", "--no-pager"],
                        ),
                    ):
                        sections.append(f"\n--- {title} ---")
                        try:
                            out = subprocess.check_output(cmd, stderr=subprocess.STDOUT, text=True, timeout=5.0)
                        except Exception as exc:
                            out = f"unavailable: {exc}"
                        sections.append(out.strip())
                    raw = ("\n".join(sections) + "\n").encode("utf-8")
                    self.send_response(HTTPStatus.OK)
                    self.send_header("Content-Type", "text/plain; charset=utf-8")
                    self.send_header("Content-Disposition", 'attachment; filename="motou-box-logs.txt"')
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)
                    return

                if route == "/api/launcher-preview.png" and portal.on_launcher_preview is not None:
                    qs = parse_qs(parsed.query)
                    show_bounds = qs.get("bounds", ["0"])[0] in ("1", "true", "yes")
                    png = portal.on_launcher_preview(show_bounds)
                    self.send_response(HTTPStatus.OK)
                    self.send_header("Content-Type", "image/png")
                    self.send_header("Cache-Control", "no-store")
                    self.send_header("Content-Length", str(len(png)))
                    self.end_headers()
                    self.wfile.write(png)
                    return

                if route in ("/", "/index.html"):
                    body = _HTML_PAGE.encode("utf-8")
                    self.send_response(HTTPStatus.OK)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return

                self.send_error(HTTPStatus.NOT_FOUND)

            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length", "0") or "0")
                route = urlparse(self.path).path

                if route == "/api/ota/upload":
                    if portal.ota_manager is None:
                        self._send_json(HTTPStatus.SERVICE_UNAVAILABLE, {"ok": False, "error": "OTA 未启用"})
                        return
                    if length <= 0 or length > MAX_OTA_BYTES:
                        self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "升级包大小无效（上限 32MB）"})
                        return
                    try:
                        raw_pkg = self._read_exact(length)
                        fname = unquote(self.headers.get("X-Filename", "update.ota.tar.gz"))
                        result = portal.ota_manager.apply_archive(raw_pkg, filename=fname)
                        self._send_json(HTTPStatus.OK, result)
                    except Exception as exc:
                        self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})
                    return

                if route == "/api/ota/rollback":
                    if portal.ota_manager is None:
                        self._send_json(HTTPStatus.SERVICE_UNAVAILABLE, {"ok": False, "error": "OTA 未启用"})
                        return
                    try:
                        res = portal.ota_manager.rollback()
                        self._send_json(HTTPStatus.OK, res)
                    except Exception as exc:
                        self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})
                    return

                raw_body = self._read_exact(min(length, 16384)) if length > 0 else b"{}"

                if route == "/api/wifi/connect":
                    if portal.wifi_manager is None:
                        self._send_json(HTTPStatus.SERVICE_UNAVAILABLE, {"ok": False, "error": "Wi-Fi 管理未启用"})
                        return
                    try:
                        payload = json.loads(raw_body.decode("utf-8"))
                        res = portal.wifi_manager.connect(
                            str(payload.get("ssid", "")),
                            str(payload.get("password", "")),
                        )
                        self._send_json(HTTPStatus.OK, res)
                    except Exception as exc:
                        self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})
                    return

                if route == "/api/wifi/select":
                    if portal.wifi_manager is None:
                        self._send_json(HTTPStatus.SERVICE_UNAVAILABLE, {"ok": False, "error": "Wi-Fi 管理未启用"})
                        return
                    try:
                        payload = json.loads(raw_body.decode("utf-8"))
                        res = portal.wifi_manager.select_saved(str(payload.get("ssid", "")))
                        self._send_json(HTTPStatus.OK, res)
                    except Exception as exc:
                        self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})
                    return

                if route == "/api/wifi/forget":
                    if portal.wifi_manager is None:
                        self._send_json(HTTPStatus.SERVICE_UNAVAILABLE, {"ok": False, "error": "Wi-Fi 管理未启用"})
                        return
                    try:
                        payload = json.loads(raw_body.decode("utf-8"))
                        res = portal.wifi_manager.forget(str(payload.get("ssid", "")))
                        self._send_json(HTTPStatus.OK, res)
                    except Exception as exc:
                        self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})
                    return

                if route == "/api/hotspot":
                    if portal.hotspot_manager is None:
                        self._send_json(HTTPStatus.SERVICE_UNAVAILABLE, {"ok": False, "error": "热点修改未启用"})
                        return
                    try:
                        payload = json.loads(raw_body.decode("utf-8"))
                        res = portal.hotspot_manager.update_hotspot(
                            str(payload.get("box_name", "")),
                            str(payload.get("wifi_password", "")),
                        )
                        self._send_json(HTTPStatus.OK, res)
                    except Exception as exc:
                        self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})
                    return

                if route == "/api/config":
                    try:
                        payload = json.loads(raw_body.decode("utf-8"))
                        if not isinstance(payload, dict):
                            raise ValueError("JSON body must be an object")
                        allowed = {}
                        if "active_mode" in payload and payload["active_mode"] in VALID_ACTIVE_MODES:
                            allowed["active_mode"] = payload["active_mode"]
                        if "bike_profile" in payload and payload["bike_profile"] in BIKE_PROFILES:
                            allowed["bike_profile"] = payload["bike_profile"]
                        if "cluster_protocol" in payload and payload["cluster_protocol"] in VALID_CLUSTER_PROTOCOLS:
                            allowed["cluster_protocol"] = payload["cluster_protocol"]
                        if "night_mode" in payload and payload["night_mode"] in VALID_NIGHT_MODES:
                            allowed["night_mode"] = payload["night_mode"]
                        if "night_start" in payload:
                            allowed["night_start"] = sanitize_hhmm(payload["night_start"], "18:30")
                        if "night_end" in payload:
                            allowed["night_end"] = sanitize_hhmm(payload["night_end"], "06:30")
                        if "tz_offset_min" in payload:
                            allowed["tz_offset_min"] = int(payload["tz_offset_min"])
                        if "video_mode" in payload and payload["video_mode"] in VALID_VIDEO_MODES:
                            allowed["video_mode"] = payload["video_mode"]
                        for bool_key in ("auto_fullscreen_enabled", "headset_audio_default"):
                            if bool_key in payload:
                                allowed[bool_key] = bool(payload[bool_key])
                        for int_key in ("viewport_top", "viewport_height", "sim_trigger_duration_ms"):
                            if int_key in payload:
                                allowed[int_key] = int(payload[int_key])
                        updated = portal.state_store.update(**allowed)
                        if portal.on_config_updated:
                            portal.on_config_updated(updated)
                        self._send_json(HTTPStatus.OK, {"ok": True, "active_mode": updated.active_mode})
                    except Exception as exc:
                        self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})
                    return

                if route == "/api/time":
                    if portal.on_sync_time is None:
                        self._send_json(HTTPStatus.SERVICE_UNAVAILABLE, {"ok": False, "error": "校时接口未启用"})
                        return
                    try:
                        payload = json.loads(raw_body.decode("utf-8"))
                        if "epoch_ms" in payload:
                            epoch_ms = float(payload["epoch_ms"])
                        elif "epoch_s" in payload:
                            epoch_ms = float(payload["epoch_s"]) * 1000.0
                        else:
                            raise ValueError("缺少 epoch_ms 参数")
                        tz_raw = payload.get("tz_offset_min")
                        tz_min = int(tz_raw) if tz_raw is not None else None
                        res = portal.on_sync_time(epoch_ms, tz_min)
                        self._send_json(HTTPStatus.OK, res)
                    except Exception as exc:
                        self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})
                    return

                if route == "/api/launcher-key":
                    try:
                        payload = json.loads(raw_body.decode("utf-8"))
                        action = str(payload.get("action", "")).strip().lower()
                        changed = portal.on_launcher_key(action) if portal.on_launcher_key else False
                        self._send_json(HTTPStatus.OK, {"ok": True, "changed": changed})
                    except Exception as exc:
                        self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})
                    return

                if route == "/api/test-trigger":
                    triggered = portal.on_test_trigger() if portal.on_test_trigger else False
                    self._send_json(HTTPStatus.OK, {"ok": True, "triggered": triggered})
                    return

                if route == "/api/navi/test":
                    if portal.on_navi_test is None:
                        self._send_json(HTTPStatus.SERVICE_UNAVAILABLE, {"ok": False, "error": "简图测试未启用"})
                        return
                    try:
                        payload = json.loads(raw_body.decode("utf-8")) if raw_body else {}
                        if not isinstance(payload, dict):
                            raise ValueError("JSON body must be an object")
                        res = portal.on_navi_test(payload)
                        self._send_json(HTTPStatus.OK, res)
                    except Exception as exc:
                        self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})
                    return

                if route == "/api/phones/switch":
                    if portal.on_switch_phone is None:
                        self._send_json(HTTPStatus.SERVICE_UNAVAILABLE, {"ok": False, "error": "切机功能未启用"})
                        return
                    try:
                        payload = json.loads(raw_body.decode("utf-8"))
                        mode = str(payload.get("mode", "")).strip().lower()
                        if mode not in ("carplay", "carlife"):
                            raise ValueError("mode 必须为 carplay 或 carlife")
                        addr = str(payload.get("address", "")).strip() or None
                        res = portal.on_switch_phone(mode, addr)
                        self._send_json(HTTPStatus.OK, res)
                    except Exception as exc:
                        self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})
                    return

                if route == "/api/phones/forget":
                    if portal.on_remove_paired_device is None:
                        self._send_json(HTTPStatus.SERVICE_UNAVAILABLE, {"ok": False, "error": "单设备删除未启用"})
                        return
                    try:
                        payload = json.loads(raw_body.decode("utf-8"))
                        addr = str(payload.get("address", "")).strip()
                        res = portal.on_remove_paired_device(addr)
                        code = HTTPStatus.OK if res.get("ok") else HTTPStatus.BAD_REQUEST
                        self._send_json(code, res)
                    except Exception as exc:
                        self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})
                    return

                if route == "/api/forget-phone":
                    updated = portal.state_store.forget_phone()
                    if portal.on_forget_phone:
                        portal.on_forget_phone()
                    if portal.on_config_updated:
                        portal.on_config_updated(updated)
                    self._send_json(HTTPStatus.OK, {"ok": True, "has_paired_phone": updated.has_paired_phone})
                    return

                self.send_error(HTTPStatus.NOT_FOUND)

        bind_host = self.config.bind_host
        try:
            self._server = _FreeBindThreadingHTTPServer((bind_host, self.config.port), Handler)
        except OSError as exc:
            if exc.errno == errno.EADDRNOTAVAIL and bind_host not in ("", "0.0.0.0", "127.0.0.1"):
                logger.warning(
                    "Web portal bind on %s:%d unavailable (%s); falling back to 127.0.0.1",
                    bind_host,
                    self.config.port,
                    exc,
                )
                bind_host = "127.0.0.1"
                self._server = _FreeBindThreadingHTTPServer((bind_host, self.config.port), Handler)
            else:
                raise
        self._thread = threading.Thread(
            target=self._server.serve_forever, name="SiQiWebPortal", daemon=True
        )
        self._thread.start()
        logger.info("Web config portal listening on http://%s:%d", bind_host, self.port)

    def stop(self) -> None:
        srv = self._server
        self._server = None
        if srv is not None:
            try:
                srv.shutdown()
                srv.server_close()
            except Exception:
                pass
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=1.0)
        self._thread = None
