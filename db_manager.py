import sqlite3
import json
from dataclasses import dataclass, asdict
from typing import List, Optional

@dataclass
class Task:
    id: str
    name: str
    hint: str
    raw_path: str = ""
    raw_html: str = ""
    final_selector: str = ""
    status: str = "pending" 
    note: str = ""
    checked: bool = True
    type: str = "unknown"
    role: str = "unknown"
    verify_mode: str = "locate_only"

@dataclass
class PageMaterial:
    title: str = ""
    visible_html: str = ""
    full_html: str = ""
    screenshot_note: str = ""

@dataclass
class ExportMeta:
    rules_version: int = 0
    exported_at: str = ""
    export_source: str = "gui_controls_route3"

@dataclass
class TaskPayload:
    site_key: str
    host: str
    page_url: str
    page_type: str
    tasks: List[Task]
    page_material: PageMaterial
    export_meta: ExportMeta

class TaskDBManager:
    def __init__(self, db_name="webtiqu_route3.db"):
        self.db_name = db_name
        self._init_db()

    def _init_db(self):
        conn = sqlite3.connect(self.db_name)
        cursor = conn.cursor()
        cursor.execute('''CREATE TABLE IF NOT EXISTS sessions 
                          (site_key TEXT PRIMARY KEY, payload_json TEXT)''')
        try:
            cursor.execute("ALTER TABLE sessions ADD COLUMN last_updated TIMESTAMP DEFAULT CURRENT_TIMESTAMP")
        except sqlite3.OperationalError:
            pass
        cursor.execute('''CREATE TABLE IF NOT EXISTS api_settings 
                          (id INTEGER PRIMARY KEY CHECK (id = 1), api_key TEXT, base_url TEXT, model_name TEXT)''')
        cursor.execute('''CREATE TABLE IF NOT EXISTS api_history 
                          (id INTEGER PRIMARY KEY AUTOINCREMENT, 
                           created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP, 
                           request_payload TEXT, 
                           response_data TEXT)''')
        conn.commit()
        conn.close()

    def save_payload(self, payload: TaskPayload):
        conn = sqlite3.connect(self.db_name)
        cursor = conn.cursor()
        json_str = json.dumps(asdict(payload), ensure_ascii=False)
        cursor.execute('INSERT OR REPLACE INTO sessions (site_key, payload_json, last_updated) VALUES (?, ?, CURRENT_TIMESTAMP)', 
                       (payload.site_key, json_str))
        conn.commit()
        conn.close()

    def get_last_active_site(self) -> str:
        conn = sqlite3.connect(self.db_name)
        cursor = conn.cursor()
        try:
            # 尝试拿最新的
            cursor.execute('SELECT site_key FROM sessions ORDER BY last_updated DESC LIMIT 1')
            row = cursor.fetchone()
        except sqlite3.OperationalError:
            # 如果旧表没有 last_updated 报错了，就随便拿一条有效数据，防止显示空项目
            try:
                cursor.execute('SELECT site_key FROM sessions LIMIT 1')
                row = cursor.fetchone()
            except:
                row = None
        conn.close()
        return row[0] if row else "default_project"

    def load_payload(self, site_key: str) -> Optional[TaskPayload]:
        conn = sqlite3.connect(self.db_name)
        cursor = conn.cursor()
        cursor.execute('SELECT payload_json FROM sessions WHERE site_key = ?', (site_key,))
        row = cursor.fetchone()
        conn.close()
        if row:
            d = json.loads(row[0])
            tasks = []
            for t in d.get('tasks', []):
                # 极端兼容：暴力解包，不管少了什么字段都用默认值填补
                tasks.append(Task(
                    id=t.get('id', 'unknown'),
                    name=t.get('name', '未命名'),
                    hint=t.get('hint', ''),
                    raw_path=t.get('raw_path', ''),
                    raw_html=t.get('raw_html', ''),
                    final_selector=t.get('final_selector', ''),
                    status=t.get('status', 'pending'),
                    note=t.get('note', ''),
                    checked=t.get('checked', True),
                    type=t.get('type', 'unknown'),
                    role=t.get('role', 'unknown'),
                    verify_mode=t.get('verify_mode', 'locate_only')
                ))
                
            pm_data = d.get('page_material', {})
            em_data = d.get('export_meta', {})
            pm = PageMaterial(title=pm_data.get('title',''), visible_html=pm_data.get('visible_html',''), full_html=pm_data.get('full_html',''), screenshot_note=pm_data.get('screenshot_note',''))
            em = ExportMeta(rules_version=em_data.get('rules_version',0), exported_at=em_data.get('exported_at',''), export_source=em_data.get('export_source','gui_controls_route3'))
            
            return TaskPayload(site_key=d.get('site_key', site_key), host=d.get('host',''), page_url=d.get('page_url',''),
                               page_type=d.get('page_type',''), tasks=tasks, page_material=pm, export_meta=em)
        return None

    def save_api_settings(self, api_key: str, base_url: str, model_name: str):
        conn = sqlite3.connect(self.db_name)
        cursor = conn.cursor()
        cursor.execute('INSERT OR REPLACE INTO api_settings (id, api_key, base_url, model_name) VALUES (1, ?, ?, ?)',
                       (api_key, base_url, model_name))
        conn.commit()
        conn.close()

    def load_api_settings(self) -> dict:
        conn = sqlite3.connect(self.db_name)
        cursor = conn.cursor()
        cursor.execute('SELECT api_key, base_url, model_name FROM api_settings WHERE id = 1')
        row = cursor.fetchone()
        conn.close()
        if row: return {"api_key": row[0], "base_url": row[1], "model_name": row[2]}
        return {"api_key": "", "base_url": "https://api.deepseek.com/v1", "model_name": "deepseek-chat"}

    def save_api_history(self, req_data: str, resp_data: str):
        conn = sqlite3.connect(self.db_name)
        cursor = conn.cursor()
        cursor.execute('INSERT INTO api_history (request_payload, response_data) VALUES (?, ?)', (req_data, resp_data))
        conn.commit()
        conn.close()

    def get_api_history(self) -> list:
        conn = sqlite3.connect(self.db_name)
        cursor = conn.cursor()
        cursor.execute('SELECT id, created_at, response_data FROM api_history ORDER BY id DESC LIMIT 50')
        rows = [{"id": r[0], "time": r[1], "result": r[2]} for r in cursor.fetchall()]
        conn.close()
        return rows