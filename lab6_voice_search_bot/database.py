import sqlite3

DB_FILE = "notes.db"

def init_db():
    """初始化 SQLite 資料庫，建立筆記表與設定表。"""
    conn = sqlite3.connect(DB_FILE)
    c = conn.cursor()
    
    # 建立筆記資料表
    c.execute('''
        CREATE TABLE IF NOT EXISTS notes (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER,
            content TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    ''')
    
    # 建立使用者設定資料表 (Key-Value 格式)
    c.execute('''
        CREATE TABLE IF NOT EXISTS settings (
            user_id INTEGER,
            setting_key TEXT,
            setting_value TEXT,
            PRIMARY KEY (user_id, setting_key)
        )
    ''')
    
    conn.commit()
    conn.close()

def add_note(user_id: int, content: str):
    """新增一筆筆記至資料庫。"""
    conn = sqlite3.connect(DB_FILE)
    c = conn.cursor()
    c.execute(
        "INSERT INTO notes (user_id, content) VALUES (?, ?)",
        (user_id, content)
    )
    conn.commit()
    conn.close()

def get_notes(user_id: int) -> list:
    """取得特定使用者的所有筆記，依建立時間由新到舊排序。"""
    conn = sqlite3.connect(DB_FILE)
    c = conn.cursor()
    c.execute(
        "SELECT id, content, created_at FROM notes WHERE user_id = ? ORDER BY created_at DESC",
        (user_id,)
    )
    rows = c.fetchall()
    conn.close()
    return rows

def delete_note(user_id: int, note_id: int) -> bool:
    """刪除指定 ID 且屬於該使用者的筆記。回傳刪除是否成功。"""
    conn = sqlite3.connect(DB_FILE)
    c = conn.cursor()
    c.execute(
        "DELETE FROM notes WHERE id = ? AND user_id = ?",
        (note_id, user_id)
    )
    affected = c.rowcount > 0
    conn.commit()
    conn.close()
    return affected

def get_setting(user_id: int, key: str, default: str = "0") -> str:
    """取得特定使用者的設定值。"""
    conn = sqlite3.connect(DB_FILE)
    c = conn.cursor()
    c.execute(
        "SELECT setting_value FROM settings WHERE user_id = ? AND setting_key = ?",
        (user_id, key)
    )
    row = c.fetchone()
    conn.close()
    if row:
        return row[0]
    return default

def set_setting(user_id: int, key: str, value: str):
    """更新或新增特定使用者的設定值。"""
    conn = sqlite3.connect(DB_FILE)
    c = conn.cursor()
    c.execute('''
        INSERT INTO settings (user_id, setting_key, setting_value)
        VALUES (?, ?, ?)
        ON CONFLICT(user_id, setting_key)
        DO UPDATE SET setting_value = excluded.setting_value
    ''', (user_id, key, value))
    conn.commit()
    conn.close()
