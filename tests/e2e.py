"""Сквозная проверка: зритель подключается, агент (headless) отвечает, идут кадры и события."""
import asyncio, json, sys
from websockets.asyncio.client import connect

CODE = sys.argv[1]
URL = f"ws://localhost:8765/?role=viewer&code={CODE}"

async def main():
    got = {"accepted": False, "frames": 0, "cur": 0}
    async with connect(URL, max_size=None) as ws:
        await ws.send(json.dumps({"t": "hello", "name": "Тест"}))
        async def reader():
            async for m in ws:
                if isinstance(m, bytes):
                    got["frames"] += 1
                    if got["frames"] == 1:
                        print("первый кадр:", len(m), "байт, JPEG:", m[:2] == b"\xff\xd8")
                else:
                    d = json.loads(m)
                    if d["t"] == "accepted":
                        got["accepted"] = True; print("accepted", d)
                    elif d["t"] == "cur":
                        got["cur"] += 1
                    else:
                        print("msg", d)
        task = asyncio.create_task(reader())
        await asyncio.sleep(1.0)
        for ev in [
            {"t": "move", "x": .5, "y": .5},
            {"t": "down", "x": .25, "y": .25, "b": 0},
            {"t": "up", "x": .25, "y": .25, "b": 0},
            {"t": "wheel", "x": .5, "y": .5, "dy": 2},
            {"t": "key", "down": True, "code": "KeyA", "key": "a"},
            {"t": "key", "down": False, "code": "KeyA", "key": "a"},
            {"t": "key", "down": True, "code": "Enter", "key": "Enter"},
            {"t": "key", "down": False, "code": "Enter", "key": "Enter"},
            {"t": "draw", "pts": [[.1, .1], [.2, .2]], "c": "#ff3b30"},
            {"t": "clear"},
        ]:
            await ws.send(json.dumps(ev)); await asyncio.sleep(0.05)
        await asyncio.sleep(1.5)
        task.cancel()
    print("итог:", got)
    assert got["accepted"] and got["frames"] > 0
    print("OK")

asyncio.run(main())
