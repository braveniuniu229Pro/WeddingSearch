#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
婚宴座位查询系统

运行：
    python search.py

默认启动在 0.0.0.0:8000，同一 Wi-Fi 下的手机可以通过电脑局域网 IP 访问。
数据保存在当前目录的 wedding_tables.db 文件中。
"""

from __future__ import annotations

import argparse
import html
import json
import socket
import sqlite3
from contextlib import contextmanager
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Iterator
from urllib.parse import parse_qs, urlparse


BASE_DIR = Path(__file__).resolve().parent
DATABASE_PATH = BASE_DIR / "wedding_tables.db"
DEFAULT_TABLE_COUNT = 23
DEFAULT_SEATS_PER_TABLE = 10
MAX_BODY_SIZE = 1024 * 1024


def normalize_name(name: str) -> str:
    """用于搜索：去掉所有空白并转小写。"""
    return "".join(str(name).split()).lower()


def get_connection() -> sqlite3.Connection:
    conn = sqlite3.connect(DATABASE_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


@contextmanager
def db_session() -> Iterator[sqlite3.Connection]:
    conn = get_connection()
    try:
        with conn:
            yield conn
    finally:
        conn.close()


def init_db(
    table_count: int = DEFAULT_TABLE_COUNT,
    seats_per_table: int = DEFAULT_SEATS_PER_TABLE,
) -> None:
    with db_session() as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS tables (
                table_no INTEGER PRIMARY KEY,
                table_name TEXT NOT NULL DEFAULT '',
                updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TABLE IF NOT EXISTS guests (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                table_no INTEGER NOT NULL,
                seat_no INTEGER NOT NULL,
                guest_name TEXT NOT NULL DEFAULT '',
                normalized_name TEXT NOT NULL DEFAULT '',
                updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(table_no, seat_no),
                FOREIGN KEY(table_no) REFERENCES tables(table_no) ON DELETE CASCADE
            );

            CREATE INDEX IF NOT EXISTS idx_guests_normalized_name
            ON guests(normalized_name);
            """
        )

        for table_no in range(1, table_count + 1):
            conn.execute(
                """
                INSERT INTO tables(table_no, table_name)
                VALUES(?, '')
                ON CONFLICT(table_no) DO NOTHING
                """,
                (table_no,),
            )
            for seat_no in range(1, seats_per_table + 1):
                conn.execute(
                    """
                    INSERT INTO guests(table_no, seat_no, guest_name, normalized_name)
                    VALUES(?, ?, '', '')
                    ON CONFLICT(table_no, seat_no) DO NOTHING
                    """,
                    (table_no, seat_no),
                )


def load_tables() -> list[dict[str, Any]]:
    with db_session() as conn:
        rows = conn.execute(
            """
            SELECT
                t.table_no,
                t.table_name,
                g.seat_no,
                g.guest_name
            FROM tables AS t
            LEFT JOIN guests AS g ON g.table_no = t.table_no
            ORDER BY t.table_no, g.seat_no
            """
        ).fetchall()

    result: dict[int, dict[str, Any]] = {}
    for row in rows:
        table_no = int(row["table_no"])
        result.setdefault(
            table_no,
            {
                "table_no": table_no,
                "table_name": row["table_name"] or "",
                "guests": [],
            },
        )
        if row["seat_no"] is not None:
            result[table_no]["guests"].append(
                {
                    "seat_no": int(row["seat_no"]),
                    "guest_name": row["guest_name"] or "",
                }
            )

    return [result[key] for key in sorted(result)]


def save_tables(tables: list[dict[str, Any]]) -> None:
    with db_session() as conn:
        for table in tables:
            table_no = int(table.get("table_no", 0))
            if not 1 <= table_no <= DEFAULT_TABLE_COUNT:
                raise ValueError(f"桌号必须在 1 到 {DEFAULT_TABLE_COUNT} 之间")

            table_name = str(table.get("table_name", "")).strip()[:80]
            conn.execute(
                """
                UPDATE tables
                SET table_name = ?, updated_at = CURRENT_TIMESTAMP
                WHERE table_no = ?
                """,
                (table_name, table_no),
            )

            guests = table.get("guests", [])
            if not isinstance(guests, list):
                raise ValueError("宾客名单格式不正确")

            for guest in guests[:DEFAULT_SEATS_PER_TABLE]:
                seat_no = int(guest.get("seat_no", 0))
                if not 1 <= seat_no <= DEFAULT_SEATS_PER_TABLE:
                    raise ValueError(
                        f"座位号必须在 1 到 {DEFAULT_SEATS_PER_TABLE} 之间"
                    )

                guest_name = str(guest.get("guest_name", "")).strip()[:40]
                conn.execute(
                    """
                    INSERT INTO guests(
                        table_no,
                        seat_no,
                        guest_name,
                        normalized_name,
                        updated_at
                    )
                    VALUES(?, ?, ?, ?, CURRENT_TIMESTAMP)
                    ON CONFLICT(table_no, seat_no) DO UPDATE SET
                        guest_name = excluded.guest_name,
                        normalized_name = excluded.normalized_name,
                        updated_at = CURRENT_TIMESTAMP
                    """,
                    (table_no, seat_no, guest_name, normalize_name(guest_name)),
                )


def search_guests(name: str) -> dict[str, Any]:
    query = str(name).strip()
    normalized = normalize_name(query)
    if not normalized:
        return {"query": query, "match_type": "empty", "matches": []}

    with db_session() as conn:
        exact_rows = conn.execute(
            """
            SELECT
                t.table_no,
                t.table_name,
                g.seat_no,
                g.guest_name
            FROM guests AS g
            JOIN tables AS t ON t.table_no = g.table_no
            WHERE g.normalized_name = ?
              AND g.guest_name <> ''
            ORDER BY t.table_no, g.seat_no
            """,
            (normalized,),
        ).fetchall()

        if exact_rows:
            rows = exact_rows
            match_type = "exact"
        else:
            rows = conn.execute(
                """
                SELECT
                    t.table_no,
                    t.table_name,
                    g.seat_no,
                    g.guest_name
                FROM guests AS g
                JOIN tables AS t ON t.table_no = g.table_no
                WHERE g.normalized_name LIKE ?
                  AND g.guest_name <> ''
                ORDER BY t.table_no, g.seat_no
                LIMIT 20
                """,
                (f"%{normalized}%",),
            ).fetchall()
            match_type = "partial" if rows else "none"

    return {
        "query": query,
        "match_type": match_type,
        "matches": [
            {
                "table_no": int(row["table_no"]),
                "table_name": row["table_name"] or "",
                "seat_no": int(row["seat_no"]),
                "guest_name": row["guest_name"] or "",
            }
            for row in rows
        ],
    }


def get_lan_ip() -> str:
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.connect(("8.8.8.8", 80))
            return sock.getsockname()[0]
    except OSError:
        try:
            return socket.gethostbyname(socket.gethostname())
        except OSError:
            return "127.0.0.1"


class WeddingRequestHandler(BaseHTTPRequestHandler):
    server_version = "WeddingSeatSearch/1.0"

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path.rstrip("/") or "/"

        if path == "/":
            self.send_html(INDEX_HTML)
            return

        if path == "/admin":
            self.send_html(ADMIN_HTML)
            return

        if path == "/api/tables":
            self.send_json({"tables": load_tables()})
            return

        if path == "/api/search":
            params = parse_qs(parsed.query)
            name = params.get("name", [""])[0]
            self.send_json(search_guests(name))
            return

        self.send_error(HTTPStatus.NOT_FOUND, "页面不存在")

    def do_POST(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path.rstrip("/") or "/"

        if path != "/api/tables":
            self.send_error(HTTPStatus.NOT_FOUND, "接口不存在")
            return

        try:
            content_length = int(self.headers.get("Content-Length", "0"))
            if content_length > MAX_BODY_SIZE:
                raise ValueError("提交内容过大")

            body = self.rfile.read(content_length).decode("utf-8")
            payload = json.loads(body or "{}")
            tables = payload.get("tables", [])
            if not isinstance(tables, list):
                raise ValueError("tables 必须是数组")

            save_tables(tables)
            self.send_json({"ok": True, "tables": load_tables()})
        except (json.JSONDecodeError, UnicodeDecodeError, ValueError) as exc:
            self.send_json({"ok": False, "error": str(exc)}, status=400)

    def send_html(self, content: str, status: int = 200) -> None:
        data = content.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def send_json(self, payload: dict[str, Any], status: int = 200) -> None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, fmt: str, *args: Any) -> None:
        safe_message = html.escape(fmt % args)
        print(f"[访问] {self.address_string()} - {safe_message}")


INDEX_HTML = r"""<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>婚宴座位查询</title>
  <style>
    :root {
      color-scheme: light;
      --bg: #f7f3ee;
      --panel: #ffffff;
      --text: #26201c;
      --muted: #716862;
      --line: #ded4ca;
      --accent: #b3424a;
      --accent-dark: #8d2e36;
      --ok: #22715d;
      --shadow: 0 18px 45px rgba(71, 42, 30, 0.13);
    }

    * {
      box-sizing: border-box;
    }

    body {
      margin: 0;
      min-height: 100vh;
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", "Microsoft YaHei", sans-serif;
      color: var(--text);
      background:
        linear-gradient(135deg, rgba(179, 66, 74, 0.11), transparent 38%),
        linear-gradient(225deg, rgba(34, 113, 93, 0.10), transparent 32%),
        var(--bg);
    }

    .page {
      width: min(760px, calc(100% - 32px));
      margin: 0 auto;
      padding: 42px 0 32px;
    }

    header {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 16px;
      margin-bottom: 26px;
    }

    h1 {
      margin: 0;
      font-size: clamp(30px, 8vw, 54px);
      line-height: 1.05;
      letter-spacing: 0;
    }

    .admin-link {
      flex: 0 0 auto;
      color: var(--accent-dark);
      font-size: 15px;
      text-decoration: none;
      border-bottom: 1px solid currentColor;
    }

    .search-panel {
      background: var(--panel);
      border: 1px solid var(--line);
      border-radius: 8px;
      box-shadow: var(--shadow);
      padding: 22px;
    }

    .search-form {
      display: grid;
      grid-template-columns: 1fr auto;
      gap: 12px;
    }

    input,
    button {
      height: 52px;
      border-radius: 8px;
      font: inherit;
    }

    input {
      width: 100%;
      border: 1px solid #cfc3b8;
      padding: 0 15px;
      font-size: 18px;
      background: #fffdfa;
      color: var(--text);
      outline: none;
    }

    input:focus {
      border-color: var(--accent);
      box-shadow: 0 0 0 3px rgba(179, 66, 74, 0.15);
    }

    button {
      border: 0;
      padding: 0 22px;
      cursor: pointer;
      color: #fff;
      background: var(--accent);
      font-weight: 700;
    }

    button:active {
      background: var(--accent-dark);
    }

    .hint {
      margin: 14px 0 0;
      color: var(--muted);
      font-size: 14px;
      line-height: 1.6;
    }

    .result {
      margin-top: 18px;
      display: grid;
      gap: 12px;
    }

    .empty,
    .result-card {
      border: 1px solid var(--line);
      border-radius: 8px;
      background: #fffdfa;
      padding: 16px;
    }

    .empty {
      color: var(--muted);
      line-height: 1.7;
    }

    .result-card {
      display: grid;
      grid-template-columns: auto 1fr;
      gap: 14px;
      align-items: center;
    }

    .table-badge {
      display: grid;
      place-items: center;
      min-width: 86px;
      min-height: 86px;
      border-radius: 8px;
      color: #fff;
      background: var(--ok);
      font-weight: 800;
      text-align: center;
      line-height: 1.15;
    }

    .table-badge strong {
      display: block;
      font-size: 34px;
    }

    .guest-name {
      margin: 0 0 8px;
      font-size: 24px;
      font-weight: 800;
    }

    .meta {
      margin: 0;
      color: var(--muted);
      line-height: 1.7;
    }

    .match-type {
      margin-top: 8px;
      color: var(--accent-dark);
      font-size: 14px;
    }

    @media (max-width: 560px) {
      .page {
        width: min(100% - 24px, 760px);
        padding-top: 26px;
      }

      header {
        align-items: flex-start;
        flex-direction: column;
      }

      .search-panel {
        padding: 16px;
      }

      .search-form {
        grid-template-columns: 1fr;
      }

      button {
        width: 100%;
      }

      .result-card {
        grid-template-columns: 1fr;
      }

      .table-badge {
        min-height: 74px;
      }
    }
  </style>
</head>
<body>
  <main class="page">
    <header>
      <h1>婚宴座位查询</h1>
      <a class="admin-link" href="/admin">录入 / 管理</a>
    </header>

    <section class="search-panel">
      <form class="search-form" id="searchForm">
        <input id="nameInput" name="name" type="search" placeholder="请输入姓名" autocomplete="off" autofocus>
        <button type="submit">查询桌号</button>
      </form>
      <p class="hint">输入完整姓名会优先精确匹配；没有精确结果时，会显示包含该文字的名单。</p>
      <div class="result" id="result"></div>
    </section>
  </main>

  <script>
    const form = document.querySelector("#searchForm");
    const input = document.querySelector("#nameInput");
    const result = document.querySelector("#result");

    function escapeHtml(value) {
      return String(value)
        .replaceAll("&", "&amp;")
        .replaceAll("<", "&lt;")
        .replaceAll(">", "&gt;")
        .replaceAll('"', "&quot;")
        .replaceAll("'", "&#039;");
    }

    function renderEmpty(message) {
      result.innerHTML = `<div class="empty">${escapeHtml(message)}</div>`;
    }

    function renderMatches(data) {
      if (!data.matches || data.matches.length === 0) {
        renderEmpty(`没有找到“${data.query}”的座位，请确认姓名是否录入或是否有错别字。`);
        return;
      }

      const prefix = data.match_type === "partial"
        ? `<div class="match-type">未找到完全一致的姓名，以下是可能匹配的结果。</div>`
        : "";

      result.innerHTML = prefix + data.matches.map(item => {
        const tableName = item.table_name ? `（${escapeHtml(item.table_name)}）` : "";
        return `
          <article class="result-card">
            <div class="table-badge">第<strong>${item.table_no}</strong>桌</div>
            <div>
              <p class="guest-name">${escapeHtml(item.guest_name)}</p>
              <p class="meta">桌号：第 ${item.table_no} 桌 ${tableName}</p>
              <p class="meta">座位序号：${item.seat_no}</p>
            </div>
          </article>
        `;
      }).join("");
    }

    async function searchName() {
      const name = input.value.trim();
      if (!name) {
        renderEmpty("请输入要查询的姓名。");
        input.focus();
        return;
      }

      result.innerHTML = `<div class="empty">查询中...</div>`;
      try {
        const response = await fetch(`/api/search?name=${encodeURIComponent(name)}`);
        const data = await response.json();
        renderMatches(data);
      } catch (error) {
        renderEmpty("查询失败，请确认电脑上的后端服务正在运行。");
      }
    }

    form.addEventListener("submit", event => {
      event.preventDefault();
      searchName();
    });
  </script>
</body>
</html>
"""


ADMIN_HTML = r"""<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>婚宴座位录入</title>
  <style>
    :root {
      color-scheme: light;
      --bg: #f6f4f1;
      --panel: #ffffff;
      --text: #241f1b;
      --muted: #706861;
      --line: #ddd5ce;
      --field: #fffdfa;
      --accent: #b3424a;
      --accent-dark: #8d2e36;
      --ok: #22715d;
      --shadow: 0 10px 28px rgba(54, 38, 29, 0.09);
    }

    * {
      box-sizing: border-box;
    }

    body {
      margin: 0;
      min-height: 100vh;
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", "Microsoft YaHei", sans-serif;
      color: var(--text);
      background: var(--bg);
    }

    .topbar {
      position: sticky;
      top: 0;
      z-index: 10;
      border-bottom: 1px solid var(--line);
      background: rgba(246, 244, 241, 0.94);
      backdrop-filter: blur(12px);
    }

    .topbar-inner {
      width: min(1180px, calc(100% - 28px));
      min-height: 72px;
      margin: 0 auto;
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 14px;
    }

    h1 {
      margin: 0;
      font-size: 24px;
      letter-spacing: 0;
    }

    .nav {
      display: flex;
      align-items: center;
      gap: 10px;
    }

    .query-link,
    button {
      height: 42px;
      border-radius: 8px;
      font: inherit;
      font-weight: 700;
    }

    .query-link {
      display: inline-flex;
      align-items: center;
      padding: 0 14px;
      color: var(--accent-dark);
      text-decoration: none;
      border: 1px solid #cdbfba;
      background: #fffdfa;
    }

    button {
      border: 0;
      padding: 0 16px;
      cursor: pointer;
      color: #fff;
      background: var(--accent);
    }

    button:disabled {
      cursor: wait;
      opacity: 0.68;
    }

    main {
      width: min(1180px, calc(100% - 28px));
      margin: 0 auto;
      padding: 22px 0 44px;
    }

    .notice {
      margin: 0 0 16px;
      color: var(--muted);
      line-height: 1.7;
    }

    .status {
      margin: 0 0 16px;
      min-height: 26px;
      color: var(--muted);
      font-weight: 700;
    }

    .status.ok {
      color: var(--ok);
    }

    .status.error {
      color: var(--accent-dark);
    }

    .tables {
      display: grid;
      grid-template-columns: repeat(auto-fit, minmax(280px, 1fr));
      gap: 14px;
    }

    .table-card {
      border: 1px solid var(--line);
      border-radius: 8px;
      background: var(--panel);
      box-shadow: var(--shadow);
      overflow: hidden;
    }

    .table-header {
      display: grid;
      grid-template-columns: 72px 1fr;
      align-items: center;
      border-bottom: 1px solid var(--line);
      background: #faf8f5;
    }

    .table-no {
      display: grid;
      place-items: center;
      min-height: 58px;
      color: #fff;
      background: var(--ok);
      font-weight: 800;
      line-height: 1.15;
      text-align: center;
    }

    .table-no strong {
      display: block;
      font-size: 24px;
    }

    .table-name {
      height: 58px;
      border: 0;
      border-radius: 0;
      border-left: 1px solid var(--line);
      background: transparent;
      font-weight: 800;
    }

    .guest-list {
      display: grid;
      gap: 8px;
      padding: 12px;
    }

    .guest-row {
      display: grid;
      grid-template-columns: 34px 1fr;
      align-items: center;
      gap: 8px;
    }

    .seat-no {
      color: var(--muted);
      text-align: right;
      font-size: 14px;
      font-variant-numeric: tabular-nums;
    }

    input {
      width: 100%;
      height: 38px;
      border: 1px solid #cdc4bc;
      border-radius: 8px;
      padding: 0 10px;
      color: var(--text);
      background: var(--field);
      font: inherit;
      outline: none;
    }

    input:focus {
      border-color: var(--accent);
      box-shadow: 0 0 0 3px rgba(179, 66, 74, 0.14);
    }

    @media (max-width: 680px) {
      .topbar-inner {
        min-height: 96px;
        align-items: flex-start;
        flex-direction: column;
        justify-content: center;
        padding: 12px 0;
      }

      .nav {
        width: 100%;
      }

      .query-link,
      button {
        flex: 1;
        justify-content: center;
      }

      main {
        width: min(100% - 20px, 1180px);
        padding-top: 16px;
      }

      .tables {
        grid-template-columns: 1fr;
      }
    }
  </style>
</head>
<body>
  <header class="topbar">
    <div class="topbar-inner">
      <h1>婚宴座位录入</h1>
      <div class="nav">
        <a class="query-link" href="/">查询页</a>
        <button id="saveButton" type="button">保存名单</button>
      </div>
    </div>
  </header>

  <main>
    <p class="notice">共 23 桌，每桌 10 人。录入后点击保存，手机查询页会立即使用最新名单。</p>
    <p class="status" id="status"></p>
    <section class="tables" id="tables"></section>
  </main>

  <script>
    const tablesEl = document.querySelector("#tables");
    const statusEl = document.querySelector("#status");
    const saveButton = document.querySelector("#saveButton");
    let currentTables = [];

    function escapeHtml(value) {
      return String(value)
        .replaceAll("&", "&amp;")
        .replaceAll("<", "&lt;")
        .replaceAll(">", "&gt;")
        .replaceAll('"', "&quot;")
        .replaceAll("'", "&#039;");
    }

    function setStatus(message, type = "") {
      statusEl.textContent = message;
      statusEl.className = `status ${type}`;
    }

    function renderTables(tables) {
      currentTables = tables;
      tablesEl.innerHTML = tables.map(table => {
        const guests = table.guests.map(guest => `
          <label class="guest-row">
            <span class="seat-no">${guest.seat_no}</span>
            <input
              data-table-no="${table.table_no}"
              data-seat-no="${guest.seat_no}"
              class="guest-name"
              type="text"
              value="${escapeHtml(guest.guest_name || "")}"
              placeholder="姓名"
              autocomplete="off">
          </label>
        `).join("");

        return `
          <article class="table-card">
            <div class="table-header">
              <div class="table-no">第<strong>${table.table_no}</strong>桌</div>
              <input
                data-table-no="${table.table_no}"
                class="table-name"
                type="text"
                value="${escapeHtml(table.table_name || "")}"
                placeholder="桌名">
            </div>
            <div class="guest-list">${guests}</div>
          </article>
        `;
      }).join("");
    }

    function collectTables() {
      return currentTables.map(table => {
        const tableNameInput = document.querySelector(
          `.table-name[data-table-no="${table.table_no}"]`
        );
        const guests = table.guests.map(guest => {
          const input = document.querySelector(
            `.guest-name[data-table-no="${table.table_no}"][data-seat-no="${guest.seat_no}"]`
          );
          return {
            seat_no: guest.seat_no,
            guest_name: input ? input.value.trim() : ""
          };
        });

        return {
          table_no: table.table_no,
          table_name: tableNameInput ? tableNameInput.value.trim() : "",
          guests
        };
      });
    }

    async function loadTables() {
      setStatus("正在加载名单...");
      try {
        const response = await fetch("/api/tables");
        const data = await response.json();
        renderTables(data.tables);
        setStatus("名单已加载。");
      } catch (error) {
        setStatus("加载失败，请确认后端服务正在运行。", "error");
      }
    }

    async function saveTables() {
      saveButton.disabled = true;
      setStatus("正在保存...");

      try {
        const response = await fetch("/api/tables", {
          method: "POST",
          headers: {"Content-Type": "application/json"},
          body: JSON.stringify({tables: collectTables()})
        });
        const data = await response.json();
        if (!response.ok || !data.ok) {
          throw new Error(data.error || "保存失败");
        }
        renderTables(data.tables);
        setStatus(`保存成功：${new Date().toLocaleTimeString()}`, "ok");
      } catch (error) {
        setStatus(error.message || "保存失败，请稍后重试。", "error");
      } finally {
        saveButton.disabled = false;
      }
    }

    saveButton.addEventListener("click", saveTables);
    loadTables();
  </script>
</body>
</html>
"""


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="婚宴座位查询系统")
    parser.add_argument(
        "--host",
        default="0.0.0.0",
        help="监听地址，默认 0.0.0.0，允许局域网手机访问",
    )
    parser.add_argument("--port", type=int, default=8000, help="监听端口，默认 8000")
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    init_db()

    server = ThreadingHTTPServer((args.host, args.port), WeddingRequestHandler)
    lan_ip = get_lan_ip()
    local_url = f"http://127.0.0.1:{args.port}/"
    lan_url = f"http://{lan_ip}:{args.port}/"

    print("婚宴座位查询系统已启动")
    print(f"电脑查询页：{local_url}")
    print(f"电脑录入页：{local_url}admin")
    print(f"手机查询页：{lan_url}")
    print(f"手机录入页：{lan_url}admin")
    print("停止服务：在这个终端按 Ctrl + C")

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n服务已停止")
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
