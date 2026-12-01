import unittest
import threading
import time
import json
import urllib.request
import urllib.parse
from pathlib import Path
import shutil
import os

from convert_raw import ThreadingHTTPServer, WebRequestHandler, get_state

class TestHybridConverterAPI(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # 啟動背景伺服器 (Port 8888)
        cls.port = 8888
        cls.server = ThreadingHTTPServer(('127.0.0.1', cls.port), WebRequestHandler)
        cls.server_thread = threading.Thread(target=cls.server.serve_forever)
        cls.server_thread.daemon = True
        cls.server_thread.start()
        print("\n[Test] Test server started on port 8888", flush=True)

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        print("[Test] Test server shut down", flush=True)

    def test_upload_conversion_download_cleanup_flow(self):
        # 1. 準備 multipart/form-data 資料來上傳 DNG 檔案
        raw_image_path = Path("/home/cliff/Desktop/Picture/test/IMG_1888.DNG")
        self.assertTrue(raw_image_path.exists(), "IMG_1888.DNG file must exist for this test")
        
        boundary = '----WebKitFormBoundary7MA4YWxkTrZu0gW'
        
        # 讀取 ARW 資料並計算 MD5
        import hashlib
        with open(raw_image_path, 'rb') as f:
            file_content = f.read()
        orig_md5 = hashlib.md5(file_content).hexdigest()
        print(f"[Test] Original DNG MD5: {orig_md5}", flush=True)
            
        # 建立 body bytes
        parts = []
        parts.append(f'--{boundary}\r\n'.encode('utf-8'))
        parts.append(f'Content-Disposition: form-data; name="files"; filename="{raw_image_path.name}"\r\n'.encode('utf-8'))
        parts.append('Content-Type: application/octet-stream\r\n\r\n'.encode('utf-8'))
        parts.append(file_content)
        parts.append(b'\r\n')
        parts.append(f'--{boundary}--\r\n'.encode('utf-8'))
        
        body = b''.join(parts)
        
        # 發送上傳請求
        url = f"http://127.0.0.1:{self.port}/api/upload?output_format=jpg&mode=preview&quality=85&use_time_prefix=true"
        req = urllib.request.Request(url, data=body, method='POST')
        req.add_header('Content-Type', f'multipart/form-data; boundary={boundary}')
        
        print("[Test] Uploading raw image test.arw...", flush=True)
        try:
            response = urllib.request.urlopen(req)
            self.assertEqual(response.status, 200)
            res_data = json.loads(response.read().decode('utf-8'))
            print("[Test] Upload API Response:", res_data, flush=True)
            self.assertTrue(res_data['success'])
            task_id = res_data['task_id']
            self.assertEqual(res_data['total_files'], 1)
        except Exception as e:
            self.fail(f"Upload request failed: {e}")

        # 在轉檔期間，驗證伺服器端寫入的檔案 MD5 是否一致
        server_raw_path = Path(f"./web_uploads/{task_id}/raw/{raw_image_path.name}")
        self.assertTrue(server_raw_path.exists(), "Uploaded file should exist on server")
        with open(server_raw_path, 'rb') as f:
            uploaded_content = f.read()
        uploaded_md5 = hashlib.md5(uploaded_content).hexdigest()
        print(f"[Test] Uploaded DNG MD5: {uploaded_md5}", flush=True)
        self.assertEqual(orig_md5, uploaded_md5, "MD5 mismatch! Uploaded file is corrupted!")
            
        # 2. 輪詢進度 API
        progress_url = f"http://127.0.0.1:{self.port}/api/progress?task_id={task_id}"
        print(f"[Test] Polling progress for task_id: {task_id}...", flush=True)
        
        completed = False
        for _ in range(30):  # 最多等待 15 秒
            time.sleep(0.5)
            req = urllib.request.Request(progress_url)
            try:
                resp = urllib.request.urlopen(req)
                prog_data = json.loads(resp.read().decode('utf-8'))
                print(f"[Test] Progress: {prog_data['current_index']}/{prog_data['total_files']} - running: {prog_data['is_running']}", flush=True)
                if not prog_data['is_running']:
                    completed = True
                    self.assertEqual(prog_data['success_count'], 1)
                    break
            except Exception as e:
                self.fail(f"Progress request failed: {e}")
                
        self.assertTrue(completed, "Conversion did not complete within timeout")
        
        # 3. 下載 ZIP 照片
        download_url = f"http://127.0.0.1:{self.port}/api/download_zip?task_id={task_id}"
        print("[Test] Downloading converted ZIP...", flush=True)
        req = urllib.request.Request(download_url)
        try:
            resp = urllib.request.urlopen(req)
            self.assertEqual(resp.status, 200)
            self.assertEqual(resp.headers.get('Content-Type'), 'application/zip')
            zip_content = resp.read()
            self.assertGreater(len(zip_content), 0)
            print(f"[Test] Downloaded ZIP size: {len(zip_content)} bytes", flush=True)
        except Exception as e:
            self.fail(f"ZIP download failed: {e}")
            
        # 4. 驗證延遲自動清理
        task_dir = Path(f"./web_uploads/{task_id}")
        self.assertTrue(task_dir.exists(), "Task directory should still exist immediately after download")
        
        print("[Test] Waiting 6 seconds for background folder cleanup...", flush=True)
        time.sleep(6)
        self.assertFalse(task_dir.exists(), "Task directory should be automatically cleaned up after 5 seconds")
        print("[Test] Cleanup verified successfully!", flush=True)

if __name__ == '__main__':
    unittest.main()
