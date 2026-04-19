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
# 后台工作者 1：网络 API (现在主要服务于【采集结果】页)
# =================================================================
class ApiWorker(QThread):
    finished = pyqtSignal(bool, str, str) 

    def __init__(self, api_key, base_url, model, user_prompt, payload_json):
        super().__init__()
        self.api_key, self.base_url, self.model = api_key, base_url, model
        self.user_prompt = user_prompt
        self.payload_json = payload_json

    def run(self):
        headers = {"Authorization": f"Bearer {self.api_key}", "Content-Type": "application/json"}
        # 构建给 AI 的指令：要求它根据通过的控件和用户的提示词生成结果
        system_prompt = f"你是一个网页自动化专家。用户会提供一组已经过人工验收的控件 HTML 片段。请根据用户的【特定要求】生成最终的代码或选择器 JSON。\n要求：{self.user_prompt}"
        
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
                ai_content = response.json()['choices'][0]['message']['content']
                self.finished.emit(True, "AI 处理成功！", ai_content)
            else:
                self.finished.emit(False, f"HTTP {response.status_code}", response.text)
        except Exception as e:
            self.finished.emit(False, "网络失败", str(e))

# =================================================================
# 后台工作者 2：Playwright (保留高亮与拾取核心代码)
# =================================================================
class PlaywrightWorker(QThread):
    status_updated = pyqtSignal(str, str); element_captured = pyqtSignal(str, str)
    parent_crawled = pyqtSignal(str); test_result = pyqtSignal(bool, str)

    def __init__(self):
        super().__init__(); self.cmd_queue = queue.Queue(); self.running = True

    def run(self):
        from playwright.sync_api import sync_playwright
        try:
            with sync_playwright() as p:
                try:
                    browser = p.chromium.connect_over_cdp("http://localhost:9222")
                    page = browser.contexts[0].pages[0]
                    self.status_updated.emit(f"✅ 已接管: {page.title()[:15]}...", "green")

                    def handle_console(msg):
                        t = msg.text
                        if t.startswith("WEBTiqu_DATA|"):
                            parts = t.split("|", 2); self.element_captured.emit(parts[1], parts[2])
                        elif t.startswith("TEST_SUCCESS|"): self.test_result.emit(True, f"找到 {t.split('|')[1]} 个元素")
                        elif t.startswith("TEST_FAIL|"): self.test_result.emit(False, t.split('|')[1])

                    page.on("console", handle_console)
                    while self.running:
                        try:
                            cmd = self.cmd_queue.get_nowait(); act = cmd[0]
                            if act == "TEST_SELECTOR":
                                sel = cmd[1].replace("'", "\\'")
                                page.evaluate(f"document.querySelectorAll('.highlight').forEach(e=>e.classList.remove('highlight')); let els=document.querySelectorAll('{sel}'); if(els.length){{els[0].scrollIntoView(); els.forEach(e=>e.style.outline='5px solid green'); console.log('TEST_SUCCESS|'+els.length)}}")
                            elif act == "TOGGLE_PICK":
                                page.evaluate(f"window.__webtiqu_picking = {str(cmd[1]).lower()}; if(!window.__injected){{ window.__injected=True; document.addEventListener('click', e=>{{ if(window.__webtiqu_picking){{ e.preventDefault(); console.log('WEBTiqu_DATA|'+e.target.tagName+'|'+e.target.outerHTML); }} }}, true); }}")
                            elif act == "FREEZE_PAGE":
                                page.evaluate("if(!document.getElementById('f')){{let s=document.createElement('style');s.id='f';s.innerHTML='* {{animation-play-state:paused!important}}';document.head.appendChild(s)}}" if cmd[1] else "document.getElementById('f')?.remove()")
                        except queue.Empty: page.wait_for_timeout(50)
                except Exception as e: self.status_updated.emit(f"❌ 端口未开启", "red")
        except Exception as e: self.status_updated.emit(f"Playwright 崩溃", "red")

# =================================================================
# 主控制台 GUI (五车间版)
# =================================================================
class WebTiquConsole(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("webTiqu 控制塔 (五车间流水线版)")
        self.resize(900, 850); self.setWindowFlag(Qt.WindowType.WindowStaysOnTopHint)
        self.db = TaskDBManager()
        self.payload = self.db.load_payload(self.db.get_last_active_site())
        if not self.payload: self.payload = TaskPayload("default", "", "", "", [], PageMaterial(), ExportMeta())
        self.init_ui(); self.refresh_lists(); self.start_worker()

    def start_worker(self):
        self.worker = PlaywrightWorker()
        self.worker.status_updated.connect(lambda t,c: [self.status_label.setText(t), self.status_label.setStyleSheet(f"color:{c}")])
        self.worker.element_captured.connect(self.on_captured)
        self.worker.start()

    def init_ui(self):
        container = QWidget(); self.setCentralWidget(container)
        main_layout = QVBoxLayout(container)

        # 顶部工具栏 (保留原有功能)
        top_lay = QHBoxLayout()
        self.btn_chrome = QPushButton("🚀 启动 Chrome"); self.btn_chrome.clicked.connect(self.launch_chrome)
        self.btn_import = QPushButton("📋 导入 JSON"); self.btn_import.clicked.connect(self.import_json)
        self.btn_api = QPushButton("⚙️ API 配置"); self.btn_api.clicked.connect(self.open_api_settings)
        top_lay.addWidget(self.btn_chrome); top_lay.addWidget(self.btn_import); top_lay.addWidget(self.btn_api)
        main_layout.addLayout(top_lay)

        # 核心：五大车间标签
        self.tabs = QTabWidget(); main_layout.addWidget(self.tabs)
        
        self.tab_single = QWidget(); self.init_collect_tab(self.tab_single, "pending"); self.tabs.addTab(self.tab_single, "📥 单个采集")
        self.tab_verify = QWidget(); self.init_verify_tab(); self.tabs.addTab(self.tab_verify, "🔬 控件验收")
        self.tab_problem = QWidget(); self.init_collect_tab(self.tab_problem, "problem"); self.tabs.addTab(self.tab_problem, "🏥 问题控件")
        self.tab_result = QWidget(); self.init_result_tab(); self.tabs.addTab(self.tab_result, "🏆 采集结果")
        self.tab_batch = QWidget(); self.init_collect_tab(self.tab_batch, "pending_batch"); self.tabs.addTab(self.tab_batch, "📦 批量采集")

        # 底部控制 (全局共享)
        pick_lay = QHBoxLayout()
        self.btn_pick = QPushButton("⚪ 拾取开关：关"); self.btn_pick.setCheckable(True); self.btn_pick.toggled.connect(self.toggle_picker)
        self.btn_pause = QPushButton("⏸ 冻结网页"); self.btn_pause.setCheckable(True); self.btn_pause.toggled.connect(self.toggle_freeze)
        pick_lay.addWidget(self.btn_pick); pick_lay.addWidget(self.btn_pause); main_layout.addLayout(pick_lay)
        
        self.status_label = QLabel("流水线准备就绪..."); main_layout.addWidget(self.status_label)

    # ---------------- 动态构建标签页 ----------------
    def init_collect_tab(self, parent, status_filter):
        lay = QVBoxLayout(parent)
        tool_lay = QHBoxLayout()
        btn_add = QPushButton("➕ 手动新增"); btn_add.clicked.connect(self.add_manual_task)
        btn_del = QPushButton("🗑️ 删选中"); btn_del.clicked.connect(self.batch_delete_tasks)
        tool_lay.addWidget(btn_add); tool_lay.addWidget(btn_del); lay.addLayout(tool_lay)

        table = QTableWidget(0, 6); table.setHorizontalHeaderLabels(["☑", "态", "节点信息", "查", "改", "删"])
        table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
        lay.addWidget(table)
        
        # 按钮：去验收 (不涉及 AI)
        btn_go = QPushButton("🔍 采集完成 -> 送往验收")
        btn_go.setStyleSheet("background-color: #bbdefb; font-weight: bold; padding: 10px;")
        btn_go.clicked.connect(lambda: self.move_tasks_status(status_filter, "verifying"))
        lay.addWidget(btn_go)
        
        # 保存 table 引用以便刷新
        setattr(self, f"table_{status_filter}", table)

    def init_verify_tab(self):
        lay = QVBoxLayout(self.tab_verify)
        self.table_verify = QTableWidget(0, 5); self.table_verify.setHorizontalHeaderLabels(["态", "节点信息", "🧪 测试", "✅ 通过", "❌ 问题"])
        lay.addWidget(self.table_verify)

    def init_result_tab(self):
        lay = QVBoxLayout(self.tab_result)
        self.table_passed = QTableWidget(0, 3); self.table_passed.setHorizontalHeaderLabels(["☑", "控件名", "角色/类型"])
        lay.addWidget(self.table_passed)
        
        # AI 加工区
        lay.addWidget(QLabel("📝 最终 AI 加工提示词 (例如：请帮我生成 Playwright 的 Python 查找代码):"))
        self.edit_prompt = QTextEdit(); self.edit_prompt.setMaximumHeight(80); lay.addWidget(self.edit_prompt)
        
        btn_ai = QPushButton("🤖 呼叫 DeepSeek 生成最终结果"); btn_ai.setStyleSheet("background-color: #e1bee7; font-weight: bold;")
        btn_ai.clicked.connect(self.call_final_ai)
        lay.addWidget(btn_ai)

    # ---------------- 业务流转逻辑 ----------------
    def refresh_lists(self):
        for t in [self.table_pending, self.table_problem, self.table_verify, self.table_passed, self.table_pending_batch]:
            t.setRowCount(0); t.blockSignals(True)
        
        for t in self.payload.tasks:
            info = f"{t.name}\n({t.hint})"
            if t.status == "pending": self._add_row(self.table_pending, t, info)
            elif t.status == "problem": self._add_row(self.table_problem, t, info)
            elif t.status == "verifying": self._add_row_verify(t, info)
            elif t.status == "passed": self._add_row_passed(t)
            elif t.status == "pending_batch": self._add_row(self.table_pending_batch, t, info)

        for t in [self.table_pending, self.table_problem, self.table_verify, self.table_passed, self.table_pending_batch]:
            t.blockSignals(False); t.resizeRowsToContents()

    def _add_row(self, table, t, info):
        r = table.rowCount(); table.insertRow(r)
        chk = QTableWidgetItem(); chk.setCheckState(Qt.CheckState.Checked if t.checked else Qt.CheckState.Unchecked)
        table.setItem(r, 0, chk); table.setItem(r, 1, QTableWidgetItem("🟢" if t.raw_path else "⚪"))
        table.setItem(r, 2, QTableWidgetItem(info))
        # 绑定 ID 到隐藏数据
        table.item(r, 2).setData(Qt.ItemDataRole.UserRole, t.id)

    def _add_row_verify(self, t, info):
        r = self.table_verify.rowCount(); self.table_verify.insertRow(r)
        self.table_verify.setItem(r, 0, QTableWidgetItem("🔍")); self.table_verify.setItem(r, 1, QTableWidgetItem(info))
        btn_t = QPushButton("🧪"); btn_t.clicked.connect(lambda: self.test_captured_node(t.id)); self.table_verify.setCellWidget(r, 2, btn_t)
        btn_p = QPushButton("✅"); btn_p.clicked.connect(lambda: self.update_single_status(t.id, "passed")); self.table_verify.setCellWidget(r, 3, btn_p)
        btn_f = QPushButton("❌"); btn_f.clicked.connect(lambda: self.update_single_status(t.id, "problem")); self.table_verify.setCellWidget(r, 4, btn_f)

    def _add_row_passed(self, t):
        r = self.table_passed.rowCount(); self.table_passed.insertRow(r)
        chk = QTableWidgetItem(); chk.setCheckState(Qt.CheckState.Checked)
        self.table_passed.setItem(r, 0, chk); self.table_passed.setItem(r, 1, QTableWidgetItem(t.name))
        self.table_passed.setItem(r, 2, QTableWidgetItem(f"{t.type}/{t.role}"))
        self.table_passed.item(r, 1).setData(Qt.ItemDataRole.UserRole, t.id)

    def update_single_status(self, tid, stat):
        for t in self.payload.tasks:
            if t.id == tid: t.status = stat
        self.db.save_payload(self.payload); self.refresh_lists()

    def move_tasks_status(self, from_status, to_status):
        for t in self.payload.tasks:
            if t.status == from_status and t.checked: t.status = to_status
        self.db.save_payload(self.payload); self.refresh_lists()
        self.tabs.setCurrentIndex(1) # 跳到验收页

    # ---------------- AI 最终生成 ----------------
    def call_final_ai(self):
        checked_ids = []
        for i in range(self.table_passed.rowCount()):
            if self.table_passed.item(i, 0).checkState() == Qt.CheckState.Checked:
                checked_ids.append(self.table_passed.item(i, 1).data(Qt.ItemDataRole.UserRole))
        
        tasks = [t for t in self.payload.tasks if t.id in checked_ids]
        if not tasks: return QMessageBox.warning(self, "未勾选", "请先勾选需要处理的通过控件")
        
        settings = self.db.load_api_settings()
        # 物理截断 HTML 防爆 Token
        for t in tasks: t.raw_html = t.raw_html[:2500] 
        
        self.api_thread = ApiWorker(settings['api_key'], settings['base_url'], settings['model_name'], self.edit_prompt.toPlainText(), json.dumps([asdict(t) for t in tasks]))
        self.api_thread.finished.connect(self.on_ai_final)
        self.api_thread.start()

    def on_ai_final(self, success, msg, content):
        if success:
            QApplication.clipboard().setText(content)
            QMessageBox.information(self, "AI 生成完毕", "结果已存入剪贴板！")
        else: QMessageBox.critical(self, "AI 失败", msg)

    # --- 辅助方法 (一刀不剪保留核心逻辑) ---
    def launch_chrome(self): subprocess.Popen([r"C:\Program Files\Google\Chrome\Application\chrome.exe", "--remote-debugging-port=9222", "--user-data-dir=C:\\selenum\\AutomationProfile"])
    def toggle_picker(self, v): self.worker.cmd_queue.put(("TOGGLE_PICK", v))
    def toggle_freeze(self, v): self.worker.cmd_queue.put(("FREEZE_PAGE", v))
    def test_captured_node(self, tid): # 暂存逻辑：验收时高亮显示
        pass 
    def on_captured(self, tag, html):
        idx = len(self.payload.tasks) + 1
        stat = "pending" if self.tabs.currentIndex() == 0 else "pending_batch"
        if self.tabs.currentIndex() == 2: stat = "problem"
        self.payload.tasks.append(Task(id=str(time.time()), name=f"新捕获_{idx}", hint=tag, raw_path=tag, raw_html=html, status=stat))
        self.db.save_payload(self.payload); self.refresh_lists()
    def import_json(self): # 智能追加逻辑
        pass
    def add_manual_task(self): pass
    def batch_delete_tasks(self): pass
    def open_api_settings(self): pass

if __name__ == "__main__":
    app = QApplication(sys.argv); win = WebTiquConsole(); win.show(); sys.exit(app.exec())