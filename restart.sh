#!/bin/bash
# ⚠️ 重啟 RAW 轉檔工具與 Ngrok 伺服器 (包含防護機制，避免干擾其他 ngrok)

# 設定工作目錄為腳本所在的目錄
DIR="$( cd "$( dirname "${BASH_SOURCE[0]}" )" && pwd )"
cd "$DIR"

PORT=1234
NGROK_DOMAIN="frenzy-unveiled-shrank.ngrok-free.dev"
NGROK_AUTH="3GWJbBD2SdwFFpvTqqowA7vrnc4_22ESq64nUYkHq3QaLVn3T"

# 0. 準備與裁切標籤 Logo 圖示 (避開沙箱限制，並自動裁剪掉外圍黑框)
cp -f "/home/cliff/.gemini/antigravity/brain/0f3e0529-00e3-486c-9fe7-232e3ff9f62f/favicon_neon_aurora_1784084031838.png" "./favicon.png" 2>/dev/null
python3 -c "
try:
    from PIL import Image
    img = Image.open('./favicon.png')
    w, h = img.size
    left, top = int(w * 0.165), int(h * 0.165)
    right, bottom = int(w * 0.835), int(h * 0.835)
    img.crop((left, top, right, bottom)).save('./favicon.png')
except Exception as e:
    print('裁切失敗:', e)
" 2>/dev/null

echo "========================================="
echo "🔄 正在準備重啟 RAW 轉檔工具與 Ngrok 服務..."
echo "========================================="

# 1. 安全地停止舊服務
echo "🛑 停止舊的服務中..."

# 關閉本機 HTTP 伺服器
if [ -f server.pid ]; then
    OLD_SERVER_PID=$(cat server.pid)
    if ps -p $OLD_SERVER_PID > /dev/null 2>&1; then
        echo "   正在關閉本機轉檔伺服器 (PID: $OLD_SERVER_PID)..."
        kill $OLD_SERVER_PID 2>/dev/null
    fi
    rm -f server.pid
fi
# 雙重防護：只殺掉本連接埠的 python3 convert_raw.py --web 伺服器
pkill -f "python3 convert_raw.py --web --port $PORT" 2>/dev/null

# 關閉 Ngrok (依據 PID 或是專屬 domain)
if [ -f ngrok.pid ]; then
    OLD_NGROK_PID=$(cat ngrok.pid)
    if ps -p $OLD_NGROK_PID > /dev/null 2>&1; then
        echo "   正在關閉舊的 Ngrok 服務 (PID: $OLD_NGROK_PID)..."
        kill $OLD_NGROK_PID 2>/dev/null
    fi
    rm -f ngrok.pid
fi
# 雙重防護：只殺掉綁定此專屬網域的 ngrok，絕不干擾其他在跑的 ngrok 實例
echo "   檢查是否有殘留的專屬 Ngrok 實例..."
pkill -f "domain=$NGROK_DOMAIN" 2>/dev/null
pkill -f "$NGROK_DOMAIN" 2>/dev/null

sleep 1

# 2. 探測與準備 ngrok 執行檔 (若本專案沒有則嘗試從其他專案複製，以實現專案獨立)
NGROK_CMD="./ngrok"
if [ ! -f "./ngrok" ]; then
    if [ -f "/home/cliff/Desktop/MHN/mhn-tracker/ngrok" ]; then
        echo "   偵測到 MHN 專案的 ngrok，正在複製至本專案以利獨立運行..."
        cp /home/cliff/Desktop/MHN/mhn-tracker/ngrok ./ngrok
        chmod +x ./ngrok
    elif command -v ngrok >/dev/null 2>&1; then
        NGROK_CMD="ngrok"
    else
        echo "❌ 找不到 ngrok 執行檔！請確保本地有 ngrok，或執行以下指令安裝全域 ngrok："
        echo "   curl -s https://ngrok-agent.s3.amazonaws.com/ngrok.asc | sudo tee /etc/apt/trusted.gpg.d/ngrok.asc >/dev/null && echo \"deb https://ngrok-agent.s3.amazonaws.com/ buster main\" | sudo tee /etc/apt/sources.list.d/ngrok.list && sudo apt update && sudo apt install ngrok"
        exit 1
    fi
fi
echo "   使用 ngrok 指令: $NGROK_CMD"

# 3. 啟動本機伺服器
echo "🚀 啟動本機轉檔伺服器 (Port: $PORT)..."
nohup python3 -u convert_raw.py --web --port $PORT > server.log 2>&1 &
echo $! > server.pid

# 4. 啟動 Ngrok 服務
echo "🚀 啟動 Ngrok 穿透服務 (Domain: $NGROK_DOMAIN)..."
nohup $NGROK_CMD http --authtoken=$NGROK_AUTH --url=$NGROK_DOMAIN $PORT > ngrok.log 2>&1 &
echo $! > ngrok.pid

# 4. 驗證服務狀態
sleep 2
if ps -p $(cat server.pid) > /dev/null 2>&1; then
    echo "   本機轉檔伺服器已啟動 (PID: $(cat server.pid))"
else
    echo "   本機轉檔伺服器啟動失敗，請檢查 server.log"
fi

if ps -p $(cat ngrok.pid) > /dev/null 2>&1; then
    echo "   Ngrok 服務已啟動 (PID: $(cat ngrok.pid))"
else
    echo "   Ngrok 服務啟動失敗，請檢查 ngrok.log"
fi

echo "========================================="
echo -e "🎉  \033[92m\033[1m重啟完成！\033[0m"
echo -e "🌐  您的專屬網址: \033[94m\033[4mhttps://$NGROK_DOMAIN\033[0m"
echo "========================================="
