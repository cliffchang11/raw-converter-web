#!/bin/bash
# ⚠️ 停止 RAW 轉檔工具與 Ngrok 伺服器

# 設定工作目錄為腳本所在的目錄
DIR="$( cd "$( dirname "${BASH_SOURCE[0]}" )" && pwd )"
cd "$DIR"

PORT=1234
NGROK_DOMAIN="frenzy-unveiled-shrank.ngrok-free.dev"

echo "========================================="
echo "🛑 正在停止 RAW 轉檔工具與 Ngrok 服務..."
echo "========================================="

# 1. 關閉本機 HTTP 伺服器 (多重管道關閉)

# 管道 A: 根據 server.pid 關閉
if [ -f server.pid ]; then
    SERVER_PID=$(cat server.pid)
    if ps -p $SERVER_PID > /dev/null 2>&1; then
        echo "   正在根據 server.pid 關閉伺服器 (PID: $SERVER_PID)..."
        kill $SERVER_PID 2>/dev/null
    fi
    rm -f server.pid
fi

# 管道 B: 根據 web.pid 關閉 (相容舊版或其他腳本)
if [ -f web.pid ]; then
    WEB_PID=$(cat web.pid)
    if ps -p $WEB_PID > /dev/null 2>&1; then
        echo "   正在根據 web.pid 關閉伺服器 (PID: $WEB_PID)..."
        kill $WEB_PID 2>/dev/null
    fi
    rm -f web.pid
fi

# 管道 C: 根據進程名稱特徵 (python3 convert_raw.py) 進行 pkill
echo "   正在以進程特徵關閉轉檔伺服器..."
pkill -f "python3.*convert_raw.py.*--port $PORT" 2>/dev/null
pkill -f "python3.*convert_raw.py" 2>/dev/null
pkill -f "convert_raw.py.*--web" 2>/dev/null

# 管道 D: 強制釋放 TCP Port 1234
if command -v fuser >/dev/null 2>&1; then
    echo "   使用 fuser 強制釋放 Port $PORT..."
    fuser -k $PORT/tcp 2>/dev/null
fi


# 2. 關閉 Ngrok 服務

# 管道 A: 根據 ngrok.pid 關閉
if [ -f ngrok.pid ]; then
    NGROK_PID=$(cat ngrok.pid)
    if ps -p $NGROK_PID > /dev/null 2>&1; then
        echo "   正在根據 ngrok.pid 關閉 Ngrok (PID: $NGROK_PID)..."
        kill $NGROK_PID 2>/dev/null
    fi
    rm -f ngrok.pid
fi

# 管道 B: 根據網域或 port 進行 pkill
echo "   正在以進程特徵關閉 Ngrok 服務..."
pkill -f "domain=$NGROK_DOMAIN" 2>/dev/null
pkill -f "$NGROK_DOMAIN" 2>/dev/null
pkill -f "ngrok.*$PORT" 2>/dev/null

sleep 1

# 3. 驗證是否成功關閉
echo "   檢查服務狀態..."
SERVER_CLOSED=true
NGROK_CLOSED=true

# 檢查是否還有 port 1234 相關的進程
if pgrep -f "convert_raw.py" > /dev/null || (command -v fuser >/dev/null 2>&1 && fuser $PORT/tcp >/dev/null 2>&1); then
    SERVER_CLOSED=false
fi

# 檢查是否還有本專案相關的 ngrok 實例
if pgrep -f "$NGROK_DOMAIN" > /dev/null || pgrep -f "ngrok.*$PORT" > /dev/null; then
    NGROK_CLOSED=false
fi

echo "========================================="
if [ "$SERVER_CLOSED" = true ] && [ "$NGROK_CLOSED" = true ]; then
    echo -e "🎉  \033[92m\033[1m所有服務已成功關閉！\033[0m"
else
    [ "$SERVER_CLOSED" = false ] && echo -e "⚠️  \033[91m警告：本機轉檔伺服器 (Port $PORT) 仍在運行或未釋放。\033[0m"
    [ "$NGROK_CLOSED" = false ] && echo -e "⚠️  \033[91m警告：與 Port $PORT 相關的 Ngrok 服務可能仍在運行。\033[0m"
fi
echo "========================================="
