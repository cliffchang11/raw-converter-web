#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
照片與檔案智慧地點/日期分類模組

功能：
1. 掃描來源資料夾，區分「照片與影片（媒體檔）」及「非照片檔案」。
2. 透過 exiftool 批次讀取拍攝時間與 GPS 座標（支援 Live Photo 同名影片繼承 GPS）。
3. 依 1000 公尺（可調）半徑與連續跨日規則聚類，並以首日 YYYY-MM-DD_地點名稱 命名。
4. 過濾少於門檻張數的零散照片與無 GPS 截圖，歸入「其他」資料夾；非影音歸入「非照片檔案」。
5. 透過 OpenStreetMap Nominatim 查詢繁體中文地名，支援預覽改名後再複製或移動執行。
"""

import json
import math
import re
import shutil
import subprocess
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, date
from pathlib import Path
from typing import Dict, List, Optional, Tuple


# 支援參與地點分類的媒體副檔名（靜態照片 + 影片）
PHOTO_EXTENSIONS = {
    ".heic", ".heif", ".jpg", ".jpeg", ".png", ".dng", ".webp",
    ".tiff", ".tif", ".gif", ".bmp",
    ".raw", ".arw", ".cr2", ".cr3", ".nef", ".raf", ".orf", ".rw2", ".pef", ".sr2",
}
VIDEO_EXTENSIONS = {".mov", ".mp4", ".m4v", ".3gp", ".avi", ".mkv"}
MEDIA_EXTENSIONS = PHOTO_EXTENSIONS | VIDEO_EXTENSIONS

OTHER_FOLDER_NAME = "其他"
NON_PHOTO_FOLDER_NAME = "非照片檔案"


class OrganizerState:
    """管理照片分類任務的背景執行狀態與進度。"""

    def __init__(self):
        self.lock = threading.Lock()
        self.is_running = False
        self.stop_requested = False
        self.total_files = 0
        self.current_index = 0
        self.current_file = ""
        self.success_count = 0
        self.fail_count = 0
        self.start_time = 0.0
        self.elapsed_time = 0.0
        self.error_message = ""
        self.dest_dir = ""
        self.operation = "copy"


organizer_state = OrganizerState()

# 座標逆地理編碼快取，避免重複查詢相近位置
_geocode_cache: Dict[Tuple[float, float], str] = {}
_geocode_lock = threading.Lock()
_last_geocode_time = 0.0


def haversine_meters(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """計算兩組經緯度座標之間的大圓距離（單位：公尺）。"""
    r = 6371000.0
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    d_phi = math.radians(lat2 - lat1)
    d_lambda = math.radians(lon2 - lon1)
    a = (
        math.sin(d_phi / 2.0) ** 2
        + math.cos(phi1) * math.cos(phi2) * math.sin(d_lambda / 2.0) ** 2
    )
    return 2.0 * r * math.atan2(math.sqrt(a), math.sqrt(1.0 - a))


def sanitize_folder_name(name: str) -> str:
    """移除資料夾名稱中不合法的路徑字元。"""
    cleaned = re.sub(r'[\\/:*?"<>|]+', "_", name).strip()
    return cleaned or "未命名資料夾"


def _parse_exif_datetime(raw_value: Optional[str], fallback_ts: float) -> datetime:
    """解析 EXIF 日期字串，失敗時退回檔案修改時間。"""
    if isinstance(raw_value, str) and raw_value.strip():
        text = raw_value.strip()
        # 移除時區後綴或次秒數（例如 2026:11:03 14:22:10+08:00 或 .123）
        text = re.sub(r"([+-]\d{2}:?\d{2}|Z)$", "", text).split(".")[0].strip()
        for fmt in ("%Y:%m:%d %H:%M:%S", "%Y-%m-%d %H:%M:%S", "%Y:%m:%d", "%Y-%m-%d"):
            try:
                return datetime.strptime(text, fmt)
            except ValueError:
                continue
    return datetime.fromtimestamp(fallback_ts)


def _parse_float(val) -> Optional[float]:
    if val is None or val == "":
        return None
    try:
        f = float(val)
        if math.isnan(f) or math.isinf(f) or (f == 0.0):
            return None
        return f
    except (TypeError, ValueError):
        return None


def read_media_metadata(media_files: List[Path]) -> Dict[Path, dict]:
    """使用 exiftool 批次讀取媒體檔案的拍攝時間與 GPS 座標。"""
    metadata_map: Dict[Path, dict] = {}
    if not media_files:
        return metadata_map

    exiftool_bin = shutil.which("exiftool")
    batch_size = 150

    if exiftool_bin:
        for i in range(0, len(media_files), batch_size):
            batch = media_files[i : i + batch_size]
            cmd = [
                exiftool_bin,
                "-json",
                "-n",
                "-charset", "filename=UTF8",
                "-DateTimeOriginal",
                "-CreateDate",
                "-MediaCreateDate",
                "-GPSLatitude",
                "-GPSLongitude",
            ] + [str(p) for p in batch]
            try:
                res = subprocess.run(
                    cmd,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=60,
                )
                if res.stdout.strip():
                    records = json.loads(res.stdout)
                    for rec in records:
                        src = rec.get("SourceFile")
                        if not src:
                            continue
                        p = Path(src).resolve()
                        lat = _parse_float(rec.get("GPSLatitude"))
                        lon = _parse_float(rec.get("GPSLongitude"))
                        raw_dt = (
                            rec.get("DateTimeOriginal")
                            or rec.get("CreateDate")
                            or rec.get("MediaCreateDate")
                        )
                        dt = _parse_exif_datetime(raw_dt, p.stat().st_mtime if p.exists() else time.time())
                        metadata_map[p] = {"dt": dt, "lat": lat, "lon": lon}
            except Exception as e:
                print(f"[Organizer] exiftool 讀取批次失敗: {e}", flush=True)

    # 補齊未被 exiftool 回傳到的媒體檔案
    for p in media_files:
        rp = p.resolve()
        if rp not in metadata_map:
            dt = datetime.fromtimestamp(rp.stat().st_mtime)
            metadata_map[rp] = {"dt": dt, "lat": None, "lon": None}

    # Live Photo 支援：若同目錄下同名影片缺乏 GPS，自動繼承同名靜態照片的 GPS 與時間
    photo_by_stem: Dict[Tuple[Path, str], dict] = {}
    for p in media_files:
        rp = p.resolve()
        if rp.suffix.lower() in PHOTO_EXTENSIONS:
            meta = metadata_map[rp]
            if meta["lat"] is not None and meta["lon"] is not None:
                photo_by_stem[(rp.parent, rp.stem.lower())] = meta

    for p in media_files:
        rp = p.resolve()
        if rp.suffix.lower() in VIDEO_EXTENSIONS:
            meta = metadata_map[rp]
            if meta["lat"] is None or meta["lon"] is None:
                paired = photo_by_stem.get((rp.parent, rp.stem.lower()))
                if paired:
                    meta["lat"] = paired["lat"]
                    meta["lon"] = paired["lon"]
                    meta["dt"] = paired["dt"]

    return metadata_map


def _extract_place_name(address: dict) -> str:
    """從 Nominatim address 物件萃取精簡的「縣市＋行政區」繁體中文地名。"""
    city = (
        address.get("city")
        or address.get("county")
        or address.get("state")
        or address.get("region")
        or ""
    )
    district = (
        address.get("suburb")
        or address.get("city_district")
        or address.get("district")
        or address.get("town")
        or address.get("village")
        or address.get("neighbourhood")
        or ""
    )
    if city and district and district not in city:
        return sanitize_folder_name(f"{city}{district}")
    if city:
        return sanitize_folder_name(city)
    if district:
        return sanitize_folder_name(district)
    return ""


def reverse_geocode(lat: float, lon: float, allow_network: bool = True) -> str:
    """將經緯度轉換為繁體中文地名，支援快取與離線降級。"""
    key = (round(lat, 3), round(lon, 3))
    with _geocode_lock:
        if key in _geocode_cache:
            return _geocode_cache[key]

    if not allow_network:
        return f"座標_{lat:.2f}_{lon:.2f}"

    global _last_geocode_time
    with _geocode_lock:
        elapsed = time.time() - _last_geocode_time
        if elapsed < 1.05:
            time.sleep(1.05 - elapsed)
        _last_geocode_time = time.time()

    url = (
        f"https://nominatim.openstreetmap.org/reverse"
        f"?format=jsonv2&lat={lat:.6f}&lon={lon:.6f}&accept-language=zh-TW&zoom=14"
    )
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "RawConverterPhotoOrganizer/1.0 (local-desktop-tool)"},
    )
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            place = _extract_place_name(data.get("address", {}))
            if not place:
                display = data.get("display_name", "")
                if display:
                    place = sanitize_folder_name(display.split(",")[0])
            if place:
                with _geocode_lock:
                    _geocode_cache[key] = place
                return place
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError, OSError):
        pass

    return f"座標_{lat:.2f}_{lon:.2f}"


class _LocationCluster:
    """內部聚類容器，記錄群組中心座標與起迄日期。"""

    def __init__(self, first_file: Path, dt: datetime, lat: float, lon: float):
        self.files: List[Path] = [first_file]
        self.min_date: date = dt.date()
        self.max_date: date = dt.date()
        self.lat_sum: float = lat
        self.lon_sum: float = lon

    @property
    def center(self) -> Tuple[float, float]:
        n = len(self.files)
        return self.lat_sum / n, self.lon_sum / n

    def matches(self, dt: datetime, lat: float, lon: float, distance_m: float) -> bool:
        d = dt.date()
        # 連續跨日規則：與群組目前日期範圍相差不超過 1 天
        if d < self.min_date and (self.min_date - d).days > 1:
            return False
        if d > self.max_date and (d - self.max_date).days > 1:
            return False
        c_lat, c_lon = self.center
        return haversine_meters(c_lat, c_lon, lat, lon) <= distance_m

    def add(self, file_path: Path, dt: datetime, lat: float, lon: float):
        self.files.append(file_path)
        d = dt.date()
        if d < self.min_date:
            self.min_date = d
        if d > self.max_date:
            self.max_date = d
        self.lat_sum += lat
        self.lon_sum += lon


def analyze_and_plan(
    source_dir: Path,
    dest_dir: Optional[Path] = None,
    distance_m: float = 1000.0,
    min_photos: int = 3,
    allow_network: bool = True,
) -> dict:
    """
    掃描來源資料夾並產生預覽分類計畫（不移動或複製任何檔案）。

    回傳包含各分類群組、檔案路徑清單與統計資訊的字典。
    """
    source_resolved = source_dir.expanduser().resolve()
    dest_resolved = dest_dir.expanduser().resolve() if dest_dir else None

    media_files: List[Path] = []
    non_photo_files: List[Path] = []

    for item in sorted(source_resolved.rglob("*")):
        if not item.is_file():
            continue
        resolved_item = item.resolve()
        # 避免掃描到輸出資料夾內的檔案（若輸出在來源資料夾內部）
        if dest_resolved and dest_resolved != source_resolved:
            try:
                resolved_item.relative_to(dest_resolved)
                continue
            except ValueError:
                pass

        if resolved_item.suffix.lower() in MEDIA_EXTENSIONS:
            media_files.append(resolved_item)
        else:
            non_photo_files.append(resolved_item)

    metadata_map = read_media_metadata(media_files)

    gps_items = []
    other_files: List[Path] = []

    for p in media_files:
        meta = metadata_map[p]
        if meta["lat"] is not None and meta["lon"] is not None:
            gps_items.append((p, meta["dt"], meta["lat"], meta["lon"]))
        else:
            other_files.append(p)

    # 依拍攝時間由早到晚排序，確保跨日連續合併與首日計算穩定
    gps_items.sort(key=lambda x: x[1])

    clusters: List[_LocationCluster] = []
    for p, dt, lat, lon in gps_items:
        matched_cluster = None
        for cluster in clusters:
            if cluster.matches(dt, lat, lon, distance_m):
                matched_cluster = cluster
                break
        if matched_cluster:
            matched_cluster.add(p, dt, lat, lon)
        else:
            clusters.append(_LocationCluster(p, dt, lat, lon))

    # 過濾零散照片群組並命名
    groups = []
    used_folder_names: Dict[str, int] = {}

    for cluster in clusters:
        if len(cluster.files) < min_photos:
            other_files.extend(cluster.files)
            continue

        c_lat, c_lon = cluster.center
        place_name = reverse_geocode(c_lat, c_lon, allow_network=allow_network)
        base_name = f"{cluster.min_date.strftime('%Y-%m-%d')}_{place_name}"

        if base_name in used_folder_names:
            used_folder_names[base_name] += 1
            folder_name = f"{base_name}_{used_folder_names[base_name]}"
        else:
            used_folder_names[base_name] = 1
            folder_name = base_name

        groups.append({
            "id": f"loc_{len(groups) + 1}",
            "kind": "location",
            "folder_name": folder_name,
            "date_start": cluster.min_date.strftime("%Y-%m-%d"),
            "date_end": cluster.max_date.strftime("%Y-%m-%d"),
            "place_name": place_name,
            "count": len(cluster.files),
            "files": [str(f) for f in cluster.files],
        })

    if other_files:
        groups.append({
            "id": "other",
            "kind": "other",
            "folder_name": OTHER_FOLDER_NAME,
            "date_start": "",
            "date_end": "",
            "place_name": "截圖 / 無地點 / 零散照片",
            "count": len(other_files),
            "files": [str(f) for f in other_files],
        })

    if non_photo_files:
        groups.append({
            "id": "non_photo",
            "kind": "non_photo",
            "folder_name": NON_PHOTO_FOLDER_NAME,
            "date_start": "",
            "date_end": "",
            "place_name": "非照片與非影片檔案",
            "count": len(non_photo_files),
            "files": [str(f) for f in non_photo_files],
        })

    total_files = len(media_files) + len(non_photo_files)
    return {
        "success": True,
        "source_dir": str(source_resolved),
        "total_files": total_files,
        "media_count": len(media_files),
        "non_photo_count": len(non_photo_files),
        "other_count": len(other_files),
        "location_group_count": sum(1 for g in groups if g["kind"] == "location"),
        "groups": groups,
    }


def _unique_dest_path(target_dir: Path, filename: str) -> Path:
    """若目標路徑已存在同名檔案，自動加上 _1, _2 後綴避免覆蓋。"""
    candidate = target_dir / filename
    if not candidate.exists():
        return candidate
    stem = Path(filename).stem
    suffix = Path(filename).suffix
    idx = 1
    while True:
        candidate = target_dir / f"{stem}_{idx}{suffix}"
        if not candidate.exists():
            return candidate
        idx += 1


def execute_organize_plan(groups: List[dict], dest_dir: Path, operation: str = "copy"):
    """依使用者確認後的分組清單，在背景執行複製或移動檔案。"""
    dest_resolved = dest_dir.expanduser().resolve()
    dest_resolved.mkdir(parents=True, exist_ok=True)

    work_items: List[Tuple[Path, Path]] = []
    for g in groups:
        folder_name = sanitize_folder_name(g.get("folder_name", ""))
        target_dir = dest_resolved / folder_name
        for f_str in g.get("files", []):
            work_items.append((Path(f_str), target_dir))

    with organizer_state.lock:
        organizer_state.total_files = len(work_items)

    try:
        for idx, (src_path, target_dir) in enumerate(work_items, 1):
            with organizer_state.lock:
                if organizer_state.stop_requested:
                    organizer_state.is_running = False
                    organizer_state.elapsed_time = time.time() - organizer_state.start_time
                    organizer_state.error_message = "整理任務已被使用者手動取消"
                    return
                organizer_state.current_index = idx
                organizer_state.current_file = src_path.name

            try:
                if not src_path.exists():
                    raise FileNotFoundError(f"找不到來源檔案: {src_path}")
                target_dir.mkdir(parents=True, exist_ok=True)
                dest_path = _unique_dest_path(target_dir, src_path.name)
                if operation == "move":
                    shutil.move(str(src_path), str(dest_path))
                else:
                    shutil.copy2(str(src_path), str(dest_path))
                with organizer_state.lock:
                    organizer_state.success_count += 1
            except Exception as e:
                print(f"[Organizer] 處理檔案失敗 {src_path}: {e}", flush=True)
                with organizer_state.lock:
                    organizer_state.fail_count += 1

        with organizer_state.lock:
            organizer_state.is_running = False
            organizer_state.elapsed_time = time.time() - organizer_state.start_time
    except Exception as e:
        with organizer_state.lock:
            organizer_state.is_running = False
            organizer_state.elapsed_time = time.time() - organizer_state.start_time
            organizer_state.error_message = str(e)

