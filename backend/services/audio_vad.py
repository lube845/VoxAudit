"""
音频语音活动检测（VAD）与双声道能量仲裁

为什么需要「仲裁」
------------------
声道模式下左右声道各含一方说话，但真实录音里经常有串音/回声：对方的声音会以
低十几 dB 的音量混进本声道。若只用「本声道有没有声音」来切回合，串音会被误判成
本侧开口 —— 同一句话在两个声道各转一遍，合并后就出现重叠、重复。

所以这里做两步：
  1. 逐帧（20ms）比较左右声道能量：一方比另一方高出 dominance_db 以上，
     就认为是「真声」，另一方同帧视为串音（丢弃）。
  2. 按各自声道的相对阈值（噪声底 + 余量，或比峰值低 dynamic_range）挑出语音段。

纯能量计算用 audioop（C 实现，速度足够），解码交给 pydub/ffmpeg。
audioop 在 Python 3.13 被移除；本模块在缺失时给出明确告警并退化为不做 VAD。
"""
import asyncio
import io
import logging
import math
from typing import List, Optional, Sequence, Tuple

logger = logging.getLogger(__name__)

Interval = Tuple[float, float]

try:  # 3.13 起标准库移除 audioop
    import audioop
except ImportError:  # pragma: no cover - 当前部署镜像为 3.11
    audioop = None

HOP_MS = 20          # 帧长，越小边界越准、帧数越多
_TARGET_RATE = 8000  # 重采样率，20ms = 160 采样点，足够判断能量
_FLOOR_DB = -90.0    # 静音下限

# 相对阈值参数
_NOISE_MARGIN_DB = 10.0    # 高于本声道噪声底多少 dB 算有声
_DYNAMIC_RANGE_DB = 22.0   # 比本声道峰值低多少 dB 以内算有声
_MIN_THRESHOLD_DB = -55.0  # 阈值下限，避免数字静音里把底噪当语音


def dbfs_levels(audio, hop_ms: int = HOP_MS) -> Tuple[List[float], int]:
    """把 pydub AudioSegment 转成逐帧 RMS(dBFS) 列表。

    Returns:
        (levels, hop_ms)
    """
    if audioop is None:
        raise RuntimeError("audioop 不可用（Python 3.13+ 已移除），无法做能量分析")

    seg = audio.set_channels(1).set_sample_width(2).set_frame_rate(_TARGET_RATE)
    raw = seg.raw_data
    frame_bytes = max(2, int(_TARGET_RATE * hop_ms / 1000) * 2)

    levels: List[float] = []
    rms = audioop.rms
    log10 = math.log10
    for i in range(0, len(raw) - frame_bytes + 1, frame_bytes):
        r = rms(raw[i:i + frame_bytes], 2)
        levels.append(20.0 * log10(r / 32768.0) if r > 0 else _FLOOR_DB)
    return levels, hop_ms


def percentile(values: Sequence[float], q: float) -> float:
    """简单的分位数（q ∈ [0,1]）。"""
    if not values:
        return _FLOOR_DB
    ordered = sorted(values)
    idx = min(len(ordered) - 1, max(0, int(round(q * (len(ordered) - 1)))))
    return ordered[idx]


def channel_threshold(levels: Sequence[float], absolute: Optional[float] = None) -> float:
    """计算本声道的语音判定阈值。

    Args:
        levels: 逐帧 dBFS
        absolute: 手动指定的绝对阈值（dBFS）；传 None/0 则自动按相对阈值
    """
    if absolute is not None and absolute < 0:
        return float(absolute)
    if not levels:
        return _MIN_THRESHOLD_DB

    noise = percentile(levels, 0.10)
    speech = percentile(levels, 0.90)
    if speech < -60.0:  # 整条几乎无声
        return _MIN_THRESHOLD_DB
    relative = min(speech - _DYNAMIC_RANGE_DB, noise + _NOISE_MARGIN_DB)
    return max(_MIN_THRESHOLD_DB, relative)


def arbitrate(
    left_levels: Sequence[float],
    right_levels: Sequence[float],
    dominance_db: float = 8.0,
) -> Tuple[List[float], List[float], int]:
    """双声道能量仲裁：一方明显更响时，另一方同帧被判为串音（置为静音）。

    Returns:
        (left_masked, right_masked, 被判定为串音的帧数)
    """
    n = min(len(left_levels), len(right_levels))
    left_out = list(left_levels[:n])
    right_out = list(right_levels[:n])
    leaked = 0
    for i in range(n):
        lv = left_levels[i]
        rv = right_levels[i]
        if lv - rv > dominance_db:
            right_out[i] = _FLOOR_DB
            leaked += 1
        elif rv - lv > dominance_db:
            left_out[i] = _FLOOR_DB
            leaked += 1
    return left_out, right_out, leaked


def level_intervals(
    levels: Sequence[float],
    hop_ms: int,
    threshold_db: float,
    min_speech: float = 0.12,
    min_silence: float = 0.3,
) -> List[Interval]:
    """由逐帧能量切出语音区间，单位为秒。"""
    if not levels:
        return []

    min_gap_frames = max(1, int(round(min_silence * 1000.0 / hop_ms)))
    min_speech_frames = max(1, int(round(min_speech * 1000.0 / hop_ms)))

    runs: List[List[int]] = []
    start = None
    for i, lv in enumerate(levels):
        if lv >= threshold_db:
            if start is None:
                start = i
        elif start is not None:
            runs.append([start, i])  # 半开区间 [start, i)
            start = None
    if start is not None:
        runs.append([start, len(levels)])

    if not runs:
        return []

    # 合并间隔过短的语音段（停顿 < min_silence 视为同一回合）
    merged: List[List[int]] = [runs[0]]
    for s, e in runs[1:]:
        if s - merged[-1][1] < min_gap_frames:
            merged[-1][1] = e
        else:
            merged.append([s, e])

    frame_sec = hop_ms / 1000.0
    return [
        (round(s * frame_sec, 3), round(e * frame_sec, 3))
        for s, e in merged
        if (e - s) >= min_speech_frames
    ]


def pair_turn_intervals(
    left_audio,
    right_audio,
    *,
    hop_ms: int = HOP_MS,
    dominance_db: float = 8.0,
    noise_db: Optional[float] = None,
    min_speech: float = 0.12,
    min_silence: float = 0.3,
) -> Tuple[List[Interval], List[Interval], dict]:
    """左右声道一起分析：仲裁串音后，各自切出「真实开口回合」。

    Returns:
        (左声道区间, 右声道区间, 诊断信息)
    """
    left_levels, hop = dbfs_levels(left_audio, hop_ms)
    right_levels, _ = dbfs_levels(right_audio, hop_ms)

    n = min(len(left_levels), len(right_levels))
    left_levels, right_levels = left_levels[:n], right_levels[:n]

    left_thr = channel_threshold(left_levels, noise_db)
    right_thr = channel_threshold(right_levels, noise_db)

    left_masked, right_masked, leaked = arbitrate(left_levels, right_levels, dominance_db)

    left_iv = level_intervals(left_masked, hop, left_thr, min_speech, min_silence)
    right_iv = level_intervals(right_masked, hop, right_thr, min_speech, min_silence)

    diag = {
        "hop_ms": hop,
        "frames": n,
        "left_threshold_db": round(left_thr, 1),
        "right_threshold_db": round(right_thr, 1),
        "leaked_frames": leaked,
        "leak_ratio": round(leaked / n, 3) if n else 0.0,
        "left_turns": len(left_iv),
        "right_turns": len(right_iv),
    }
    logger.info("[VAD] 双声道分析 %s", diag)
    return left_iv, right_iv, diag


def mean_level(levels: Sequence[float], hop_ms: int, start: float, end: float) -> float:
    """求某个时间段内的平均能量（dBFS）。"""
    if not levels:
        return _FLOOR_DB
    a = max(0, int(start * 1000.0 / hop_ms))
    b = min(len(levels), int(end * 1000.0 / hop_ms) + 1)
    if b <= a:
        return _FLOOR_DB
    window = levels[a:b]
    return sum(window) / len(window)


async def detect_speech_intervals(
    wav_bytes: bytes,
    duration: Optional[float] = None,
    *,
    noise_db: Optional[float] = None,
    min_silence: float = 0.3,
    min_speech: float = 0.12,
    **_: object,
) -> List[Interval]:
    """单条音频（字节）的语音区间，供单声道 / 测试使用。"""
    if not wav_bytes:
        return []
    try:
        from pydub import AudioSegment
        audio = await asyncio.to_thread(
            lambda: AudioSegment.from_file(io.BytesIO(wav_bytes))
        )
        levels, hop = await asyncio.to_thread(dbfs_levels, audio)
        thr = channel_threshold(levels, noise_db)
        return level_intervals(levels, hop, thr, min_speech, min_silence)
    except Exception as e:  # noqa: BLE001 - VAD 失败不应影响转写
        logger.warning("[VAD] 语音区间检测失败，跳过 VAD 切分: %r", e)
        return []
