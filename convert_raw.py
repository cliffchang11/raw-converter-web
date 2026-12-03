#!/usr/bin/env python3
# -*- coding: utf-8 -*-

import os
import sys
import shutil
import subprocess
import time
import argparse
import threading
import json
import webbrowser
import zipfile
import uuid
import re
from pathlib import Path
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import photo_organizer

# ANSI 顏色碼，用於美化終端輸出
class Color:
    GREEN = '\033[92m'
    BLUE = '\033[94m'
    YELLOW = '\033[93m'
    RED = '\033[91m'
    BOLD = '\033[1m'
    UNDERLINE = '\033[4m'
    END = '\033[0m'

# --- 全域狀態管理，用於 Web UI 的多執行緒同步 ---
class ConversionState:
    def __init__(self):
        self.is_running = False
        self.total_files = 0
        self.current_index = 0
        self.current_file = ""
        self.success_count = 0
        self.fail_count = 0
        self.saved_space = 0
        self.elapsed_time = 0.0
        self.start_time = 0.0
        self.raw_files = []
        self.stop_requested = False
        self.error_message = ""
        self.lock = threading.Lock()

# 多工狀態字典與鎖
tasks = {
    "local": ConversionState()
}
tasks_lock = threading.Lock()

def get_state(task_id):
    if not task_id:
        task_id = "local"
    with tasks_lock:
        if task_id not in tasks:
            tasks[task_id] = ConversionState()
        return tasks[task_id]

state = tasks["local"]

def print_banner():
    banner = f"""
{Color.BLUE}{Color.BOLD}=============================================================
             RAW 檔案批量轉檔工具 (保留 EXIF 資訊)
============================================================={Color.END}
    """
    print(banner)

def check_dependencies(output_format):
    """檢查系統上是否安裝了必要的工具"""
    missing = []
    
    # 檢查 exiftool
    if not shutil.which('exiftool'):
        missing.append(("exiftool", "用於複製與寫入照片中繼資料（拍攝時間、地點等）。\n安裝指令：sudo apt update && sudo apt install exiftool"))
        
    # 檢查 heif-enc (如果選擇 HEIF 格式)
    if output_format == 'heif' and not shutil.which('heif-enc'):
        missing.append(("libheif-examples (heif-enc)", "用於將照片壓縮為 HEIF/HEIC 格式。\n安裝指令：sudo apt update && sudo apt install libheif-examples"))
        
    if missing:
        print(f"\n{Color.RED}{Color.BOLD}❌ 偵測到遺失必要的系統工具：{Color.END}")
        for tool, desc in missing:
            print(f"\n{Color.BOLD}• {tool}{Color.END}:\n{desc}")
        print(f"\n{Color.YELLOW}請先在終端機執行上述安裝指令，安裝完成後重新執行此腳本。{Color.END}\n")
        sys.exit(1)

def get_raw_files(source_dir):
    """遞迴掃描目錄下的所有 RAW 檔案"""
    raw_extensions = {'.arw', '.cr2', '.cr3', '.nef', '.dng', '.orf', '.raf', '.rw2', '.pef', '.sr2', '.mef'}
    raw_files = []
    
    for root, _, files in os.walk(source_dir):
        for file in files:
            ext = os.path.splitext(file)[1].lower()
            if ext in raw_extensions:
                raw_files.append(Path(root) / file)
                
    # 排序確保轉換順序一致
    raw_files.sort()
    return raw_files

def run_exiftool_args(args, stdout_file=None, timeout=30):
    """
    透過臨時 UTF-8 .args 檔案執行 ExifTool，以完美且安全地支援 Windows 與 Linux 上的 Unicode 路徑。
    """
    import tempfile
    import os
    
    fd, temp_path = tempfile.mkstemp(suffix='.args')
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as f:
            for arg in args:
                f.write(f"{arg}\n")
                
        cmd = ['exiftool', '-charset', 'filename=utf8', '-@', temp_path]
        
        kwargs = {
            'timeout': timeout,
        }
        if sys.platform == 'win32':
            kwargs['creationflags'] = subprocess.CREATE_NO_WINDOW
            
        if stdout_file:
            with open(stdout_file, 'wb') as out_f:
                res = subprocess.run(cmd, stdout=out_f, stderr=subprocess.PIPE, **kwargs)
        else:
            res = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, **kwargs)
            
        return res
    finally:
        try:
            os.unlink(temp_path)
        except Exception:
            pass


def convert_single_raw(raw_path, dest_path, output_format, mode, quality=85):
    """轉換單張 RAW 照片，並完美複製 EXIF"""
    temp_jpg = dest_path.with_suffix('.temp.jpg')
    success = False
    last_err = ""
    
    try:
        raw_posix = raw_path.as_posix()
        dest_posix = dest_path.as_posix()
        temp_jpg_posix = temp_jpg.as_posix()

        # --- 提取內嵌預覽圖 (極速且保留相機原廠發色) ---
        # 優先嘗試提取 JpgFromRaw (Nikon, Sony, Canon 等常用)
        res = run_exiftool_args(['-b', '-JpgFromRaw', raw_posix], stdout_file=temp_jpg)
        if res.returncode == 0 and temp_jpg.exists() and temp_jpg.stat().st_size > 50 * 1024:
            success = True
        else:
            if res.stderr:
                last_err = res.stderr.decode('utf-8', errors='ignore').strip()
            
        # 如果檔案大小太小，說明沒有 JpgFromRaw，嘗試 PreviewImage (Canon CR3, Sony 等常用)
        if not success:
            res = run_exiftool_args(['-b', '-PreviewImage', raw_posix], stdout_file=temp_jpg)
            if res.returncode == 0 and temp_jpg.exists() and temp_jpg.stat().st_size > 50 * 1024:
                success = True
            else:
                if res.stderr:
                    last_err = res.stderr.decode('utf-8', errors='ignore').strip()
                
        # 依然失敗的話，嘗試 ThumbnailImage
        if not success:
            res = run_exiftool_args(['-b', '-ThumbnailImage', raw_posix], stdout_file=temp_jpg)
            if res.returncode == 0 and temp_jpg.exists() and temp_jpg.stat().st_size > 10 * 1024:
                success = True
            else:
                if res.stderr:
                    last_err = res.stderr.decode('utf-8', errors='ignore').strip()

        # 檢查最後是否提取成功
        if success and temp_jpg.exists() and temp_jpg.stat().st_size > 50 * 1024:
            pass
        else:
            if temp_jpg.exists():
                temp_jpg.unlink()
            err_msg = f"無法提取內置預覽圖。ExifTool 錯誤：{last_err}" if last_err else "無法從 RAW 檔中提取出任何有效的內置預覽圖"
            return False, err_msg


        # --- 轉檔至最終目標格式 ---
        if success:
            if output_format == 'jpg':
                if dest_path.exists():
                    dest_path.unlink()
                temp_jpg.rename(dest_path)
            elif output_format == 'heif':
                if dest_path.exists():
                    dest_path.unlink()
                cmd = ['heif-enc', '-q', str(quality), temp_jpg_posix, '-o', dest_posix]
                res = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                if temp_jpg.exists():
                    temp_jpg.unlink()
                if res.returncode != 0 or not dest_path.exists():
                    return False, "HEIF 編碼失敗"

            # --- 複製 EXIF 資訊 (關鍵步驟) ---
            res_exif = run_exiftool_args([
                '-overwrite_original',
                '-TagsFromFile',
                raw_posix,
                '-all:all>all:all',
                '-unsafe',
                dest_posix
            ])
            if res_exif.returncode != 0:
                return True, "照片轉換成功，但 EXIF 複製過程中出現警告"
            
            return True, "成功"
            
    except Exception as e:
        if temp_jpg.exists():
            temp_jpg.unlink()
        return False, str(e)
        
    return False, "未知錯誤"

def format_size(size_bytes):
    """格式化檔案大小"""
    for unit in ['B', 'KB', 'MB', 'GB']:
        if size_bytes < 1024.0:
            return f"{size_bytes:.2f} {unit}"
        size_bytes /= 1024.0
    return f"{size_bytes:.2f} TB"

def select_directory_gui(title="選擇資料夾"):
    # 0. 優先嘗試 Windows 原生對話框 (PowerShell)
    if sys.platform == 'win32' or os.name == 'nt':
        try:
            import subprocess
            ps_cmd = (
                "[System.Reflection.Assembly]::LoadWithPartialName('System.Windows.Forms') | Out-Null;"
                "$dialog = New-Object System.Windows.Forms.FolderBrowserDialog;"
                f"$dialog.Description = '{title}';"
                "$dialog.ShowNewFolderButton = $true;"
                "if ($dialog.ShowDialog() -eq [System.Windows.Forms.DialogResult]::OK) {"
                "    Write-Output $dialog.SelectedPath"
                "}"
            )
            result = subprocess.run(
                ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", ps_cmd],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True
            )
            if result.returncode == 0:
                path = result.stdout.strip()
                if path:
                    return path
        except Exception as e:
            print(f"Windows PowerShell 彈窗失敗: {e}", flush=True)

    # 1. 優先嘗試使用 zenity (Linux 桌面標準工具)
    try:
        import subprocess
        env = os.environ.copy()
        result = subprocess.run(
            ["zenity", "--file-selection", "--directory", f"--title={title}"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=env
        )
        if result.returncode == 0:
            path = result.stdout.strip()
            if path:
                return path
    except Exception as e:
        print(f"Zenity 失敗: {e}", flush=True)
        
    # 2. 備用：tkinter
    try:
        import tkinter as tk
        from tkinter import filedialog
        root = tk.Tk()
        root.withdraw()
        root.attributes('-topmost', True)
        path = filedialog.askdirectory(title=title)
        root.destroy()
        if path:
            return path
    except Exception as e:
        print(f"Tkinter 失敗: {e}", flush=True)
        
    return None

def parse_multipart_streaming(rfile, boundary_str, raw_dir, content_length):
    boundary = b"--" + boundary_str.encode('utf-8')
    boundary_pattern = b"\r\n" + boundary
    
    buffer = bytearray()
    chunk_size = 65536
    total_read = 0
    
    def fill_buffer():
        nonlocal total_read
        if total_read >= content_length:
            return False
        to_read = min(chunk_size, content_length - total_read)
        chunk = rfile.read(to_read)
        if not chunk:
            return False
        buffer.extend(chunk)
        total_read += len(chunk)
        return True

    # 讀取首個 chunk
    fill_buffer()
    
    # 尋找第一個 boundary
    idx = buffer.find(boundary)
    if idx == -1:
        return []
    
    buffer = buffer[idx:]
    raw_file_paths = []
    
    while True:
        # 當 buffer 太短時，補足長度
        if len(buffer) < len(boundary) + 4:
            if not fill_buffer() and len(buffer) < len(boundary):
                break
                
        if buffer.startswith(boundary + b"--"):
            break
            
        if not buffer.startswith(boundary):
            # 未對齊，尋找下一個 boundary
            idx = buffer.find(boundary)
            if idx == -1:
                if not fill_buffer():
                    break
                continue
            buffer = buffer[idx:]
            continue
            
        # 尋找檔頭的結尾
        h_end = buffer.find(b"\r\n\r\n")
        while h_end == -1:
            if not fill_buffer():
                break
            h_end = buffer.find(b"\r\n\r\n")
            
        if h_end == -1:
            break
            
        header_bytes = buffer[len(boundary):h_end]
        headers_str = header_bytes.decode('utf-8', errors='ignore')
        
        filename = None
        if "filename=" in headers_str:
            filename_match = re.search(r'filename="([^"]+)"', headers_str)
            if filename_match:
                filename = filename_match.group(1)
                
        # 從 buffer 中移除已處理的 boundary 與檔頭
        buffer = buffer[h_end + 4:]
        
        out_f = None
        if filename:
            filename = Path(filename).name
            filepath = raw_dir / filename
            out_f = open(filepath, 'wb')
            raw_file_paths.append(filepath)
            
        # 讀取區塊內容直到遇到 boundary_pattern
        part_done = False
        while not part_done:
            needed = len(boundary_pattern) + 16
            if len(buffer) < needed:
                if not fill_buffer():
                    # 串流結束，寫入所有剩餘內容
                    if out_f and buffer:
                        out_f.write(buffer)
                    buffer = bytearray()
                    part_done = True
                    break
            
            b_idx = buffer.find(boundary_pattern)
            if b_idx != -1:
                if out_f:
                    out_f.write(buffer[:b_idx])
                # 跳過 b"\r\n" 前綴，將 boundary 保留給下一輪判斷
                buffer = buffer[b_idx + 2:]
                part_done = True
            else:
                # 寫入 buffer 中的安全區段
                write_len = len(buffer) - len(boundary_pattern)
                if write_len > 0:
                    if out_f:
                        out_f.write(buffer[:write_len])
                    buffer = buffer[write_len:]
                else:
                    if not fill_buffer():
                        if out_f and buffer:
                            out_f.write(buffer)
                        buffer = bytearray()
                        part_done = True
                        break
                        
        if out_f:
            out_f.close()
            
    return raw_file_paths

# --- Web UI 後端實現 ---
class WebRequestHandler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        # 關閉連線日誌，避免大量 API 請求刷屏
        pass

    def do_GET(self):
        # 解析路徑與 Query Params
        path_parts = self.path.split('?', 1)
        route = path_parts[0]
        query_params = {}
        if len(path_parts) > 1:
            for param in path_parts[1].split('&'):
                if '=' in param:
                    k, v = param.split('=', 1)
                    query_params[k] = v

        if route == '/' or route == '/index.html':
            self.send_response(200)
            self.send_header('Content-Type', 'text/html; charset=utf-8')
            self.end_headers()
            try:
                html_path = Path(__file__).parent / 'index.html'
                with open(html_path, 'r', encoding='utf-8') as f:
                    self.wfile.write(f.read().encode('utf-8'))
            except Exception as e:
                self.wfile.write(f"<h1>找不到 index.html</h1><p>{str(e)}</p>".encode('utf-8'))
        elif route == '/favicon.png':
            self.send_response(200)
            self.send_header('Content-Type', 'image/png')
            self.end_headers()
            try:
                fav_path = Path(__file__).parent / 'favicon.png'
                if fav_path.exists():
                    with open(fav_path, 'rb') as f:
                        self.wfile.write(f.read())
                else:
                    self.wfile.write(b"")
            except Exception:
                pass

        elif route == '/favicon.ico':
            self.send_response(200)
            self.send_header('Content-Type', 'image/x-icon')
            self.end_headers()
            try:
                ico_path = Path(__file__).parent / 'favicon.ico'
                if ico_path.exists():
                    with open(ico_path, 'rb') as f:
                        self.wfile.write(f.read())
            except Exception:
                pass

        elif route == '/vercel_organizer.js':
            self.send_response(200)
            self.send_header('Content-Type', 'application/javascript; charset=utf-8')
            self.end_headers()
            try:
                js_path = Path(__file__).parent / 'vercel_organizer.js'
                with open(js_path, 'rb') as f:
                    self.wfile.write(f.read())
            except Exception:
                pass

        elif route == '/api/progress':
            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.end_headers()
            
            task_id = query_params.get('task_id', 'local')
            current_state = get_state(task_id)
            
            with current_state.lock:
                current_elapsed = 0.0
                if current_state.is_running and current_state.start_time > 0:
                    current_elapsed = time.time() - current_state.start_time
                else:
                    current_elapsed = current_state.elapsed_time

                res = {
                    "is_running": current_state.is_running,
                    "total_files": current_state.total_files,
                    "current_index": current_state.current_index,
                    "current_file": current_state.current_file,
                    "success_count": current_state.success_count,
                    "fail_count": current_state.fail_count,
                    "saved_space": current_state.saved_space,
                    "saved_space_formatted": format_size(current_state.saved_space),
                    "elapsed_time": round(current_elapsed, 1),
                    "error_message": current_state.error_message
                }
            self.wfile.write(json.dumps(res).encode('utf-8'))
            
        elif route == '/api/organizer/progress':
            org = photo_organizer.organizer_state
            with org.lock:
                current_elapsed = (
                    time.time() - org.start_time
                    if org.is_running and org.start_time > 0
                    else org.elapsed_time
                )
                res = {
                    "is_running": org.is_running,
                    "total_files": org.total_files,
                    "current_index": org.current_index,
                    "current_file": org.current_file,
                    "success_count": org.success_count,
                    "fail_count": org.fail_count,
                    "elapsed_time": round(current_elapsed, 1),
                    "error_message": org.error_message,
                    "dest_dir": org.dest_dir,
                    "operation": org.operation,
                }
            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.end_headers()
            self.wfile.write(json.dumps(res).encode('utf-8'))

        elif route == '/api/download_zip':
            task_id = query_params.get('task_id')
            if not task_id:
                self.send_error(400, "Missing task_id")
                return
                
            task_dir = Path(f"./web_uploads/{task_id}").resolve()
            converted_dir = task_dir / "converted"
            zip_path = task_dir / "converted_images.zip"
            
            # 若背景尚未封裝好 ZIP，在此進行備用封裝
            if not zip_path.exists() and converted_dir.exists():
                try:
                    with zipfile.ZipFile(zip_path, 'w', zipfile.ZIP_DEFLATED) as zipf:
                        for f in converted_dir.glob('*'):
                            if f.is_file() and f.suffix.lower() in ['.jpg', '.heic', '.jpeg']:
                                zipf.write(f, f.name)
                except Exception as e:
                    self.send_error(500, f"Zip compression failed: {str(e)}")
                    return
            
            if not zip_path.exists():
                self.send_error(404, "No converted files found to download")
                return
                
            self.send_response(200)
            self.send_header('Content-Type', 'application/zip')
            self.send_header('Content-Disposition', f'attachment; filename="converted_images_{task_id[:8]}.zip"')
            self.send_header('Content-Length', str(zip_path.stat().st_size))
            self.end_headers()
            
            try:
                with open(zip_path, 'rb') as f:
                    self.wfile.write(f.read())
            except Exception:
                pass
                
            # 背景清理臨時目錄
            def cleanup_task():
                time.sleep(5)
                try:
                    if task_dir.exists():
                        shutil.rmtree(task_dir)
                except Exception:
                    pass
            t = threading.Thread(target=cleanup_task)
            t.daemon = True
            t.start()
        else:
            self.send_error(404)

    def do_POST(self):
        # 解析路徑與 Query Params
        path_parts = self.path.split('?', 1)
        route = path_parts[0]
        query_params = {}
        if len(path_parts) > 1:
            for param in path_parts[1].split('&'):
                if '=' in param:
                    k, v = param.split('=', 1)
                    query_params[k] = v

        content_length = int(self.headers.get('Content-Length', 0))
        
        if route == '/api/upload':
            content_type = self.headers.get('Content-Type', '')
            if 'multipart/form-data' not in content_type:
                self.send_response(400)
                self.end_headers()
                self.wfile.write(json.dumps({"success": False, "message": "Invalid Content-Type"}).encode('utf-8'))
                return
                
            # 建立任務目錄
            task_id = str(uuid.uuid4())
            task_dir = Path(f"./web_uploads/{task_id}").resolve()
            raw_dir = task_dir / "raw"
            converted_dir = task_dir / "converted"
            raw_dir.mkdir(parents=True, exist_ok=True)
            converted_dir.mkdir(parents=True, exist_ok=True)

            # 解析 boundary
            boundary_str = content_type.split("boundary=")[1]
            
            # 使用記憶體友善的串流寫入
            raw_file_paths = parse_multipart_streaming(self.rfile, boundary_str, raw_dir, content_length)
            
            if not raw_file_paths:
                self.send_response(200)
                self.send_header('Content-Type', 'application/json')
                self.end_headers()
                self.wfile.write(json.dumps({"success": False, "message": "上傳的照片檔案為空！"}).encode('utf-8'))
                return

            # 初始化並啟動此 task_id 任務
            current_state = get_state(task_id)
            with current_state.lock:
                current_state.raw_files = raw_file_paths
                current_state.total_files = len(raw_file_paths)
                
                # 重設狀態
                current_state.is_running = True
                current_state.stop_requested = False
                current_state.current_index = 0
                current_state.current_file = ""
                current_state.success_count = 0
                current_state.fail_count = 0
                current_state.saved_space = 0
                current_state.start_time = time.time()
                current_state.elapsed_time = 0.0
                current_state.error_message = ""
                
            # 從 query_params 取得轉檔設定
            output_format = query_params.get('output_format', 'jpg')
            mode = query_params.get('mode', 'preview')
            quality = int(query_params.get('quality', 85))
            use_time_prefix = query_params.get('use_time_prefix', 'false').lower() == 'true'
            
            # 啟動轉檔執行緒
            t = threading.Thread(target=background_conversion_thread, args=(raw_dir, converted_dir, output_format, mode, quality, use_time_prefix, task_id))
            t.daemon = True
            t.start()
            
            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.end_headers()
            self.wfile.write(json.dumps({
                "success": True, 
                "task_id": task_id, 
                "total_files": len(raw_file_paths),
                "message": "上傳成功，背景轉檔已啟動！"
            }).encode('utf-8'))
            return

        # 讀取 POST JSON 數據 (用於其他 API)
        post_data = self.rfile.read(content_length)
        try:
            params = json.loads(post_data.decode('utf-8')) if post_data else {}
        except Exception:
            params = {}

        if route == '/api/choose_directory':
            title = params.get('title', '選擇資料夾')
            path = select_directory_gui(title)
            response_data = {}
            if path:
                response_data = {"success": True, "path": path}
            else:
                response_data = {"success": False, "message": "使用者取消選取"}
            
            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.end_headers()
            self.wfile.write(json.dumps(response_data).encode('utf-8'))

        elif route == '/api/scan':
            source_input = params.get('source_dir', '').strip()
            if not source_input:
                source_dir = Path.cwd()
            else:
                source_dir = Path(source_input).expanduser().resolve()

            response_data = {}
            if not source_dir.exists() or not source_dir.is_dir():
                response_data = {"success": False, "message": "此路徑不存在，或者不是一個有效的資料夾！"}
            else:
                raw_files = get_raw_files(source_dir)
                total_size = sum(f.stat().st_size for f in raw_files)
                with state.lock:
                    state.raw_files = raw_files
                    state.total_files = len(raw_files)
                    
                response_data = {
                    "success": True,
                    "total_files": len(raw_files),
                    "total_size": total_size,
                    "total_size_formatted": format_size(total_size),
                    "source_dir": str(source_dir)
                }

            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.end_headers()
            self.wfile.write(json.dumps(response_data).encode('utf-8'))

        elif route == '/api/start':
            source_input = params.get('source_dir', '').strip()
            dest_input = params.get('dest_dir', '').strip()
            output_format = params.get('output_format', 'jpg')
            mode = params.get('mode', 'preview')
            quality = int(params.get('quality', 85))
            use_time_prefix = params.get('use_time_prefix', False)

            source_dir = Path(source_input).expanduser().resolve()
            if not dest_input:
                dest_dir = source_dir / "converted_images"
            else:
                dest_dir = Path(dest_input).expanduser().resolve()

            # 檢查依賴環境
            missing = []
            if not shutil.which('exiftool'):
                missing.append("exiftool")
            if output_format == 'heif' and not shutil.which('heif-enc'):
                missing.append("heif-enc")

            if missing:
                self.send_response(200)
                self.send_header('Content-Type', 'application/json')
                self.end_headers()
                self.wfile.write(json.dumps({
                    "success": False,
                    "message": f"系統缺少必要的轉換組件: {', '.join(missing)}。請參考報告進行安裝。"
                }).encode('utf-8'))
                return

            with state.lock:
                if state.is_running:
                    self.send_response(200)
                    self.send_header('Content-Type', 'application/json')
                    self.end_headers()
                    self.wfile.write(json.dumps({"success": False, "message": "轉檔任務已在背景運行中！"}).encode('utf-8'))
                    return
                
                # 重設狀態
                state.is_running = True
                state.stop_requested = False
                state.current_index = 0
                state.current_file = ""
                state.success_count = 0
                state.fail_count = 0
                state.saved_space = 0
                state.start_time = time.time()
                state.elapsed_time = 0.0
                state.error_message = ""

            # 啟動後端轉檔執行緒
            t = threading.Thread(target=background_conversion_thread, args=(source_dir, dest_dir, output_format, mode, quality, use_time_prefix, "local"))
            t.daemon = True
            t.start()

            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.end_headers()
            self.wfile.write(json.dumps({"success": True, "message": "轉檔任務已成功啟動！"}).encode('utf-8'))

        elif route == '/api/stop':
            task_id = query_params.get('task_id', 'local')
            current_state = get_state(task_id)
            with current_state.lock:
                current_state.stop_requested = True
            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.end_headers()
            self.wfile.write(json.dumps({"success": True, "message": "已成功送出終止請求！"}).encode('utf-8'))

        elif route == '/api/organizer/scan':
            source_input = params.get('source_dir', '').strip()
            dest_input = params.get('dest_dir', '').strip()
            distance_m = float(params.get('distance_m', 1000))
            min_photos = int(params.get('min_photos', 3))
            allow_network = bool(params.get('allow_network', True))

            if not source_input:
                response_data = {"success": False, "message": "請選擇或輸入來源資料夾路徑！"}
            else:
                source_dir = Path(source_input).expanduser().resolve()
                dest_dir = Path(dest_input).expanduser().resolve() if dest_input else (source_dir / "organized_photos")
                if not source_dir.exists() or not source_dir.is_dir():
                    response_data = {"success": False, "message": "來源資料夾不存在，或者不是有效的資料夾！"}
                else:
                    response_data = photo_organizer.analyze_and_plan(
                        source_dir=source_dir,
                        dest_dir=dest_dir,
                        distance_m=distance_m,
                        min_photos=min_photos,
                        allow_network=allow_network,
                    )
                    response_data["dest_dir"] = str(dest_dir)

            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.end_headers()
            self.wfile.write(json.dumps(response_data, ensure_ascii=False).encode('utf-8'))

        elif route == '/api/organizer/start':
            dest_input = params.get('dest_dir', '').strip()
            operation = params.get('operation', 'copy')
            groups = params.get('groups', [])

            if not dest_input:
                response_data = {"success": False, "message": "缺少輸出資料夾路徑！"}
            elif not groups:
                response_data = {"success": False, "message": "沒有可整理的分類群組！"}
            else:
                org = photo_organizer.organizer_state
                with org.lock:
                    if org.is_running:
                        response_data = {"success": False, "message": "照片整理任務已在背景執行中！"}
                    else:
                        org.is_running = True
                        org.stop_requested = False
                        org.total_files = sum(len(g.get('files', [])) for g in groups)
                        org.current_index = 0
                        org.current_file = ""
                        org.success_count = 0
                        org.fail_count = 0
                        org.start_time = time.time()
                        org.elapsed_time = 0.0
                        org.error_message = ""
                        org.dest_dir = dest_input
                        org.operation = operation

                        t = threading.Thread(
                            target=photo_organizer.execute_organize_plan,
                            args=(groups, Path(dest_input), operation),
                        )
                        t.daemon = True
                        t.start()
                        response_data = {"success": True, "message": "照片整理任務已啟動！"}

            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.end_headers()
            self.wfile.write(json.dumps(response_data, ensure_ascii=False).encode('utf-8'))

        elif route == '/api/organizer/stop':
            org = photo_organizer.organizer_state
            with org.lock:
                org.stop_requested = True
            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.end_headers()
            self.wfile.write(json.dumps({"success": True, "message": "已送出停止整理請求！"}).encode('utf-8'))
        else:
            self.send_error(404)

def background_conversion_thread(source_dir, dest_dir, output_format, mode, quality, use_time_prefix, task_id="local"):
    import traceback
    dest_dir.mkdir(parents=True, exist_ok=True)
    current_state = get_state(task_id)
    
    try:
        with current_state.lock:
            files_to_process = list(current_state.raw_files)
            current_state.total_files = len(files_to_process)
        
        # DEBUG: 列出找到的檔案
        print(f"[DEBUG] Task {task_id}: source_dir={source_dir}, dest_dir={dest_dir}", flush=True)
        print(f"[DEBUG] Task {task_id}: files_to_process count={len(files_to_process)}", flush=True)
        for f in files_to_process:
            print(f"[DEBUG] Task {task_id}: file={f}, exists={f.exists()}", flush=True)
            
        for idx, raw_path in enumerate(files_to_process, 1):
            with current_state.lock:
                if current_state.stop_requested:
                    current_state.is_running = False
                    current_state.elapsed_time = time.time() - current_state.start_time
                    current_state.error_message = "任務已被使用者手動取消"
                    return
                current_state.current_index = idx
                current_state.current_file = raw_path.name

            # 1. 取得拍攝時間並建立檔名前綴
            time_prefix = ""
            if use_time_prefix:
                try:
                    cmd = ['exiftool', '-charset', 'filename=utf8', '-s3', '-DateTimeOriginal', '-@', '-']
                    res = subprocess.run(cmd, input=f"{raw_path}\n".encode('utf-8'),
                                         stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
                    dt_str = res.stdout.decode('utf-8', errors='ignore').strip()
                    if dt_str:
                        clean_dt = "".join(c for c in dt_str if c.isdigit())
                        if len(clean_dt) >= 14:
                            time_prefix = f"{clean_dt[:8]}_{clean_dt[8:14]}_"
                except Exception:
                    pass

            rel_path = raw_path.relative_to(source_dir)
            new_stem = f"{time_prefix}{rel_path.stem}"
            dest_path = dest_dir / rel_path.with_name(new_stem).with_suffix('.' + ('heic' if output_format == 'heif' else 'jpg'))
            dest_path.parent.mkdir(parents=True, exist_ok=True)
            
            raw_size = raw_path.stat().st_size
            success, message = convert_single_raw(raw_path, dest_path, output_format, mode, quality)
            
            with current_state.lock:
                if success:
                    current_state.success_count += 1
                    dest_size = dest_path.stat().st_size
                    current_state.saved_space += max(0, raw_size - dest_size)
                else:
                    current_state.fail_count += 1
                    current_state.error_message = f"檔案 {raw_path.name} 轉換失敗: {message}"
                    print(f"[ERROR] Task {task_id} - File {raw_path.name} failed: {message}", flush=True)

        # 網頁版轉換完成，直接在背景封裝為 ZIP 壓縮檔，避免點選下載按鈕時在主執行緒卡頓
        if task_id != "local" and current_state.success_count > 0:
            with current_state.lock:
                current_state.current_file = "正在封裝轉檔相片為 ZIP 壓縮檔..."
            try:
                task_dir = dest_dir.parent
                zip_path = task_dir / "converted_images.zip"
                if dest_dir.exists():
                    with zipfile.ZipFile(zip_path, 'w', zipfile.ZIP_DEFLATED) as zipf:
                        for f in dest_dir.glob('*'):
                            if f.is_file() and f.suffix.lower() in ['.jpg', '.heic', '.jpeg']:
                                zipf.write(f, f.name)
            except Exception as e:
                print(f"[ERROR] Task {task_id} 壓縮 ZIP 失敗: {e}", flush=True)
                    
        with current_state.lock:
            current_state.is_running = False
            current_state.elapsed_time = time.time() - current_state.start_time

    except Exception as e:
        tb_str = traceback.format_exc()
        print(f"[CRITICAL] Exception in background thread for task {task_id}:\n{tb_str}", flush=True)
        with current_state.lock:
            current_state.is_running = False
            current_state.elapsed_time = time.time() - current_state.start_time
            current_state.error_message = f"背景轉換執行緒發生異常: {str(e)}"

def start_periodic_cleanup():
    def cleanup_loop():
        time.sleep(30)  # 啟動後延遲 30 秒執行首次檢查
        while True:
            try:
                web_uploads = Path("./web_uploads")
                if web_uploads.exists():
                    now = time.time()
                    for item in web_uploads.iterdir():
                        if item.is_dir():
                            mtime = item.stat().st_mtime
                            # 若資料夾超過 30 分鐘未被修改，判定為過期並清理
                            if now - mtime > 1800:
                                shutil.rmtree(item)
                                print(f"[CLEANUP] Automatically removed expired task directory: {item.name}", flush=True)
            except Exception as e:
                print(f"[CLEANUP ERROR] {e}", flush=True)
            time.sleep(600)  # 每 10 分鐘檢查一次

    t = threading.Thread(target=cleanup_loop)
    t.daemon = True
    t.start()

def run_web_server(port=1234):
    start_periodic_cleanup()
    server = ThreadingHTTPServer(('127.0.0.1', port), WebRequestHandler)
    print(f"\n{Color.GREEN}{Color.BOLD}🚀 已在本地啟動 Web 服務！{Color.END}")
    print(f"請在瀏覽器中開啟: {Color.BLUE}{Color.UNDERLINE}http://localhost:{port}{Color.END}")
    print(f"您可以透過網頁直觀地選擇資料夾、格式與查看即時轉檔進度。")
    print(f"{Color.YELLOW}按下 Ctrl+C 可停止伺服器。{Color.END}\n")
    
    # 伺服器啟動完成，等待請求 (已關閉自動開啟 localhost 分頁)
        
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print(f"\n{Color.YELLOW}⚠️ 正在關閉 Web 伺服器...{Color.END}")
        server.server_close()
        print(f"{Color.GREEN}已安全關閉。{Color.END}\n")

# --- 原有的 Command Line 互動模式 ---
def run_cli_mode():
    print_banner()
    source_input = input(f"{Color.BOLD}1. 請輸入包含 RAW 照片的「來源資料夾」路徑 (預設為目前目錄):{Color.END} ").strip()
    if not source_input:
        source_dir = Path.cwd()
    else:
        source_dir = Path(source_input).expanduser().resolve()
        
    if not source_dir.exists() or not source_dir.is_dir():
        print(f"{Color.RED}❌ 來源路徑不存在或不是一個資料夾！{Color.END}")
        return

    print(f"\n正在掃描 {source_dir} 中的 RAW 照片...")
    raw_files = get_raw_files(source_dir)
    total_files = len(raw_files)
    
    if total_files == 0:
        print(f"{Color.YELLOW}⚠️ 找不到任何支援的 RAW 照片檔案！(.arw, .cr2, .cr3, .nef, .dng, .orf, .raf, .rw2, .pef){Color.END}\n")
        return
        
    print(f"找到 {Color.GREEN}{Color.BOLD}{total_files}{Color.END} 個 RAW 檔案。")

    default_dest = source_dir / "converted_images"
    dest_input = input(f"\n{Color.BOLD}2. 請輸入「輸出資料夾」路徑 (預設為 '{default_dest.name}'):{Color.END} ").strip()
    if not dest_input:
        dest_dir = default_dest
    else:
        dest_dir = Path(dest_input).expanduser().resolve()

    print(f"\n{Color.BOLD}3. 請選擇輸出格式：{Color.END}")
    print("   [1] JPEG (.jpg) - 相容性最好 (預設)")
    print("   [2] HEIF (.heic) - 節省高達 50% 空間，畫質佳")
    choice = input("   請輸入選項 (1 或 2): ").strip()
    output_format = 'heif' if choice == '2' else 'jpg'

    mode = 'preview'

    check_dependencies(output_format)
    dest_dir.mkdir(parents=True, exist_ok=True)
    
    print(f"\n{Color.GREEN}{Color.BOLD}開始批量轉換照片...{Color.END}")
    print(f"輸出格式: {output_format.upper()}")
    print("=" * 60)

    
    success_count = 0
    fail_count = 0
    total_saved_space = 0
    start_time = time.time()
    
    for idx, raw_path in enumerate(raw_files, 1):
        rel_path = raw_path.relative_to(source_dir)
        dest_path = dest_dir / rel_path.with_suffix('.' + ('heic' if output_format == 'heif' else 'jpg'))
        dest_path.parent.mkdir(parents=True, exist_ok=True)
        
        percent = (idx / total_files) * 100
        print(f"[{idx}/{total_files}] ({percent:.1f}%) 正在處理: {raw_path.name} ... ", end='', flush=True)
        
        raw_size = raw_path.stat().st_size
        item_start = time.time()
        
        success, message = convert_single_raw(raw_path, dest_path, output_format, mode)
        item_elapsed = time.time() - item_start
        
        if success:
            success_count += 1
            dest_size = dest_path.stat().st_size
            saved = raw_size - dest_size
            total_saved_space += max(0, saved)
            print(f"{Color.GREEN}成功{Color.END} ({format_size(raw_size)} -> {format_size(dest_size)}, 耗時 {item_elapsed:.2f}秒)")
        else:
            fail_count += 1
            print(f"{Color.RED}失敗 ({message}){Color.END}")

    elapsed_time = time.time() - start_time
    print("=" * 60)
    print(f"{Color.BOLD}轉換工作完成！{Color.END}")
    print(f"總耗時: {elapsed_time:.1f} 秒 (平均每張 {elapsed_time/total_files:.2f} 秒)")
    print(f"成功: {Color.GREEN}{success_count}{Color.END} 張 | 失敗: {Color.RED}{fail_count}{Color.END} 張")
    if success_count > 0:
        print(f"節省空間: {Color.BLUE}{Color.BOLD}{format_size(total_saved_space)}{Color.END}")
    print(f"所有已轉換的照片保存在: {dest_dir}")
    print("=" * 60)

# --- 入口函數 ---
def main():
    parser = argparse.ArgumentParser(description="RAW 檔案批量轉檔工具 (保留 EXIF 資訊)")
    parser.add_argument('--web', action='store_true', help='啟動本地網頁版 UI 介面')
    parser.add_argument('--port', type=int, default=1234, help='指定網頁伺服器埠號 (預設 1234)')
    args = parser.parse_args()

    if args.web:
        run_web_server(args.port)
    else:
        run_cli_mode()

if __name__ == '__main__':
    try:
        main()
    except KeyboardInterrupt:
        print(f"\n\n{Color.YELLOW}⚠️ 使用者中斷執行。{Color.END}\n")
        sys.exit(0)
