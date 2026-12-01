const assert = require('assert');
const fs = require('fs');
const path = require('path');

// 載入純前端引擎
require('./vercel_organizer.js');
const org = globalThis.VercelPhotoOrganizer;

function makeMockFile(name, content = 'data', lastModified = Date.now()) {
  const buf = Buffer.isBuffer(content) ? content : Buffer.from(content);
  return {
    name,
    size: buf.length,
    lastModified,
    slice(start, end) {
      const sub = buf.subarray(start, end);
      return {
        async arrayBuffer() {
          return sub.buffer.slice(sub.byteOffset, sub.byteOffset + sub.byteLength);
        },
      };
    },
    stream() {
      return {
        async pipeTo(writable) {
          writable._chunks.push(buf);
          writable.closed = true;
        },
      };
    },
  };
}

class MockDirHandle {
  constructor(name) {
    this.name = name;
    this.dirs = new Map();
    this.files = new Map();
  }
  async getDirectoryHandle(name, opts = {}) {
    if (!this.dirs.has(name)) {
      if (!opts.create) throw Object.assign(new Error('NotFound'), { name: 'NotFoundError' });
      this.dirs.set(name, new MockDirHandle(name));
    }
    return this.dirs.get(name);
  }
  async getFileHandle(name, opts = {}) {
    if (!this.files.has(name)) {
      if (!opts.create) throw Object.assign(new Error('NotFound'), { name: 'NotFoundError' });
      const rec = { _chunks: [], closed: false };
      this.files.set(name, rec);
    }
    const rec = this.files.get(name);
    return {
      async createWritable() {
        return rec;
      },
    };
  }
}

async function run() {
  // 1. 驗證 QuickTime ISO-6709 GPS 解析
  const movBytes = Buffer.from('...moov...©xyz+25.0339+121.5645+015.00/...');
  const parsedGps = org.parseQuickTimeGpsFromBuffer(new Uint8Array(movBytes));
  assert(Math.abs(parsedGps.lat - 25.0339) < 1e-4, '應正確解析 QuickTime 緯度');
  assert(Math.abs(parsedGps.lon - 121.5645) < 1e-4, '應正確解析 QuickTime 經度');

  // 2. 預先寫入座標快取，驗證完整分類、跨日首日命名、Live Photo 繼承與零散/非照片分離
  org.geocodeCache.set('25.034,121.564', '台北市信義區');
  org.geocodeCache.set('24.163,120.640', '台中市西屯區');

  const d1 = new Date('2026-11-10T10:00:00');
  const d2 = new Date('2026-11-10T15:00:00');
  const d3 = new Date('2026-11-11T09:00:00');
  const dLater = new Date('2026-11-20T14:00:00');
  const dScatter = new Date('2026-11-15T12:00:00');

  const mediaEntries = [
    { file: makeMockFile('IMG_1001.HEIC'), dirKey: 'root', meta: { dt: d1, lat: 25.0339, lon: 121.5645 } },
    { file: makeMockFile('IMG_1002.JPG'), dirKey: 'root', meta: { dt: d2, lat: 25.0342, lon: 121.5641 } },
    { file: makeMockFile('IMG_1003.HEIC'), dirKey: 'root', meta: { dt: d3, lat: 25.0338, lon: 121.5644 } },
    // Live Photo 同名 .MOV 無自身 GPS，應繼承 IMG_1003.HEIC
    { file: makeMockFile('IMG_1003.MOV'), dirKey: 'root', meta: { dt: d3, lat: null, lon: null } },
    // 不同時段同地點 (11/20, 3 張)
    { file: makeMockFile('IMG_2001.JPG'), dirKey: 'root', meta: { dt: dLater, lat: 25.0340, lon: 121.5642 } },
    { file: makeMockFile('IMG_2002.JPG'), dirKey: 'root', meta: { dt: dLater, lat: 25.0341, lon: 121.5643 } },
    { file: makeMockFile('IMG_2003.MP4'), dirKey: 'root', meta: { dt: dLater, lat: 25.0339, lon: 121.5641 } },
    // 零散照片 (< 3 張)
    { file: makeMockFile('IMG_3001.JPG'), dirKey: 'root', meta: { dt: dScatter, lat: 24.1630, lon: 120.6400 } },
    { file: makeMockFile('IMG_3002.JPG'), dirKey: 'root', meta: { dt: dScatter, lat: 24.1631, lon: 120.6401 } },
    // 無 GPS 截圖
    { file: makeMockFile('Screenshot_01.PNG'), dirKey: 'root', meta: { dt: dScatter, lat: null, lon: null } },
  ];

  const nonPhotoEntries = [
    { file: makeMockFile('IMG_1001.AAE'), dirKey: 'root' },
    { file: makeMockFile('readme.txt'), dirKey: 'root' },
  ];

  const plan = await org.buildClassificationPlan({
    mediaEntries,
    nonPhotoEntries,
    distanceM: 1000,
    minPhotos: 3,
    allowNetwork: false,
  });

  assert.strictEqual(plan.total_files, 12);
  assert.strictEqual(plan.location_group_count, 2);
  assert.strictEqual(plan.other_count, 3);
  assert.strictEqual(plan.non_photo_count, 2);

  const locGroups = plan.groups.filter((g) => g.kind === 'location');
  assert.strictEqual(locGroups[0].folder_name, '2026-11-10_台北市信義區');
  assert.strictEqual(locGroups[0].date_end, '2026-11-11');
  assert.strictEqual(locGroups[0].count, 4);
  assert.strictEqual(locGroups[1].folder_name, '2026-11-20_台北市信義區');
  assert.strictEqual(locGroups[1].count, 3);

  // 3. 模擬使用者在預覽改名並寫入本機 DirectoryHandle
  locGroups[0].folder_name = '2026-11-10_台北跨日旅遊';
  const mockDest = new MockDirHandle('out');
  const writeRes = await org.writeGroupsToDirectory(plan.groups, mockDest);
  assert.strictEqual(writeRes.stopped, false);
  assert.strictEqual(writeRes.successCount, 12);
  assert.strictEqual(writeRes.failCount, 0);
  assert.strictEqual(mockDest.dirs.get('2026-11-10_台北跨日旅遊').files.size, 4);
  assert.strictEqual(mockDest.dirs.get('2026-11-20_台北市信義區').files.size, 3);
  assert.strictEqual(mockDest.dirs.get('其他').files.size, 3);
  assert.strictEqual(mockDest.dirs.get('非照片檔案').files.size, 2);

  // 4. 檢查 vercel.json 與 index.html 基本結構存在
  const vercelCfg = JSON.parse(fs.readFileSync(path.join(__dirname, 'vercel.json'), 'utf8'));
  assert(vercelCfg.rewrites && vercelCfg.rewrites.length > 0);
  const html = fs.readFileSync(path.join(__dirname, 'index.html'), 'utf8');
  assert(html.includes('/vercel_organizer.js'));
  assert(html.includes('detectExecutionEnvironment'));

  console.log('ALL VERCEL CLIENT-SIDE ORGANIZER TESTS PASSED!');
}

run().catch((err) => {
  console.error(err);
  process.exit(1);
});
