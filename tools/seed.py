"""sqlite 种子数据：首次运行时创建 users / orders 表并写入演示数据（幂等）。"""

from __future__ import annotations

import sqlite3
from pathlib import Path

_USERS = [
    (1, "张伟", "北京", "admin", "2025-01-04"),
    (2, "李娜", "上海", "member", "2025-02-11"),
    (3, "王强", "深圳", "member", "2025-03-19"),
    (4, "刘洋", "成都", "member", "2025-04-02"),
    (5, "陈静", "杭州", "analyst", "2025-05-27"),
]

_ORDERS = [
    (1001, 1, 128.0, "paid", "2025-06-01"),
    (1002, 1, 59.9, "paid", "2025-06-03"),
    (1003, 2, 320.0, "paid", "2025-06-05"),
    (1004, 2, 15.5, "refunded", "2025-06-06"),
    (1005, 3, 880.0, "paid", "2025-06-09"),
    (1006, 4, 42.0, "pending", "2025-06-10"),
    (1007, 4, 260.0, "paid", "2025-06-12"),
    (1008, 5, 99.0, "paid", "2025-06-15"),
]


def ensure_database(db_path: str | Path) -> Path:
    """幂等地准备演示数据库：建表 + 首次写入种子数据。

    参数:
        db_path: sqlite 文件路径（目录不存在会自动创建）。

    返回:
        归一化后的数据库文件 Path（供上层拼接只读 URI 使用）。

    说明:
        用 ``CREATE TABLE IF NOT EXISTS`` + 空表判断保证重复调用不会重复插入，
        因此每次启动都可无条件调用。
    """
    path = Path(db_path)
    # 先建目录：sqlite 不会自动创建不存在的父目录
    path.parent.mkdir(parents=True, exist_ok=True)

    with sqlite3.connect(path) as conn:
        # 建表语句幂等，已存在则跳过
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY,
                name TEXT NOT NULL,
                city TEXT NOT NULL,
                role TEXT NOT NULL,
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS orders (
                id INTEGER PRIMARY KEY,
                user_id INTEGER NOT NULL,
                amount REAL NOT NULL,
                status TEXT NOT NULL,
                created_at TEXT NOT NULL
            );
            """
        )
        user_count = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]
        # 只在空表时插入，保证幂等（重复运行不会产生重复数据）
        if user_count == 0:
            conn.executemany("INSERT INTO users (id, name, city, role, created_at) VALUES (?, ?, ?, ?, ?)", _USERS)
        order_count = conn.execute("SELECT COUNT(*) FROM orders").fetchone()[0]
        if order_count == 0:
            conn.executemany(
                "INSERT INTO orders (id, user_id, amount, status, created_at) VALUES (?, ?, ?, ?, ?)",
                _ORDERS,
            )
        # 显式提交：确保写入落盘后工具再以只读方式打开数据库
        conn.commit()
    return path
