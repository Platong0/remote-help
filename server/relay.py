"""Реле: сводит агента (у Миши) и зрителя (у Платона) по коду и пересылает всё между ними.

Подключение: ws://host:PORT/?role=agent&code=ABCD2345  или  ?role=viewer&code=ABCD2345
Текст (JSON) и бинарные кадры пересылаются как есть, реле их не читает.
"""
import asyncio
import os
import sys
from http import HTTPStatus
from urllib.parse import parse_qs, urlparse

from websockets.asyncio.server import serve

rooms = {}  # code -> {"agent": ws | None, "viewer": ws | None}


async def handler(ws):
    q = parse_qs(urlparse(ws.request.path).query)
    role = (q.get("role") or [""])[0]
    code = (q.get("code") or [""])[0].upper()
    if role not in ("agent", "viewer") or not (4 <= len(code) <= 16):
        await ws.close(4000, "bad request")
        return

    other_role = "viewer" if role == "agent" else "agent"

    if role == "agent":
        if code in rooms and rooms[code]["agent"] is not None:
            await ws.close(4001, "code busy")
            return
        rooms[code] = {"agent": ws, "viewer": None}
    else:
        room = rooms.get(code)
        if not room or room["agent"] is None:
            await ws.close(4004, "no such code")
            return
        if room["viewer"] is not None:
            await ws.close(4001, "viewer already connected")
            return
        room["viewer"] = ws
        await room["agent"].send('{"t":"viewer_joined"}')

    print(f"[{code}] {role} подключился", flush=True)
    try:
        async for msg in ws:
            peer = rooms.get(code, {}).get(other_role)
            if peer is not None:
                try:
                    await peer.send(msg)
                except Exception:
                    pass
    finally:
        room = rooms.get(code)
        if room:
            if room.get(role) is ws:
                room[role] = None
            peer = room.get(other_role)
            if peer is not None:
                try:
                    await peer.send('{"t":"peer_left"}')
                except Exception:
                    pass
            if room["agent"] is None and room["viewer"] is None:
                rooms.pop(code, None)
            elif role == "agent":
                # агент ушёл: комнату закрываем целиком
                if peer is not None:
                    await peer.close(4005, "agent left")
                rooms.pop(code, None)
        print(f"[{code}] {role} отключился", flush=True)


VIEWER = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "viewer", "index.html")


def serve_page(connection, request):
    """Обычный HTTP-запрос (не WebSocket) отдаёт страницу зрителя."""
    path = urlparse(request.path).path
    if request.headers.get("Upgrade", "").lower() == "websocket":
        return None
    if path == "/health":
        return connection.respond(HTTPStatus.OK, "ok\n")
    if path in ("/", "/index.html"):
        try:
            with open(VIEWER, "r", encoding="utf-8") as f:
                body = f.read()
        except OSError:
            return connection.respond(HTTPStatus.NOT_FOUND, "viewer not found\n")
        resp = connection.respond(HTTPStatus.OK, body)  # сам ставит Content-Length
        del resp.headers["Content-Type"]
        resp.headers["Content-Type"] = "text/html; charset=utf-8"
        resp.headers["Cache-Control"] = "no-store"
        return resp
    return connection.respond(HTTPStatus.NOT_FOUND, "not found\n")


async def main():
    port = int(os.environ.get("PORT", "8765"))
    async with serve(handler, "0.0.0.0", port, max_size=8 * 1024 * 1024, process_request=serve_page):
        print(f"Реле слушает порт {port}", flush=True)
        await asyncio.Future()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        sys.exit(0)
