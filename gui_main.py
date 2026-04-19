import sys
import json
import queue
import requests
import os
import subprocess
import copy
import time
from dataclasses import asdict
from PyQt6.QtWidgets import (QApplication, QMainWindow, QWidget, QVBoxLayout, QHBoxLayout, 
                             QPushButton, QLabel, QMessageBox, QDialog, QTextEdit, QFormLayout, 
                             QLineEdit, QSplitter, QInputDialog, QTableWidget, QTableWidgetItem, 
                             QHeaderView, QAbstractItemView, QListWidget, QTabWidget, QComboBox)
from PyQt6.QtCore import Qt, QThread, pyqtSignal, QSettings
from PyQt6.QtGui import QColor, QBrush, QFont

from db_manager import TaskDBManager, TaskPayload, Task, PageMaterial, ExportMeta

# =================================================================
# API 历史记录查看器
# =================================================================
class HistoryDialog(QDialog):
    def __init__(self, db_manager, parent=None):
        super().__init__(parent)
        self.setWindowTitle("🗄️ API 解析历史记录")
        self.resize(800, 500)
        self.db = db_manager
        self.history_data = self.db.get_api_history()

        layout = QHBoxLayout(self)
        splitter = QSplitter(Qt.Orientation.Horizontal)
        self.list_widget = QListWidget()
        for item in self.history_data:
            self.list_widget.addItem(f"[{item['id']}] {item['time']}")
        self.list_widget.currentRowChanged.connect(self.on_select)
        
        right_panel = QWidget()
        right_lay = QVBoxLayout(right_panel)
        self.text_edit = QTextEdit()
        self.text_edit.setReadOnly(True)
        self.text_edit.setStyleSheet("font-family: Consolas; background: #f5f5f5;")
        btn_copy = QPushButton("📋 复制选中的 JSON")
        btn_copy.clicked.connect(lambda: QApplication.clipboard().setText(self.text_edit.toPlainText()))
        right_lay.addWidget(self.text_edit)
        right_lay.addWidget(btn_copy)
        
        splitter.addWidget(self.list_widget)
        splitter.addWidget(right_panel)
        splitter.setSizes([200, 600])
        layout.addWidget(splitter)

    def on_select(self, idx):
        if idx >= 0: self.text_edit.setPlainText(self.history_data[idx]['result'])

# =================================================================
# 后台工作者 1：网络 API
# =================================================================
class ApiWorker(QThread):
    finished = pyqtSignal(bool, str, str, str) 

    def __init__(self, api_key, base_url, model, payload_json, action_type="collect"):
        super().__init__()
        self.api_key = api_key
        self.base_url = base_url
        self.model = model
        self.payload_json = payload_json
        self.action_type = action_type 

    def run(self):
        headers = {"Authorization": f"Bearer {self.api_key}", "Content-Type": "application/json"}
        system_prompt = """你是一个专业的 RPA 网页自动化元素分析引擎。
请直接根据每个 task 内部提供的 `raw_path` 和 `raw_html`，推导出一个最精简、低歧义的 CSS 选择器作为 `final_selector`。
必须开启 JSON Mode，只返回与输入完全一致的 JSON 结构（严禁丢失原有 id、name 等字段）。重点更新 final_selector 和 note 字段。绝对不要输出任何废话。"""

        data = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": self.payload_json}
            ],
            "response_format": {"type": "json_object"}
        }

        try:
            url = self.base_url.rstrip('/') + '/chat/completions'
            response = requests.post(url, headers=headers, json=data, timeout=60)
            if response.status_code == 200:
                resp_json = response.json()
                ai_content = resp_json['choices'][0]['message']['content']
                self.finished.emit(True, "API 调用成功！", ai_content, self.action_type)
            else:
                self.finished.emit(False, f"HTTP 错误 {response.status_code}", response.text, self.action_type)
        except Exception as e:
            self.finished.emit(False, "网络请求失败", str(e), self.action_type)

# =================================================================
# 后台工作者 2：Playwright
# =================================================================
class PlaywrightWorker(QThread):
    status_updated = pyqtSignal(str, str)     
    element_captured = pyqtSignal(str, str)    
    parent_crawled = pyqtSignal(str)
    test_result = pyqtSignal(bool, str) 

    def __init__(self):
        super().__init__()
        self.cmd_queue = queue.Queue()
        self.running = True

    def run(self):
        from playwright.sync_api import sync_playwright
        try:
            with sync_playwright() as p:
                try:
                    browser = p.chromium.connect_over_cdp("http://localhost:9222")
                    page = browser.contexts[0].pages[0]
                    self.status_updated.emit(f"✅ 已接管: {page.title()[:15]}...", "green")

                    def handle_console(msg):
                        text = msg.text
                        if text.startswith("WEBTiqu_DATA|"):
                            parts = text.split("|", 2)
                            if len(parts) >= 3: self.element_captured.emit(parts[1], parts[2])
                        elif text.startswith("TEST_SUCCESS|"):
                            count = text.split("|")[1]
                            self.test_result.emit(True, f"找到 {count} 个元素，已在浏览器中绿框高亮！")
                        elif text.startswith("TEST_FAIL|"):
                            reason = text.split("|")[1]
                            self.test_result.emit(False, f"测试失败: {reason}")

                    page.on("console", handle_console)

                    while self.running:
                        try:
                            cmd = self.cmd_queue.get_nowait()
                            action = cmd[0]
                            
                            if action == "TEST_SELECTOR":
                                sel = cmd[1].replace("'", "\\'")
                                js_code = f"""
                                document.querySelectorAll('.webtiqu-test-highlight').forEach(e => e.classList.remove('webtiqu-test-highlight'));
                                if (!document.getElementById('webtiqu-test-style')) {{
                                    let s = document.createElement('style');
                                    s.id = 'webtiqu-test-style';
                                    s.innerHTML = '.webtiqu-test-highlight {{ outline: 5px solid #00E676 !important; background-color: rgba(0,230,118,0.2) !important; transition: all 0.3s; }}';
                                    document.head.appendChild(s);
                                }}
                                try {{
                                    let els = document.querySelectorAll('{sel}');
                                    if(els.length > 0) {{
                                        els.forEach(e => e.classList.add('webtiqu-test-highlight'));
                                        els[0].scrollIntoView({{behavior: 'smooth', block: 'center'}});
                                        console.log("TEST_SUCCESS|" + els.length);
                                    }} else {{
                                        console.log("TEST_FAIL|未在页面中找到该选择器");
                                    }}
                                }} catch(e) {{ console.log("TEST_FAIL|选择器语法非法"); }}
                                """
                                page.evaluate(js_code)

                            elif action == "FREEZE_PAGE":
                                if cmd[1]:
                                    page.evaluate("if (!document.getElementById('webtiqu-freeze')) { let s = document.createElement('style'); s.id='webtiqu-freeze'; s.innerHTML='* {animation-play-state:paused!important; transition:none!important;}'; document.head.appendChild(s); }")
                                else:
                                    page.evaluate("let s=document.getElementById('webtiqu-freeze'); if(s)s.remove();")

                            elif action == "TOGGLE_PICK":
                                is_active = "true" if cmd[1] else "false"
                                js_code = f"""
                                if (!window.__webtiqu_injected) {{
                                    window.__webtiqu_injected = true;
                                    const styleID = 'webtiqu-outline-style';
                                    if (!document.getElementById(styleID)) {{
                                        const s = document.createElement('style'); s.id = styleID;
                                        s.innerHTML = '.webtiqu-highlight {{ outline: 3px solid red !important; cursor: crosshair !important; }}';
                                        document.head.appendChild(s);
                                    }}
                                    document.addEventListener('mouseover', (e) => {{ if(window.__webtiqu_picking) e.target.classList.add('webtiqu-highlight'); }}, true);
                                    document.addEventListener('mouseout', (e) => {{ e.target.classList.remove('webtiqu-highlight'); }}, true);
                                    document.addEventListener('click', (e) => {{
                                        if(!window.__webtiqu_picking) return;
                                        e.preventDefault(); e.stopPropagation(); e.target.classList.remove('webtiqu-highlight');
                                        function getXPath(el) {{
                                            if (el.id) return '//*[@id="' + el.id + '"]';
                                            let parts = [];
                                            while (el && el.nodeType === Node.ELEMENT_NODE) {{
                                                let sibling = el, count = 1;
                                                while (sibling = sibling.previousElementSibling) {{ if (sibling.nodeName === el.nodeName) count++; }}
                                                parts.unshift(el.nodeName.toLowerCase() + '[' + count + ']'); el = el.parentNode;
                                            }}
                                            return parts.length ? '/' + parts.join('/') : null;
                                        }}
                                        let html = e.target.outerHTML || "";
                                        if(html.length > 3000) html = html.substring(0, 3000) + "...(截断)";
                                        console.log("WEBTiqu_DATA|" + getXPath(e.target) + "|" + html);
                                    }}, true);
                                }}
                                window.__webtiqu_picking = {is_active};
                                """
                                page.evaluate(js_code)
                                
                            elif action == "CRAWL_UP":
                                try:
                                    html = page.evaluate(cmd[1])
                                    self.parent_crawled.emit(html or "未找到节点")
                                except Exception:
                                    self.status_updated.emit("抓取父节点失败", "red")

                        except queue.Empty:
                            page.wait_for_timeout(50) 
                
                except Exception as e:
                    self.status_updated.emit(f"❌ 未检测到 9222 端口，请先启动 Chrome", "red")
        except Exception as e:
            self.status_updated.emit(f"Playwright 崩溃: {e}", "red")

    def stop(self):
        self.running = False
        self.wait()


# =================================================================
# 主控制台 GUI
# =================================================================
class WebTiquConsole(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("webTiqu 控制塔 (状态机流水线版)")
        self.resize(800, 850) 
        self.setMinimumSize(600, 700)
        self.setWindowFlag(Qt.WindowType.WindowStaysOnTopHint)
        self.settings = QSettings("WebTiqu", "TableSettings")

        self.db = TaskDBManager()
        last_site = self.db.get_last_active_site()
        self.payload = self.db.load_payload(last_site)
        
        if not self.payload:
            self.payload = TaskPayload(site_key="default_project", host="", page_url="", page_type="", tasks=[], page_material=PageMaterial(), export_meta=ExportMeta())
            self.db.save_payload(self.payload)

        self.preview_dialog = None 
        self._all_checked = True 

        self.init_ui()
        self.refresh_lists()
        self.start_worker()

    def launch_chrome(self):
        paths = [
            r"C:\Program Files\Google\Chrome\Application\chrome.exe",
            r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
            os.path.expanduser(r"~\AppData\Local\Google\Chrome\Application\chrome.exe")
        ]
        chrome_path = next((p for p in paths if os.path.exists(p)), None)
        if not chrome_path:
            QMessageBox.warning(self, "找不到 Chrome", "系统未在默认路径找到 Chrome，请手动在终端启动！")
            return
        user_data_dir = r"C:\selenum\AutomationProfile"
        subprocess.Popen([chrome_path, "--remote-debugging-port=9222", f"--user-data-dir={user_data_dir}"])
        self.update_status("🚀 Chrome 已唤醒！请点击【🔄 重连】", "green")

    def start_worker(self):
        self.status_label.setText("正在连接 9222...")
        self.worker = PlaywrightWorker()
        self.worker.status_updated.connect(self.update_status)
        self.worker.element_captured.connect(self.on_captured)
        self.worker.parent_crawled.connect(self.on_parent_crawled)
        self.worker.test_result.connect(self.on_test_result)
        self.worker.start()

    def update_status(self, text, color):
        self.status_label.setText(text)
        self.status_label.setStyleSheet(f"color: {color}; font-weight: bold;")

    def init_ui(self):
        container = QWidget()
        self.setCentralWidget(container)
        main_layout = QVBoxLayout(container)

        # ====== 顶部全局控制区 ======
        top_layout = QHBoxLayout()
        self.btn_launch_chrome = QPushButton("🚀 启动 Chrome")
        self.btn_launch_chrome.clicked.connect(self.launch_chrome)
        self.btn_conn = QPushButton("🔄 重连浏览器")
        self.btn_conn.clicked.connect(self.start_worker)
        self.btn_import = QPushButton("📋 导入 JSON (智能识别)")
        self.btn_import.clicked.connect(self.import_json)
        self.btn_history = QPushButton("🗄️ API 历史")
        self.btn_history.clicked.connect(self.open_history)
        self.btn_api = QPushButton("⚙️ API 配置")
        self.btn_api.clicked.connect(self.open_api_settings)

        top_layout.addWidget(self.btn_launch_chrome)
        top_layout.addWidget(self.btn_conn)
        top_layout.addWidget(self.btn_import)
        top_layout.addWidget(self.btn_history)
        top_layout.addWidget(self.btn_api)
        main_layout.addLayout(top_layout)

        # ====== 项目信息区 ======
        header_lay = QHBoxLayout()
        self.title_label = QLabel(f"项目: {self.payload.site_key}")
        self.title_label.setStyleSheet("font-weight: bold; font-size: 14px;")
        
        self.btn_switch_proj = QPushButton("📁 切换项目")
        self.btn_switch_proj.clicked.connect(self.switch_project)
        
        self.btn_clear = QPushButton("🔥 清空当前项目")
        self.btn_clear.clicked.connect(self.clear_tasks)
        self.btn_clear.setStyleSheet("color: red;")
        
        header_lay.addWidget(self.title_label)
        header_lay.addWidget(self.btn_switch_proj)
        header_lay.addStretch()
        header_lay.addWidget(self.btn_clear)
        main_layout.addLayout(header_lay)

        # ====== 核心：三大车间选项卡 ======
        self.tabs = QTabWidget()
        main_layout.addWidget(self.tabs)

        self.tab_collect = QWidget()
        self.init_collect_tab()
        self.tabs.addTab(self.tab_collect, "📥 控件采集 (原料区)")

        self.tab_verify = QWidget()
        self.init_verify_tab()
        self.tabs.addTab(self.tab_verify, "🔬 控件验收 (质检区)")

        self.tab_problem = QWidget()
        self.init_problem_tab()
        self.tabs.addTab(self.tab_problem, "🏥 问题控件 (抢救室)")

        self.tabs.currentChanged.connect(lambda idx: self.refresh_lists())

        # ====== 底部拾取控制区 ======
        pick_layout = QHBoxLayout()
        self.btn_pick = QPushButton("⚪ 拾取开关：关")
        self.btn_pick.setCheckable(True)
        self.btn_pick.setStyleSheet("padding: 15px; font-weight: bold; background-color: #f5f5f5;")
        self.btn_pick.toggled.connect(self.toggle_picker)
        
        self.btn_pause = QPushButton("⏸ 冻结网页")
        self.btn_pause.setCheckable(True)
        self.btn_pause.setStyleSheet("padding: 15px; font-weight: bold; background-color: #e0f7fa;")
        self.btn_pause.toggled.connect(self.toggle_freeze)
        
        pick_layout.addWidget(self.btn_pick)
        pick_layout.addWidget(self.btn_pause)
        main_layout.addLayout(pick_layout)
        
        self.status_label = QLabel("流水线准备就绪...")
        main_layout.addWidget(self.status_label)

    # ---------------- 构造每个 Tab 的专属 UI ----------------
    def create_base_table(self, cols, headers):
        table = QTableWidget(0, cols)
        table.setHorizontalHeaderLabels(headers)
        table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        table.verticalHeader().setVisible(False)
        table.setShowGrid(True)
        table.setStyleSheet("""
            QTableWidget { gridline-color: #e0e0e0; background-color: white; font-size: 13px; }
            QTableWidget::item { padding: 4px; }
            QTableWidget::item:hover { background-color: #f5f5f5; }
            QTableWidget::item:selected { background-color: #e3f2fd; color: black; }
            QHeaderView::section { background-color: #f0f0f0; padding: 4px; border: 1px solid #d0d0d0; font-weight: bold; }
        """)
        header = table.horizontalHeader()
        for i in range(cols): header.setSectionResizeMode(i, QHeaderView.ResizeMode.Interactive)
        return table

    def init_collect_tab(self):
        lay = QVBoxLayout(self.tab_collect)
        tool_lay = QHBoxLayout()
        btn_add = QPushButton("➕ 手动新增")
        btn_add.clicked.connect(self.add_manual_task)
        btn_del = QPushButton("🗑️ 删选中")
        btn_del.clicked.connect(self.batch_delete_tasks)
        btn_deselect = QPushButton("⨂ 取消高亮行 (进入新增模式)")
        btn_deselect.clicked.connect(lambda: self.table_collect.clearSelection())
        tool_lay.addWidget(btn_add)
        tool_lay.addWidget(btn_del)
        tool_lay.addWidget(btn_deselect)
        lay.addLayout(tool_lay)

        self.table_collect = self.create_base_table(6, ["☑", "态", "节点与分类", "查", "改", "删"])
        self.table_collect.horizontalHeader().sectionClicked.connect(self.on_collect_header_click)
        self.table_collect.itemChanged.connect(self.on_collect_item_changed)
        
        self.table_collect.setColumnWidth(0, 30); self.table_collect.setColumnWidth(1, 30)
        self.table_collect.setColumnWidth(2, 350); self.table_collect.setColumnWidth(3, 40)
        self.table_collect.setColumnWidth(4, 40); self.table_collect.setColumnWidth(5, 40)
        lay.addWidget(self.table_collect)

        bot_lay = QHBoxLayout()
        btn_api = QPushButton("🤖 AI 一键提炼 (送往验收车间)")
        btn_api.setStyleSheet("background-color: #e1bee7; font-weight: bold; padding: 10px;")
        btn_api.clicked.connect(lambda: self.trigger_api_fetch("collect"))
        bot_lay.addWidget(btn_api)
        lay.addLayout(bot_lay)

    def init_verify_tab(self):
        lay = QVBoxLayout(self.tab_verify)
        lbl = QLabel("📌 此处仅显示提炼完毕待验收，或已通过的控件")
        lbl.setStyleSheet("color: #555; font-style: italic;")
        lay.addWidget(lbl)

        self.table_verify = self.create_base_table(6, ["态", "节点与分类", "选择器 (Selector)", "🧪 测", "✅ 过", "❌ 退"])
        self.table_verify.setColumnWidth(0, 30); self.table_verify.setColumnWidth(1, 200)
        self.table_verify.setColumnWidth(2, 200); self.table_verify.setColumnWidth(3, 40)
        self.table_verify.setColumnWidth(4, 40); self.table_verify.setColumnWidth(5, 40)
        lay.addWidget(self.table_verify)

        bot_lay = QHBoxLayout()
        btn_export = QPushButton("📤 导出最终 JSON (仅打包已通过 ✅ 的节点)")
        btn_export.setStyleSheet("background-color: #c8e6c9; font-weight: bold; padding: 10px;")
        btn_export.clicked.connect(self.export_passed_json)
        bot_lay.addWidget(btn_export)
        lay.addLayout(bot_lay)

    def init_problem_tab(self):
        lay = QVBoxLayout(self.tab_problem)
        lbl = QLabel("🏥 被退回的问题控件：请开启拾取开关重抓，或修改名字/提示词后重新叫 AI 提炼。")
        lbl.setStyleSheet("color: #d32f2f; font-style: italic;")
        lay.addWidget(lbl)

        self.table_problem = self.create_base_table(6, ["☑", "态", "节点与分类", "查", "改", "删"])
        self.table_problem.horizontalHeader().sectionClicked.connect(self.on_problem_header_click)
        self.table_problem.itemChanged.connect(self.on_problem_item_changed)
        self.table_problem.setColumnWidth(0, 30); self.table_problem.setColumnWidth(1, 30)
        self.table_problem.setColumnWidth(2, 350); self.table_problem.setColumnWidth(3, 40)
        self.table_problem.setColumnWidth(4, 40); self.table_problem.setColumnWidth(5, 40)
        lay.addWidget(self.table_problem)
        
        btn_deselect = QPushButton("⨂ 取消高亮行 (开启拾取将新建问题节点)")
        btn_deselect.clicked.connect(lambda: self.table_problem.clearSelection())
        lay.addWidget(btn_deselect)

        bot_lay = QHBoxLayout()
        btn_api = QPushButton("⚕️ AI 重新抢救 (成功后送回验收)")
        btn_api.setStyleSheet("background-color: #ffcc80; font-weight: bold; padding: 10px;")
        btn_api.clicked.connect(lambda: self.trigger_api_fetch("problem"))
        bot_lay.addWidget(btn_api)
        lay.addLayout(bot_lay)

    # ---------------- 核心流水线：表单刷新与状态分流 ----------------
    def switch_project(self):
        name, ok = QInputDialog.getText(self, "切换/新建项目", "输入你想切换或新建的项目名称:", text=self.payload.site_key)
        if ok and name.strip():
            new_site = name.strip()
            loaded = self.db.load_payload(new_site)
            if loaded:
                self.payload = loaded
            else:
                self.payload = TaskPayload(site_key=new_site, host="", page_url="", page_type="", tasks=[], page_material=PageMaterial(), export_meta=ExportMeta())
            self.db.save_payload(self.payload)
            self.refresh_lists()
            self.update_status(f"📁 已切换到项目: {new_site}", "blue")

    def refresh_lists(self):
        if not hasattr(self, 'table_collect'): return 
        self.title_label.setText(f"项目: {self.payload.site_key}")

        for tb in [self.table_collect, self.table_verify, self.table_problem]:
            tb.blockSignals(True)
            tb.setRowCount(0)

        for t in self.payload.tasks:
            info_text = f"【{t.name}】\n类型:{t.type} | 角色:{t.role} | 验:{t.verify_mode}\n备注:{t.hint}"
            
            if t.status == "pending": self._insert_into_collect(t, info_text)
            elif t.status in ["verifying", "passed"]: self._insert_into_verify(t, info_text)
            elif t.status == "problem": self._insert_into_problem(t, info_text)

        for tb in [self.table_collect, self.table_verify, self.table_problem]:
            tb.resizeRowsToContents()
            tb.blockSignals(False)

    def _insert_into_collect(self, t, info_text):
        row = self.table_collect.rowCount()
        self.table_collect.insertRow(row)
        chk_item = QTableWidgetItem()
        chk_item.setFlags(Qt.ItemFlag.ItemIsUserCheckable | Qt.ItemFlag.ItemIsEnabled)
        chk_item.setCheckState(Qt.CheckState.Checked if t.checked else Qt.CheckState.Unchecked)
        self.table_collect.setItem(row, 0, chk_item)
        st_item = QTableWidgetItem("🟢" if t.raw_path else "⚪")
        st_item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
        self.table_collect.setItem(row, 1, st_item)
        self.table_collect.setItem(row, 2, QTableWidgetItem(info_text))
        
        btn_view = QPushButton("查")
        btn_view.clicked.connect(lambda chk, tid=t.id: self.show_preview_by_id(tid))
        self.table_collect.setCellWidget(row, 3, btn_view)
        btn_edit = QPushButton("改")
        btn_edit.clicked.connect(lambda chk, tid=t.id: self.edit_task_by_id(tid))
        self.table_collect.setCellWidget(row, 4, btn_edit)
        btn_del = QPushButton("删")
        btn_del.setStyleSheet("color: red;")
        btn_del.clicked.connect(lambda chk, tid=t.id: self.delete_task_by_id(tid))
        self.table_collect.setCellWidget(row, 5, btn_del)
        self.table_collect.item(row, 2).setData(Qt.ItemDataRole.UserRole, t.id) 

    def _insert_into_verify(self, t, info_text):
        row = self.table_verify.rowCount()
        self.table_verify.insertRow(row)
        st_item = QTableWidgetItem("✅" if t.status == "passed" else "🟡")
        st_item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
        self.table_verify.setItem(row, 0, st_item)
        self.table_verify.setItem(row, 1, QTableWidgetItem(info_text))
        
        sel_item = QTableWidgetItem(t.final_selector)
        self.table_verify.setItem(row, 2, sel_item)
        self.table_verify.item(row, 2).setData(Qt.ItemDataRole.UserRole, t.id)
        
        btn_test = QPushButton("🧪 测")
        btn_test.setStyleSheet("background-color: #e3f2fd;")
        btn_test.clicked.connect(lambda chk, r=row: self.worker.cmd_queue.put(("TEST_SELECTOR", self.table_verify.item(r, 2).text())))
        self.table_verify.setCellWidget(row, 3, btn_test)
        
        btn_pass = QPushButton("✅ 过")
        btn_pass.setStyleSheet("color: green;")
        btn_pass.clicked.connect(lambda chk, tid=t.id, r=row: self.change_task_status_and_save(tid, "passed", self.table_verify.item(r, 2).text()))
        self.table_verify.setCellWidget(row, 4, btn_pass)
        
        btn_fail = QPushButton("❌ 退")
        btn_fail.setStyleSheet("color: red;")
        btn_fail.clicked.connect(lambda chk, tid=t.id: self.change_task_status_and_save(tid, "problem", ""))
        self.table_verify.setCellWidget(row, 5, btn_fail)

    def _insert_into_problem(self, t, info_text):
        row = self.table_problem.rowCount()
        self.table_problem.insertRow(row)
        chk_item = QTableWidgetItem()
        chk_item.setFlags(Qt.ItemFlag.ItemIsUserCheckable | Qt.ItemFlag.ItemIsEnabled)
        chk_item.setCheckState(Qt.CheckState.Checked if t.checked else Qt.CheckState.Unchecked)
        self.table_problem.setItem(row, 0, chk_item)
        st_item = QTableWidgetItem("🔴" if t.raw_path else "⚪")
        st_item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
        self.table_problem.setItem(row, 1, st_item)
        self.table_problem.setItem(row, 2, QTableWidgetItem(info_text))
        
        btn_view = QPushButton("查")
        btn_view.clicked.connect(lambda chk, tid=t.id: self.show_preview_by_id(tid))
        self.table_problem.setCellWidget(row, 3, btn_view)
        btn_edit = QPushButton("改")
        btn_edit.clicked.connect(lambda chk, tid=t.id: self.edit_task_by_id(tid))
        self.table_problem.setCellWidget(row, 4, btn_edit)
        btn_del = QPushButton("删")
        btn_del.setStyleSheet("color: red;")
        btn_del.clicked.connect(lambda chk, tid=t.id: self.delete_task_by_id(tid))
        self.table_problem.setCellWidget(row, 5, btn_del)
        self.table_problem.item(row, 2).setData(Qt.ItemDataRole.UserRole, t.id) 

    # ---------------- 状态流转操作 ----------------
    def change_task_status_and_save(self, task_id, new_status, manual_selector=""):
        for t in self.payload.tasks:
            if t.id == task_id:
                t.status = new_status
                if manual_selector: t.final_selector = manual_selector
                break
        self.db.save_payload(self.payload)
        self.refresh_lists()

    def on_test_result(self, success, msg):
        if success: self.update_status(msg, "green")
        else:
            self.update_status(msg, "red")
            QMessageBox.warning(self, "高亮失败", msg)

    # ---------------- 拾取定位与更新 ----------------
    def _get_active_task_id(self):
        idx = self.tabs.currentIndex()
        if idx == 0 and self.table_collect.currentRow() >= 0:
            return self.table_collect.item(self.table_collect.currentRow(), 2).data(Qt.ItemDataRole.UserRole)
        elif idx == 2 and self.table_problem.currentRow() >= 0:
            return self.table_problem.item(self.table_problem.currentRow(), 2).data(Qt.ItemDataRole.UserRole)
        return None

    def on_captured(self, path, html):
        target_id = self._get_active_task_id()
        if target_id:
            for t in self.payload.tasks:
                if t.id == target_id:
                    t.raw_path, t.raw_html, t.checked = path, html, True
                    self.update_status(f"✅ 节点 '{t.name}' 已覆盖更新", "green")
                    break
        else:
            new_status = "problem" if self.tabs.currentIndex() == 2 else "pending"
            idx = len(self.payload.tasks) + 1
            new_task = Task(id=f"dyn_node_{idx}", name=f"新增节点 {idx}", hint="", raw_path=path, raw_html=html, checked=True, status=new_status)
            self.payload.tasks.append(new_task)
            self.update_status(f"➕ 追加节点 {idx} 到当前车间", "green")

        self.db.save_payload(self.payload)
        self.refresh_lists()

    # ---------------- 核心突破：防爆盾与容错解析的 API 模块 ----------------
    def trigger_api_fetch(self, action_type):
        if not self.payload or not self.payload.tasks: return
        
        target_status = "pending" if action_type == "collect" else "problem"
        tasks_to_send = [t for t in self.payload.tasks if t.checked and t.status == target_status]
        
        if not tasks_to_send:
            return QMessageBox.warning(self, "未勾选", f"请先在当前车间打勾需要提炼的控件！")

        settings = self.db.load_api_settings()
        if not settings.get("api_key"): return QMessageBox.warning(self, "无 API Key", "请先配置 API！")

        temp_payload = TaskPayload(site_key=self.payload.site_key, host=self.payload.host, page_url=self.payload.page_url,
                                   page_type=self.payload.page_type, tasks=[], 
                                   page_material=PageMaterial(full_html=""), export_meta=ExportMeta())
        
        for t in tasks_to_send:
            safe_t = copy.deepcopy(t)
            if len(safe_t.raw_html) > 2500:
                safe_t.raw_html = safe_t.raw_html[:2500] + "\n...(由于过长，后端已强行物理截断防爆)"
            temp_payload.tasks.append(safe_t)

        json_req = json.dumps(asdict(temp_payload), ensure_ascii=False, indent=2)

        self.update_status(f"🤖 呼叫 DeepSeek (发送 {len(tasks_to_send)} 个)...", "purple")
        self.api_thread = ApiWorker(settings['api_key'], settings['base_url'], settings['model_name'], json_req, action_type)
        self.api_thread.finished.connect(lambda s, m, d, a: self.on_api_returned(s, m, d, json_req, a))
        self.api_thread.start()

    def on_api_returned(self, success, msg, raw_resp, req_json, action_type):
        if not success:
            self.update_status("❌ API 请求失败", "red")
            return QMessageBox.critical(self, "API 失败", f"{msg}\n\n{raw_resp}")

        try:
            resp_data = json.loads(raw_resp)
            ai_tasks = []
            if isinstance(resp_data, dict):
                ai_tasks = resp_data.get('tasks', [])
            elif isinstance(resp_data, list):
                ai_tasks = resp_data
                
            if not ai_tasks:
                return QMessageBox.warning(self, "解析为空", "AI 未提取出 tasks，请查看历史记录了解原因。")
            
            update_count = 0
            for ai_t in ai_tasks:
                match_id = ai_t.get('id')
                match_name = ai_t.get('name')
                for real_t in self.payload.tasks:
                    if (match_id and real_t.id == match_id) or (match_name and real_t.name == match_name):
                        real_t.final_selector = ai_t.get('final_selector', real_t.final_selector)
                        real_t.note = ai_t.get('note', real_t.note)
                        real_t.status = "verifying" 
                        update_count += 1
                        break
                        
            self.db.save_payload(self.payload)
            self.db.save_api_history(req_json, raw_resp)
            self.refresh_lists()
            
            if update_count > 0:
                self.update_status(f"🎉 提炼成功！{update_count} 个控件已流入【验收车间】", "green")
                self.tabs.setCurrentIndex(1) 
            else:
                QMessageBox.warning(self, "匹配失败", "AI 返回了数据，但未能与现有节点的 ID/Name 匹配上！请检查历史记录。")
            
        except Exception as e:
            QMessageBox.critical(self, "解析失败", f"AI 返回格式有误:\n{str(e)}\n\n{raw_resp}")

    def export_passed_json(self):
        passed_tasks = [t for t in self.payload.tasks if t.status == "passed"]
        if not passed_tasks:
            return QMessageBox.warning(self, "无数据", "当前没有状态为 ✅通过 的控件可以导出。")
        exp_payload = TaskPayload(site_key=self.payload.site_key, host=self.payload.host, page_url=self.payload.page_url,
                                  page_type=self.payload.page_type, tasks=passed_tasks, 
                                  page_material=self.payload.page_material, export_meta=ExportMeta())
        final_json = json.dumps(asdict(exp_payload), ensure_ascii=False, indent=2)
        QApplication.clipboard().setText(final_json)
        self.update_status("✨ 通过的控件已打包入剪贴板！", "#d81b60")
        QMessageBox.information(self, "导出成功", "可以拿去写爬虫代码了！")

    # ---------------- 智能导入：追加模式 + 自动分流 ----------------
    def import_json(self):
        text = QApplication.clipboard().text()
        try:
            data = json.loads(text)
            imported_tasks = []
            
            if isinstance(data, dict) and 'tasks' in data:
                imported_tasks = data.get('tasks', [])
            elif isinstance(data, list):
                imported_tasks = data
            elif isinstance(data, dict) and ('id' in data or 'name' in data):
                imported_tasks = [data]
            else:
                raise ValueError("JSON 结构无法识别")

            if not imported_tasks:
                return QMessageBox.warning(self, "为空", "JSON 中没有找到任何任务。")

            count = 0
            for t_dict in imported_tasks:
                status = t_dict.get('status', 'pending')
                final_sel = t_dict.get('final_selector', '').strip()
                
                if final_sel and status == "pending":
                    status = "verifying"

                new_task = Task(
                    id=t_dict.get('id', f'imp_node_{int(time.time()*1000)}_{count}'),
                    name=t_dict.get('name', '未命名'),
                    hint=t_dict.get('hint', ''),
                    raw_path=t_dict.get('raw_path', ''),
                    raw_html=t_dict.get('raw_html', ''),
                    final_selector=final_sel,
                    status=status,
                    note=t_dict.get('note', ''),
                    checked=t_dict.get('checked', True),
                    type=t_dict.get('type', 'unknown'),
                    role=t_dict.get('role', 'unknown'),
                    verify_mode=t_dict.get('verify_mode', 'locate_only')
                )
                self.payload.tasks.append(new_task)
                count += 1

            self.db.save_payload(self.payload)
            self.refresh_lists()
            self.update_status(f"📋 成功追加 {count} 个节点！", "green")
            
        except Exception as e: 
            QMessageBox.warning(self, "错误", f"剪贴板无有效 JSON 或格式解析失败:\n{str(e)}")

    # ---------------- 增删改查表单 ----------------
    def edit_task_by_id(self, task_id):
        task = next((t for t in self.payload.tasks if t.id == task_id), None)
        if not task: return
        self._show_task_form(task)

    def add_manual_task(self):
        idx = len(self.payload.tasks) + 1
        new_status = "problem" if self.tabs.currentIndex() == 2 else "pending"
        new_task = Task(id=f"man_node_{idx}", name=f"新控件", hint="", type="unknown", role="unknown", verify_mode="locate_only", status=new_status)
        self._show_task_form(new_task, is_new=True)

    def _show_task_form(self, task, is_new=False):
        dlg = QDialog(self)
        dlg.setWindowTitle("✏️ 节点高级编辑" if not is_new else "➕ 添加新节点")
        dlg.resize(350, 250)
        lay = QFormLayout(dlg)
        
        e_name = QLineEdit(task.name)
        e_hint = QLineEdit(task.hint)
        e_hint.setPlaceholderText("选填，可以为空")
        e_type = QLineEdit(task.type)
        e_type.setPlaceholderText("如: scope, action_button, text_node")
        e_role = QLineEdit(task.role)
        e_role.setPlaceholderText("如: submit, assistant_block")
        
        e_verify = QComboBox()
        v_modes = ["locate_only", "read_text", "input_text", "click_only", "click_and_state", "state_watch"]
        e_verify.addItems(v_modes)
        if task.verify_mode in v_modes: e_verify.setCurrentText(task.verify_mode)
        
        lay.addRow("名字 (必填):", e_name)
        lay.addRow("解释提示:", e_hint)
        lay.addRow("Type (大类):", e_type)
        lay.addRow("Role (角色):", e_role)
        lay.addRow("Verify (验法):", e_verify)
        
        btn_save = QPushButton("保存")
        btn_save.clicked.connect(lambda: self._save_form(dlg, task, e_name.text(), e_hint.text(), e_type.text(), e_role.text(), e_verify.currentText(), is_new))
        lay.addRow("", btn_save)
        dlg.exec()

    def _save_form(self, dlg, task, name, hint, typ, role, verify, is_new):
        if not name.strip(): return QMessageBox.warning(dlg, "错误", "名字不能为空！")
        task.name, task.hint, task.type, task.role, task.verify_mode = name.strip(), hint.strip(), typ.strip(), role.strip(), verify.strip()
        if is_new: self.payload.tasks.append(task)
        self.db.save_payload(self.payload)
        self.refresh_lists()
        dlg.accept()

    def delete_task_by_id(self, task_id):
        if QMessageBox.question(self, "确认删除", "确认删除该节点吗？") == QMessageBox.StandardButton.Yes:
            self.payload.tasks = [t for t in self.payload.tasks if t.id != task_id]
            self.db.save_payload(self.payload)
            self.refresh_lists()

    def batch_delete_tasks(self):
        target_status = "pending" if self.tabs.currentIndex() == 0 else "problem"
        to_del = [t for t in self.payload.tasks if t.checked and t.status == target_status]
        if not to_del: return QMessageBox.warning(self, "提示", "当前车间没有勾选的节点！")
        if QMessageBox.question(self, "确认删除", f"删除这 {len(to_del)} 个节点？") == QMessageBox.StandardButton.Yes:
            self.payload.tasks = [t for t in self.payload.tasks if not (t.checked and t.status == target_status)]
            self.db.save_payload(self.payload)
            self.refresh_lists()

    # --- Header Checkboxes ---
    def on_collect_header_click(self, col):
        if col == 0: self._toggle_all("pending")
    def on_problem_header_click(self, col):
        if col == 0: self._toggle_all("problem")
        
    def _toggle_all(self, status_filter):
        self._all_checked = not self._all_checked
        for t in self.payload.tasks:
            if t.status == status_filter: t.checked = self._all_checked
        self.db.save_payload(self.payload)
        self.refresh_lists()

    def on_collect_item_changed(self, item): self._sync_checked(self.table_collect, item)
    def on_problem_item_changed(self, item): self._sync_checked(self.table_problem, item)
    
    def _sync_checked(self, table, item):
        if item.column() == 0:
            task_id = table.item(item.row(), 2).data(Qt.ItemDataRole.UserRole)
            for t in self.payload.tasks:
                if t.id == task_id:
                    t.checked = (item.checkState() == Qt.CheckState.Checked)
                    self.db.save_payload(self.payload)
                    break

    # ---------------- 开关与配置 ----------------
    def toggle_picker(self, checked):
        text = "🔴 拾取已开启 (去浏览器点击)" if checked else "⚪ 拾取开关：关"
        style = "background-color: #ffcdd2; border: 2px solid red;" if checked else "background-color: #f5f5f5;"
        self.btn_pick.setText(text)
        self.btn_pick.setStyleSheet(f"padding: 15px; font-weight: bold; {style}")
        self.worker.cmd_queue.put(("TOGGLE_PICK", checked))

    def toggle_freeze(self, checked):
        text = "▶ 解除冻结" if checked else "⏸ 冻结网页"
        style = "background-color: #ffcc80;" if checked else "background-color: #e0f7fa;"
        self.btn_pause.setText(text)
        self.btn_pause.setStyleSheet(f"padding: 15px; font-weight: bold; {style}")
        self.worker.cmd_queue.put(("FREEZE_PAGE", checked))

    def open_history(self):
        HistoryDialog(self.db, self).exec()
        
    def show_preview_by_id(self, task_id):
        task = next((t for t in self.payload.tasks if t.id == task_id), None)
        if not task or not task.raw_path: return QMessageBox.warning(self, "为空", "无代码！")
        self.preview_dialog = QDialog(self)
        self.preview_dialog.setWindowTitle(f"预览 - {task.name}")
        lay = QVBoxLayout(self.preview_dialog)
        edit = QTextEdit(task.raw_html)
        edit.setReadOnly(True)
        lay.addWidget(edit)
        btn_up = QPushButton("↑ 向上爬一层")
        btn_up.clicked.connect(lambda: self.crawl_up(task))
        lay.addWidget(btn_up)
        self.preview_dialog.exec()

    def crawl_up(self, task):
        task.raw_path += "/.."
        js = f"document.evaluate('{task.raw_path}', document, null, 9, null).singleNodeValue.outerHTML"
        self.worker.cmd_queue.put(("CRAWL_UP", js))
        self._current_preview_task = task

    def on_parent_crawled(self, html):
        if self.preview_dialog: self.preview_dialog.accept()
        task = getattr(self, "_current_preview_task", None)
        if task:
            task.raw_html = html[:3000] + "...(截断)" if len(html) > 3000 else html
            self.db.save_payload(self.payload)
            self.show_preview_by_id(task.id)

    def import_json(self):
        text = QApplication.clipboard().text()
        try:
            d = json.loads(text)
            tasks = []
            for t in d.get('tasks', []):
                if 'checked' not in t: t['checked'] = True
                if 'status' not in t: t['status'] = "pending"
                if 'type' not in t: t['type'] = "unknown"
                if 'role' not in t: t['role'] = "unknown"
                if 'verify_mode' not in t: t['verify_mode'] = "locate_only"
                tasks.append(Task(**t))
            self.payload = TaskPayload(site_key=d['site_key'], host=d.get('host',''), page_url=d.get('page_url',''), page_type=d.get('page_type',''), tasks=tasks, page_material=PageMaterial(), export_meta=ExportMeta())
            self.db.save_payload(self.payload)
            self.refresh_lists()
        except: QMessageBox.warning(self, "错误", "剪贴板无有效 JSON")

    def clear_tasks(self):
        if QMessageBox.question(self, "确认清空", "删除项目的所有节点？") == QMessageBox.StandardButton.Yes:
            self.payload.tasks.clear()
            self.db.save_payload(self.payload)
            self.refresh_lists()

    def open_api_settings(self):
        settings = self.db.load_api_settings()
        dialog = QDialog(self)
        dialog.setWindowTitle("⚙️ API 配置与测试")
        lay = QFormLayout(dialog)
        ek, eu, em = QLineEdit(settings.get('api_key', '')), QLineEdit(settings.get('base_url', '')), QLineEdit(settings.get('model_name', ''))
        ek.setEchoMode(QLineEdit.EchoMode.Password)
        lay.addRow("API Key:", ek); lay.addRow("Base URL:", eu); lay.addRow("Model:", em)
        bt, bs = QPushButton("测试"), QPushButton("保存")
        bt.clicked.connect(lambda: self.test_api(ek.text(), eu.text(), em.text()))
        bs.clicked.connect(lambda: [self.db.save_api_settings(ek.text(), eu.text(), em.text()), dialog.accept()])
        lay.addRow(bt, bs)
        dialog.exec()

    def test_api(self, key, url, model):
        try:
            resp = requests.post(url.strip().rstrip('/') + '/chat/completions', headers={"Authorization": f"Bearer {key.strip()}"}, json={"model": model.strip(), "messages": [{"role": "user", "content": "hello"}]}, timeout=10)
            if resp.status_code == 200: QMessageBox.information(self, "成功", "通讯正常！")
            else: QMessageBox.critical(self, "失败", f"{resp.status_code}")
        except Exception as e: QMessageBox.critical(self, "异常", str(e))

if __name__ == "__main__":
    app = QApplication(sys.argv)
    win = WebTiquConsole()
    win.show()
    sys.exit(app.exec())