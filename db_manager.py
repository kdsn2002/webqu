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
    type: str = "其他"           # 已中文化
    role: str = "其他"           # 已中文化
    verify_mode: str = "仅定位"  # 已中文化
    collect_method: str = "拾取" # 【新增字段】采集方式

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
            cursor.execute("ALTER TABLE sessions ADD COLUMN last_updated TIMESTAMP DEFAULT datetime('now','localtime')")
        except sqlite3.OperationalError:
            pass
        cursor.execute('''CREATE TABLE IF NOT EXISTS api_settings 
                          (id INTEGER PRIMARY KEY CHECK (id = 1), api_key TEXT, base_url TEXT, model_name TEXT)''')
        cursor.execute('''CREATE TABLE IF NOT EXISTS api_history 
                          (id INTEGER PRIMARY KEY AUTOINCREMENT, 
                           created_at TIMESTAMP DEFAULT (datetime('now','localtime')), 
                           title TEXT,
                           request_payload TEXT, 
                           response_data TEXT)''')
        # 兼容老数据库，自动追加 title 字段
        try:
            cursor.execute("ALTER TABLE api_history ADD COLUMN title TEXT DEFAULT 'AI提炼'")
        except sqlite3.OperationalError:
            pass

        # Profile Key -> 自定义验收脚本（用于“验收室”动态加载/保存）
        cursor.execute('''CREATE TABLE IF NOT EXISTS validation_scripts
                          (profile_key TEXT PRIMARY KEY,
                           script_text TEXT NOT NULL,
                           updated_at TIMESTAMP DEFAULT (datetime('now','localtime')))''')

        cursor.execute('''
                CREATE TABLE IF NOT EXISTS final_verified_assets (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    task_name TEXT,
                    profile_key TEXT,
                    selector TEXT,
                    script_content TEXT,
                    created_at TEXT
                )
            ''')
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
            cursor.execute('SELECT site_key FROM sessions ORDER BY last_updated DESC LIMIT 1')
            row = cursor.fetchone()
        except sqlite3.OperationalError:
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
            # 兼容旧数据的英文转换为中文
            v_map = {"locate_only":"仅定位", "read_text":"读文本", "input_text":"可输入", "click_only":"可点击", "click_and_state":"点击后状态变化", "state_watch":"状态监看"}
            
            for t in d.get('tasks', []):
                old_type = t.get('type', '其他')
                old_role = t.get('role', '其他')
                old_verify = t.get('verify_mode', '仅定位')
                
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
                    type="其他" if old_type == "unknown" else old_type,
                    role="其他" if old_role == "unknown" else old_role,
                    verify_mode=v_map.get(old_verify, old_verify),
                    collect_method=t.get('collect_method', '拾取')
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

    def save_api_history(self, title: str, req_data: str, resp_data: str):
        conn = sqlite3.connect(self.db_name)
        cursor = conn.cursor()
        # 显式插入本地时间，确保即使旧表结构不改也能对上时间
        cursor.execute("INSERT INTO api_history (title, request_payload, response_data, created_at) VALUES (?, ?, ?, datetime('now','localtime'))", 
                       (title, req_data, resp_data))
        conn.commit()
        conn.close()

    def get_api_history(self) -> list:
        conn = sqlite3.connect(self.db_name)
        cursor = conn.cursor()
        cursor.execute('SELECT id, created_at, title, response_data FROM api_history ORDER BY id DESC LIMIT 50')
        rows = [{"id": r[0], "time": r[1], "title": r[2] if r[2] else "AI请求", "result": r[3]} for r in cursor.fetchall()]
        conn.close()
        return rows

    def save_validation_script(self, profile_key: str, script_text: str) -> bool:
        try:
            conn = sqlite3.connect(self.db_name)
            cursor = conn.cursor()
            cursor.execute(
                "INSERT OR REPLACE INTO validation_scripts (profile_key, script_text, updated_at) VALUES (?, ?, datetime('now','localtime'))",
                (profile_key, script_text),
            )
            conn.commit()
            conn.close()
            return True
        except Exception:
            try:
                conn.close()
            except Exception:
                pass
            return False

    def load_validation_script(self, profile_key: str) -> Optional[str]:
        conn = sqlite3.connect(self.db_name)
        cursor = conn.cursor()
        cursor.execute("SELECT script_text FROM validation_scripts WHERE profile_key = ? LIMIT 1", (profile_key,))
        row = cursor.fetchone()
        conn.close()
        return row[0] if row and row[0] else None

    def save_final_asset(self, task_name, profile_key, selector, script_content):
        try:
            conn = sqlite3.connect(self.db_name)
            cursor = conn.cursor()
            cursor.execute('''
                INSERT INTO final_verified_assets (task_name, profile_key, selector, script_content, created_at)
                VALUES (?, ?, ?, ?, datetime('now', 'localtime'))
            ''', (task_name, profile_key, selector, script_content))
            conn.commit()
            conn.close()
            return True
        except Exception as e:
            print(f"保存最终资产失败: {e}")
            try:
                conn.close()
            except Exception:
                pass
            return False

    def get_final_assets(self):
        try:
            conn = sqlite3.connect(self.db_name)
            conn.row_factory = sqlite3.Row
            cursor = conn.cursor()
            cursor.execute('SELECT * FROM final_verified_assets ORDER BY id DESC')
            rows = [dict(row) for row in cursor.fetchall()]
            conn.close()
            return rows
        except Exception as e:
            print(f"读取最终资产失败: {e}")
            try:
                conn.close()
            except Exception:
                pass
            return []

    def delete_final_asset(self, asset_id):
        try:
            conn = sqlite3.connect(self.db_name)
            cursor = conn.cursor()
            cursor.execute('DELETE FROM final_verified_assets WHERE id = ?', (asset_id,))
            conn.commit()
            conn.close()
            return True
        except Exception as e:
            print(f"删除最终资产失败: {e}")
            try:
                conn.close()
            except Exception:
                pass
            return False