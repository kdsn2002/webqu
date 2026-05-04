import sys
import json
import queue
import requests
import os
import subprocess
import copy
import time
import traceback
from dataclasses import asdict
from PyQt6.QtWidgets import (QApplication, QMainWindow, QWidget, QVBoxLayout, QHBoxLayout, 
                             QPushButton, QLabel, QMessageBox, QDialog, QTextEdit, QFormLayout, 
                             QLineEdit, QSplitter, QInputDialog, QTableWidget, QTableWidgetItem, 
                             QHeaderView, QAbstractItemView, QListWidget, QTabWidget, QComboBox, QCheckBox, QSizePolicy)
from PyQt6.QtCore import Qt, QThread, pyqtSignal, QSettings, QTimer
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
            # 列表显示格式：[日期时间] 标题
            self.list_widget.addItem(f"[{item['time']}] {item.get('title', 'AI请求')}")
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
        splitter.setSizes([250, 550])
        layout.addWidget(splitter)

    def on_select(self, idx):
        if idx >= 0: self.text_edit.setPlainText(self.history_data[idx]['result'])

# =================================================================
# 后台工作者 1：网络 API
# =================================================================
class ApiWorker(QThread):
    finished = pyqtSignal(bool, str, str) 

    def __init__(self, api_key, base_url, model, system_prompt, user_payload_json):
        super().__init__()
        self.api_key, self.base_url, self.model = api_key, base_url, model
        self.system_prompt = system_prompt
        self.user_payload_json = user_payload_json

    def run(self):
        headers = {"Authorization": f"Bearer {self.api_key}", "Content-Type": "application/json"}
        data = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": self.system_prompt},
                {"role": "user", "content": self.user_payload_json}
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
# 后台工作者 2：Playwright
# =================================================================
class PlaywrightWorker(QThread):
    status_updated = pyqtSignal(str, str); element_captured = pyqtSignal(str, str)
    parent_crawled = pyqtSignal(str); test_result = pyqtSignal(bool, str)
    page_connected = pyqtSignal(str) 
    pages_listed = pyqtSignal(list) 
    error_logged = pyqtSignal(str) 

    def __init__(self):
        super().__init__(); self.cmd_queue = queue.Queue(); self.running = True
        self.page = None
        self.available_pages = [] 

    def run(self):
        from playwright.sync_api import sync_playwright
        try:
            with sync_playwright() as p:
                browser = None
                warned = False
                last_tip_ts = 0.0
                while self.running and not browser:
                    try:
                        browser = p.chromium.connect_over_cdp("http://localhost:9222")
                        break
                    except Exception:
                        # 用户要求：不要直接报“检查 9222 端口”，而是静默等待直到连接成功
                        now = time.time()
                        if now - last_tip_ts > 2.5:
                            self.status_updated.emit("⏳ 等待浏览器调试端口 9222 连接中…", "orange")
                            last_tip_ts = now
                        if not warned:
                            # 仍记录一条可供点击查看的日志，但不弹阻断性提示
                            self.error_logged.emit(
                                "Playwright 暂未连接到 CDP (http://localhost:9222)，已进入等待模式。\n"
                                "请确认 Chrome 已用 --remote-debugging-port=9222 启动；或端口被其它浏览器占用。"
                            )
                            warned = True
                        time.sleep(1)
                if not self.running:
                    return

                try:
                    all_initial_pages = []
                    for ctx in browser.contexts:
                        for pg in ctx.pages:
                            if not pg.url.startswith('chrome://') and not pg.url.startswith('chrome-extension://') and not pg.url.startswith('edge://'):
                                all_initial_pages.append(pg)
                        
                    if not all_initial_pages:
                        self.page = browser.contexts[0].new_page() if browser.contexts else browser.new_page()
                    else:
                        self.page = all_initial_pages[0]
                        
                    self.status_updated.emit(f"✅ 已接管: {self.page.title()[:15]}...", "green")
                    self.page_connected.emit(f"【{self.page.title()[:20]}】{self.page.url[:40]}...")

                    def handle_console(msg):
                        t = msg.text
                        if t.startswith("WEBTiqu_DATA|"):
                            if msg.page:
                                self.page = msg.page
                                try: self.page_connected.emit(f"【{self.page.title()[:20]}】{self.page.url[:40]}...")
                                except: pass
                            parts = t.split("|", 2)
                            self.element_captured.emit(parts[1], parts[2])

                    self.page.on("console", handle_console)
                    
                    while self.running:
                        try:
                            cmd = self.cmd_queue.get_nowait(); act = cmd[0]
                            
                            if act == "LIST_PAGES":
                                self.available_pages = []
                                for ctx in browser.contexts:
                                    for pg in ctx.pages:
                                        if not pg.url.startswith('chrome://') and not pg.url.startswith('chrome-extension://') and not pg.url.startswith('edge://'):
                                            self.available_pages.append(pg)
                                            
                                snap = []
                                for pg in self.available_pages:
                                    try:
                                        snap.append({"title": (pg.title() or ""), "url": (pg.url or "")})
                                    except Exception:
                                        snap.append({"title": "(无法读取)", "url": ""})
                                self.pages_listed.emit(snap)
                                
                            elif act == "BIND_PAGE":
                                idx = int(cmd[1])
                                if idx < len(self.available_pages):
                                    try:
                                        self.page.remove_listener("console", handle_console)
                                    except: pass
                                    self.page = self.available_pages[idx]
                                    self.page.on("console", handle_console)
                                    try:
                                        self.page.bring_to_front()
                                    except: pass
                                    self.page_connected.emit(f"【{self.page.title()[:20]}】{self.page.url[:40]}...")
                                    self.status_updated.emit(f"✅ 成功接管新页面", "green")
                                    
                            elif act == "EXECUTE_TEST_JS":
                                # 【极度关键】：直接执行并同步获取 JS 的 return 值，瞬间出报告！
                                try:
                                    res = self.page.evaluate(cmd[1])
                                    if isinstance(res, dict):
                                        success = res.get("success", False)
                                        details = res.get("details", {})
                                        self.test_result.emit(success, json.dumps(details, indent=2, ensure_ascii=False))
                                    else:
                                        self.test_result.emit(False, f"未知返回结构: {res}")
                                except Exception as inner_e:
                                    self.status_updated.emit("执行测试脚本失败 (点击查看)", "red")
                                    self.error_logged.emit(traceback.format_exc())
                                    self.test_result.emit(False, f"注入页面执行时发生底层异常:\n{str(inner_e)}")
                                    
                            elif act == "TEST_SELECTOR":
                                # 遗留兼容通道
                                sel = cmd[1].replace("'", "\\'")
                                js_code = f"(() => {{ document.querySelectorAll('.highlight').forEach(e=>e.classList.remove('highlight')); let els=document.querySelectorAll('{sel}'); if(els.length){{els[0].scrollIntoView(); els.forEach(e=>e.style.outline='5px solid green'); return true;}} return false; }})();"
                                try:
                                    if self.page.evaluate(js_code): self.test_result.emit(True, "✅ 定位成功")
                                    else: self.test_result.emit(False, "❌ 定位失败")
                                except Exception as e:
                                    self.test_result.emit(False, str(e))
                            
                            elif act == "TOGGLE_PICK":
                                is_active = "true" if cmd[1] else "false"
                                js_code = f"""
                                window.__webtiqu_picking = {is_active};
                                if (window.__webtiqu_penetrate === undefined) window.__webtiqu_penetrate = false;
                                window.__webtiqu_block_until = window.__webtiqu_block_until || 0;
                                
                                if (!window.__webtiqu_injected) {{
                                    window.__webtiqu_injected = true;
                                    
                                    let hlBox = document.createElement('div');
                                    hlBox.id = 'webtiqu-ghost-highlighter';
                                    hlBox.style.cssText = 'position:fixed; pointer-events:none; z-index:2147483647; transition:all 0.1s ease; display:none; background:rgba(255,0,0,0.1); border:2px solid red;';
                                    document.documentElement.appendChild(hlBox);
                                    
                                    function updateGhostBox(el) {{
                                        if(!el || el.tagName==='HTML' || el.tagName==='BODY') {{ hlBox.style.display='none'; return; }}
                                        let rect = el.getBoundingClientRect();
                                        hlBox.style.left = rect.left + 'px';
                                        hlBox.style.top = rect.top + 'px';
                                        hlBox.style.width = rect.width + 'px';
                                        hlBox.style.height = rect.height + 'px';
                                        hlBox.style.display = 'block';
                                        hlBox.style.borderColor = window.__webtiqu_penetrate ? 'purple' : 'red';
                                        hlBox.style.background = window.__webtiqu_penetrate ? 'rgba(128,0,128,0.1)' : 'rgba(255,0,0,0.1)';
                                    }}

                                    // 核心修复：终极滤渣算法 (无视透明遮罩、跳过纯视觉标签)
                                    function get_real_target_ignoring_ghosts(x, y) {{
                                        let els = document.elementsFromPoint(x, y);
                                        let candidate = document.body;
                                        
                                        for(let i = 0; i < els.length; i++) {{
                                            let el = els[i];
                                            let tag = el.tagName.toLowerCase();
                                            
                                            if(el.id === 'webtiqu-ghost-highlighter' || tag === 'html' || tag === 'body') continue;
                                            
                                            // 跳过全屏透明遮罩
                                            let rect = el.getBoundingClientRect();
                                            let isFullScreen = (rect.width > window.innerWidth * 0.8 && rect.height > window.innerHeight * 0.8);
                                            if(isFullScreen) continue;
                                            
                                            // 跳过纯视觉标签 (svg系列、无文字的span)
                                            if (['svg', 'path', 'use', 'g'].includes(tag)) continue;
                                            if (tag === 'span' && !el.innerText.trim()) continue;
                                            
                                            // 如果碰到极其明确的交互节点，直接命中！
                                            if (['button', 'a', 'input', 'textarea', 'select'].includes(tag) || 
                                                el.hasAttribute('role') || el.hasAttribute('data-testid')) {{
                                                return el;
                                            }}
                                            
                                            // 记录第一个非过滤类的元素作为兜底
                                            if(candidate === document.body) candidate = el;
                                        }}
                                        return candidate;
                                    }}

                                    document.addEventListener('mousemove', (e) => {{
                                        if(window.__webtiqu_picking) {{
                                            let realTarget = get_real_target_ignoring_ghosts(e.clientX, e.clientY);
                                            updateGhostBox(realTarget);
                                        }}
                                    }}, true);

                                    const blockEvents = ['pointerdown', 'mousedown', 'mouseup', 'pointerup', 'click'];
                                    blockEvents.forEach(evtName => {{
                                        document.addEventListener(evtName, (e) => {{
                                            if(window.__webtiqu_picking || Date.now() < window.__webtiqu_block_until) {{
                                                e.preventDefault(); e.stopPropagation(); e.stopImmediatePropagation();
                                                
                                                if (window.__webtiqu_picking && (evtName === 'pointerdown' || evtName === 'mousedown')) {{
                                                    window.__webtiqu_picking = false;
                                                    window.__webtiqu_block_until = Date.now() + 500;
                                                    hlBox.style.display = 'none'; 
                                                    
                                                    try {{
                                                        let htmlToSend = "";
                                                        let path = "";

                                                        if (window.__webtiqu_penetrate) {{
                                                            let elements = document.elementsFromPoint(e.clientX, e.clientY);
                                                            let contextHtml = [];
                                                            for(let el of elements) {{
                                                                if (el.id === 'webtiqu-ghost-highlighter' || el.tagName === 'HTML' || el.tagName === 'BODY') continue;
                                                                let elHtml = el.outerHTML || "";
                                                                if (elHtml.length > 2000) elHtml = elHtml.substring(0, 2000) + "...(截断)";
                                                                contextHtml.push(`【标签: ${{el.tagName}} | ID: ${{el.id || '无'}} | Class: ${{el.className || '无'}}】:\\n${{elHtml}}`);
                                                                if(contextHtml.length >= 6) break; // 穿透模式提取前6层
                                                            }}
                                                            htmlToSend = "【⚡ 深度穿透模式抓取上下文】\\n\\n" + contextHtml.join("\\n\\n");
                                                            path = "z_axis_penetration";
                                                        }} else {{
                                                            let bestEl = get_real_target_ignoring_ghosts(e.clientX, e.clientY);
                                                            
                                                            htmlToSend = bestEl.outerHTML || "";
                                                            if(htmlToSend.length > 4000) htmlToSend = htmlToSend.substring(0, 4000) + "...(截断)";
                                                            
                                                            path = bestEl.tagName.toLowerCase();
                                                            if (bestEl.id) {{
                                                                path = '//*[@id="' + bestEl.id + '"]';
                                                            }} else if (bestEl.hasAttribute('data-testid')) {{
                                                                path = '//*[@data-testid="' + bestEl.getAttribute('data-testid') + '"]';
                                                            }} else {{
                                                                let parts = [];
                                                                let curr = bestEl;
                                                                while (curr && curr.nodeType === 1) {{
                                                                    let sibling = curr, count = 1;
                                                                    while (sibling = sibling.previousElementSibling) {{ 
                                                                        if (sibling.nodeType === 1 && sibling.nodeName === curr.nodeName) count++; 
                                                                    }}
                                                                    parts.unshift(curr.nodeName.toLowerCase() + '[' + count + ']'); 
                                                                    curr = curr.parentNode;
                                                                }}
                                                                if(parts.length > 0) path = '/' + parts.join('/');
                                                            }}
                                                        }}
                                                        console.log("WEBTiqu_DATA|" + path + "|" + htmlToSend);
                                                    }} catch(err) {{
                                                        console.log("WEBTiqu_DATA|ERROR|" + err.message);
                                                    }}
                                                }}
                                            }}
                                        }}, true);
                                    }});
                                }} else {{
                                    let hlBox = document.getElementById('webtiqu-ghost-highlighter');
                                    if(hlBox) hlBox.style.display = window.__webtiqu_picking ? 'block' : 'none';
                                }}
                                """
                                for ctx in browser.contexts:
                                    for pg in ctx.pages:
                                        try: pg.evaluate(js_code)
                                        except: pass
                                        
                            elif act == "FREEZE_PAGE":
                                js_freeze = "if(!document.getElementById('f')){{let s=document.createElement('style');s.id='f';s.innerHTML='* {{animation-play-state:paused!important}}';document.head.appendChild(s)}}" if cmd[1] else "document.getElementById('f')?.remove()"
                                for ctx in browser.contexts:
                                    for pg in ctx.pages:
                                        try: pg.evaluate(js_freeze)
                                        except: pass
                                        
                            elif act == "SET_PENETRATE":
                                is_pen = "true" if cmd[1] else "false"
                                for ctx in browser.contexts:
                                    for pg in ctx.pages:
                                        try: pg.evaluate(f"window.__webtiqu_penetrate = {is_pen};")
                                        except: pass
                                        
                            elif act in ["CRAWL_UP", "CRAWL_NODE"]:
                                try:
                                    html = self.page.evaluate(cmd[1])
                                    self.parent_crawled.emit(html or "未找到节点")
                                except Exception:
                                    self.status_updated.emit("抓取层级节点失败 (点击查看)", "red")
                                    self.error_logged.emit(traceback.format_exc())
                        except queue.Empty:
                            try:
                                if self.page and not self.page.is_closed():
                                    self.page.wait_for_timeout(50)
                                else:
                                    time.sleep(0.05)
                            except:
                                time.sleep(0.05)
                except Exception as e: 
                    self.status_updated.emit(f"❌ 通讯异常 (点击查看日志)", "red")
                    self.error_logged.emit(traceback.format_exc())
        except Exception as e: 
            self.status_updated.emit(f"Playwright 崩溃 (点击查看日志)", "red")
            self.error_logged.emit(traceback.format_exc())

    def stop(self):
        self.running = False
        self.wait()

# =================================================================
# 主控制台 GUI
# =================================================================
class WebTiquConsole(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("webqu 控制塔 (五车间流水线版)")
        self.resize(950, 850)
        self.setWindowFlag(Qt.WindowType.WindowStaysOnTopHint, False)
        self._pages_updated = False
        self.db = TaskDBManager()
        self.payload = self.db.load_payload(self.db.get_last_active_site())
        if not self.payload: self.payload = TaskPayload("default", "", "", "", [], PageMaterial(), ExportMeta())
        self.preview_dialog = None
        self.last_error_log = "" 
        self._locked_task_id = None 
        
        self.init_ui(); self.refresh_lists()
        self.launch_chrome()
        QTimer.singleShot(1500, self.start_worker)

    def start_worker(self):
        self.update_status("正在连接浏览器后台...", "orange")
        if hasattr(self, 'worker') and self.worker.isRunning():
            self.worker.stop()
            
        self.worker = PlaywrightWorker()
        self.worker.status_updated.connect(self.update_status)
        self.worker.element_captured.connect(self.on_captured)
        self.worker.parent_crawled.connect(self.on_parent_crawled)
        self.worker.test_result.connect(self.on_test_result)
        self.worker.page_connected.connect(self.update_page_info)
        self.worker.pages_listed.connect(self.on_pages_listed) 
        self.worker.error_logged.connect(self.log_error) 
        self.worker.start()

    def log_error(self, err_str):
        self.last_error_log = err_str

    def show_error_log(self):
        if self.last_error_log:
            dlg = QDialog(self)
            dlg.setWindowTitle("后台错误日志详单")
            dlg.resize(700, 450)
            lay = QVBoxLayout(dlg)
            text = QTextEdit(self.last_error_log)
            text.setReadOnly(True)
            text.setStyleSheet("font-family: Consolas; background: #f5f5f5; color: #d32f2f; font-size: 13px;")
            lay.addWidget(text)
            btn_copy = QPushButton("📋 复制日志")
            btn_copy.clicked.connect(lambda: QApplication.clipboard().setText(text.toPlainText()))
            lay.addWidget(btn_copy)
            dlg.exec()
        else:
            QMessageBox.information(self, "日志", "后台运行正常，当前没有任何异常错误日志。")

    def update_status(self, text, color):
        self.status_btn.setText(text)
        self.status_btn.setStyleSheet(f"color: {color}; font-weight: bold; border: none; text-align: left; padding: 0px;")

    def update_page_info(self, info_str):
        # page_info_btn 已移除，改为在状态栏展示绑定信息
        self.update_status(f"🔗 已绑定: {info_str}", "#1565c0")

    def copy_page_info(self):
        text = self.status_btn.text().replace("🔗 已绑定: ", "")
        if text and text != "流水线准备就绪...":
            QApplication.clipboard().setText(text)
            self.update_status("✅ 页面信息已复制到剪贴板", "green")

    def on_test_result(self, success, msg):
        if hasattr(self, '_active_test_callback') and self._active_test_callback:
            self._active_test_callback(success, msg)
            self.update_status(f"动体验收: {'通过' if success else '失败'}", "green" if success else "red")
        else:
            if '"silent": true' in msg or '"silent":true' in msg or "'silent': true" in msg: return
            if success:
                self.update_status("✅ 动体验收通过", "green")
                QMessageBox.information(self, "📊 动体验收报告", f"🟢 目标控件已命中！\n\n结果明细：\n{msg}")
            else:
                self.update_status("❌ 动体验收失败", "red")
                QMessageBox.warning(self, "⚠️ 动体验收失败", f"🔴 未命中或出错：\n\n{msg}")

    def init_ui(self):
        container = QWidget(); self.setCentralWidget(container)
        main_layout = QVBoxLayout(container)

        top_lay = QHBoxLayout()
        self.btn_chrome = QPushButton("🚀 启动 Chrome"); self.btn_chrome.clicked.connect(self.launch_chrome)
        self.btn_conn = QPushButton("🔄 重连浏览器"); self.btn_conn.clicked.connect(self.start_worker)
        self.btn_history = QPushButton("🗄️ API 历史"); self.btn_history.clicked.connect(self.open_history)
        self.btn_api = QPushButton("⚙️ API 配置"); self.btn_api.clicked.connect(self.open_api_settings)
        self.chk_main_topmost = QCheckBox("📌 控制塔始终置顶")
        self.chk_main_topmost.setChecked(False)
        def toggle_main_topmost(state):
            if state: self.setWindowFlag(Qt.WindowType.WindowStaysOnTopHint, True)
            else: self.setWindowFlag(Qt.WindowType.WindowStaysOnTopHint, False)
            self.show()
        self.chk_main_topmost.stateChanged.connect(toggle_main_topmost)
        top_lay.addWidget(self.btn_chrome); top_lay.addWidget(self.btn_conn)
        top_lay.addWidget(self.btn_history); top_lay.addWidget(self.btn_api)
        top_lay.addWidget(self.chk_main_topmost)
        main_layout.addLayout(top_lay)

        header_lay = QHBoxLayout()
        self.title_label = QLabel(f"项目: {self.payload.site_key}")
        self.title_label.setStyleSheet("font-weight: bold; font-size: 14px;")
        self.btn_switch_proj = QPushButton("📁 切换项目"); self.btn_switch_proj.clicked.connect(self.switch_project)
        self.btn_clear = QPushButton("🔥 清空当前项目"); self.btn_clear.clicked.connect(self.clear_tasks); self.btn_clear.setStyleSheet("color: red;")
        header_lay.addWidget(self.title_label); header_lay.addWidget(self.btn_switch_proj); header_lay.addStretch(); header_lay.addWidget(self.btn_clear)
        main_layout.addLayout(header_lay)

        self.tabs = QTabWidget(); main_layout.addWidget(self.tabs)
        
        self.tab_single = QWidget(); self.init_collect_tab(self.tab_single, "pending"); self.tabs.addTab(self.tab_single, "📥 单个采集")
        self.tab_verify = QWidget(); self.init_verify_tab(); self.tabs.addTab(self.tab_verify, "🔬 控件验收")
        self.tab_result = QWidget(); self.init_result_tab(); self.tabs.addTab(self.tab_result, "🏆 采集结果 (资产库)")
        self.tab_batch = QWidget(); self.init_collect_tab(self.tab_batch, "pending_batch"); self.tabs.addTab(self.tab_batch, "📦 批量采集")

        # 核心修改：Tab 切换时，如果是采集或验收页，强制触发带进度条的自动刷新
        self.tabs.currentChanged.connect(self.handle_tab_change)

        pick_lay = QHBoxLayout()
        self.btn_pick = QPushButton("⚪ 拾取开关：关"); self.btn_pick.setCheckable(True); self.btn_pick.toggled.connect(self.toggle_picker)
        self.btn_pause = QPushButton("⏸ 冻结网页"); self.btn_pause.setCheckable(True); self.btn_pause.toggled.connect(self.toggle_freeze)
        
        # 核心恢复：找回遗失的穿透模式多选框
        self.chk_penetrate = QCheckBox("🪟 深度穿透模式 (Z轴全抓)")
        self.chk_penetrate.setToolTip("勾选后，拾取将无视遮罩，垂直抓取鼠标点位下方所有层级的元素")
        self.chk_penetrate.stateChanged.connect(self.toggle_penetrate)
        
        pick_lay.addWidget(self.btn_pick)
        pick_lay.addWidget(self.btn_pause)
        pick_lay.addWidget(self.chk_penetrate)
        main_layout.addLayout(pick_lay)
        
        status_bar_lay = QHBoxLayout()
        
        self.status_btn = QPushButton("流水线准备就绪...")
        self.status_btn.setStyleSheet("border: none; text-align: left; padding: 0px;")
        self.status_btn.setFlat(True)
        self.status_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.status_btn.setToolTip("点击查看后台日志")
        self.status_btn.clicked.connect(self.show_error_log)
        
        # 彻底干掉那个丑陋可笑的 page_info_btn
        self.btn_refresh_pages = QPushButton("🔄 扫描浏览器网页")
        self.btn_refresh_pages.clicked.connect(self.request_page_list)
        
        self.combo_pages = QComboBox()
        self.combo_pages.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.combo_pages.setMinimumWidth(250)
        self.combo_pages.addItem("— 网页列表空，请点击扫描 —")
        
        self.btn_bind_action = QPushButton("🔗 强制绑定并置前")
        self.btn_bind_action.setStyleSheet("background-color: #bbdefb; font-weight: bold;")
        self.btn_bind_action.clicked.connect(
            lambda: self.worker.cmd_queue.put(("BIND_PAGE", self.combo_pages.currentData()))
            if hasattr(self, "worker") and self.worker and self.worker.isRunning() and self.combo_pages.currentData() is not None
            else None
        )
        
        status_bar_lay.addWidget(self.status_btn)
        status_bar_lay.addStretch()
        # 核心修改 1：将“强制绑定”按钮放到“扫描浏览器网页”前面
        status_bar_lay.addWidget(self.btn_bind_action)
        status_bar_lay.addWidget(self.btn_refresh_pages)
        status_bar_lay.addWidget(self.combo_pages, stretch=1)
        main_layout.addLayout(status_bar_lay)

    def init_collect_tab(self, parent, status_filter):
        lay = QVBoxLayout(parent)
        tool_lay = QHBoxLayout()
        
        if status_filter == "pending_batch":
            btn_import = QPushButton("📋 导入 JSON (追加)")
            btn_import.setStyleSheet("background-color: #ffe0b2; font-weight: bold;")
            btn_import.clicked.connect(self.import_json)
            tool_lay.addWidget(btn_import)
            
        btn_add = QPushButton("➕ 手动新增"); btn_add.clicked.connect(self.add_manual_task)
        btn_del = QPushButton("🗑️ 删选中"); btn_del.clicked.connect(self.batch_delete_tasks)
        
        table = QTableWidget(0, 6)
        btn_deselect = QPushButton("⨂ 取消高亮行 (进入新增模式)")
        btn_deselect.clicked.connect(lambda: table.clearSelection())
        
        tool_lay.addWidget(btn_add); tool_lay.addWidget(btn_del); tool_lay.addWidget(btn_deselect)
        lay.addLayout(tool_lay)

        table.setHorizontalHeaderLabels(["☑", "态", "节点信息", "查", "改", "删"])
        table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
        table.setColumnWidth(0, 30); table.setColumnWidth(1, 30); table.setColumnWidth(2, 450)
        table.setColumnWidth(3, 40); table.setColumnWidth(4, 40); table.setColumnWidth(5, 40)
        table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        table.verticalHeader().setVisible(False)
        table.itemChanged.connect(lambda item: self.on_table_item_changed(item, table))
        lay.addWidget(table)
        
        btn_go = QPushButton("🔍 采集完成 -> 送往验收")
        btn_go.setStyleSheet("background-color: #bbdefb; font-weight: bold; padding: 10px;")
        btn_go.clicked.connect(lambda: self.move_tasks_status(status_filter, "verifying"))
        lay.addWidget(btn_go)
        
        setattr(self, f"table_{status_filter}", table)

    def init_verify_tab(self):
        lay = QVBoxLayout(self.tab_verify)
        
        self.table_verify = QTableWidget(0, 7)
        self.table_verify.setHorizontalHeaderLabels(["☑", "态", "节点信息", "改", "🧪 2. 透明验收", "↩️ 打回采集", "❌ 丢弃废案"])
        self.table_verify.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
        self.table_verify.setColumnWidth(0, 30)
        self.table_verify.setColumnWidth(1, 30)
        self.table_verify.setColumnWidth(2, 350)
        self.table_verify.setColumnWidth(3, 40)
        self.table_verify.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table_verify.verticalHeader().setVisible(False)
        self.table_verify.itemChanged.connect(lambda item: self.on_table_item_changed(item, self.table_verify))
        lay.addWidget(self.table_verify)

        # AI 按钮移至表格下方
        ai_lay = QHBoxLayout()
        btn_ai = QPushButton("🤖 1. 呼叫 DeepSeek 提炼勾选控件")
        btn_ai.setStyleSheet("background-color: #e1bee7; font-weight: bold; padding: 10px; font-size: 14px;")
        btn_ai.clicked.connect(self.call_verify_ai)
        ai_lay.addWidget(btn_ai)
        lay.addLayout(ai_lay)

    def handle_tab_change(self, idx):
        self.refresh_lists()
        # 只要进入“单个采集”(0) 或“控件验收”(1)，就强制召唤扫描进度条，确保页面绑定不瞎
        if idx in [0, 1]:
            # 只有在浏览器连接活跃的情况下才扫描
            if hasattr(self, 'worker') and self.worker and self.worker.isRunning():
                self.request_page_list()

    def init_result_tab(self):
        lay = QVBoxLayout(self.tab_result)
        lbl = QLabel("📌 这里是已强绑定并封存的【最终资产大盘】。按时间倒序排列。")
        lbl.setStyleSheet("color: #2e7d32; font-weight: bold; font-size: 13px;")
        lay.addWidget(lbl)
        
        self.table_result = QTableWidget(0, 4)
        self.table_result.setHorizontalHeaderLabels(["生成时间", "控件名(双击)", "钥匙 (双击/按钮)", "操作(脚本/重验/删除)"])
        self.table_result.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
        self.table_result.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        self.table_result.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        self.table_result.horizontalHeader().setSectionResizeMode(2, QHeaderView.ResizeMode.Stretch)
        self.table_result.horizontalHeader().setSectionResizeMode(3, QHeaderView.ResizeMode.ResizeToContents)
        self.table_result.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table_result.verticalHeader().setVisible(False)
        lay.addWidget(self.table_result)
        
        btn_copy_all = QPushButton("📋 将全盘资产导出为 JSON 供大模型直接对接使用")
        btn_copy_all.setStyleSheet("background-color: #ffd54f; font-weight: bold; padding: 10px; font-size: 14px;")
        btn_copy_all.clicked.connect(lambda: QApplication.clipboard().setText(json.dumps(self.db.get_final_assets(), ensure_ascii=False, indent=2)))
        lay.addWidget(btn_copy_all)

    def switch_project(self):
        name, ok = QInputDialog.getText(self, "切换/新建项目", "输入你想切换或新建的项目名称:", text=self.payload.site_key)
        if ok and name.strip():
            new_site = name.strip()
            loaded = self.db.load_payload(new_site)
            if loaded: self.payload = loaded
            else: self.payload = TaskPayload(site_key=new_site, host="", page_url="", page_type="", tasks=[], page_material=PageMaterial(), export_meta=ExportMeta())
            self.db.save_payload(self.payload); self.refresh_lists()
            self.update_status(f"📁 已切换到项目: {new_site}", "blue")

    def refresh_lists(self):
        tables = [
            getattr(self, "table_pending", None), 
            self.table_verify, 
            getattr(self, "table_result", None), 
            getattr(self, "table_pending_batch", None)
        ]
        
        for t in tables:
            if t: t.blockSignals(True); t.setRowCount(0)
            
        c_pending = c_verifying = c_batch = 0
        
        for t in self.payload.tasks:
            rp = t.raw_path or ""
            fs = t.final_selector or ""
            path_str = rp[:60] + "..." if len(rp) > 60 else (rp or "无")
            sel_str = fs[:60] + "..." if len(fs) > 60 else (fs or "无")
            info = f"【{t.name}】 ({getattr(t, 'collect_method', '未知')}) | 类型:{t.type} | 角色:{t.role} | 验法:{t.verify_mode}\n📍路径: {path_str}\n🎯选择器: {sel_str}"
            if t.hint:
                info += f"\n📝备注: {t.hint}"
                
            if t.status == "pending":
                c_pending += 1
                if getattr(self, "table_pending", None): self._add_row(self.table_pending, t, info)
            elif t.status == "verifying":
                c_verifying += 1
                self._add_row_verify(t, info)
            elif t.status == "pending_batch":
                c_batch += 1
                if getattr(self, "table_pending_batch", None): self._add_row(self.table_pending_batch, t, info)

        final_assets = self.db.get_final_assets()
        c_passed = len(final_assets)
        if getattr(self, "table_result", None):
            
            def on_res_double_click(row, col):
                if col == 1:
                    QApplication.clipboard().setText(final_assets[row].get("task_name", ""))
                    self.update_status("✅ 已双击复制控件名称！", "green")
                elif col == 2:
                    QApplication.clipboard().setText(final_assets[row].get("selector", ""))
                    self.update_status("✅ 已双击复制钥匙！", "green")

            try: self.table_result.cellDoubleClicked.disconnect() 
            except: pass
            self.table_result.cellDoubleClicked.connect(on_res_double_click)

            for item in final_assets:
                r = self.table_result.rowCount()
                self.table_result.insertRow(r)
                
                def make_item(text):
                    it = QTableWidgetItem(text)
                    it.setFlags(Qt.ItemFlag.ItemIsSelectable | Qt.ItemFlag.ItemIsEnabled)
                    return it
                    
                # 0: 时间
                self.table_result.setItem(r, 0, make_item(item.get("created_at", "")))
                
                name_item = make_item(item.get("task_name", ""))
                name_item.setToolTip("双击可直接复制")
                self.table_result.setItem(r, 1, name_item)
                
                # 核心修改：移除字符截断并开启自动换行，让长钥匙完全暴露
                sel_widget = QWidget(); sel_lay = QHBoxLayout(sel_widget); sel_lay.setContentsMargins(4, 2, 4, 2)
                raw_sel = item.get("selector", "")
                sel_lbl = QLabel(raw_sel)
                sel_lbl.setWordWrap(True)
                sel_btn = QPushButton("📋")
                sel_btn.setFixedWidth(36)
                sel_btn.setStyleSheet("background-color: #e0f7fa; border-radius: 4px; padding: 2px;")
                sel_btn.clicked.connect(lambda chk, txt=raw_sel: [QApplication.clipboard().setText(txt), self.update_status("✅ 已复制钥匙", "green")])
                sel_lay.addWidget(sel_lbl, stretch=1); sel_lay.addWidget(sel_btn)
                self.table_result.setCellWidget(r, 2, sel_widget)

                # 核心修改：缩放脚本列，并加入删除功能
                op_widget = QWidget(); op_lay = QHBoxLayout(op_widget); op_lay.setContentsMargins(4, 2, 4, 2)
                
                raw_scr = item.get("script_content", "")
                btn_cpy_scr = QPushButton("📋 脚本")
                btn_cpy_scr.setStyleSheet("background-color: #f3e5f5; font-weight: bold;")
                btn_cpy_scr.clicked.connect(lambda chk, txt=raw_scr: [QApplication.clipboard().setText(txt), self.update_status("✅ 已复制专属脚本", "green")])
                
                btn_reverify = QPushButton("⬇️ 重验")
                btn_reverify.setStyleSheet("background-color: #fff9c4; font-weight: bold;")
                def make_reverify(ast):
                    return lambda: self.reverify_asset(ast)
                btn_reverify.clicked.connect(make_reverify(item))
                
                btn_del = QPushButton("❌ 删")
                btn_del.setStyleSheet("color: white; background-color: #e53935; font-weight: bold;")
                def make_del(a_id):
                    return lambda: self.delete_asset(a_id)
                btn_del.clicked.connect(make_del(item.get("id")))

                op_lay.addWidget(btn_cpy_scr)
                op_lay.addWidget(btn_reverify)
                op_lay.addWidget(btn_del)
                self.table_result.setCellWidget(r, 3, op_widget)

        for t in tables:
            if t: t.resizeRowsToContents(); t.blockSignals(False)
            
        # 动态更新顶部 Tab 标题，带上数字角标
        self.tabs.setTabText(0, f"📥 单个采集 ({c_pending})")
        self.tabs.setTabText(1, f"🔬 控件验收 ({c_verifying})")
        self.tabs.setTabText(2, f"🏆 采集结果 ({c_passed})")
        self.tabs.setTabText(3, f"📦 批量采集 ({c_batch})")

    def reverify_asset(self, asset):
        new_task = Task(
            id=f"rev_{time.time()}",
            name=asset.get("task_name", "重验控件"),
            hint="自资产库打回重验",
            raw_path=asset.get("selector", ""),
            final_selector=asset.get("selector", ""),
            status="verifying",
            type="其他",
            role=asset.get("profile_key", "").split('.')[-1] if "." in asset.get("profile_key", "") else "其他",
            verify_mode="exists",
            collect_method="重验",
            checked=True
        )
        self.payload.tasks.append(new_task)
        self.db.save_payload(self.payload)
        self.tabs.setCurrentIndex(1) # 直接跳转到验收页
        self.update_status(f"✅ 资产 [{new_task.name}] 已打回验收车间！", "green")
        QMessageBox.information(self, "重验准备就绪", f"该资产已转换回验证任务并放入【控件验收】车间！\n请点击“🧪 透明验收”测试旧钥匙是否依然有效。")

    def delete_asset(self, asset_id):
        if QMessageBox.question(self, "确认删除", "确定要永久删除这个资产吗？\n删除后不可恢复！") == QMessageBox.StandardButton.Yes:
            if self.db.delete_final_asset(asset_id):
                self.update_status("✅ 资产已彻底删除", "green")
                self.refresh_lists()
            else:
                QMessageBox.critical(self, "失败", "删除失败。")

    def _add_row(self, table, t, info):
        r = table.rowCount(); table.insertRow(r)
        chk = QTableWidgetItem(); chk.setFlags(Qt.ItemFlag.ItemIsUserCheckable | Qt.ItemFlag.ItemIsEnabled)
        chk.setCheckState(Qt.CheckState.Checked if t.checked else Qt.CheckState.Unchecked)
        table.setItem(r, 0, chk)
        
        st_item = QTableWidgetItem("🟢" if t.raw_path else "⚪")
        st_item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
        table.setItem(r, 1, st_item)
        
        table.setItem(r, 2, QTableWidgetItem(info))
        table.item(r, 2).setData(Qt.ItemDataRole.UserRole, t.id)
        
        btn_view = QPushButton("查"); btn_view.clicked.connect(lambda chk, tid=t.id: self.show_preview_by_id(tid)); table.setCellWidget(r, 3, btn_view)
        btn_edit = QPushButton("改"); btn_edit.clicked.connect(lambda chk, tid=t.id: self.edit_task_by_id(tid)); table.setCellWidget(r, 4, btn_edit)
        btn_del = QPushButton("删"); btn_del.setStyleSheet("color: red;"); btn_del.clicked.connect(lambda chk, tid=t.id: self.delete_task_by_id(tid)); table.setCellWidget(r, 5, btn_del)

    def _add_row_verify(self, t, info):
        r = self.table_verify.rowCount(); self.table_verify.insertRow(r)
        
        chk = QTableWidgetItem(); chk.setFlags(Qt.ItemFlag.ItemIsUserCheckable | Qt.ItemFlag.ItemIsEnabled)
        chk.setCheckState(Qt.CheckState.Checked if t.checked else Qt.CheckState.Unchecked)
        self.table_verify.setItem(r, 0, chk)
        
        st_item = QTableWidgetItem("🔍"); st_item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
        self.table_verify.setItem(r, 1, st_item)
        
        self.table_verify.setItem(r, 2, QTableWidgetItem(info))
        self.table_verify.item(r, 2).setData(Qt.ItemDataRole.UserRole, t.id)
        
        btn_edit = QPushButton("改"); btn_edit.clicked.connect(lambda chk, tid=t.id: self.edit_task_by_id(tid)); self.table_verify.setCellWidget(r, 3, btn_edit)
        btn_t = QPushButton("🧪"); btn_t.clicked.connect(lambda chk, tid=t.id: self.test_captured_node(tid)); self.table_verify.setCellWidget(r, 4, btn_t)
        
        def do_reject():
            self.update_single_status(t.id, "pending")
            self.tabs.setCurrentIndex(0) # 打回后直接跳回单个采集
            
        def do_drop():
            ans = QMessageBox.question(self, "丢弃废案", f"确定要永久删除控件 [{t.name}] 吗？", QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No)
            if ans == QMessageBox.StandardButton.Yes:
                self.delete_task_by_id(t.id)

        btn_back = QPushButton("↩️ 打回"); btn_back.clicked.connect(lambda chk: do_reject()); self.table_verify.setCellWidget(r, 5, btn_back)
        btn_drop = QPushButton("❌ 丢弃"); btn_drop.setStyleSheet("color: red;"); btn_drop.clicked.connect(lambda chk: do_drop()); self.table_verify.setCellWidget(r, 6, btn_drop)

    def on_table_item_changed(self, item, table):
        if item.column() == 0:
            task_id = table.item(item.row(), 2).data(Qt.ItemDataRole.UserRole)
            for t in self.payload.tasks:
                if t.id == task_id:
                    t.checked = (item.checkState() == Qt.CheckState.Checked)
                    self.db.save_payload(self.payload)
                    break

    def update_single_status(self, tid, stat):
        for t in self.payload.tasks:
            if t.id == tid: t.status = stat
        self.db.save_payload(self.payload); self.refresh_lists()

    def move_tasks_status(self, from_status, to_status):
        for t in self.payload.tasks:
            if t.status == from_status and t.checked: t.status = to_status
        self.db.save_payload(self.payload); self.refresh_lists()
        self.tabs.setCurrentIndex(1)

    def call_verify_ai(self):
        checked_ids = []
        for i in range(self.table_verify.rowCount()):
            if self.table_verify.item(i, 0).checkState() == Qt.CheckState.Checked:
                checked_ids.append(self.table_verify.item(i, 2).data(Qt.ItemDataRole.UserRole))

        if not checked_ids: return QMessageBox.warning(self, "未勾选", "请先在下方列表中勾选 ☑ 要提炼的控件！")

        tasks_to_process = [t for t in self.payload.tasks if t.id in checked_ids]

        payload_list = []
        for task in tasks_to_process:
            # 严格贯彻新协议：加入 source_name 和 task_id 区分任务
            payload_list.append({
                "task_id": task.id,
                "source_name": task.name,
                "role_name": task.role,
                "raw_evidence": {
                    "dom_snippets": [task.raw_html[:2500]],
                    "visible_text": [task.name] if task.name != "新控件" else [],
                    "aria_hints": [],
                    "placeholder_hints": [],
                    "candidate_selectors": [task.raw_path] if task.raw_path else []
                }
            })

        # 终极系统提示词，支持单体和批量数组自适应，强制回传锚点
        default_prompt = """你现在是控件钥匙生成器。

你的任务：
根据我提供的一个或多个任务中的 task_id、source_name、role_name 和 raw_evidence，
为每个任务返回一个可供本地 GUI 验收的控件候选。

要求：
1. 只返回 JSON，不要解释，不要 markdown。
2. 如果输入是数组，你必须返回等长数组；不要丢任务，不要合并任务。
3. 每个结果必须原样回传 task_id、source_name 和 role_name。
4. selector_type 只能是 css 或 xpath。
5. normalized_selector 给主选择器。
6. fallback_selectors 给备选选择器数组，没有就返回空数组。
7. confidence 用 0 到 1 的小数。
8. evidence 用一句简短理由。
9. 不要复述 raw_evidence，不要输出多余字段。
10. 如果证据较粗糙，也要尽量给出最可能的候选，不要因为输入不完美而拒绝。

如果输入是单个对象，返回单个对象：
{
  "task_id": "<原样回传>",
  "source_name": "<原样回传>",
  "role_name": "<原样回传>",
  "selector_type": "<css|xpath>",
  "normalized_selector": "<主选择器>",
  "fallback_selectors": [],
  "confidence": 0.0,
  "evidence": "<简短理由>"
}

如果输入是数组，返回数组：
[
  {
    "task_id": "<原样回传>",
    "source_name": "<原样回传>",
    "role_name": "<原样回传>",
    "selector_type": "<css|xpath>",
    "normalized_selector": "<主选择器>",
    "fallback_selectors": [],
    "confidence": 0.0,
    "evidence": "<简短理由>"
  }
]"""

        settings_store = QSettings("WebTiqu", "Console")
        saved_prompt = settings_store.value("verify_system_prompt", default_prompt)

        payload_str = json.dumps(payload_list, indent=2, ensure_ascii=False)

        dlg = QDialog(self)
        dlg.setWindowTitle(f"📡 提炼请求透明控制台 ({len(tasks_to_process)} 个控件)")
        dlg.resize(850, 700)
        lay = QVBoxLayout(dlg)

        splitter = QSplitter(Qt.Orientation.Vertical)

        prompt_widget = QWidget()
        prompt_lay = QVBoxLayout(prompt_widget)
        prompt_lay.setContentsMargins(0, 0, 0, 0)
        prompt_lay.addWidget(QLabel("<b>⚙️ DeepSeek 提炼提示词 (可随时修改，发送后自动保存为默认值)：</b>"))
        edit_prompt = QTextEdit()
        edit_prompt.setPlainText(saved_prompt)
        edit_prompt.setStyleSheet("font-family: Consolas; background: #fffde7; font-size: 13px;")
        prompt_lay.addWidget(edit_prompt)

        payload_widget = QWidget()
        payload_lay = QVBoxLayout(payload_widget)
        payload_lay.setContentsMargins(0, 0, 0, 0)
        payload_lay.addWidget(QLabel("<b>👇 发往 DeepSeek 的 JSON 生肉矩阵 (与上方提示词拼接发送)：</b>"))
        edit_payload = QTextEdit()
        edit_payload.setPlainText(payload_str)
        edit_payload.setStyleSheet("font-family: Consolas; background: #f5f5f5; font-size: 13px;")
        payload_lay.addWidget(edit_payload)

        splitter.addWidget(prompt_widget)
        splitter.addWidget(payload_widget)
        splitter.setSizes([300, 400])
        lay.addWidget(splitter)

        btn_lay = QHBoxLayout()
        btn_copy = QPushButton("📋 一键复制完整请求 (提示词 + 载荷)")
        btn_copy.clicked.connect(lambda: QApplication.clipboard().setText(f"【System Prompt】:\n{edit_prompt.toPlainText()}\n\n【User Payload】:\n{edit_payload.toPlainText()}"))

        btn_send = QPushButton("🚀 确认无误，发送提炼请求")
        btn_send.setStyleSheet("background-color: #bbdefb; font-weight: bold; padding: 10px;")
        btn_send.clicked.connect(dlg.accept)

        btn_lay.addWidget(btn_copy)
        btn_lay.addWidget(btn_send)
        lay.addLayout(btn_lay)

        if dlg.exec() != QDialog.DialogCode.Accepted:
            return

        final_prompt = edit_prompt.toPlainText().strip()
        settings_store.setValue("verify_system_prompt", final_prompt)

        settings = self.db.load_api_settings()
        if not settings.get("api_key"): return QMessageBox.warning(self, "无 API Key", "请先配置 API！")

        self.update_status(f"🤖 正在呼叫 DeepSeek 提炼 {len(tasks_to_process)} 个控件...", "purple")

        req_title = f"批量提炼 {len(tasks_to_process)} 个控件"
        self.api_thread_verify = ApiWorker(settings['api_key'], settings['base_url'], settings['model_name'], final_prompt, payload_str)
        self.api_thread_verify.finished.connect(lambda s, m, c: self.on_verify_ai_final(s, m, c, "BATCH_PROCESS", req_title, payload_str))
        self.api_thread_verify.start()

    def on_verify_ai_final(self, success, msg, content, task_id, req_title, req_payload):
        self.db.save_api_history(req_title, req_payload, content)
        
        def show_dialog(title, text_content, is_error=False):
            dlg = QDialog(self)
            dlg.setWindowTitle(title)
            dlg.resize(750, 500)
            lay = QVBoxLayout(dlg)
            if is_error:
                lbl = QLabel("<b>⚠️ 出现异常或解析失败，请查看底层日志：</b>")
                lbl.setStyleSheet("color: red; font-size: 14px;")
                lay.addWidget(lbl)
            edit = QTextEdit()
            edit.setPlainText(text_content)
            edit.setStyleSheet("font-family: Consolas; background: #f5f5f5; font-size: 13px; padding: 5px;")
            lay.addWidget(edit)
            btn_copy = QPushButton("📋 一键复制全部内容")
            btn_copy.setStyleSheet("background-color: #e3f2fd; font-weight: bold; padding: 10px;")
            btn_copy.clicked.connect(lambda: QApplication.clipboard().setText(edit.toPlainText()))
            lay.addWidget(btn_copy)
            dlg.exec()

        if success:
            try:
                import re
                clean_content = re.sub(r'^\s*\x60{3}[A-Za-z0-9_-]*\s*\n?', '', content.strip(), flags=re.MULTILINE)
                clean_content = re.sub(r'\n?\s*\x60{3}\s*$', '', clean_content, flags=re.MULTILINE).strip()

                ai_results = json.loads(clean_content)
                if isinstance(ai_results, dict): ai_results = [ai_results]
                    
                updated_count = 0
                match_log = []
                
                for ai_res in ai_results:
                    target_id = str(ai_res.get("task_id", ""))
                    target_source = str(ai_res.get("source_name", ""))
                    
                    found = False
                    if not target_id and task_id != "BATCH_PROCESS":
                        target_id = str(task_id)
                        
                    for t in self.payload.tasks:
                        if (target_id and (target_id == str(t.id) or target_id == t.name)) or \
                           (target_source and (target_source == t.name or target_source == str(t.id))) or \
                           (not target_id and not target_source and task_id != "BATCH_PROCESS" and str(t.id) == str(task_id)):
                            t.final_selector = ai_res.get("normalized_selector", "")
                            t.note = json.dumps(ai_res, ensure_ascii=False)
                            updated_count += 1
                            match_log.append(f"✅ 已成功映射到本地控件: {t.name}")
                            found = True
                            break
                            
                    if not found:
                         match_log.append(f"❌ 未能映射到任何控件: task_id=[{target_id}] source_name=[{target_source}]")
                            
                self.db.save_payload(self.payload)
                self.refresh_lists()
                
                self.update_status(f"✅ 提炼成功！已装填 {updated_count} 个控件", "green")
                
                report = f"批量提炼结果装填报告：\n" + "\n".join(match_log) + f"\n\n==========================\n原始清洗后 JSON：\n{clean_content}"
                show_dialog(f"提炼完成 - 装填了 {updated_count} 个", report)
                
            except Exception as e:
                self.update_status("❌ JSON 解析失败", "red")
                err_msg = f"大模型未返回标准 JSON:\n异常信息: {str(e)}\n\n原文：\n{content}"
                show_dialog("数据解析异常", err_msg, is_error=True)
        else:
            self.update_status("❌ API 请求网络异常", "red")
            show_dialog("AI 请求失败", msg, is_error=True)

    def on_ai_final(self, success, msg, content, req_title, req_payload):
        # 补全：正式将加工结果落库保存
        self.db.save_api_history(req_title, req_payload, content)
        
        if success:
            QApplication.clipboard().setText(content)
            self.update_status("✅ AI 终极加工成功！", "green")
            QMessageBox.information(self, "AI 生成完毕", "结果已存入剪贴板！\n可点击上方【历史记录】随时查看。")
        else: 
            self.update_status("❌ AI 请求失败", "red")
            QMessageBox.critical(self, "AI 失败", msg)

    def launch_chrome(self): 
        paths = [
            r"C:\Program Files\Google\Chrome\Application\chrome.exe",
            r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
            os.path.expanduser(r"~\AppData\Local\Google\Chrome\Application\chrome.exe")
        ]
        chrome_path = next((p for p in paths if os.path.exists(p)), None)
        if not chrome_path:
            QMessageBox.warning(self, "找不到 Chrome", "系统未在默认路径找到 Chrome，请手动在终端启动，命令：\nchrome.exe --remote-debugging-port=9222")
            return
        user_data_dir = r"C:\selenum\AutomationProfile"
        try:
            flags = [
                chrome_path, 
                "--remote-debugging-port=9222", 
                f"--user-data-dir={user_data_dir}",
                "--restore-last-session",
                "--hide-crash-restore-bubble",
                "--disable-infobars",
                "--no-first-run",
                "--no-default-browser-check"
            ]
            subprocess.Popen(flags)
            self.update_status("🚀 Chrome 已唤醒！正在静默接管页面...", "green")
        except Exception as e:
            self.log_error(traceback.format_exc())
            QMessageBox.critical(self, "启动失败", f"无法启动 Chrome:\n{str(e)}")

    def toggle_picker(self, v): 
        text = "🔴 拾取已开启 (去浏览器点击)" if v else "⚪ 拾取开关：关"
        style = "background-color: #ffcdd2; border: 2px solid red;" if v else "background-color: #f5f5f5;"
        self.btn_pick.setText(text)
        self.btn_pick.setStyleSheet(f"padding: 15px; font-weight: bold; {style}")
        self.worker.cmd_queue.put(("TOGGLE_PICK", v))

    def toggle_freeze(self, v): 
        text = "▶ 解除冻结" if v else "⏸ 冻结网页"
        style = "background-color: #ffcc80;" if v else "background-color: #e0f7fa;"
        self.btn_pause.setText(text)
        self.btn_pause.setStyleSheet(f"padding: 15px; font-weight: bold; {style}")
        self.worker.cmd_queue.put(("FREEZE_PAGE", v))
    
    # 核心恢复：新增穿透模式状态分发方法
    def toggle_penetrate(self, state):
        is_pen = bool(state)
        self.worker.cmd_queue.put(("SET_PENETRATE", is_pen))
    
    def request_page_list(self):
        if hasattr(self, 'worker') and self.worker.isRunning():
            self._pages_updated = False
            self.worker.cmd_queue.put(("LIST_PAGES", None))
        else:
            self.start_worker()
            QMessageBox.information(self, "重连中", "后台端口已断开，现已自动发起重连，请一秒后重试切换！")

    def process_cmd_result(self, cmd, data):
        if cmd == "PAGES_LIST":
            self.available_pages = data
            self._pages_updated = True  # 【核心修复】：激活状态锁，通知所有子窗体数据已到达
            self.combo_pages.clear()
            if self.available_pages:
                for i, pg in enumerate(self.available_pages):
                    try:
                        if isinstance(pg, dict):
                            title = pg.get('title', '未知网页')
                            url = pg.get('url', '')
                        else:
                            title = pg.title() if callable(getattr(pg, 'title', None)) else getattr(pg, 'title', '未知网页')
                            url = getattr(pg, 'url', '')
                        self.combo_pages.addItem(f"[{i}] {str(title)[:40]}... - {str(url)[:40]}", i)
                    except: pass
                self.update_status(f"✅ 已同步获取 {len(self.available_pages)} 个页面", "green")
            else:
                self.combo_pages.addItem("⏳ 暂无可用网页标签页（请先打开目标网页）")

    def on_pages_listed(self, page_list):
        self.process_cmd_result("PAGES_LIST", page_list if page_list is not None else [])
        # 旧行为会弹出“绑定浏览器标签页”对话框，导致绑定流程重复。
        # 现在统一：只刷新主界面/子窗体下拉列表；接管动作由下拉选择或显式按钮触发。
        return

    def test_captured_node(self, tid):
        from PyQt6.QtWidgets import QGroupBox, QHeaderView, QTableWidget, QTableWidgetItem, QInputDialog, QAbstractItemView, QComboBox, QVBoxLayout, QHBoxLayout, QWidget, QPushButton, QLabel, QTextEdit, QDialog, QMessageBox, QApplication, QCheckBox, QLineEdit
        from PyQt6.QtGui import QBrush, QColor
        from PyQt6.QtCore import Qt, QTimer
        import json, time, html, re
        
        t = next((x for x in self.payload.tasks if x.id == tid), None)
        
        ai_json_str = t.note if t.note and (t.note.startswith('{') or t.note.startswith('[')) else "{}"
        fallback_sel = (t.final_selector or "").strip() or (t.raw_path or "").strip()
        if not fallback_sel: return QMessageBox.warning(self, "警告", "没有选择器可测试！")
        
        ai_data = {}
        try: 
            parsed = json.loads(ai_json_str)
            if isinstance(parsed, list) and len(parsed) > 0:
                ai_data = parsed[0]
            elif isinstance(parsed, dict):
                ai_data = parsed
        except: pass
        
        role_name_val = ai_data.get("role_name", t.name)

        state = {
            "sel": ai_data.get("normalized_selector", fallback_sel),
            "sel_type": ai_data.get("selector_type", ""),
            "ai_data": ai_data
        }
        
        VALIDATION_PROFILES = {
            "gpt.chat_page.composer_input": {
                "forbidden_selectors": ["textarea[name='prompt-textarea']", ".wcDTda_prosemirror-parent", "#prompt-textarea p", "#prompt-textarea p.placeholder"],
                "hard_checks": ["exists", "visible", "editable"],
                "soft_checks": ["clickable", "text_readable"]
            },
            "gpt.chat_page.send_button": {
                "forbidden_selectors": ["[data-testid='composer-footer-actions']", ".composer-footer", ".toolbar", "div[grid-area='footer']"],
                "hard_checks": ["exists", "visible", "clickable"],
                "soft_checks": ["text_readable", "editable"]
            }
        }
        
        test_snapshots = {}

        dlg = QDialog(self)
        dlg.setWindowTitle(f"🔬 控件专属透明验收室 - [{t.name}]")
        dlg.resize(1200, 850)
        lay = QVBoxLayout(dlg)
        
        top_bar = QHBoxLayout()
        chk_top = QCheckBox("📌 验收窗体始终置顶")
        chk_top.setChecked(False)
        def toggle_topmost(s):
            if s: dlg.setWindowFlag(Qt.WindowType.WindowStaysOnTopHint, True)
            else: dlg.setWindowFlag(Qt.WindowType.WindowStaysOnTopHint, False)
            dlg.show()
        chk_top.stateChanged.connect(toggle_topmost)
        top_bar.addWidget(chk_top)
        top_bar.addStretch()
        lay.addLayout(top_bar)
        
        raw_info = {"task_name": t.name, "raw_path": t.raw_path, "raw_html": t.raw_html[:1500] if t.raw_html else ""}
        
        table_modes = QTableWidget(5, 3)
        edit_js = QTextEdit()
        
        def get_js(check_mode):
            return f"""(async () => {{
    document.querySelectorAll('.webtiqu-highlight').forEach(e => {{
        e.style.outline = ''; e.style.backgroundColor = ''; e.classList.remove('webtiqu-highlight');
    }});

    let sel = {json.dumps(state['sel'])};
    let sel_type = '{state['sel_type']}';
    let check_mode = '{check_mode}';
    let els = [];

    try {{
        if (sel_type === 'xpath' || sel.startsWith('/') || sel.startsWith('(')) {{
            let nodes = document.evaluate(sel, document, null, XPathResult.ORDERED_NODE_SNAPSHOT_TYPE, null);
            for (let i = 0; i < nodes.snapshotLength; i++) els.push(nodes.snapshotItem(i));
        }} else {{
            els = Array.from(document.querySelectorAll(sel));
        }}
    }} catch(e) {{
        return {{ success: false, details: {{ check_mode: check_mode, error: '语法错误: ' + e.message }} }};
    }}

    if(els.length === 0) return {{ success: false, details: {{ check_mode: check_mode, error: "未在网页中找到匹配的节点" }} }};

    let el = els[0];
    let highlight_els = [el];
    let result = {{ check_mode: check_mode, found_count: els.length, node_name: el.tagName }};
    try {{ result.html_snapshot = el.outerHTML.substring(0, 1500); }} catch(e){{}}
    
    let passed = false;
    let rect = el.getBoundingClientRect();
    let style = window.getComputedStyle(el);
    let is_visible = (rect.width > 0 && rect.height > 0 && style.visibility !== 'hidden' && style.display !== 'none');

    if (check_mode === 'exists') {{
        passed = true; result.msg = is_visible ? "节点存在于 DOM 中" : "节点存在于 DOM 中 (但当前被隐藏或宽高等于0，无法显示绿框高亮)";
    }} else if (check_mode === 'visible') {{
        passed = is_visible; result.msg = is_visible ? "肉眼可见" : "处于隐藏状态或尺寸为0";
    }} else if (check_mode === 'clickable') {{
        passed = is_visible && !el.disabled && style.pointerEvents !== 'none';
        if (passed) {{
            try {{ el.scrollIntoView({{behavior: "smooth", block: "center"}}); el.focus(); el.click(); result.msg = "派发 click() 成功 (注: 当前点击的是原始命中外壳，未做穿透确认)"; }}
            catch(e) {{ result.msg = "派发点击失败: " + e.message; }}
        }} else result.msg = "不可点击 (被隐藏/禁用或拦截)";
    }} else if (check_mode === 'editable') {{
        let is_direct_editable = is_visible && !el.disabled && !el.readOnly && (el.tagName === 'INPUT' || el.tagName === 'TEXTAREA' || el.isContentEditable);
        
        async function verifyInput(targetEl) {{
            const CMD_REQ = '__WEBTiqu_REQ_TEXT__';
            const CMD_MODE = '__WEBTiqu_MODE_FLAG__';
            
            let requested_text = CMD_REQ;
            let input_mode = CMD_MODE;
            let test_text = "";
            let fallback_used = false;

            if (input_mode === 'inject_user_text') {{
                test_text = requested_text;
            }} else {{
                test_text = 'WebTiqu_Verify_' + Math.random().toString(36).substring(7);
                input_mode = 'verify_only';
                fallback_used = true;
            }}

            try {{
                targetEl.focus();
                
                if (targetEl.isContentEditable) {{
                    if (!document.execCommand('insertText', false, test_text)) {{
                        targetEl.innerText = test_text;
                    }}
                }} else {{
                    targetEl.value = test_text;
                }}
                
                targetEl.dispatchEvent(new Event('input', {{ bubbles: true }})); 
                targetEl.dispatchEvent(new Event('change', {{ bubbles: true }}));
                
                await new Promise(r => requestAnimationFrame(r));
                
                let read_txt = targetEl.innerText || targetEl.value || targetEl.textContent || "";
                let actual_injected_text = read_txt;
                
                let is_success = false;
                if (input_mode === 'inject_user_text') {{
                    is_success = actual_injected_text.includes(requested_text);
                }} else {{
                    is_success = actual_injected_text.includes(test_text);
                }}
                
                let log_str = "\\n[运行模式]: " + input_mode + "\\n[随机兜底]: " + fallback_used + "\\n[预期写入]: " + (fallback_used ? "(探针能力随机码)" : requested_text) + "\\n[实际读出]: " + actual_injected_text;

                if (is_success) {{
                     return {{ ok: true, msg: "\\n✅ 写入验证成功！" + log_str }};
                }} else {{
                     return {{ ok: false, msg: "\\n❌ 伪装失败：置入未生效或回读内容不一致，底层框架拦截了输入！" + log_str }};
                }}
            }} catch(e) {{ return {{ ok: false, msg: "\\n❌ 写入异常: " + e.message }}; }}
        }}

        if (is_direct_editable) {{
            let verify_res = await verifyInput(el);
            passed = verify_res.ok;
            result.msg = "节点直接可编辑测试: " + verify_res.msg;
        }} else {{
            if (is_visible) {{
                try {{
                    el.scrollIntoView({{behavior: "smooth", block: "center"}});
                    el.focus(); el.click();
                    await new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)));
                    
                    let activeEl = document.activeElement;
                    if (activeEl && el.contains(activeEl) && activeEl !== document.body) {{
                        let isActiveEditable = (activeEl.tagName === 'INPUT' || activeEl.tagName === 'TEXTAREA' || activeEl.isContentEditable || activeEl.getAttribute('role') === 'textbox');
                        if (isActiveEditable) {{
                            result.msg = "🚀 【行为穿透成功】找到内部输入层！";
                            result.effective_target_tag = activeEl.tagName;
                            result.effective_target_id = activeEl.id || "";
                            result.effective_target_class = activeEl.className || "";
                            result.effective_target_role = activeEl.getAttribute('role') || "";
                            result.effective_target_is_contenteditable = !!activeEl.isContentEditable;
                            try {{ result.effective_target_html_snapshot = activeEl.outerHTML.substring(0, 1500); }} catch(e){{}}
                            highlight_els = [activeEl];
                            
                            let verify_res = await verifyInput(activeEl);
                            passed = verify_res.ok;
                            result.msg += verify_res.msg;
                        }} else {{
                            passed = false; result.msg = "不可编辑 (穿透后，焦点落在不可编辑节点上: " + activeEl.tagName + ")";
                        }}
                    }} else {{
                        passed = false; result.msg = "不可编辑 (点击外壳后，未发现有效输入子节点获取焦点)";
                    }}
                }} catch(e) {{
                    passed = false; result.msg = "行为穿透异常: " + e.message;
                }}
            }} else {{
                passed = false; result.msg = "不可编辑 (节点处于隐藏状态)";
            }}
        }}
    }} else if (check_mode === 'text_readable') {{
        let txt = "";
        if (el.tagName === 'INPUT' || el.tagName === 'TEXTAREA') {{
            txt = el.value || "";
        }} else {{
            let clone = el.cloneNode(true);
            clone.querySelectorAll('script, style, noscript').forEach(n => n.remove());
            txt = clone.innerText || clone.textContent || "";
        }}
        passed = txt.trim().length > 0;
        result.msg = passed ? "读取到文本(已清洗script):\\n" + txt.substring(0, 200) : "节点内无任何有效文本";
    }}

    // 核心修复：绝对无创的幽灵遮罩高亮，绝不修改目标元素的内联 style，防止 React 崩溃销毁节点
    highlight_els.forEach(e => {{
        let rect = e.getBoundingClientRect();
        let overlay = document.createElement('div');
        let borderColor = passed ? '#00e676' : '#ff9800';
        let bgColor = passed ? 'rgba(0, 230, 118, 0.2)' : 'rgba(255, 152, 0, 0.2)';
        
        overlay.style.cssText = `position: fixed; top: ${{rect.top}}px; left: ${{rect.left}}px; width: ${{rect.width}}px; height: ${{rect.height}}px; pointer-events: none; z-index: 2147483647; transition: opacity 0.5s ease; border: 4px solid ${{borderColor}}; background-color: ${{bgColor}}; border-radius: 6px;`;
        
        document.documentElement.appendChild(overlay);
        
        setTimeout(() => {{
            overlay.style.opacity = '0';
            setTimeout(() => overlay.remove(), 500);
        }}, 3000);
    }});
    try {{ highlight_els[0].scrollIntoView({{behavior: "smooth", block: "center"}}); }} catch(e){{}}
    return {{ success: passed, details: result }};
}})();"""

        def get_current_profile_key():
            return f"{cmb_site.currentText()}.{cmb_page.currentText()}.{edit_role.text().strip()}"

        def update_js(row):
            if row < 0: return
            en = table_modes.item(row, 0).data(Qt.ItemDataRole.UserRole)
            profile_key = get_current_profile_key()
            
            custom_script = None 
            if custom_script:
                injected_script = f"/* ⚡ 已自动加载 [{profile_key}] 专属方案脚本 */\n"
                injected_script += f"const WEBTIQU_SEL = {json.dumps(state['sel'])};\n"
                injected_script += f"const WEBTIQU_SEL_TYPE = '{state['sel_type']}';\n"
                injected_script += f"const WEBTIQU_CHECK_MODE = '{en}';\n\n"
                injected_script += custom_script
                edit_js.setPlainText(injected_script)
            else:
                edit_js.setPlainText(get_js(en))

        def update_ui_with_new_key(new_data):
            state["ai_data"] = new_data
            state["sel"] = new_data.get("normalized_selector", fallback_sel)
            state["sel_type"] = new_data.get("selector_type", "")
            
            new_role = new_data.get("role_name", "")
            if new_role: edit_role.setText(new_role)
            
            curr_key = get_current_profile_key()
            profile = VALIDATION_PROFILES.get(curr_key, {})
            if "forbidden_selectors" in profile and state["sel"] in profile["forbidden_selectors"]:
                QMessageBox.warning(dlg, "🚫 触发方案黑名单拦截", f"注意：AI 装配的钥匙 [{state['sel']}]\n已被该方案 ({curr_key}) 列入绝对禁用黑名单！\n请务必拒绝此钥匙并打回重验！")
            
            row = table_modes.currentRow()
            if row >= 0: update_js(row)
                
            for i in range(table_modes.rowCount()):
                table_modes.item(i, 1).setText("待测")
                table_modes.item(i, 1).setForeground(QBrush(QColor("black")))
                table_modes.item(i, 2).setCheckState(Qt.CheckState.Unchecked)
            test_snapshots.clear()

        # 【核心落地 1：顶部按钮区追加 🏆 【最终生成】 按钮】
        gb_ctx = QGroupBox("📦 节点数据与历史操作")
        lay_ctx = QHBoxLayout(gb_ctx)
        btn_cpy_raw = QPushButton("📋 复制原始证据")
        btn_cpy_raw.clicked.connect(lambda: QApplication.clipboard().setText(json.dumps(raw_info, indent=2, ensure_ascii=False)))
        btn_cpy_key = QPushButton("📋 复制当前钥匙")
        btn_cpy_key.clicked.connect(lambda: QApplication.clipboard().setText(json.dumps(state["ai_data"], indent=2, ensure_ascii=False)))
        btn_history = QPushButton("🗄️ AI 返回记录")
        btn_history.setStyleSheet("background-color: #ffe082; font-weight: bold;")
        btn_final_asset = QPushButton("🏆 【最终生成】(资产收容)")
        btn_final_asset.setStyleSheet("background-color: #ffd54f; font-weight: bold; border: 2px solid #ff8f00;")
        
        def show_history():
            hdlg = QDialog(dlg)
            hdlg.setWindowTitle(f"🗄️ [{t.name}] 的 AI 钥匙历史记录")
            hdlg.resize(850, 450)
            hlay = QVBoxLayout(hdlg)
            table = QTableWidget(0, 3)
            table.setHorizontalHeaderLabels(["生成时间", "选择器 (预览)", "操作"])
            table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
            table.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
            table.horizontalHeader().setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
            table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
            
            all_hist = self.db.get_api_history()
            tick_mark = chr(96) * 3
            for r in all_hist:
                try:
                    clean_res = r['result'].strip()
                    if clean_res.startswith(tick_mark):
                        lines = clean_res.split('\n')
                        if len(lines)>1 and lines[0].startswith(tick_mark): lines=lines[1:]
                        if len(lines)>0 and lines[-1].strip()==tick_mark: lines=lines[:-1]
                        clean_res = '\n'.join(lines).strip()
                        
                    data = json.loads(clean_res)
                    if isinstance(data, dict): data = [data]
                    for item in data:
                        t_id = str(item.get("task_id", ""))
                        t_src = str(item.get("source_name", ""))
                        if (t_id and (t_id == str(t.id) or t_id == t.name)) or (t_src and (t_src == t.name or t_src == str(t.id))):
                            row = table.rowCount()
                            table.insertRow(row)
                            table.setItem(row, 0, QTableWidgetItem(r['time']))
                            table.setItem(row, 1, QTableWidgetItem(item.get("normalized_selector", "")))
                            btn_load = QPushButton("⬇️ 实时载入")
                            def make_load(val):
                                return lambda: [
                                    setattr(t, 'final_selector', val.get("normalized_selector", "")),
                                    setattr(t, 'note', json.dumps(val, ensure_ascii=False)),
                                    self.db.save_payload(self.payload),
                                    update_ui_with_new_key(val),
                                    QMessageBox.information(hdlg, "加载成功", "历史钥匙已热加载完成！您可以直接点击验收进行测试。"),
                                    hdlg.accept()
                                ]
                            btn_load.clicked.connect(make_load(item))
                            table.setCellWidget(row, 2, btn_load)
                except: pass
            if table.rowCount() == 0: hlay.addWidget(QLabel("暂无历史记录。"))
            hlay.addWidget(table)
            hdlg.exec()

        # 【核心落地 2：资产大盘展示与存入判定】
        def show_final_assets():
            hdlg = QDialog(dlg)
            hdlg.setWindowTitle("🏆 最终验证通过资产大盘 (支持重验版)")
            hdlg.resize(1050, 550) 
            hlay = QVBoxLayout(hdlg)
            
            assets = self.db.get_final_assets()
            
            btn_save_curr = QPushButton("📥 将当前页面成果判定并存入资产库")
            btn_save_curr.setStyleSheet("background-color: #81c784; font-weight: bold; font-size: 14px; padding: 10px;")
            
            def do_verify_and_save():
                p_key = get_current_profile_key()
                profile = VALIDATION_PROFILES.get(p_key, {})
                
                if "hard_checks" in profile:
                    hard_checks = profile["hard_checks"]
                else:
                    c_type = str(t.type).lower() if hasattr(t, 'type') and t.type else ""
                    if "输入" in c_type or "文本区" in c_type or "input" in c_type:
                        hard_checks = ["exists", "visible", "editable"]
                    elif "按钮" in c_type or "button" in c_type or "触发" in c_type:
                        hard_checks = ["exists", "visible", "clickable"]
                    elif "文本" in c_type or "标签" in c_type or "text" in c_type or "label" in c_type:
                        hard_checks = ["exists", "visible"]
                    else:
                        hard_checks = ["exists"]
                
                is_perfect = True
                failed_items = []
                for i in range(table_modes.rowCount()):
                    mode_en = table_modes.item(i, 0).data(Qt.ItemDataRole.UserRole)
                    mode_cn = table_modes.item(i, 0).text()
                    status_text = table_modes.item(i, 1).text()
                    
                    if mode_en in hard_checks and "✅" not in status_text:
                        is_perfect = False
                        failed_items.append(mode_cn)
                        
                if not is_perfect:
                    ans = QMessageBox.warning(hdlg, "硬指标未达标", f"当前控件类型为 [{getattr(t, 'type', '未知')}]。\n系统认定该类型的硬指标 ({', '.join(hard_checks)}) 必须全部通过！\n\n当前以下项未通过：\n{', '.join(failed_items)}\n\n是否无视系统警告，强行作为特例强制入库？", QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No)
                    if ans != QMessageBox.StandardButton.Yes:
                        return
                
                if self.db.save_final_asset(t.name, p_key, state['sel'], edit_js.toPlainText()):
                    self.payload.tasks = [tk for tk in self.payload.tasks if tk.id != t.id]
                    self.db.save_payload(self.payload)
                    self.refresh_lists()
                    QMessageBox.information(hdlg, "收容成功", f"🎉 [{t.name}] 的成果已封存入库，该任务已从流水线自动清除！")
                    hdlg.accept()
                    dlg.accept() 
                else:
                    QMessageBox.critical(hdlg, "失败", "存入数据库时发生异常。")

            btn_save_curr.clicked.connect(do_verify_and_save)
            hlay.addWidget(btn_save_curr)
            
            # 【核心扩展：强制改为 5 列，包含重验按钮】
            table = QTableWidget(0, 5)
            table.setHorizontalHeaderLabels(["生成时间", "控件名称(双击)", "钥匙 (双击/按钮)", "脚本 (双击/按钮)", "操作"])
            table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
            table.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
            table.horizontalHeader().setSectionResizeMode(2, QHeaderView.ResizeMode.Stretch)
            table.horizontalHeader().setSectionResizeMode(3, QHeaderView.ResizeMode.Stretch)
            table.horizontalHeader().setSectionResizeMode(4, QHeaderView.ResizeMode.ResizeToContents)
            table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
            
            def on_double_click(row, col):
                if col == 1:
                    QApplication.clipboard().setText(assets[row].get("task_name", ""))
                    self.update_status("✅ 已双击复制控件名称！", "green")
                elif col == 2:
                    QApplication.clipboard().setText(assets[row].get("selector", ""))
                    self.update_status("✅ 已双击复制钥匙！", "green")
                elif col == 3:
                    QApplication.clipboard().setText(assets[row].get("script_content", ""))
                    self.update_status("✅ 已双击复制专属脚本！", "green")

            table.cellDoubleClicked.connect(on_double_click)
            
            for i, item in enumerate(assets):
                row = table.rowCount()
                table.insertRow(row)
                
                table.setItem(row, 0, QTableWidgetItem(item.get("created_at", "")))
                
                name_item = QTableWidgetItem(item.get("task_name", ""))
                name_item.setToolTip("双击可直接复制")
                table.setItem(row, 1, name_item)
                
                sel_widget = QWidget()
                sel_lay = QHBoxLayout(sel_widget)
                sel_lay.setContentsMargins(4, 2, 4, 2)
                raw_sel = item.get("selector", "")
                sel_lbl = QLabel(raw_sel[:40] + "..." if len(raw_sel) > 40 else raw_sel)
                sel_btn = QPushButton("📋")
                sel_btn.setFixedWidth(36)
                sel_btn.setStyleSheet("background-color: #e0f7fa; border-radius: 4px; padding: 4px;")
                sel_btn.clicked.connect(lambda chk, txt=raw_sel: [QApplication.clipboard().setText(txt), self.update_status("✅ 已复制钥匙", "green")])
                sel_lay.addWidget(sel_lbl, stretch=1)
                sel_lay.addWidget(sel_btn)
                table.setCellWidget(row, 2, sel_widget)
                
                scr_widget = QWidget()
                scr_lay = QHBoxLayout(scr_widget)
                scr_lay.setContentsMargins(4, 2, 4, 2)
                raw_scr = item.get("script_content", "")
                scr_preview = raw_scr.replace('\n', ' ')
                scr_lbl = QLabel(scr_preview[:40] + "..." if len(scr_preview) > 40 else scr_preview)
                scr_btn = QPushButton("📋")
                scr_btn.setFixedWidth(36)
                scr_btn.setStyleSheet("background-color: #f3e5f5; border-radius: 4px; padding: 4px;")
                scr_btn.clicked.connect(lambda chk, txt=raw_scr: [QApplication.clipboard().setText(txt), self.update_status("✅ 已复制专属脚本", "green")])
                scr_lay.addWidget(scr_lbl, stretch=1)
                scr_lay.addWidget(scr_btn)
                table.setCellWidget(row, 3, scr_widget)

                # 新增操作列：重验载入
                op_widget = QWidget()
                op_lay = QHBoxLayout(op_widget)
                op_lay.setContentsMargins(4, 2, 4, 2)
                btn_reverify = QPushButton("⬇️ 载入重验")
                btn_reverify.setStyleSheet("background-color: #fff9c4; font-weight: bold; border-radius: 4px; padding: 4px 8px;")
                
                def make_reverify(val_sel, val_script):
                    return lambda: [
                        state.update({"sel": val_sel}),
                        edit_js.setPlainText(val_script),
                        QMessageBox.information(hdlg, "载入成功", "该资产的钥匙和脚本已覆盖到当前验收控制台！\n请关闭此窗口并点击左下角的【✅ 验收】进行重验。"),
                        hdlg.accept()
                    ]
                btn_reverify.clicked.connect(make_reverify(raw_sel, raw_scr))
                op_lay.addWidget(btn_reverify)
                table.setCellWidget(row, 4, op_widget)
                
            if table.rowCount() == 0: hlay.addWidget(QLabel("暂无已封存的最终资产。"))
            hlay.addWidget(table)
            hdlg.exec()

        btn_history.clicked.connect(show_history)
        btn_final_asset.clicked.connect(show_final_assets)
        
        lay_ctx.addWidget(btn_cpy_raw)
        lay_ctx.addWidget(btn_cpy_key)
        lay_ctx.addWidget(btn_history)
        lay_ctx.addWidget(btn_final_asset)
        lay.addWidget(gb_ctx)
        
        gb_dyn = QGroupBox("🎯 动态质检与日志区")
        lay_dyn = QHBoxLayout(gb_dyn)
        
        left_pane = QWidget()
        lay_left = QVBoxLayout(left_pane)
        lay_left.setContentsMargins(0, 0, 0, 0)
        
        table_modes.setHorizontalHeaderLabels(["验收项", "测试结果", "反馈给AI"])
        table_modes.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        table_modes.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        table_modes.horizontalHeader().setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        table_modes.verticalHeader().setVisible(False)
        table_modes.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        table_modes.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)

        modes = [("1. 定位存在", "exists"), ("2. 是否可见", "visible"), ("3. 能否点击", "clickable"), ("4. 能否输入", "editable"), ("5. 能否读取", "text_readable")]
        for i, (cn, en) in enumerate(modes):
            item_name = QTableWidgetItem(cn)
            item_name.setFlags(Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable)
            item_name.setData(Qt.ItemDataRole.UserRole, en)
            table_modes.setItem(i, 0, item_name)
            item_res = QTableWidgetItem("待测")
            item_res.setFlags(Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable)
            table_modes.setItem(i, 1, item_res)
            chk = QTableWidgetItem()
            chk.setFlags(Qt.ItemFlag.ItemIsUserCheckable | Qt.ItemFlag.ItemIsEnabled)
            chk.setCheckState(Qt.CheckState.Unchecked)
            table_modes.setItem(i, 2, chk)
            
        lay_left.addWidget(table_modes, stretch=2)
        
        btn_lay_action = QHBoxLayout()
        btn_verify = QPushButton("✅ 验收")
        btn_ai_retry = QPushButton("🤖 AI 重验")
        btn_copy_all = QPushButton("🌟 全案整合复制")
        
        btn_verify.setStyleSheet("background-color: #c8e6c9; font-weight: bold; padding: 8px;")
        btn_ai_retry.setStyleSheet("background-color: #ce93d8; font-weight: bold; padding: 8px;")
        btn_copy_all.setStyleSheet("background-color: #fff59d; font-weight: bold; padding: 8px;")
        
        btn_lay_action.addWidget(btn_verify)
        btn_lay_action.addWidget(btn_ai_retry)
        btn_lay_action.addWidget(btn_copy_all)
        lay_left.addLayout(btn_lay_action)
        
        gb_log = QGroupBox("🖥️ 实时运行日志")
        lay_log = QVBoxLayout(gb_log)
        lay_log.setContentsMargins(2, 5, 2, 2)
        log_panel = QTextEdit()
        log_panel.setReadOnly(True)
        log_panel.setStyleSheet("font-family: Consolas; background: #000; color: #0f0; font-size: 13px;")
        lay_log.addWidget(log_panel)
        
        btn_lay_log = QHBoxLayout()
        btn_cpy_log = QPushButton("📋 复制日志")
        btn_cpy_log.clicked.connect(lambda: QApplication.clipboard().setText(log_panel.toPlainText()))
        btn_clr_log = QPushButton("🗑️ 清空日志")
        btn_clr_log.clicked.connect(log_panel.clear)
        btn_lay_log.addWidget(btn_cpy_log)
        btn_lay_log.addWidget(btn_clr_log)
        lay_log.addLayout(btn_lay_log)
        
        lay_left.addWidget(gb_log, stretch=3)
        
        right_pane = QWidget()
        lay_right = QVBoxLayout(right_pane)
        lay_right.setContentsMargins(0, 0, 0, 0)
        
        gb_profile = QGroupBox("🛠️ 运行脚本方案归属 (Profile Key)")
        lay_profile = QHBoxLayout(gb_profile)
        lay_profile.setContentsMargins(5, 5, 5, 5)
        cmb_site = QComboBox()
        cmb_site.addItems(["gpt", "gemini", "claude", "other"])
        cmb_page = QComboBox()
        cmb_page.addItems(["chat_page", "list_page", "codex_page", "other"])
        edit_role = QLineEdit(role_name_val)
        edit_role.setPlaceholderText("输入角色名,如 composer_input")
        lay_profile.addWidget(QLabel("站点:"))
        lay_profile.addWidget(cmb_site)
        lay_profile.addWidget(QLabel("页面:"))
        lay_profile.addWidget(cmb_page)
        lay_profile.addWidget(QLabel("角色:"))
        lay_profile.addWidget(edit_role)
        lay_right.addWidget(gb_profile)

        cmb_site.currentTextChanged.connect(lambda: update_js(table_modes.currentRow()))
        cmb_page.currentTextChanged.connect(lambda: update_js(table_modes.currentRow()))
        edit_role.textChanged.connect(lambda: update_js(table_modes.currentRow()))

        edit_js = QTextEdit()
        edit_js.setStyleSheet("font-family: Consolas; background: #2b2b2b; color: #a9b7c6; font-size: 13px;")
        table_modes.currentCellChanged.connect(lambda r, c, pr, pc: update_js(r))
        
        btn_lay_js = QHBoxLayout()
        btn_cpy_js = QPushButton("📋 复制本段脚本")
        btn_cpy_js.clicked.connect(lambda: QApplication.clipboard().setText(edit_js.toPlainText()))
        
        # 【核心落地 3：修改按钮名称】
        btn_save_js = QPushButton("💾 指定为控件专属脚本")
        btn_save_js.setStyleSheet("background-color: #e1bee7; font-weight: bold;")
        def save_custom_script():
            p_key = get_current_profile_key()
            if self.db.save_validation_script(p_key, edit_js.toPlainText()):
                QMessageBox.information(dlg, "保存成功", f"方案 [{p_key}] 的专属验证模板已固化！")
            else:
                QMessageBox.critical(dlg, "保存失败", "验证模板保存至数据库失败。")
        btn_save_js.clicked.connect(save_custom_script)
        
        btn_lay_js.addWidget(btn_cpy_js)
        btn_lay_js.addWidget(btn_save_js)
        
        lay_right.addWidget(QLabel("📝 验证执行脚本 (支持手动覆写):"))
        lay_right.addWidget(edit_js)
        lay_right.addLayout(btn_lay_js)
        
        lay_dyn.addWidget(left_pane, stretch=5)
        lay_dyn.addWidget(right_pane, stretch=5)
        lay.addWidget(gb_dyn, stretch=4)

        gb_web = QGroupBox("🌐 目标网页连接与接管")
        lay_web = QHBoxLayout(gb_web)
        lay_web.addWidget(QLabel("当前可用网页："))
        
        from PyQt6.QtWidgets import QSizePolicy, QProgressDialog
        combo_pages = QComboBox()
        combo_pages.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        combo_pages.setEnabled(False)
        combo_pages.addItem("⏳ 正在获取 9222 页面列表…")
        
        def refresh_pages_ui():
            combo_pages.clear()
            if hasattr(self, 'available_pages') and self.available_pages:
                for i, pg in enumerate(self.available_pages):
                    try: 
                        if isinstance(pg, dict):
                            title = pg.get('title', '未知网页')
                            url = pg.get('url', '')
                        else:
                            title = pg.title() if callable(getattr(pg, 'title', None)) else getattr(pg, 'title', '未知网页')
                            url = getattr(pg, 'url', '')
                        combo_pages.addItem(f"[{i}] {str(title)[:30]}... - {str(url)[:40]}", i)
                    except: pass
                combo_pages.setEnabled(True)
            else:
                combo_pages.addItem("⏳ 等待检测到已打开的网页标签页…")
                combo_pages.setEnabled(False)

        self._is_refreshing = False
        def trigger_refresh_with_progress():
            if getattr(self, '_is_refreshing', False): return
            self._is_refreshing = True
            self._wait_pages_cancelled = False

            loading = QProgressDialog("正在获取 9222 页面列表…", "取消等待", 0, 0, dlg)
            loading.setWindowTitle("加载中")
            loading.setWindowModality(Qt.WindowModality.ApplicationModal)
            loading.setMinimumDuration(0)
            loading.setAutoClose(True)
            loading.setAutoReset(True)
            loading.canceled.connect(lambda: setattr(self, "_wait_pages_cancelled", True))
            loading.show()

            self.available_pages = []
            self._pages_updated = False
            self.worker.cmd_queue.put(("LIST_PAGES", ""))

            def check_pages_progress():
                if getattr(self, "_wait_pages_cancelled", False):
                    self._is_refreshing = False
                    try: loading.close()
                    except: pass
                    combo_pages.clear()
                    combo_pages.addItem("⏸ 已取消等待（可点右侧刷新重试）")
                    combo_pages.setEnabled(True)
                    return

                if getattr(self, '_pages_updated', False):
                    self._is_refreshing = False
                    try: loading.close()
                    except: pass
                    refresh_pages_ui()
                else:
                    check_pages_progress.attempts += 1
                    if check_pages_progress.attempts % 8 == 0:
                        try: loading.setLabelText("未检测到已打开的网页标签页…请先打开目标网页（持续等待中）")
                        except: pass
                    if check_pages_progress.attempts % 10 == 0:
                        self._pages_updated = False
                        self.worker.cmd_queue.put(("LIST_PAGES", ""))
                    QTimer.singleShot(250, check_pages_progress)
            check_pages_progress.attempts = 0
            QTimer.singleShot(200, check_pages_progress)

        btn_refresh = QPushButton("🔄 刷新网页列表")
        btn_refresh.clicked.connect(trigger_refresh_with_progress)
        
        btn_bind = QPushButton("🔗 接管并置前")
        btn_bind.setStyleSheet("background-color: #bbdefb; font-weight: bold;")
        btn_bind.clicked.connect(lambda: self.worker.cmd_queue.put(("BIND_PAGE", combo_pages.currentData())) if combo_pages.currentData() is not None else None)
        
        lay_web.addWidget(combo_pages)
        lay_web.addWidget(btn_refresh)
        lay_web.addWidget(btn_bind)
        lay.addWidget(gb_web)

        QTimer.singleShot(100, trigger_refresh_with_progress)

        def execute_test():
            js_script = edit_js.toPlainText()
            row = table_modes.currentRow()
            if row < 0: return QMessageBox.warning(dlg, "提示", "请先在左侧表格中选中一项验收方式！")
            active_mode = table_modes.item(row, 0).data(Qt.ItemDataRole.UserRole)
            
            if active_mode == "editable":
                text, ok = QInputDialog.getText(dlg, "强行输入探测", "请输入测试文字 (留空将强制使用隐藏特征码测试)：")
                if not ok: return
                
                safe_text = text.replace('\\', '\\\\').replace("'", "\\'").replace('"', '\\"').replace('\n', '\\n') if text else ""
                mode_str = "inject_user_text" if text else "verify_only"
                
                js_script = js_script.replace('__WEBTiqu_REQ_TEXT__', safe_text)
                js_script = js_script.replace('__WEBTiqu_MODE_FLAG__', mode_str)
            
            safe_log = html.escape(f"\n--- [发起探测 {time.strftime('%H:%M:%S')}] 注入执行... ---")
            log_panel.append(safe_log)
            self.worker.cmd_queue.put(("EXECUTE_TEST_JS", js_script))

        btn_verify.clicked.connect(execute_test)
        
        def handle_test_result(success, msg):
            if '"silent": true' in msg or "'silent': true" in msg: return
            status_icon = "✅ 【判定成功】" if success else "❌ 【判定失败】"
            color = "#00ff00" if success else "#ff5555"
            safe_msg = html.escape(msg)
            log_panel.append(f"<span style='color:{color};'>[{time.strftime('%H:%M:%S')}] {status_icon}<br>{safe_msg}</span><br>")
            
            try:
                res = json.loads(msg)
                c_mode = res.get("check_mode", "")
                if c_mode:
                    test_snapshots[c_mode] = res
                    for i in range(table_modes.rowCount()):
                        if table_modes.item(i, 0).data(Qt.ItemDataRole.UserRole) == c_mode:
                            table_modes.item(i, 1).setText("✅ 通过" if success else f"❌ 失败")
                            table_modes.item(i, 1).setForeground(QBrush(QColor("green") if success else QColor("red")))
                            if not success: table_modes.item(i, 2).setCheckState(Qt.CheckState.Checked)
                            break
                            
                html_snap = res.get("html_snapshot", "")
                if not success and html_snap:
                    safe_html = html.escape(html_snap)
                    log_panel.append(f"<span style='color:orange;'>[捕获的错误节点片段快照]:<br>{safe_html}</span><br>")
            except: pass
            
        self._active_test_callback = handle_test_result
        
        def do_copy_all():
            chk_res = []
            test_result_json = {"exists": False, "visible": False, "clickable": False, "editable": False, "text_readable": False}
            accepted = True
            
            p_key = get_current_profile_key()
            profile = VALIDATION_PROFILES.get(p_key, {})
            hard_checks = profile.get("hard_checks", ["exists", "visible", "clickable", "editable", "text_readable"])
            
            for i in range(table_modes.rowCount()):
                mode_en = table_modes.item(i, 0).data(Qt.ItemDataRole.UserRole)
                mode_name = table_modes.item(i, 0).text()
                status_text = table_modes.item(i, 1).text()
                chk_res.append(f" - [{mode_name}] 状态: {status_text}")
                
                is_passed = "✅" in status_text
                if mode_en in test_result_json:
                    test_result_json[mode_en] = is_passed
                
                if not is_passed and mode_en in hard_checks:
                    accepted = False
            
            standard_validation_result = {
                "profile_key": p_key,
                "role_name": edit_role.text().strip(),
                "test_result": test_result_json,
                "accepted": accepted
            }
            
            hist_str = ""
            try:
                all_hist = self.db.get_api_history()
                history_list = []
                tick_mark = chr(96) * 3
                for r in all_hist:
                    clean_res = r['result'].strip()
                    if clean_res.startswith(tick_mark):
                        lines = clean_res.split('\n')
                        if len(lines)>1 and lines[0].startswith(tick_mark): lines=lines[1:]
                        if len(lines)>0 and lines[-1].strip()==tick_mark: lines=lines[:-1]
                        clean_res = '\n'.join(lines).strip()
                    data = json.loads(clean_res)
                    if isinstance(data, dict): data = [data]
                    for item in data:
                        t_id = str(item.get("task_id", ""))
                        t_src = str(item.get("source_name", ""))
                        if (t_id and (t_id == str(t.id) or t_id == t.name)) or (t_src and (t_src == t.name or t_src == str(t.id))):
                            history_list.append(f"[时间: {r['time']}] 选择器: {item.get('normalized_selector')}")
                if history_list:
                    unique_h = []
                    seen = set()
                    for h in reversed(history_list):
                        if h not in seen: seen.add(h); unique_h.insert(0, h)
                    hist_str = "\n".join(unique_h)
            except: pass

            all_info = f"【当前页面全案整合信息】\n\n"
            all_info += f"=== 1. 标准验收协议 (基于方案 {p_key}) ===\n{json.dumps(standard_validation_result, ensure_ascii=False, indent=2)}\n\n"
            all_info += f"=== 2. 原始生肉证据 ===\n{json.dumps(raw_info, ensure_ascii=False, indent=2)}\n\n"
            all_info += f"=== 3. 当前装配钥匙 ===\n{json.dumps(state['ai_data'], ensure_ascii=False, indent=2)}\n\n"
            all_info += f"=== 4. 验收结果明细表 ===\n" + "\n".join(chk_res) + "\n\n"
            all_info += f"=== 5. 当前运行脚本 (JS) ===\n{edit_js.toPlainText()}\n\n"
            all_info += f"=== 6. 实时运行日志 ===\n{log_panel.toPlainText()}\n\n"
            if hist_str:
                all_info += f"=== 7. AI 历史记录 ===\n{hist_str}\n\n"
            
            QApplication.clipboard().setText(all_info)
            QMessageBox.information(dlg, "复制成功", "已将全量打包至剪贴板！")

        btn_copy_all.clicked.connect(do_copy_all)

        def do_ai_retry():
            chk_res = []
            test_result_json = {"exists": False, "visible": False, "clickable": False, "editable": False, "text_readable": False}
            accepted = True
            has_error_checked = False
            
            p_key = get_current_profile_key()
            profile = VALIDATION_PROFILES.get(p_key, {})
            hard_checks = profile.get("hard_checks", ["exists", "visible", "clickable", "editable", "text_readable"])
            
            for i in range(table_modes.rowCount()):
                mode_en = table_modes.item(i, 0).data(Qt.ItemDataRole.UserRole)
                mode_name = table_modes.item(i, 0).text()
                status_text = table_modes.item(i, 1).text()
                chk_res.append(f" - [{mode_name}] 状态: {status_text}")
                
                is_passed = "✅" in status_text
                if mode_en in test_result_json:
                    test_result_json[mode_en] = is_passed
                
                if not is_passed and mode_en in hard_checks:
                    accepted = False
                
                if table_modes.item(i, 2).checkState() == Qt.CheckState.Checked:
                    has_error_checked = True
            
            if not has_error_checked:
                ans = QMessageBox.question(dlg, "无错误项", "当前未勾选任何失败反馈项，是否继续强行重验？")
                if ans != QMessageBox.StandardButton.Yes: return
            
            standard_validation_result = {
                "profile_key": p_key,
                "role_name": edit_role.text().strip(),
                "test_result": test_result_json,
                "accepted": accepted
            }
            
            hist_str = ""
            try:
                all_hist = self.db.get_api_history()
                history_list = []
                tick_mark = chr(96) * 3
                for r in all_hist:
                    clean_res = r['result'].strip()
                    if clean_res.startswith(tick_mark):
                        lines = clean_res.split('\n')
                        if len(lines)>1 and lines[0].startswith(tick_mark): lines=lines[1:]
                        if len(lines)>0 and lines[-1].strip()==tick_mark: lines=lines[:-1]
                        clean_res = '\n'.join(lines).strip()
                    data = json.loads(clean_res)
                    if isinstance(data, dict): data = [data]
                    for item in data:
                        t_id = str(item.get("task_id", ""))
                        t_src = str(item.get("source_name", ""))
                        if (t_id and (t_id == str(t.id) or t_id == t.name)) or (t_src and (t_src == t.name or t_src == str(t.id))):
                            history_list.append(f"[时间: {r['time']}] 选择器: {item.get('normalized_selector')}")
                if history_list:
                    unique_h = []
                    seen = set()
                    for h in reversed(history_list):
                        if h not in seen: seen.add(h); unique_h.insert(0, h)
                    hist_str = "\n".join(unique_h)
            except: pass

            payload_content = f"【当前页面全案整合反馈】\n\n"
            payload_content += f"=== 1. 标准验收协议 (基于方案 {p_key}) ===\n{json.dumps(standard_validation_result, ensure_ascii=False, indent=2)}\n\n"
            payload_content += f"=== 2. 原始生肉证据 ===\n{json.dumps(raw_info, ensure_ascii=False, indent=2)}\n\n"
            payload_content += f"=== 3. 当前装配但验收未完美通过的钥匙 ===\n{json.dumps(state['ai_data'], ensure_ascii=False, indent=2)}\n\n"
            payload_content += f"=== 4. 验收结果明细表 ===\n" + "\n".join(chk_res) + "\n\n"
            payload_content += f"=== 5. 实时运行日志 (含报错与底层节点快照) ===\n{log_panel.toPlainText()}\n\n"
            if hist_str:
                payload_content += f"=== 6. AI 历史避坑记录 (注意阅读豁免条款) ===\n{hist_str}\n\n"

            sys_instruct = f"""你现在是自动化母系统的标准控件钥匙生成器。
你之前提供的钥匙在本地严格验收中失败（或部分软指标未达标）。请仔细阅读用户发给你的【全案整合反馈】，并重新提炼。

当前执行的运行方案为: {p_key}。该方案规定：
- 绝对禁止命中以下黑名单节点：{json.dumps(profile.get("forbidden_selectors", []))}
- 必须通过的硬指标为：{json.dumps(hard_checks)}

【严格修复指令】：
1. 深入穿透：如果目标是富文本(如ProseMirror)，必须寻找能接收输入的深层子节点(带有 contenteditable=true 或 role=textbox)，或者通过容器内部穿透定位。
2. 拒绝伪装：绝不要返回被隐藏(display:none)的 fallback 节点！
3. 警惕空状态陷阱：如果当前输入框为空，内部可能会出现类似 <p class="placeholder"> 的占位节点。不要被它迷惑，你应该定位包含它的那个具备 contenteditable 属性的真正输入容器！
4. 【核心修正：软指标历史豁免】：如果历史记录中的某个钥匙完美通过了本方案规定的所有硬指标（仅在非硬指标上失败），说明它其实找对了真身，请大胆保留或沿用该钥匙的主干！绝对不要为了迎合非硬指标去错误地定位内部的占位符！

【协议级输出规范】：
必须直接返回一个 JSON 数组格式！每个对象严格包含以下字段，不要附带任何 markdown 代码块或多余解释：
{{
  "task_id": "原始标识",
  "source_name": "原始来源",
  "role_name": "角色名称(如 composer_input)",
  "selector_type": "css或xpath",
  "normalized_selector": "主钥匙",
  "fallback_selectors": ["备用1", "备用2"],
  "confidence": 0.95,
  "evidence": "命中理由与逻辑说明"
}}"""

            rdlg = QDialog(dlg)
            rdlg.setWindowTitle("🤖 AI 重验 - 母系统控制台 (智能方案查表版)")
            rdlg.resize(950, 750)
            rlay = QVBoxLayout(rdlg)
            rlay.addWidget(QLabel("<b>👇 即将发送给 DeepSeek 的全案整合强壮上下文：</b>"))
            
            redit = QTextEdit()
            redit.setPlainText(f"【系统指令】\n{sys_instruct}\n\n【用户数据载荷】\n{payload_content}")
            redit.setStyleSheet("font-family: Consolas; background: #fffde7; font-size: 13px;")
            rlay.addWidget(redit)
            
            rbtn_lay = QHBoxLayout()
            rbtn_cpy = QPushButton("📋 复制协议文案")
            rbtn_cpy.clicked.connect(lambda: QApplication.clipboard().setText(redit.toPlainText()))
            rbtn_send = QPushButton("🚀 确认发送至 DeepSeek (遵循强壮母系统协议)")
            rbtn_send.setStyleSheet("background-color: #bbdefb; font-weight: bold; padding: 10px;")
            
            def send_retry_api():
                settings = self.db.load_api_settings()
                if not settings.get("api_key"): return QMessageBox.warning(rdlg, "错误", "请先配置 API Key！")
                self.update_status(f"🤖 正在呼叫 DeepSeek 提炼强壮钥匙 [{t.name}]...", "purple")
                rbtn_send.setEnabled(False)
                rbtn_send.setText("⏳ 等待协议返回...")
                
                self.api_thread_verify = ApiWorker(settings['api_key'], settings['base_url'], settings['model_name'], sys_instruct, payload_content)
                
                def handle_retry_finish(s, m, c):
                    self.on_verify_ai_final(s, m, c, t.id, f"全案重验 [{t.name}]", payload_content)
                    if s:
                        try:
                            clean_c = c.strip()
                            tick_mark = chr(96) * 3
                            if clean_c.startswith(tick_mark):
                                lines = clean_c.split('\n')
                                if len(lines)>1 and lines[0].startswith(tick_mark): lines=lines[1:]
                                if len(lines)>0 and lines[-1].strip()==tick_mark: lines=lines[:-1]
                                clean_c = '\n'.join(lines).strip()
                            res_data = json.loads(clean_c)
                            if isinstance(res_data, list) and len(res_data) > 0: res_data = res_data[0]
                            update_ui_with_new_key(res_data)
                            QMessageBox.information(rdlg, "重验成功", "标准协议钥匙已提取并热装填完毕！请再次执行验收。")
                        except: pass
                    rdlg.accept()

                self.api_thread_verify.finished.connect(handle_retry_finish)
                self.api_thread_verify.start()
                
            rbtn_send.clicked.connect(send_retry_api)
            rbtn_lay.addWidget(rbtn_cpy)
            rbtn_lay.addWidget(rbtn_send)
            rlay.addLayout(rbtn_lay)
            rdlg.exec()

        btn_ai_retry.clicked.connect(do_ai_retry)

        def on_dialog_closed():
            self._active_test_callback = None
            self.worker.cmd_queue.put(("EXECUTE_TEST_JS", "(() => { document.querySelectorAll('.webtiqu-highlight').forEach(e => { e.style.outline=''; e.style.backgroundColor=''; e.classList.remove('webtiqu-highlight'); }); return {success: true, details: {silent: true}}; })();"))
            
        dlg.finished.connect(on_dialog_closed)
        table_modes.selectRow(0) 
        dlg.exec()

    def _get_active_table(self):
        idx = self.tabs.currentIndex()
        if idx == 0: return getattr(self, "table_pending", None), "pending"
        elif idx == 3: return getattr(self, "table_pending_batch", None), "pending_batch"
        return None, None

    def on_captured(self, path, html):
        table, stat = self._get_active_table()
        if not table: return 

        target_id = None
        
        # 移除锁定逻辑，优先覆盖高亮行，其次覆盖第一个勾选行
        current_row = table.currentRow()
        if current_row >= 0:
            target_id = table.item(current_row, 2).data(Qt.ItemDataRole.UserRole)
        else:
            checked_ids = []
            for i in range(table.rowCount()):
                if table.item(i, 0).checkState() == Qt.CheckState.Checked:
                    checked_ids.append(table.item(i, 2).data(Qt.ItemDataRole.UserRole))
            if len(checked_ids) > 0:
                target_id = checked_ids[0]

        if target_id:
            for t in self.payload.tasks:
                if t.id == target_id:
                    t.raw_path, t.raw_html, t.checked = path, html, True
                    t.collect_method = "拾取" 
                    self.update_status(f"✅ 节点 '{t.name}' 已覆盖更新", "green")
                    break
        else:
            idx = len(self.payload.tasks) + 1
            self.payload.tasks.append(Task(id=f"dyn_node_{time.time()}", name=f"新控件_{idx}", hint="", raw_path=path, raw_html=html, checked=True, status=stat, type="其他", role="其他", verify_mode="仅定位", collect_method="拾取"))
            self.update_status(f"➕ 追加新控件到当前车间", "green")

        self.db.save_payload(self.payload); self.refresh_lists()
        
        if self.btn_pick.isChecked():
            self.btn_pick.setChecked(False)
            self.toggle_picker(False)

    def import_json(self):
        text = QApplication.clipboard().text()
        try:
            data = json.loads(text)
            imported_tasks = []
            if isinstance(data, dict) and 'tasks' in data: imported_tasks = data.get('tasks', [])
            elif isinstance(data, list): imported_tasks = data
            elif isinstance(data, dict) and ('id' in data or 'name' in data): imported_tasks = [data]
            else: raise ValueError("JSON 结构无法识别")

            v_map = {"locate_only":"仅定位", "read_text":"读文本", "input_text":"可输入", "click_only":"可点击", "click_and_state":"点击后状态变化", "state_watch":"状态监看"}
            count = 0
            for t_dict in imported_tasks:
                v_mode = t_dict.get('verify_mode', '仅定位')
                v_mode = v_map.get(v_mode, v_mode)
                
                new_task = Task(
                    id=t_dict.get('id', f'imp_node_{int(time.time()*1000)}_{count}'),
                    name=t_dict.get('name', '未命名'),
                    hint=t_dict.get('hint', ''),
                    raw_path=t_dict.get('raw_path', ''),
                    raw_html=t_dict.get('raw_html', ''),
                    final_selector=t_dict.get('final_selector', '').strip(),
                    status="pending_batch", 
                    note=t_dict.get('note', ''),
                    checked=t_dict.get('checked', True),
                    type="其他" if t_dict.get('type') in ["unknown", None] else t_dict.get('type'),
                    role="其他" if t_dict.get('role') in ["unknown", None] else t_dict.get('role'),
                    verify_mode=v_mode,
                    collect_method="导入" 
                )
                self.payload.tasks.append(new_task)
                count += 1
            self.db.save_payload(self.payload)
            self.refresh_lists()
            QMessageBox.information(self, "成功", f"成功追加 {count} 个节点到批量采集区！")
        except Exception as e:
            QMessageBox.warning(self, "错误", f"剪贴板无有效 JSON 或解析失败:\n{str(e)}")

    def add_manual_task(self):
        _, stat = self._get_active_table()
        if not stat: stat = "pending"
        # 默认验法改为本地多选选项的基础值：exists (存在即定位)
        new_task = Task(id=f"man_node_{time.time()}", name=f"新控件", hint="", type="button", role="other", verify_mode="exists", collect_method="拾取", status=stat)
        self._show_task_form(new_task, is_new=True)

    def edit_task_by_id(self, task_id):
        task = next((t for t in self.payload.tasks if t.id == task_id), None)
        if task: self._show_task_form(task)

    def _show_task_form(self, task, is_new=False):
        from PyQt6.QtWidgets import QCheckBox # 局部引入多选框组件
        dlg = QDialog(self)
        dlg.setWindowTitle("✏️ 节点属性映射 (设定目标与本地验收方案)" if not is_new else "➕ 添加新节点")
        lay = QFormLayout(dlg)
        
        e_name = QLineEdit(task.name)
        e_hint = QLineEdit(task.hint); e_hint.setPlaceholderText("选填，本地备注")
        
        e_type = QComboBox(); e_type.setEditable(True)
        type_opts = [("输入框", "input_field"), ("按钮", "button"), ("文本区", "text_block"), ("链接", "link"), ("选择器", "selector"), ("菜单项", "menu_item"), ("上传口", "upload_entry"), ("容器", "container"), ("其他", "other")]
        for cn, en in type_opts: e_type.addItem(f"{cn} ({en})", en)
        idx = e_type.findData(task.type)
        if idx >= 0: e_type.setCurrentIndex(idx)
        else: e_type.setCurrentText(task.type)
        
        e_role = QComboBox(); e_role.setEditable(True)
        role_opts = [("输入框", "composer_input"), ("发送按钮", "send_button"), ("停止按钮", "stop_button"), ("最后一条用户消息", "user_last_message"), ("最后一条助手消息", "assistant_last_message"), ("模型切换器", "model_selector"), ("上传按钮", "upload_button"), ("会话项", "conversation_item"), ("旧输入框", "legacy_text_input"), ("其他", "other")]
        for cn, en in role_opts: e_role.addItem(f"{cn} ({en})", en)
        idx = e_role.findData(task.role)
        if idx >= 0: e_role.setCurrentIndex(idx)
        else: e_role.setCurrentText(task.role)
        
        e_collect = QComboBox(); e_collect.addItems(["拾取", "框选", "手填", "导入"])
        e_collect.setCurrentText(getattr(task, 'collect_method', '拾取'))
        
        # 【核心改造：本地验收方式改为多选 CheckBox】
        verify_lay = QHBoxLayout()
        verify_opts = [("定位", "exists"), ("可见", "visible"), ("可点", "clickable"), ("可输", "editable"), ("可读", "text_readable")]
        checkboxes = []
        
        old_vals = task.verify_mode.split(',') if task.verify_mode else []
        # 向下兼容历史单选词
        if "click" in old_vals or task.verify_mode in ["仅定位", "可点击", "点击后状态变化", "点击"]: old_vals.extend(["exists", "visible", "clickable"])
        if "input" in old_vals or task.verify_mode in ["可输入", "输入"]: old_vals.extend(["exists", "visible", "editable"])
        if "read" in old_vals or task.verify_mode in ["读文本", "读属性", "状态监看", "读取"]: old_vals.extend(["exists", "text_readable"])
        
        for cn, en in verify_opts:
            cb = QCheckBox(f"{cn}({en})")
            cb.setProperty("en_val", en)
            if en in old_vals or (not old_vals and en == "exists"):
                cb.setChecked(True)
            checkboxes.append(cb)
            verify_lay.addWidget(cb)
            
        e_sel = QLineEdit(task.final_selector) 
        e_sel.setPlaceholderText("留空即可，将在 AI 验收通过后回填")
        
        lay.addRow("名字 (必填):", e_name); lay.addRow("备注说明:", e_hint)
        lay.addRow("类型 (What, 本地):", e_type); lay.addRow("角色 (Why, 送AI):", e_role)
        lay.addRow("采集方式:", e_collect); lay.addRow("验收项 (本地多选):", verify_lay)
        lay.addRow("最终选择器:", e_sel)
        
        btn_save = QPushButton("保存")
        btn_save.clicked.connect(lambda: [self._save_form(task, e_name.text(), e_hint.text(), e_type.currentData() or e_type.currentText(), e_role.currentData() or e_role.currentText(), e_collect.currentText(), ",".join([cb.property("en_val") for cb in checkboxes if cb.isChecked()]), e_sel.text(), is_new), dlg.accept()])
        lay.addRow("", btn_save); dlg.exec()

    def _save_form(self, task, name, hint, typ, role, collect, verify, sel, is_new):
        if not name.strip(): return QMessageBox.warning(self, "错误", "名字不能为空！")
        task.name, task.hint, task.type, task.role, task.collect_method, task.verify_mode, task.final_selector = name.strip(), hint.strip(), typ.strip(), role.strip(), collect.strip(), verify.strip(), sel.strip()
        if is_new: self.payload.tasks.append(task)
        self.db.save_payload(self.payload); self.refresh_lists()

    def delete_task_by_id(self, task_id):
        if QMessageBox.question(self, "确认删除", "确认删除该节点吗？") == QMessageBox.StandardButton.Yes:
            self.payload.tasks = [t for t in self.payload.tasks if t.id != task_id]
            self.db.save_payload(self.payload); self.refresh_lists()

    def batch_delete_tasks(self):
        _, stat = self._get_active_table()
        if not stat: return
        to_del = [t for t in self.payload.tasks if t.checked and t.status == stat]
        if not to_del: return QMessageBox.warning(self, "提示", "当前车间没有勾选任何节点！")
        if QMessageBox.question(self, "确认删除", f"删除这 {len(to_del)} 个节点？") == QMessageBox.StandardButton.Yes:
            self.payload.tasks = [t for t in self.payload.tasks if not (t.checked and t.status == stat)]
            self.db.save_payload(self.payload); self.refresh_lists()

    def show_preview_by_id(self, task_id):
        task = next((t for t in self.payload.tasks if t.id == task_id), None)
        if not task or not task.raw_path: return QMessageBox.warning(self, "为空", "无原始命中！")
        self.preview_dialog = QDialog(self)
        self.preview_dialog.setWindowTitle(f"原始命中预览 - {task.name}")
        lay = QVBoxLayout(self.preview_dialog)
        
        # 【核心修复】：使用 setPlainText 强制显示纯文本源码，防止 HTML 被渲染成按钮
        edit = QTextEdit()
        edit.setPlainText(task.raw_html)
        edit.setReadOnly(True)
        lay.addWidget(edit)
        
        # 【新增功能】：一键复制原始代码按钮
        btn_copy = QPushButton("📋 一键复制原始 HTML 代码")
        btn_copy.setStyleSheet("background-color: #e3f2fd; font-weight: bold; padding: 8px;")
        btn_copy.clicked.connect(lambda: [QApplication.clipboard().setText(edit.toPlainText()), self.update_status("✅ 原始代码已复制到剪贴板", "green")])
        lay.addWidget(btn_copy)
        
        # 【新增】：双向漫游的上下层钻取
        btn_lay = QHBoxLayout()
        btn_up = QPushButton("↑ 向上爬一层 (父节点)"); btn_up.clicked.connect(lambda: self.crawl_up(task)); btn_lay.addWidget(btn_up)
        btn_down = QPushButton("↓ 向下钻一层 (首个子节点)"); btn_down.clicked.connect(lambda: self.crawl_down(task)); btn_lay.addWidget(btn_down)
        lay.addLayout(btn_lay)
        
        self.preview_dialog.exec()

    def crawl_up(self, task):
        if not task.raw_path: return
        task.raw_path += "/.."
        # 核心修复：增加 try-catch 护盾和 null 判定，防止爬到顶层 <html> 之外导致 worker 线程崩溃
        js = f"""(() => {{ 
            try {{ 
                let n = document.evaluate('{task.raw_path}', document, null, 9, null).singleNodeValue; 
                return n ? n.outerHTML : '❌ 漫游越界：已经爬到最顶层或找不到对应父节点！'; 
            }} catch(e) {{ 
                return '❌ XPath解析错误: ' + e.message; 
            }} 
        }})()"""
        self.worker.cmd_queue.put(("CRAWL_NODE", js))
        self._current_preview_task = task

    # 【新增功能】：向下钻一层（获取 firstElementChild）
    def crawl_down(self, task):
        if not task.raw_path: return
        task.raw_path += "/*[1]"
        # 核心修复：增加 try-catch 护盾和 null 判定，防止钻到底层无子节点时导致 worker 线程崩溃
        js = f"""(() => {{ 
            try {{ 
                let n = document.evaluate('{task.raw_path}', document, null, 9, null).singleNodeValue; 
                return n ? n.outerHTML : '❌ 漫游越界：当前节点内部已经没有更深层的子标签了！'; 
            }} catch(e) {{ 
                return '❌ XPath解析错误: ' + e.message; 
            }} 
        }})()"""
        self.worker.cmd_queue.put(("CRAWL_NODE", js))
        self._current_preview_task = task

    def on_parent_crawled(self, html):
        if self.preview_dialog: self.preview_dialog.accept()
        task = getattr(self, "_current_preview_task", None)
        if task:
            task.raw_html = html[:3000] + "...(截断)" if len(html) > 3000 else html
            self.db.save_payload(self.payload); self.show_preview_by_id(task.id)

    def open_api_settings(self):
        settings = self.db.load_api_settings()
        dialog = QDialog(self)
        dialog.setWindowTitle("⚙️ API 配置与测试")
        lay = QFormLayout(dialog)
        ek, eu, em = QLineEdit(settings.get('api_key', '')), QLineEdit(settings.get('base_url', '')), QLineEdit(settings.get('model_name', ''))
        ek.setEchoMode(QLineEdit.EchoMode.Password)
        lay.addRow("API Key:", ek); lay.addRow("Base URL:", eu); lay.addRow("Model:", em)
        bt, bs = QPushButton("测试接口"), QPushButton("💾 保存配置")
        bt.clicked.connect(lambda: self.test_api(ek.text(), eu.text(), em.text()))
        bs.clicked.connect(lambda: [self.db.save_api_settings(ek.text(), eu.text(), em.text()), dialog.accept()])
        lay.addRow(bt, bs); dialog.exec()

    def test_api(self, key, url, model):
        try:
            resp = requests.post(url.strip().rstrip('/') + '/chat/completions', headers={"Authorization": f"Bearer {key.strip()}"}, json={"model": model.strip(), "messages": [{"role": "user", "content": "你好，请回复OK"}]}, timeout=10)
            if resp.status_code == 200: QMessageBox.information(self, "成功", "通讯正常！")
            else: QMessageBox.critical(self, "失败", f"状态码: {resp.status_code}")
        except Exception as e: QMessageBox.critical(self, "异常", str(e))
        
    def open_history(self): HistoryDialog(self.db, self).exec()

    def clear_tasks(self):
        if QMessageBox.question(self, "确认清空", "这会删除当前项目的所有节点，确定吗？") == QMessageBox.StandardButton.Yes:
            self.payload.tasks.clear()
            self.db.save_payload(self.payload)
            self.refresh_lists()

if __name__ == "__main__":
    app = QApplication(sys.argv); win = WebTiquConsole(); win.show(); sys.exit(app.exec())