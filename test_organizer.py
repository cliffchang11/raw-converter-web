#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
照片智慧地點與日期分類功能 - 實質行為級自動化模擬測試
"""

import json
import shutil
import subprocess
import tempfile
import threading
import time
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from PIL import Image

import convert_raw
import photo_organizer


def _create_jpg(path: Path):
    img = Image.new("RGB", (64, 64), color=(100, 150, 200))
    img.save(path, "JPEG")


def _create_png(path: Path):
    img = Image.new("RGB", (64, 64), color=(220, 220, 220))
    img.save(path, "PNG")


def _tag_exif(path: Path, dt_str: str, lat: float = None, lon: float = None):
    cmd = ["exiftool", "-overwrite_original", f"-DateTimeOriginal={dt_str}", f"-CreateDate={dt_str}"]
    if lat is not None and lon is not None:
        lat_ref = "N" if lat >= 0 else "S"
        lon_ref = "E" if lon >= 0 else "W"
        cmd += [
            f"-GPSLatitude={abs(lat)}",
            f"-GPSLatitudeRef={lat_ref}",
            f"-GPSLongitude={abs(lon)}",
            f"-GPSLongitudeRef={lon_ref}",
        ]
    cmd.append(str(path))
    res = subprocess.run(cmd, capture_output=True, text=True)
    assert res.returncode == 0, f"exiftool 寫入失敗 {path}: {res.stderr}"


def _post_json(url: str, payload: dict) -> dict:
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"}, method="POST")
    with urllib.request.urlopen(req, timeout=15) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _get_json(url: str) -> dict:
    with urllib.request.urlopen(url, timeout=10) as resp:
        return json.loads(resp.read().decode("utf-8"))


def run_tests():
    assert shutil.which("exiftool"), "測試環境必須有 exiftool"

    # 預先注入座標快取避免單元測試受外部網路波動影響，同時驗證快取與格式萃取
    with photo_organizer._geocode_lock:
        photo_organizer._geocode_cache[(25.034, 121.564)] = "台北市信義區"
        photo_organizer._geocode_cache[(24.163, 120.640)] = "台中市西屯區"

    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        src = root / "iphone_nov"
        dest_copy = root / "out_copy"
        dest_move = root / "out_move"
        src.mkdir()

        # 1. 群組 A：跨連續日同地點（台北信義區，11/10 2張 + 11/11 1張 + 同名 Live Photo .mov）
        _create_jpg(src / "IMG_1001.JPG")
        _tag_exif(src / "IMG_1001.JPG", "2026:11:10 10:00:00", 25.0339, 121.5645)

        _create_jpg(src / "IMG_1002.JPG")
        _tag_exif(src / "IMG_1002.JPG", "2026:11:10 15:30:00", 25.0342, 121.5641)  # 相距 < 100m

        _create_jpg(src / "IMG_1003.JPG")
        _tag_exif(src / "IMG_1003.JPG", "2026:11:11 09:00:00", 25.0338, 121.5644)  # 連續隔天
        # Live Photo 配對 .MOV（無自身 GPS，應繼承 IMG_1003.JPG）
        (src / "IMG_1003.MOV").write_bytes(b"fake mov live photo")

        # 2. 群組 B：相隔多日同地點（11/20 台北信義區，3 張），應分開成不同資料夾
        for i in range(1, 4):
            p = src / f"IMG_200{i}.JPG"
            _create_jpg(p)
            _tag_exif(p, f"2026:11:20 14:0{i}:00", 25.0340, 121.5642)

        # 3. 零散照片（台中西屯區僅 2 張 < 門檻 3 張），應進「其他」
        for i in range(1, 3):
            p = src / f"IMG_300{i}.JPG"
            _create_jpg(p)
            _tag_exif(p, f"2026:11:15 12:0{i}:00", 24.1630, 120.6400)

        # 4. 無 GPS 截圖，應進「其他」
        _create_png(src / "Screenshot_001.PNG")

        # 5. 非照片檔案（.AAE 與 .TXT），應進「非照片檔案」
        (src / "IMG_1001.AAE").write_text("<plist>edit</plist>", encoding="utf-8")
        (src / "notes.txt").write_text("travel memo", encoding="utf-8")

        # 啟動真實 HTTP Server
        server = ThreadingHTTPServer(("127.0.0.1", 0), convert_raw.WebRequestHandler)
        port = server.server_address[1]
        t = threading.Thread(target=server.serve_forever, daemon=True)
        t.start()

        try:
            base_url = f"http://127.0.0.1:{port}"

            # 驗證首頁包含新分頁
            with urllib.request.urlopen(f"{base_url}/", timeout=5) as r:
                html = r.read().decode("utf-8")
            assert "feature-tab-organizer" in html, "index.html 缺少照片地點分類分頁"
            assert "btn-org-scan" in html, "index.html 缺少掃描按鈕"

            # 階段一：呼叫 /api/organizer/scan
            scan_res = _post_json(f"{base_url}/api/organizer/scan", {
                "source_dir": str(src),
                "dest_dir": str(dest_copy),
                "distance_m": 1000,
                "min_photos": 3,
                "allow_network": False,
            })
            assert scan_res["success"] is True, f"掃描失敗: {scan_res}"
            assert scan_res["total_files"] == 12, f"預期 12 個檔案，實際 {scan_res['total_files']}"
            assert scan_res["location_group_count"] == 2, f"預期 2 個地點群組，實際 {scan_res['location_group_count']}"
            assert scan_res["other_count"] == 3, f"預期 3 個其他檔案(2零散+1截圖)，實際 {scan_res['other_count']}"
            assert scan_res["non_photo_count"] == 2, f"預期 2 個非照片檔案，實際 {scan_res['non_photo_count']}"

            groups = scan_res["groups"]
            loc_groups = [g for g in groups if g["kind"] == "location"]
            assert loc_groups[0]["folder_name"] == "2026-11-10_台北市信義區", f"首日命名錯誤: {loc_groups[0]}"
            assert loc_groups[0]["date_end"] == "2026-11-11", "跨日結束日期應為 2026-11-11"
            assert loc_groups[0]["count"] == 4, f"群組 A 應含 3 JPG + 1 Live Photo MOV，實際 {loc_groups[0]['count']}"
            assert loc_groups[1]["folder_name"] == "2026-11-20_台北市信義區", f"第二群組命名錯誤: {loc_groups[1]}"

            # 模擬使用者在預覽畫面修改第一個資料夾名稱
            loc_groups[0]["folder_name"] = "2026-11-10_台北跨日行"

            # 階段二：呼叫 /api/organizer/start (copy 模式)
            start_res = _post_json(f"{base_url}/api/organizer/start", {
                "dest_dir": str(dest_copy),
                "operation": "copy",
                "groups": groups,
            })
            assert start_res["success"] is True, f"啟動失敗: {start_res}"

            # 輪詢 /api/organizer/progress 直到完成
            for _ in range(40):
                prog = _get_json(f"{base_url}/api/organizer/progress")
                if not prog["is_running"]:
                    break
                time.sleep(0.1)
            assert not prog["is_running"], "任務超時未完成"
            assert prog["success_count"] == 12 and prog["fail_count"] == 0, f"進度異常: {prog}"

            # 驗證 copy 輸出結構與原檔保留
            assert len(list((dest_copy / "2026-11-10_台北跨日行").iterdir())) == 4
            assert len(list((dest_copy / "2026-11-20_台北市信義區").iterdir())) == 3
            assert len(list((dest_copy / "其他").iterdir())) == 3
            assert len(list((dest_copy / "非照片檔案").iterdir())) == 2
            assert len(list(src.iterdir())) == 12, "Copy 模式不應刪除來源檔案"

            # 測試 move 模式
            move_res = _post_json(f"{base_url}/api/organizer/start", {
                "dest_dir": str(dest_move),
                "operation": "move",
                "groups": groups,
            })
            assert move_res["success"] is True
            for _ in range(40):
                prog = _get_json(f"{base_url}/api/organizer/progress")
                if not prog["is_running"]:
                    break
                time.sleep(0.1)
            assert prog["success_count"] == 12 and prog["fail_count"] == 0
            assert len(list(src.iterdir())) == 0, "Move 模式應搬移所有來源檔案"
            assert len(list((dest_move / "2026-11-10_台北跨日行").iterdir())) == 4

            print("ALL ORGANIZER BEHAVIORAL TESTS PASSED!")
        finally:
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    run_tests()
