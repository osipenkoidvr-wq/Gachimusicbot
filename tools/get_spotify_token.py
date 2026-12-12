#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Одноразовое получение SPOTIFY_REFRESH_TOKEN для бота.

Запускать у себя на компьютере (не на хостинге):

    python tools/get_spotify_token.py

Нужен только Python 3.9+, сторонние библиотеки не требуются.

Перед запуском в https://developer.spotify.com/dashboard → ваше приложение →
Settings → Redirect URIs добавьте ровно:

    http://127.0.0.1:8888/callback

Скрипт откроет браузер, вы войдёте в Spotify тем аккаунтом, в котором
должен появиться плейлист турнира, и скрипт напечатает refresh token.
"""

import base64
import getpass
import http.server
import json
import os
import secrets
import sys
import threading
import urllib.error
import urllib.parse
import urllib.request
import webbrowser

REDIRECT_URI = "http://127.0.0.1:8888/callback"
SCOPES = "playlist-modify-public playlist-modify-private playlist-read-private"


def main() -> int:
    client_id = os.getenv("SPOTIFY_CLIENT_ID") or input("SPOTIFY_CLIENT_ID: ").strip()
    client_secret = os.getenv("SPOTIFY_CLIENT_SECRET") or getpass.getpass(
        "SPOTIFY_CLIENT_SECRET (ввод скрыт): "
    ).strip()
    if not client_id or not client_secret:
        print("Нужны Client ID и Client Secret.")
        return 1

    state = secrets.token_urlsafe(16)
    result: dict = {}

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            parsed = urllib.parse.urlparse(self.path)
            if parsed.path != "/callback":
                self.send_response(404)
                self.end_headers()
                return
            qs = urllib.parse.parse_qs(parsed.query)
            if qs.get("state", [""])[0] != state:
                result["error"] = "state не совпал"
            elif "error" in qs:
                result["error"] = qs["error"][0]
            else:
                result["code"] = qs.get("code", [""])[0]
            ok = "code" in result
            body = (
                "Готово! Можно закрыть вкладку и вернуться в терминал."
                if ok else f"Ошибка: {result.get('error')}"
            )
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(f"<h2>{body}</h2>".encode("utf-8"))
            threading.Thread(target=self.server.shutdown, daemon=True).start()

        def log_message(self, *args):
            pass

    server = http.server.HTTPServer(("127.0.0.1", 8888), Handler)

    auth_url = "https://accounts.spotify.com/authorize?" + urllib.parse.urlencode({
        "client_id": client_id,
        "response_type": "code",
        "redirect_uri": REDIRECT_URI,
        "scope": SCOPES,
        "state": state,
        "show_dialog": "true",
    })
    print("\nОткрываю браузер для входа в Spotify…")
    print("Если не открылся, перейдите по ссылке вручную:\n")
    print(auth_url + "\n")
    webbrowser.open(auth_url)

    server.serve_forever()
    server.server_close()

    if "code" not in result:
        print(f"❌ Авторизация не удалась: {result.get('error')}")
        return 1

    basic = base64.b64encode(f"{client_id}:{client_secret}".encode()).decode()
    req = urllib.request.Request(
        "https://accounts.spotify.com/api/token",
        data=urllib.parse.urlencode({
            "grant_type": "authorization_code",
            "code": result["code"],
            "redirect_uri": REDIRECT_URI,
        }).encode(),
        headers={
            "Authorization": f"Basic {basic}",
            "Content-Type": "application/x-www-form-urlencoded",
        },
    )
    try:
        with urllib.request.urlopen(req) as resp:
            tokens = json.load(resp)
    except urllib.error.HTTPError as e:
        print(f"❌ Ошибка обмена кода на токен: {e.code} {e.read().decode(errors='replace')}")
        return 1

    refresh = tokens.get("refresh_token")
    if not refresh:
        print(f"❌ Spotify не вернул refresh token: {tokens}")
        return 1

    print("✅ Готово! Добавьте в переменные окружения бота на Bothost:\n")
    print(f"SPOTIFY_REFRESH_TOKEN={refresh}\n")
    print("Никому не показывайте этот токен и не коммитьте его в репозиторий.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
