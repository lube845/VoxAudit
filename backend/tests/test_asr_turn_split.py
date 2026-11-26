# -*- coding: utf-8 -*-
"""
ASR 声道模式「逐回合切分」回归测试

覆盖三件事：
  1. VAD：从合成音频里正确找出语音区间（ffmpeg silencedetect）
  2. 自适应：ASR 整条结果把多个来回揉在一起 → 按 VAD 回合重转；本来就分得细 → 不重转
  3. 时间戳单位：结构化 segments 是毫秒还是秒，不能误判

跑法：
  python3 backend/tests/test_asr_turn_split.py     # 不依赖 pytest
  pytest backend/tests/test_asr_turn_split.py      # 装了 pytest 也能跑
"""
import asyncio
import io
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
os.environ.setdefault("DB_PASSWORD", "test")
os.environ.setdefault("ADMIN_PASSWORD", "test")
os.environ.setdefault("CSP_ADAPTER_BASE_URL", "http://csp-adapter:8081")
os.environ.setdefault("ICP_API_BASE_URL", "http://escterminal:10306/v1/icp/ICP1100010")

from backend.services import audio_vad  # noqa: E402
from backend.services.asr_service import ASRService  # noqa: E402

# 左声道（坐席）开口：0-2 / 5-8 / 12-14；右声道（客户）开口：2.5-4.5 / 8.5-11
LEFT_TURNS = [(0, 2), (5, 8), (12, 14)]
RIGHT_TURNS = [(2.5, 4.5), (8.5, 11)]
TOTAL = 15.0


def _tone_channel(turns, volume=-10):
    from pydub import AudioSegment
    from pydub.generators import Sine
    ch = AudioSegment.silent(duration=int(TOTAL * 1000), frame_rate=8000)
    for s, e in turns:
        tone = Sine(440).to_audio_segment(duration=int((e - s) * 1000), volume=volume)
        ch = ch.overlay(tone, position=int(s * 1000))
    return ch


def _stereo_bytes(leak_db=None):
    """合成双声道音频；leak_db 不为 None 时，右声道混入左声道的低音量串音"""
    from pydub import AudioSegment
    left = _tone_channel(LEFT_TURNS)
    right = _tone_channel(RIGHT_TURNS)
    if leak_db is not None:
        right = _tone_channel(LEFT_TURNS, volume=leak_db).overlay(right)
    stereo = AudioSegment.from_mono_audiosegments(left, right)
    buf = io.BytesIO()
    stereo.export(buf, format="wav")
    return buf.getvalue()


def _speech_seconds(audio):
    """50ms 窗口估算真实语音时长"""
    step, spoken = 50, 0
    for i in range(0, len(audio) - step, step):
        if audio[i:i + step].dBFS > -30:
            spoken += step
    return spoken / 1000.0


def _patch_config(svc):
    async def _load(self):
        self.api_url = "http://mock"
        self.api_key = ""
        self.channel_mode = "channel"
        self.left_channel_role = "agent"
        self.right_channel_role = "customer"
        self.turn_split = True
        self.turn_max_requests = 80
        self.turn_concurrency = 4
        self.vad_noise_db = 0.0
        self.vad_min_silence = 0.3
        self.vad_dominance_db = 8.0
        self.trim_overlap = True
        self.prompt_speaker_system = ""
        self.prompt_speaker_user = ""
    ASRService._load_config = _load


# ———————————————— 1. VAD ————————————————

def test_vad_detects_turn_boundaries():
    data = _stereo_bytes()
    left = _tone_channel(LEFT_TURNS)
    buf = io.BytesIO(); left.export(buf, format="wav")

    intervals = asyncio.run(audio_vad.detect_speech_intervals(buf.getvalue()))
    got = [(round(a, 1), round(b, 1)) for a, b in intervals]
    assert got == [(0.0, 2.0), (5.0, 8.0), (12.0, 14.0)], got


# ———————————————— 2. 自适应重转 ————————————————

def test_split_interjected_turns():
    """核心场景：坐席→客户插一句→坐席，坐席前后两段不得被糅成一段。

    合成音频 e：坐席 0-2 / 2.9-5 / 8-9.5，客户 2.3-2.6（插话）/ 6-7.5。
    上游 ASR 把坐席 0-2 与 2.9-5 并成一段 0-5 —— 必须被重新切开。
    """
    from backend.services import audio_vad as av
    import array
    import math

    RATE, TOTAL = 8000, 12.0
    n = int(TOTAL * RATE)
    L = array.array("h", [0]) * n
    R = array.array("h", [0]) * n

    def add(buf, s, e, level_db, freq):
        amp = 32767 * (10 ** (level_db / 20))
        for k in range(int(s * RATE), min(int(e * RATE), n)):
            buf[k] += int(amp * math.sin(2 * math.pi * freq * k / RATE))

    for s, e in [(0, 2), (2.9, 5), (8, 9.5)]:
        add(L, s, e, -12, 440); add(R, s, e, -36, 440)
    for s, e in [(2.3, 2.6), (6, 7.5)]:
        add(R, s, e, -12, 660); add(L, s, e, -36, 660)

    inter = array.array("h", [0]) * (2 * n)
    inter[0::2] = L
    inter[1::2] = R
    import io as _io, wave
    buf = _io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(2); w.setsampwidth(2); w.setframerate(RATE)
        w.writeframes(inter.tobytes())
    stereo = buf.getvalue()

    svc = ASRService()
    _patch_config(svc)

    async def fake_transcribe(self, content, filename="audio.wav", duration=None):
        from pydub import AudioSegment
        a = AudioSegment.from_file(_io.BytesIO(content))
        dur = len(a) / 1000.0
        if "_s" in filename:  # 子块
            txt = "子块内容" * max(1, int(dur * 2))
            return {"full_text": txt,
                    "segments": [{"speaker": "s0", "speaker_name": "s0", "start_time": 0.0,
                                  "end_time": dur, "text": txt, "confidence": 0.9}],
                    "speaker_cnt": 1}
        if filename == "left.wav":  # 上游把坐席前后两句并成一段
            return {"full_text": "坐席开场" * 5,
                    "segments": [
                        {"speaker": "s0", "speaker_name": "s0", "start_time": 0.0,
                         "end_time": 5.0, "text": "坐席开场" * 5, "confidence": 0.9},
                        {"speaker": "s0", "speaker_name": "s0", "start_time": 8.0,
                         "end_time": 9.5, "text": "坐席收尾", "confidence": 0.9}],
                    "speaker_cnt": 1}
        return {"full_text": "客户插话客户长句",
                "segments": [
                    {"speaker": "s0", "speaker_name": "s0", "start_time": 2.3,
                     "end_time": 2.6, "text": "客户插话", "confidence": 0.9},
                    {"speaker": "s0", "speaker_name": "s0", "start_time": 6.0,
                     "end_time": 7.5, "text": "客户长句", "confidence": 0.9}],
                "speaker_cnt": 1}

    orig = ASRService._transcribe_with_loaded_config
    ASRService._transcribe_with_loaded_config = fake_transcribe
    try:
        res = asyncio.run(svc.transcribe_with_role(stereo, "e.wav", force_method="channel"))
    finally:
        ASRService._transcribe_with_loaded_config = orig

    assert res["turn_split"] is True
    speakers = [s["speaker"] for s in res["segments"]]
    # 坐席、客户、坐席、客户、坐席 —— 坐席被插话切开
    assert speakers == ["agent", "customer", "agent", "customer", "agent"], speakers
    # 坐席 0-5 必须被切成两段，且第二段不早于客户插话之前
    agent_starts = [s["start_time"] for s in res["segments"] if s["speaker"] == "agent"]
    assert len(agent_starts) == 3, agent_starts
    assert abs(agent_starts[0] - 0.0) < 0.1
    assert abs(agent_starts[1] - 2.9) < 0.1, agent_starts
    # 时间单调不重叠
    prev = -1.0
    for s in res["segments"]:
        assert s["start_time"] >= prev - 1e-6, res["segments"]
        prev = s["end_time"]


def test_no_split_when_segments_granular():
    """ASR 已按真实回合切好时，不应再动它。"""
    svc = ASRService()
    _patch_config(svc)
    stereo = _stereo_bytes()
    calls = []

    GOOD = {
        "left.wav": [{"speaker": 0, "text": "坐席第一句", "start": 0, "end": 2000},
                     {"speaker": 0, "text": "坐席第二句", "start": 5000, "end": 8000},
                     {"speaker": 0, "text": "坐席第三句", "start": 12000, "end": 14000}],
        "right.wav": [{"speaker": 0, "text": "客户第一句", "start": 2500, "end": 4500},
                      {"speaker": 0, "text": "客户第二句", "start": 8500, "end": 11000}],
    }

    async def fake_transcribe(self, content, filename="audio.wav", duration=None):
        calls.append(filename)
        return self._parse_transcript_result({"segments": GOOD[filename], "speaker_cnt": 1}, duration)

    orig = ASRService._transcribe_with_loaded_config
    ASRService._transcribe_with_loaded_config = fake_transcribe
    try:
        res = asyncio.run(svc.transcribe_with_role(stereo, "stereo.wav", force_method="channel"))
    finally:
        ASRService._transcribe_with_loaded_config = orig

    assert res["turn_split"] is False
    assert calls == ["left.wav", "right.wav"], calls
    assert [s["text"] for s in res["segments"]] == [
        "坐席第一句", "客户第一句", "坐席第二句", "客户第二句", "坐席第三句",
    ]


def test_mono_audio_falls_back():
    """单声道无法声道分离 → 降级 LLM 模式并打 mono_warn"""
    from pydub import AudioSegment
    svc = ASRService()
    _patch_config(svc)
    mono = _tone_channel(LEFT_TURNS)
    buf = io.BytesIO(); mono.export(buf, format="wav")

    async def fake_llm(self, content, filename="audio.wav"):
        return {"full_text": "坐席: 你好", "segments": [
            {"speaker": "agent", "speaker_name": "坐席", "start_time": 0.0,
             "end_time": 1.0, "text": "你好", "confidence": 0.9}], "channel_mode": False}

    orig = ASRService._transcribe_with_role_llm
    ASRService._transcribe_with_role_llm = fake_llm
    try:
        res = asyncio.run(svc.transcribe_with_role(buf.getvalue(), "mono.wav", force_method="channel"))
    finally:
        ASRService._transcribe_with_role_llm = orig

    assert res["mono_warn"] is True


# ———————————————— 3. 时间戳单位 ————————————————

def test_timestamp_unit_detection():
    svc = ASRService()
    cases = [
        # (说明, segments, 时长, 期望末段结束)
        ("毫秒", [{"speaker": 0, "text": "你好啊", "start": 0, "end": 2000},
                  {"speaker": 1, "text": "嗯嗯", "start": 2500, "end": 4500}], 15.0, 4.5),
        ("秒", [{"speaker": 0, "text": "你好啊", "start": 0, "end": 2.0}], 15.0, 2.0),
        ("长通话毫秒", [{"speaker": 0, "text": "很长的一段话", "start": 0, "end": 600000}], 1800.0, 600.0),
        ("长通话秒", [{"speaker": 0, "text": "很长的一段话", "start": 0, "end": 1750.0}], 1800.0, 1750.0),
    ]
    for name, segs, dur, expected_end in cases:
        res = svc._parse_transcript_result({"segments": segs}, duration=dur)
        assert res["segments"][-1]["end_time"] == expected_end, (name, res["segments"])


def test_markdown_fallback():
    svc = ASRService()
    md = ("# 对话记录\n\n**说话人0** `00:00 - 00:08`\n\n> 你好呀\n> 第二行\n\n"
          "**说话人1** `00:08 - 00:15`\n\n> 嗯\n")
    res = svc._parse_transcript_result({"markdown": md}, duration=15.0)
    assert [s["text"] for s in res["segments"]] == ["你好呀 第二行", "嗯"]
    assert [s["start_time"] for s in res["segments"]] == [0, 8]


# ———————————————— 4. 串音 / 重叠 ————————————————

def test_vad_ignores_cross_channel_leakage():
    """右声道混入左声道 -32dB 串音时，不应多切出客户回合。"""
    from pydub import AudioSegment
    stereo = AudioSegment.from_file(io.BytesIO(_stereo_bytes(leak_db=-32)))
    left, right = stereo.split_to_mono()
    left_iv, right_iv, diag = audio_vad.pair_turn_intervals(left, right)
    assert [(round(a, 1), round(b, 1)) for a, b in left_iv] == [(0.0, 2.0), (5.0, 8.0), (12.0, 14.0)], left_iv
    assert [(round(a, 1), round(b, 1)) for a, b in right_iv] == [(2.5, 4.5), (8.5, 11.0)], right_iv
    assert diag["leaked_frames"] > 0


def test_merged_segments_have_no_time_overlap():
    """端到端：带串音的录音经转写+合并后，片段时间范围不得互相覆盖。"""
    svc = ASRService()
    _patch_config(svc)
    stereo = _stereo_bytes(leak_db=-32)

    async def fake_transcribe(self, content, filename="audio.wav", duration=None):
        from pydub import AudioSegment
        audio = AudioSegment.from_file(io.BytesIO(content))
        spoken = _speech_seconds(audio)
        txt = "字" * max(1, int(spoken * 10))
        return {"full_text": txt,
                "segments": [{"speaker": "speaker_0", "speaker_name": "speaker_0",
                              "start_time": 0.0, "end_time": len(audio) / 1000.0,
                              "text": txt, "confidence": 0.95}],
                "speaker_cnt": 1}

    orig = ASRService._transcribe_with_loaded_config
    ASRService._transcribe_with_loaded_config = fake_transcribe
    try:
        res = asyncio.run(svc.transcribe_with_role(stereo, "stereo.wav", force_method="channel"))
    finally:
        ASRService._transcribe_with_loaded_config = orig

    prev_end = -1.0
    for seg in res["segments"]:
        assert seg["start_time"] >= prev_end, [s["start_time"] for s in res["segments"]]
        prev_end = seg["end_time"]
    assert [s["speaker"] for s in res["segments"]] == ["agent", "customer", "agent", "customer", "agent"]


def test_find_split_targets():
    """一段内若含多个真实开口回合（中间有停顿），应被判为需要切开。"""
    svc = ASRService()
    _patch_config(svc)
    intervals = [(0.0, 2.0), (2.9, 5.0), (8.0, 9.5)]
    segs = [
        {"start_time": 0.0, "end_time": 5.0, "text": "坐席前后两句"},  # 跨了 2.0-2.9 的停顿
        {"start_time": 8.0, "end_time": 9.5, "text": "坐席收尾"},       # 单回合，不该切
    ]
    targets = svc._find_split_targets(segs, intervals)
    assert len(targets) == 1
    idx, inner = targets[0]
    assert idx == 0
    assert len(inner) == 2

    # 连续语音（无停顿）不应被判为多回合
    tight = [(0.0, 3.0)]
    assert svc._find_split_targets([{"start_time": 0.0, "end_time": 3.0, "text": "x"}], tight) == []


def test_mono_audio_falls_back():
    """单声道无法声道分离 → 降级 LLM 模式并打 mono_warn"""
    from pydub import AudioSegment
    svc = ASRService()
    _patch_config(svc)
    mono = _tone_channel(LEFT_TURNS)
    buf = io.BytesIO(); mono.export(buf, format="wav")

    async def fake_llm(self, content, filename="audio.wav"):
        return {"full_text": "坐席: 你好", "segments": [
            {"speaker": "agent", "speaker_name": "坐席", "start_time": 0.0,
             "end_time": 1.0, "text": "你好", "confidence": 0.9}], "channel_mode": False}

    orig = ASRService._transcribe_with_role_llm
    ASRService._transcribe_with_role_llm = fake_llm
    try:
        res = asyncio.run(svc.transcribe_with_role(buf.getvalue(), "mono.wav", force_method="channel"))
    finally:
        ASRService._transcribe_with_role_llm = orig

    assert res["mono_warn"] is True


# ———————————————— 3. 时间戳单位 ————————————————

def test_timestamp_unit_detection():
    svc = ASRService()
    cases = [
        # (说明, segments, 时长, 期望末段结束)
        ("毫秒", [{"speaker": 0, "text": "你好啊", "start": 0, "end": 2000},
                  {"speaker": 1, "text": "嗯嗯", "start": 2500, "end": 4500}], 15.0, 4.5),
        ("秒", [{"speaker": 0, "text": "你好啊", "start": 0, "end": 2.0}], 15.0, 2.0),
        ("长通话毫秒", [{"speaker": 0, "text": "很长的一段话", "start": 0, "end": 600000}], 1800.0, 600.0),
        ("长通话秒", [{"speaker": 0, "text": "很长的一段话", "start": 0, "end": 1750.0}], 1800.0, 1750.0),
    ]
    for name, segs, dur, expected_end in cases:
        res = svc._parse_transcript_result({"segments": segs}, duration=dur)
        assert res["segments"][-1]["end_time"] == expected_end, (name, res["segments"])


def test_markdown_fallback():
    svc = ASRService()
    md = ("# 对话记录\n\n**说话人0** `00:00 - 00:08`\n\n> 你好呀\n> 第二行\n\n"
          "**说话人1** `00:08 - 00:15`\n\n> 嗯\n")
    res = svc._parse_transcript_result({"markdown": md}, duration=15.0)
    assert [s["text"] for s in res["segments"]] == ["你好呀 第二行", "嗯"]
    assert [s["start_time"] for s in res["segments"]] == [0, 8]


# ———————————————— 4. 串音 / 重叠 ————————————————

def test_vad_ignores_cross_channel_leakage():
    """右声道混入左声道 -32dB 串音时，不应多切出客户回合。"""
    from pydub import AudioSegment
    stereo = AudioSegment.from_file(io.BytesIO(_stereo_bytes(leak_db=-32)))
    left, right = stereo.split_to_mono()
    left_iv, right_iv, diag = audio_vad.pair_turn_intervals(left, right)
    assert [(round(a, 1), round(b, 1)) for a, b in left_iv] == [(0.0, 2.0), (5.0, 8.0), (12.0, 14.0)], left_iv
    assert [(round(a, 1), round(b, 1)) for a, b in right_iv] == [(2.5, 4.5), (8.5, 11.0)], right_iv
    assert diag["leaked_frames"] > 0


def test_merged_segments_have_no_time_overlap():
    """端到端：带串音的录音经转写+合并后，片段时间范围不得互相覆盖。"""
    svc = ASRService()
    _patch_config(svc)
    stereo = _stereo_bytes(leak_db=-32)

    async def fake_transcribe(self, content, filename="audio.wav", duration=None):
        from pydub import AudioSegment
        audio = AudioSegment.from_file(io.BytesIO(content))
        spoken = _speech_seconds(audio)
        txt = "字" * max(1, int(spoken * 10))
        return {"full_text": txt,
                "segments": [{"speaker": "speaker_0", "speaker_name": "speaker_0",
                              "start_time": 0.0, "end_time": len(audio) / 1000.0,
                              "text": txt, "confidence": 0.95}],
                "speaker_cnt": 1}

    orig = ASRService._transcribe_with_loaded_config
    ASRService._transcribe_with_loaded_config = fake_transcribe
    try:
        res = asyncio.run(svc.transcribe_with_role(stereo, "stereo.wav", force_method="channel"))
    finally:
        ASRService._transcribe_with_loaded_config = orig

    prev_end = -1.0
    for seg in res["segments"]:
        assert seg["start_time"] >= prev_end, [s["start_time"] for s in res["segments"]]
        prev_end = seg["end_time"]
    assert [s["speaker"] for s in res["segments"]] == ["agent", "customer", "agent", "customer", "agent"]


if __name__ == "__main__":
    failures = 0
    for name, fn in sorted(globals().items()):
        if not name.startswith("test_") or not callable(fn):
            continue
        try:
            fn()
            print(f"PASS  {name}")
        except AssertionError as e:
            failures += 1
            print(f"FAIL  {name}: {e}")
        except Exception as e:  # noqa: BLE001
            failures += 1
            print(f"ERROR {name}: {e!r}")
    print(f"\n{'全部通过' if failures == 0 else f'{failures} 个失败'}")
    sys.exit(1 if failures else 0)
