"""Measure a synthetic speech response without modifying student submissions."""
from __future__ import annotations

import argparse
import asyncio
import json
import os
from pathlib import Path
import statistics
import sys
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from backend.app.services.config_store import config_store
from backend.app.services.realtime_dialog import RealtimeDialogClient, realtime_error_message


async def probe(proxy: str, save_audio: bool) -> dict:
    os.environ["VOLC_REALTIME_PROXY"] = proxy
    client = RealtimeDialogClient(system_prompt="你是语音链路测试助手，只朗读用户给出的测试文字。",
                                  config=config_store.read_private())
    frames: list[dict] = []
    audio = bytearray()
    result = {"proxy_mode": proxy if proxy in {"auto", "direct"} else "explicit"}
    try:
        await client.connect()
        result["connect_ms"] = client.connection_ms
        started = time.monotonic()
        await client.chat_text_query("请朗读：这是编译技术课程的语音链路测试。词法分析生成记号序列，语法分析构建语法树，随后检查符号表与语义规则。")
        while time.monotonic() - started < 45:
            response = await asyncio.wait_for(client.receive(), timeout=15)
            if response.get("message_type") == "SERVER_ERROR":
                raise RuntimeError("provider error " + str(response.get("code")))
            payload = response.get("payload_msg")
            if response.get("message_type") == "SERVER_ACK" and isinstance(payload, bytes):
                frames.append({"at_ms": round((time.monotonic() - started) * 1000, 2),
                               "duration_ms": len(payload) / 4 / 24, "bytes": len(payload)})
                if save_audio:
                    audio.extend(payload)
            if response.get("event") == 359:
                break
        if not frames:
            raise RuntimeError("no audio received")
        gaps = sorted(b["at_ms"] - a["at_ms"] for a, b in zip(frames, frames[1:]))
        result.update(status="ok", first_audio_ms=frames[0]["at_ms"], chunks=len(frames),
                      audio_ms=round(sum(f["duration_ms"] for f in frames), 2),
                      median_chunk_ms=statistics.median(f["duration_ms"] for f in frames),
                      max_packet_gap_ms=round(max(gaps, default=0), 2), timing=frames)
    except Exception as exc:
        result.update(status="failed", error_type=type(exc).__name__, message=realtime_error_message(exc))
    finally:
        try:
            await client.finish_session()
        except Exception:
            pass
        await client.close()
    directory = ROOT / "output/diagnostics"
    directory.mkdir(parents=True, exist_ok=True)
    name = "voice-" + str(result["proxy_mode"])
    (directory / f"{name}.json").write_text(json.dumps(result, ensure_ascii=False, indent=2))
    if save_audio and audio:
        (directory / f"{name}.f32").write_bytes(audio)
    return result


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--proxy", default="auto", help="auto, direct, or an HTTP/SOCKS proxy URL")
    parser.add_argument("--save-audio", action="store_true", help="Save only this synthetic response as 24 kHz float32 PCM")
    args = parser.parse_args()
    result = asyncio.run(probe(args.proxy, args.save_audio))
    print(json.dumps({k: v for k, v in result.items() if k != "timing"}, ensure_ascii=False, indent=2))
    return 0 if result["status"] == "ok" else 1


if __name__ == "__main__":
    raise SystemExit(main())
