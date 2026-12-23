#!/bin/bash

# index.cgi — 同源 CGI 入口，复用飞牛登录鉴权，无须对外暴露任何端口
BASE_PATH="/var/apps/lenovo-x1-hw/target/ui"
MANIFEST_FILE="/var/apps/lenovo-x1-hw/manifest"
BACKEND_PORT="18613"
if [ -f "$MANIFEST_FILE" ]; then
    _port=$(grep -E '^service_port[[:space:]]*=' "$MANIFEST_FILE" | awk -F '=' '{print $2}' | tr -d ' \r')
    [ -n "$_port" ] && BACKEND_PORT="$_port"
fi
BACKEND_URL="http://127.0.0.1:${BACKEND_PORT}"

URI_NO_QUERY="${REQUEST_URI%%\?*}"
REL_PATH="/"
case "$URI_NO_QUERY" in
    *index.cgi*)
        REL_PATH="${URI_NO_QUERY#*index.cgi}"
        ;;
esac
[ -z "$REL_PATH" ] && REL_PATH="/"
[ "$REL_PATH" = "/" ] && REL_PATH="/index.html"

# 拒绝路径穿越
case "$REL_PATH" in
    *..*)
        printf "Status: 400 Bad Request\r\nContent-Type: text/plain; charset=utf-8\r\n\r\nBad Request"
        exit 0
        ;;
esac

# /api/* 反向代理到 127.0.0.1 后端
case "$REL_PATH" in
    /api/*)
        TARGET_URL="${BACKEND_URL}${REL_PATH}"
        [ -n "$QUERY_STRING" ] && TARGET_URL="${TARGET_URL}?${QUERY_STRING}"

        case "$REQUEST_METHOD" in
            POST|PUT)
                POST_DATA=""
                if [ -n "$CONTENT_LENGTH" ] && [ "$CONTENT_LENGTH" -gt 0 ] 2>/dev/null; then
                    if [ "$CONTENT_LENGTH" -gt 65536 ]; then
                        printf "Status: 413 Payload Too Large\r\nContent-Type: application/json; charset=utf-8\r\n\r\n{\"ok\":false,\"error\":\"payload too large\"}"
                        exit 0
                    fi
                    POST_DATA=$(dd bs=1 count="$CONTENT_LENGTH" 2>/dev/null)
                fi
                RESPONSE=$(curl -s -m 10 -w $'\n%{http_code}' -X "$REQUEST_METHOD" \
                    -H "Content-Type: ${CONTENT_TYPE:-application/json}" \
                    --data-binary "$POST_DATA" \
                    "$TARGET_URL" 2>/dev/null)
                ;;
            DELETE)
                RESPONSE=$(curl -s -m 10 -w $'\n%{http_code}' -X DELETE "$TARGET_URL" 2>/dev/null)
                ;;
            *)
                RESPONSE=$(curl -s -m 10 -w $'\n%{http_code}' "$TARGET_URL" 2>/dev/null)
                ;;
        esac

        HTTP_CODE=$(printf '%s' "$RESPONSE" | tail -n 1)
        BODY=$(printf '%s' "$RESPONSE" | sed '$d')
        if ! printf '%s' "$HTTP_CODE" | grep -qE '^[0-9]{3}$'; then
            printf "Status: 502 Bad Gateway\r\nContent-Type: application/json; charset=utf-8\r\n\r\n{\"ok\":false,\"error\":\"backend unreachable\"}"
            exit 0
        fi
        printf "Status: %s\r\nContent-Type: application/json; charset=utf-8\r\nCache-Control: no-store\r\n\r\n%s" "$HTTP_CODE" "$BODY"
        exit 0
        ;;
esac

# 静态文件服务
FILE_PATH="${BASE_PATH}${REL_PATH}"
if [ ! -f "$FILE_PATH" ]; then
    printf "Status: 404 Not Found\r\nContent-Type: text/plain; charset=utf-8\r\n\r\nNot Found"
    exit 0
fi

case "$FILE_PATH" in
    *.html) CT="text/html; charset=utf-8" ;;
    *.css)  CT="text/css; charset=utf-8" ;;
    *.js)   CT="application/javascript; charset=utf-8" ;;
    *.png)  CT="image/png" ;;
    *.svg)  CT="image/svg+xml" ;;
    *.json) CT="application/json; charset=utf-8" ;;
    *)      CT="application/octet-stream" ;;
esac

printf "Content-Type: %s\r\nCache-Control: no-cache\r\n\r\n" "$CT"
cat "$FILE_PATH"
