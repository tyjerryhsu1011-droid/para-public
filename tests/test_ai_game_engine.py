from __future__ import annotations

import json
import random
from pathlib import Path

from fastapi.testclient import TestClient

from app.config import ConfigManager
from app.db import Database
from app.main import create_app
from app.services.ai_game_engine import (
    TaggedStreamParser,
    apply_state_patch,
    build_engine_system_prompt,
    default_engine_config,
    normalize_engine_config,
    roll_initial_state,
)
from app.services.ai_presets import PROMPT_MASTER_ID


def _parse_sse_events(body: str) -> list[dict]:
    out: list[dict] = []
    for frame in body.split("\n\n"):
        for line in frame.splitlines():
            if line.startswith("data:"):
                out.append(json.loads(line[5:].strip()))
    return out


def test_engine_config_state_and_prompt_substitution():
    raw_vars = [
        {"key": "bid", "label": "出價", "type": "number", "initial": 100, "min": 0, "max": 500},
        {"key": "patience", "label": "耐心", "type": "meter", "initial": 80, "min": 0, "max": 100},
        {
            "key": "reserve",
            "label": "底價",
            "type": "number",
            "initial": 250,
            "min": 100,
            "max": 400,
            "random_min": 200,
            "random_max": 350,
            "secret": True,
        },
        {"key": "status", "label": "狀態", "type": "text", "initial": "競標中"},
    ] + [{"key": f"extra_{i}", "label": f"E{i}", "type": "number", "initial": i} for i in range(20)]

    cfg = normalize_engine_config(
        {
            "enabled": True,
            "auto_format_prompt": True,
            "enable_thought": True,
            "end_statuses": ["成交", "流標", "E3", "E4", "E5", "E6", "E7", "E8", "E9"],
            "vars": raw_vars,
        }
    )
    assert len(cfg["vars"]) == 16
    assert len(cfg["end_statuses"]) == 8

    defaults = default_engine_config()
    assert defaults["enable_thought"] is True
    assert defaults["auto_format_prompt"] is True
    assert defaults["end_statuses"] == ["DEAL", "KICK_OUT", "END"]

    random.seed(42)
    rolled = roll_initial_state(cfg)
    assert 200 <= rolled["reserve"] <= 350

    prompt, live = build_engine_system_prompt(
        "目前出價 {bid}，未知 {unknown_var}。",
        cfg,
        {"bid": 100, "patience": 80, "reserve": 260, "status": "競標中"},
    )
    assert "目前出價 100，未知 {unknown_var}。" in prompt
    assert "【當前系統狀態" in prompt
    assert "絕密" in prompt
    assert "<thought>" in prompt and "<state>" in prompt and "<reply>" in prompt
    assert live["reserve"] == 260

    no_fmt_cfg = normalize_engine_config({**cfg, "auto_format_prompt": False})
    no_fmt_prompt, _ = build_engine_system_prompt("手寫規則", no_fmt_cfg, live)
    assert "<reply>" not in no_fmt_prompt

    next_state, changes, ended = apply_state_patch(
        cfg,
        live,
        {"bid_delta": 999, "patience_delta": -30, "status": "成交"},
    )
    assert next_state["bid"] == 500
    assert changes["bid"] == {"prev": 100, "next": 500, "delta": 400}
    assert next_state["patience"] == 50
    assert changes["patience"] == {"prev": 80, "next": 50, "delta": -30}
    assert ended is True and next_state["status"] == "成交"


def test_tagged_stream_parser_and_fallbacks():
    eng = normalize_engine_config(
        {
            "enabled": True,
            "enable_thought": True,
            "auto_format_prompt": True,
            "end_statuses": ["DEAL"],
            "vars": [
                {"key": "trust", "label": "信任", "type": "meter", "initial": 40, "min": 0, "max": 100},
                {"key": "status", "label": "狀態", "type": "text", "initial": "進行中"},
            ],
        }
    )

    sample = (
        "<thought>\n檢查 1：符合條件\n</thought>\n"
        '<state>{"trust_delta": 15, "status": "進行中"}</state>\n'
        "<reply>你好，這是一段正式回覆。</reply>"
    )
    parser = TaggedStreamParser(eng, {"trust": 40, "status": "進行中"})
    events = []
    for i in range(0, len(sample), 3):
        events.extend(parser.feed(sample[i : i + 3]))
    events.extend(parser.flush())

    reply_text = "".join(e["text"] for e in events if e["type"] == "delta")
    assert reply_text == "你好，這是一段正式回覆。"
    assert any(e["type"] == "thought" and "檢查 1" in e["text"] for e in events)
    state_ev = next(e for e in events if e["type"] == "state")
    assert state_ev["state"] == {"trust": 55, "status": "進行中"}
    assert state_ev["changes"]["trust"] == {"prev": 40, "next": 55, "delta": 15}
    assert state_ev["ended"] is False

    p_json = TaggedStreamParser(eng, {"trust": 40, "status": "進行中"})
    je = p_json.feed('{"thought":"純JSON","trust_delta":5,"status":"DEAL","reply":"JSON回覆"}') + p_json.flush()
    assert "".join(e["text"] for e in je if e["type"] == "delta") == "JSON回覆"
    j_state = next(e for e in je if e["type"] == "state")
    assert j_state["state"]["trust"] == 45 and j_state["ended"] is True

    p_txt = TaggedStreamParser(eng, {"trust": 40, "status": "進行中"})
    te = p_txt.feed("這是一段沒有任何標籤的普通回覆。") + p_txt.flush()
    assert "".join(e["text"] for e in te if e["type"] == "delta") == "這是一段沒有任何標籤的普通回覆。"


def test_preset_engine_and_story_stream_sse(tmp_path: Path):
    data_dir = tmp_path / "data"
    media_root = tmp_path / "library"
    data_dir.mkdir()
    media_root.mkdir()
    cfg = ConfigManager(config_path=data_dir / "config.json", data_dir=data_dir)
    cfg.update({"media_root": str(media_root), "ai_model": "demo-writer:8b"})
    db = Database(data_dir / "para.db")

    def fake_chat(_payload: dict) -> dict:
        return {
            "message": {
                "content": (
                    "<thought>規則 0 檢查：本輪增加信任。</thought>\n"
                    '<state>{"trust_delta": 10, "status": "進行中"}</state>\n'
                    "<reply>門緩緩打開，歡迎來到拍賣廳。</reply>"
                )
            }
        }

    app = create_app(config=cfg, db=db, start_workers=False, ai_chat_fn=fake_chat)
    client = TestClient(app, client=("127.0.0.1", 50000))
    assert client.post("/api/auth/setup", json={"password": "EngineTestPass123!"}).status_code == 200

    # 內建「提示詞高手」保留標準 json+text 匯入區塊且不可刪除／覆寫
    assert client.delete(f"/api/ai/presets/{PROMPT_MASTER_ID}").status_code == 400
    assert client.post("/api/ai/presets", json={"id": PROMPT_MASTER_ID, "name": "hack", "prompt": "x"}).status_code == 400
    pm = client.get("/api/ai/presets").json()["presets"][0]
    assert pm["id"] == PROMPT_MASTER_ID and "```json" in pm["prompt"] and "```text" in pm["prompt"] and "end_statuses" in pm["prompt"]

    eng = {
        "enabled": True,
        "auto_format_prompt": True,
        "enable_thought": True,
        "end_statuses": ["結束"],
        "vars": [
            {"key": "trust", "label": "信任", "type": "meter", "initial": 40, "min": 0, "max": 100, "secret": False},
            {"key": "status", "label": "狀態", "type": "text", "initial": "開場"},
        ],
    }
    r_save = client.post("/api/ai/presets", json={"name": "互動測試", "prompt": "信任：{trust}", "engine": eng})
    assert r_save.status_code == 200
    saved = r_save.json()["preset"]
    assert saved["engine"]["enabled"] is True

    r_stream = client.post(
        "/api/ai/story/stream",
        json={
            "messages": [{"role": "user", "content": "你好"}],
            "system_prompt": "信任：{trust}",
            "engine": eng,
            "engine_state": {"trust": 40, "status": "開場"},
        },
    )
    assert r_stream.status_code == 200
    evs = _parse_sse_events(r_stream.text)
    assert any(e["type"] == "thought" and "規則 0" in e["text"] for e in evs)
    rendered = ""
    for e in evs:
        if e["type"] == "replace":
            rendered = e["text"]
        elif e["type"] == "delta":
            rendered += e["text"]
    assert rendered == "門緩緩打開，歡迎來到拍賣廳。"
    state_evs = [e for e in evs if e["type"] == "state"]
    assert state_evs[-1]["state"]["trust"] == 50
    # 慢速串流附帶 changes delta；極速完成快照重播時 changes 為 {}
    if state_evs[-1]["changes"]:
        assert state_evs[-1]["changes"]["trust"]["delta"] == 10
    assert state_evs[-1]["ended"] is False

    jobs = client.get("/api/ai/stream-jobs").json()["jobs"]
    assert jobs and "規則 0" in jobs[0]["thought"]
    assert jobs[0]["engine_state"]["trust"] == 50
    db.close()


def test_repetition_loop_guard_allows_wide_markdown_tables():
    from app.services.ai_runtime import RepetitionLoopGuard

    wide_tables = (
        "1. 變數黑板設定表\n\n"
        "| 鍵名 | 顯示名 | 型別 | 初始值 | 上下限 / 隨機起迄 | 絕密 | 用途說明 | 結束狀態詞建議 |\n"
        "| :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- |\n"
        "| bid | 出價 | number | 100 | 0~500 | 否 | 玩家目前出價 | 成交 |\n",
        "| " + " | ".join(f"C{i}" for i in range(12)) + " |\n|" + " --- |" * 12 + "\n",
        "|" + ":---:|" * 10 + "\n",
        "章節標題\n\n" + ("-" * 48) + "\n\n內文繼續。",
    )
    for sample in wide_tables:
        g = RepetitionLoopGuard()
        for ch in sample:
            assert g.feed(ch) is False, f"寬版 Markdown 結構遭誤殺：{sample[:80]}"

    g_runaway = RepetitionLoopGuard()
    assert g_runaway.feed("表頭\n" + ("| :--- " * 60)) is True
