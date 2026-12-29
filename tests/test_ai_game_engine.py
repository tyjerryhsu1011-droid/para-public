from __future__ import annotations

import json
import random
from pathlib import Path

from fastapi.testclient import TestClient

from app.config import ConfigManager
from app.db import Database
from app.main import create_app
from app.services.ai_game_engine import (
    MAX_ENGINE_VARS,
    TaggedStreamParser,
    apply_state_patch,
    init_engine_state,
    normalize_engine_config,
    render_prompt_with_engine,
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
            "append_format": True,
            "include_thought": True,
            "end_statuses": ["成交", "流標"],
            "vars": raw_vars,
        }
    )
    assert cfg is not None
    assert len(cfg["vars"]) == MAX_ENGINE_VARS

    st = init_engine_state(cfg, rng=random.Random(42))
    assert 200 <= st["values"]["reserve"] <= 350
    assert st["ended"] is False

    # 僅替換已宣告鍵名，未宣告佔位符保留原樣
    prompt = render_prompt_with_engine("目前出價 {bid}，未知 {unknown_var}。", cfg, st)
    assert "目前出價 100，未知 {unknown_var}。" in prompt
    assert "【當前系統狀態】" in prompt
    assert "<thought>" in prompt and "<state>" in prompt and "<reply>" in prompt

    # 程式端精算 delta 並夾住上下限 + 觸發結束狀態
    st2 = apply_state_patch(cfg, st, {"bid_delta": 999, "patience_delta": -30, "status": "成交"})
    assert st2["values"]["bid"] == 500
    assert st2["deltas"]["bid"] == 400
    assert st2["values"]["patience"] == 50
    assert st2["deltas"]["patience"] == -30
    assert st2["ended"] is True and st2["end_status"] == "成交"
    assert st2["turn"] == 1


def test_tagged_stream_parser_and_fallbacks():
    # 1. 逐字切割仍能乾淨分離 thought / state / reply，不漏字也不外洩標籤
    sample = (
        "<thought>\n檢查 1：符合條件\n</thought>\n"
        '<state>{"trust_delta": +15, "status": "進行中"}</state>\n'
        "<reply>你好，這是一段正式回覆。</reply>"
    )
    parser = TaggedStreamParser()
    events = []
    for i in range(0, len(sample), 3):
        events.extend(parser.feed(sample[i : i + 3]))
    events.extend(parser.finalize())

    reply_text = "".join(e["text"] for e in events if e["type"] == "delta")
    assert reply_text == "你好，這是一段正式回覆。"
    assert any(e["type"] == "thought" and "檢查 1" in e["text"] for e in events)
    state_ev = next(e for e in events if e["type"] == "state_json")
    assert state_ev["patch"] == {"trust_delta": 15, "status": "進行中"}

    # 2. 純 JSON 降級容錯
    p_json = TaggedStreamParser()
    je = p_json.feed('{"thought":"純JSON","trust_delta":5,"reply":"JSON回覆"}') + p_json.finalize()
    assert "".join(e["text"] for e in je if e["type"] == "delta") == "JSON回覆"
    assert any(e["type"] == "state_json" and e["patch"]["trust_delta"] == 5 for e in je)

    # 3. 純文字降級容錯（零吞字）
    p_txt = TaggedStreamParser()
    te = p_txt.feed("這是一段沒有任何標籤的普通回覆。") + p_txt.finalize()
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

    # 內建「提示詞高手」不可刪除或覆寫
    assert client.delete(f"/api/ai/presets/{PROMPT_MASTER_ID}").status_code == 400
    assert client.post("/api/ai/presets", json={"id": PROMPT_MASTER_ID, "name": "hack", "prompt": "x"}).status_code == 400

    eng = {
        "enabled": True,
        "append_format": True,
        "include_thought": True,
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

    # 串流應依序回傳 state、engine_phase、thought、delta、state(更新後) 與 done
    r_stream = client.post(
        "/api/ai/story/stream",
        json={
            "messages": [{"role": "user", "content": "你好"}],
            "system_prompt": "信任：{trust}",
            "engine": eng,
            "engine_state": {"values": {"trust": 40, "status": "開場"}, "turn": 0},
        },
    )
    assert r_stream.status_code == 200
    evs = _parse_sse_events(r_stream.text)
    assert any(e["type"] == "thought" and "規則 0" in e["text"] for e in evs)
    # AIStreamHub 快取重播時可能以 replace 一次送回最終文字
    rendered = ""
    for e in evs:
        if e["type"] == "replace":
            rendered = e["text"]
        elif e["type"] == "delta":
            rendered += e["text"]
    assert rendered == "門緩緩打開，歡迎來到拍賣廳。"
    states = [e["state"] for e in evs if e["type"] == "state"]
    assert states[-1]["values"]["trust"] == 50
    assert states[-1]["deltas"]["trust"] == 10

    # AIStreamHub 快照應保留 thought 與 engine_state
    jobs = client.get("/api/ai/stream-jobs").json()["jobs"]
    assert jobs and "規則 0" in jobs[0]["thought"]
    assert jobs[0]["engine_state"]["values"]["trust"] == 50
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

    # 真正失控的超長分隔列（>= 240 字元）仍須煞車
    g_runaway = RepetitionLoopGuard()
    assert g_runaway.feed("表頭\n" + ("| :--- " * 60)) is True
