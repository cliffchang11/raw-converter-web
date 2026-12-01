/**
 * Vercel 純瀏覽器端照片與檔案智慧分類引擎
 * 支援：
 * 1. File System Access API (showDirectoryPicker) 直接讀寫本機資料夾
 * 2. 降級模式：webkitdirectory 讀取 + JSZip 打包下載
 * 3. exifr 讀取圖片 EXIF + QuickTime atom (©xyz / mvhd) 解析 MOV/MP4 GPS 與時間
 * 4. 1000m 半徑 + 連續跨日合併 + 首日 YYYY-MM-DD_地點名稱 + 零散/非照片分離
 */
(function (globalScope) {
  'use strict';

  const PHOTO_EXTENSIONS = new Set([
    '.heic', '.heif', '.jpg', '.jpeg', '.png', '.dng', '.webp',
    '.tiff', '.tif', '.gif', '.bmp',
    '.raw', '.arw', '.cr2', '.cr3', '.nef', '.raf', '.orf', '.rw2', '.pef', '.sr2',
  ]);
  const VIDEO_EXTENSIONS = new Set(['.mov', '.mp4', '.m4v', '.3gp', '.avi', '.mkv']);
  const MEDIA_EXTENSIONS = new Set([...PHOTO_EXTENSIONS, ...VIDEO_EXTENSIONS]);

  const OTHER_FOLDER_NAME = '其他';
  const NON_PHOTO_FOLDER_NAME = '非照片檔案';

  const geocodeCache = new Map();
  let lastGeocodeTime = 0;

  function getExt(filename) {
    const idx = filename.lastIndexOf('.');
    return idx >= 0 ? filename.slice(idx).toLowerCase() : '';
  }

  function getStem(filename) {
    const idx = filename.lastIndexOf('.');
    return idx >= 0 ? filename.slice(0, idx) : filename;
  }

  function sanitizeFolderName(name) {
    const cleaned = String(name || '').replace(/[\\/:*?"<>|]+/g, '_').trim();
    return cleaned || '未命名資料夾';
  }

  function formatDateYMD(dateObj) {
    const y = dateObj.getFullYear();
    const m = String(dateObj.getMonth() + 1).padStart(2, '0');
    const d = String(dateObj.getDate()).padStart(2, '0');
    return `${y}-${m}-${d}`;
  }

  function dayDiff(dateA, dateB) {
    const utcA = Date.UTC(dateA.getFullYear(), dateA.getMonth(), dateA.getDate());
    const utcB = Date.UTC(dateB.getFullYear(), dateB.getMonth(), dateB.getDate());
    return Math.round((utcA - utcB) / 86400000);
  }

  function haversineMeters(lat1, lon1, lat2, lon2) {
    const R = 6371000.0;
    const toRad = (deg) => (deg * Math.PI) / 180.0;
    const phi1 = toRad(lat1);
    const phi2 = toRad(lat2);
    const dPhi = toRad(lat2 - lat1);
    const dLambda = toRad(lon2 - lon1);
    const a =
      Math.sin(dPhi / 2) ** 2 +
      Math.cos(phi1) * Math.cos(phi2) * Math.sin(dLambda / 2) ** 2;
    return 2 * R * Math.atan2(Math.sqrt(a), Math.sqrt(1 - a));
  }

  /**
   * 從 MP4/MOV 二進位片段中尋找 ISO-6709 格式 GPS 字串（例如 +25.0339+121.5645/）
   */
  function parseQuickTimeGpsFromBuffer(uint8) {
    const decoder = new TextDecoder('latin1');
    // 尋找 ©xyz (\xa9xyz) 或 com.apple.quicktime.location.ISO6709
    const text = decoder.decode(uint8);
    const isoMatch = text.match(/([+-]\d{1,2}\.\d{3,})([+-]\d{1,3}\.\d{3,})(?:[+-]\d+(?:\.\d+)?)?\//);
    if (isoMatch) {
      const lat = parseFloat(isoMatch[1]);
      const lon = parseFloat(isoMatch[2]);
      if (Number.isFinite(lat) && Number.isFinite(lon) && lat !== 0 && lon !== 0) {
        return { lat, lon };
      }
    }
    return { lat: null, lon: null };
  }

  async function extractVideoMetadata(file) {
    const fallbackDt = new Date(file.lastModified || Date.now());
    let lat = null;
    let lon = null;
    try {
      const size = file.size;
      const chunkSize = 512 * 1024;
      // QuickTime moov atom 可能在檔案開頭或結尾
      const slices = [];
      slices.push(file.slice(0, Math.min(size, chunkSize)));
      if (size > chunkSize) {
        slices.push(file.slice(Math.max(0, size - chunkSize), size));
      }
      for (const blob of slices) {
        const buf = new Uint8Array(await blob.arrayBuffer());
        const gps = parseQuickTimeGpsFromBuffer(buf);
        if (gps.lat !== null && gps.lon !== null) {
          lat = gps.lat;
          lon = gps.lon;
          break;
        }
      }
    } catch (_) {
      // 忽略讀取錯誤，退回預設值
    }
    return { dt: fallbackDt, lat, lon };
  }

  async function extractMediaMetadata(file) {
    const ext = getExt(file.name);
    const fallbackDt = new Date(file.lastModified || Date.now());

    if (VIDEO_EXTENSIONS.has(ext)) {
      return extractVideoMetadata(file);
    }

    if (typeof globalScope.exifr !== 'undefined') {
      try {
        const data = await globalScope.exifr.parse(file, {
          gps: true,
          pick: ['DateTimeOriginal', 'CreateDate', 'ModifyDate', 'latitude', 'longitude'],
        });
        if (data) {
          const dt =
            data.DateTimeOriginal instanceof Date
              ? data.DateTimeOriginal
              : data.CreateDate instanceof Date
                ? data.CreateDate
                : fallbackDt;
          const lat =
            typeof data.latitude === 'number' && Number.isFinite(data.latitude) && data.latitude !== 0
              ? data.latitude
              : null;
          const lon =
            typeof data.longitude === 'number' && Number.isFinite(data.longitude) && data.longitude !== 0
              ? data.longitude
              : null;
          return { dt, lat, lon };
        }
      } catch (_) {
        // 解析失敗退回檔案修改時間
      }
    }
    return { dt: fallbackDt, lat: null, lon: null };
  }

  function extractPlaceName(address) {
    if (!address) return '';
    const city = address.city || address.county || address.state || address.region || '';
    const district =
      address.suburb ||
      address.city_district ||
      address.district ||
      address.town ||
      address.village ||
      address.neighbourhood ||
      '';
    if (city && district && !city.includes(district)) {
      return sanitizeFolderName(`${city}${district}`);
    }
    if (city) return sanitizeFolderName(city);
    if (district) return sanitizeFolderName(district);
    return '';
  }

  async function reverseGeocode(lat, lon, allowNetwork = true) {
    const key = `${lat.toFixed(3)},${lon.toFixed(3)}`;
    if (geocodeCache.has(key)) {
      return geocodeCache.get(key);
    }
    if (!allowNetwork) {
      return `座標_${lat.toFixed(2)}_${lon.toFixed(2)}`;
    }

    const now = Date.now();
    const waitMs = 1050 - (now - lastGeocodeTime);
    if (waitMs > 0) {
      await new Promise((r) => setTimeout(r, waitMs));
    }
    lastGeocodeTime = Date.now();

    try {
      const url = `https://nominatim.openstreetmap.org/reverse?format=jsonv2&lat=${lat.toFixed(6)}&lon=${lon.toFixed(6)}&accept-language=zh-TW&zoom=14`;
      const resp = await fetch(url);
      if (resp.ok) {
        const data = await resp.json();
        let place = extractPlaceName(data.address);
        if (!place && data.display_name) {
          place = sanitizeFolderName(data.display_name.split(',')[0]);
        }
        if (place) {
          geocodeCache.set(key, place);
          return place;
        }
      }
    } catch (_) {
      // 離線或 CORS 失敗時自動降級
    }
    return `座標_${lat.toFixed(2)}_${lon.toFixed(2)}`;
  }

  class LocationCluster {
    constructor(item) {
      this.items = [item];
      this.minDate = item.dt;
      this.maxDate = item.dt;
      this.latSum = item.lat;
      this.lonSum = item.lon;
    }

    get centerLat() {
      return this.latSum / this.items.length;
    }

    get centerLon() {
      return this.lonSum / this.items.length;
    }

    matches(item, distanceM) {
      if (dayDiff(this.minDate, item.dt) > 1) return false;
      if (dayDiff(item.dt, this.maxDate) > 1) return false;
      return haversineMeters(this.centerLat, this.centerLon, item.lat, item.lon) <= distanceM;
    }

    add(item) {
      this.items.push(item);
      if (item.dt < this.minDate) this.minDate = item.dt;
      if (item.dt > this.maxDate) this.maxDate = item.dt;
      this.latSum += item.lat;
      this.lonSum += item.lon;
    }
  }

  /**
   * 傳入帶有 { file, dirKey, meta } 的媒體清單與非照片清單，產生分類計畫
   */
  async function buildClassificationPlan({
    mediaEntries,
    nonPhotoEntries,
    distanceM = 1000,
    minPhotos = 3,
    allowNetwork = true,
  }) {
    // Live Photo 支援：同目錄下同名影片缺乏 GPS 時，繼承同名靜態照片的 GPS 與時間
    const photoGpsByStem = new Map();
    for (const entry of mediaEntries) {
      const ext = getExt(entry.file.name);
      if (PHOTO_EXTENSIONS.has(ext) && entry.meta.lat !== null && entry.meta.lon !== null) {
        const stemKey = `${entry.dirKey || ''}::${getStem(entry.file.name).toLowerCase()}`;
        photoGpsByStem.set(stemKey, entry.meta);
      }
    }

    const gpsItems = [];
    const otherEntries = [];

    for (const entry of mediaEntries) {
      const ext = getExt(entry.file.name);
      if (VIDEO_EXTENSIONS.has(ext) && (entry.meta.lat === null || entry.meta.lon === null)) {
        const stemKey = `${entry.dirKey || ''}::${getStem(entry.file.name).toLowerCase()}`;
        const paired = photoGpsByStem.get(stemKey);
        if (paired) {
          entry.meta = { dt: paired.dt, lat: paired.lat, lon: paired.lon };
        }
      }

      if (entry.meta.lat !== null && entry.meta.lon !== null) {
        gpsItems.push({
          entry,
          dt: entry.meta.dt,
          lat: entry.meta.lat,
          lon: entry.meta.lon,
        });
      } else {
        otherEntries.push(entry);
      }
    }

    gpsItems.sort((a, b) => a.dt.getTime() - b.dt.getTime());

    const clusters = [];
    for (const item of gpsItems) {
      const matched = clusters.find((c) => c.matches(item, distanceM));
      if (matched) {
        matched.add(item);
      } else {
        clusters.push(new LocationCluster(item));
      }
    }

    const groups = [];
    const usedFolderNames = new Map();

    for (const cluster of clusters) {
      if (cluster.items.length < minPhotos) {
        for (const it of cluster.items) {
          otherEntries.push(it.entry);
        }
        continue;
      }

      const placeName = await reverseGeocode(cluster.centerLat, cluster.centerLon, allowNetwork);
      const dateStart = formatDateYMD(cluster.minDate);
      const dateEnd = formatDateYMD(cluster.maxDate);
      const baseName = `${dateStart}_${placeName}`;

      const countUsed = (usedFolderNames.get(baseName) || 0) + 1;
      usedFolderNames.set(baseName, countUsed);
      const folderName = countUsed > 1 ? `${baseName}_${countUsed}` : baseName;

      groups.push({
        id: `loc_${groups.length + 1}`,
        kind: 'location',
        folder_name: folderName,
        date_start: dateStart,
        date_end: dateEnd,
        place_name: placeName,
        count: cluster.items.length,
        entries: cluster.items.map((it) => it.entry),
      });
    }

    if (otherEntries.length > 0) {
      groups.push({
        id: 'other',
        kind: 'other',
        folder_name: OTHER_FOLDER_NAME,
        date_start: '',
        date_end: '',
        place_name: '截圖 / 無地點 / 零散照片',
        count: otherEntries.length,
        entries: otherEntries,
      });
    }

    if (nonPhotoEntries.length > 0) {
      groups.push({
        id: 'non_photo',
        kind: 'non_photo',
        folder_name: NON_PHOTO_FOLDER_NAME,
        date_start: '',
        date_end: '',
        place_name: '非照片與非影片檔案',
        count: nonPhotoEntries.length,
        entries: nonPhotoEntries,
      });
    }

    return {
      success: true,
      total_files: mediaEntries.length + nonPhotoEntries.length,
      media_count: mediaEntries.length,
      non_photo_count: nonPhotoEntries.length,
      other_count: otherEntries.length,
      location_group_count: groups.filter((g) => g.kind === 'location').length,
      groups,
    };
  }

  async function collectFromDirectoryHandle(dirHandle, prefix = '', outList = []) {
    for await (const [name, handle] of dirHandle.entries()) {
      if (handle.kind === 'file') {
        const file = await handle.getFile();
        outList.push({ file, dirKey: prefix });
      } else if (handle.kind === 'directory') {
        const nextPrefix = prefix ? `${prefix}/${name}` : name;
        await collectFromDirectoryHandle(handle, nextPrefix, outList);
      }
    }
    return outList;
  }

  async function analyzeBrowserFiles(rawEntries, options = {}) {
    const mediaEntries = [];
    const nonPhotoEntries = [];

    for (const item of rawEntries) {
      const ext = getExt(item.file.name);
      if (MEDIA_EXTENSIONS.has(ext)) {
        const meta = await extractMediaMetadata(item.file);
        mediaEntries.push({ file: item.file, dirKey: item.dirKey || '', meta });
      } else {
        nonPhotoEntries.push({ file: item.file, dirKey: item.dirKey || '' });
      }
    }

    return buildClassificationPlan({
      mediaEntries,
      nonPhotoEntries,
      distanceM: options.distanceM ?? 1000,
      minPhotos: options.minPhotos ?? 3,
      allowNetwork: options.allowNetwork ?? true,
    });
  }

  async function getUniqueFileHandle(dirHandle, filename) {
    const dotIdx = filename.lastIndexOf('.');
    const stem = dotIdx >= 0 ? filename.slice(0, dotIdx) : filename;
    const ext = dotIdx >= 0 ? filename.slice(dotIdx) : '';

    let candidate = filename;
    let idx = 1;
    while (true) {
      try {
        await dirHandle.getFileHandle(candidate, { create: false });
        candidate = `${stem}_${idx}${ext}`;
        idx += 1;
      } catch (err) {
        if (err && err.name === 'NotFoundError') {
          return dirHandle.getFileHandle(candidate, { create: true });
        }
        throw err;
      }
    }
  }

  async function writeGroupsToDirectory(groups, destDirHandle, onProgress, shouldStop) {
    const total = groups.reduce((acc, g) => acc + g.entries.length, 0);
    let current = 0;
    let successCount = 0;
    let failCount = 0;

    for (const g of groups) {
      const folderName = sanitizeFolderName(g.folder_name);
      const subDirHandle = await destDirHandle.getDirectoryHandle(folderName, { create: true });

      for (const entry of g.entries) {
        if (shouldStop && shouldStop()) {
          return { stopped: true, total, current, successCount, failCount };
        }
        current += 1;
        if (onProgress) onProgress({ total, current, filename: entry.file.name });

        try {
          const targetHandle = await getUniqueFileHandle(subDirHandle, entry.file.name);
          const writable = await targetHandle.createWritable();
          await entry.file.stream().pipeTo(writable);
          successCount += 1;
        } catch (err) {
          console.error('寫入檔案失敗:', entry.file.name, err);
          failCount += 1;
        }
      }
    }
    return { stopped: false, total, current, successCount, failCount };
  }

  async function exportGroupsAsZip(groups, onProgress, shouldStop) {
    if (typeof globalScope.JSZip === 'undefined') {
      throw new Error('缺少 JSZip 函式庫，無法打包下載');
    }
    const zip = new globalScope.JSZip();
    const total = groups.reduce((acc, g) => acc + g.entries.length, 0);
    let current = 0;
    let successCount = 0;
    let failCount = 0;

    for (const g of groups) {
      const folderName = sanitizeFolderName(g.folder_name);
      const folder = zip.folder(folderName);
      const usedNames = new Set();

      for (const entry of g.entries) {
        if (shouldStop && shouldStop()) {
          return { stopped: true, total, current, successCount, failCount };
        }
        current += 1;
        if (onProgress) onProgress({ total, current, filename: entry.file.name });

        let name = entry.file.name;
        if (usedNames.has(name)) {
          const dotIdx = name.lastIndexOf('.');
          const stem = dotIdx >= 0 ? name.slice(0, dotIdx) : name;
          const ext = dotIdx >= 0 ? name.slice(dotIdx) : '';
          let idx = 1;
          while (usedNames.has(`${stem}_${idx}${ext}`)) idx += 1;
          name = `${stem}_${idx}${ext}`;
        }
        usedNames.add(name);
        folder.file(name, entry.file);
        successCount += 1;
      }
    }

    const blob = await zip.generateAsync({ type: 'blob' });
    const url = URL.createObjectURL(blob);
    const a = document.createElement('a');
    a.href = url;
    a.download = 'organized_photos.zip';
    document.body.appendChild(a);
    a.click();
    a.remove();
    setTimeout(() => URL.revokeObjectURL(url), 5000);

    return { stopped: false, total, current, successCount, failCount };
  }

  globalScope.VercelPhotoOrganizer = {
    PHOTO_EXTENSIONS,
    VIDEO_EXTENSIONS,
    MEDIA_EXTENSIONS,
    haversineMeters,
    parseQuickTimeGpsFromBuffer,
    buildClassificationPlan,
    collectFromDirectoryHandle,
    analyzeBrowserFiles,
    writeGroupsToDirectory,
    exportGroupsAsZip,
    geocodeCache,
  };
})(typeof window !== 'undefined' ? window : globalThis);
