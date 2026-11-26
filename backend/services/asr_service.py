"""
ASR转写服务 - 基于 FunASR API

声道模式的核心思路
------------------
左右声道各只含一方说话，所以「对方开口的每个回合」在本声道上都是一段静音。
先用 ffmpeg silencedetect 找出本声道的语音区间（真实开口回合），再按回合切片
送 ASR，得到的就是逐回合的对话，而不是被 ASR 自身 VAD 揉成的一大段。

为避免「本来分得挺好」的通话也被逐句重转（额外请求成本），采用自适应策略：
先整条声道转一次，若发现结果确实跨越了静音停顿（说明多个来回被合并），
才按 VAD 回合重新转写；否则沿用整条结果。
"""
import asyncio
import io
import json
import logging
import re
from typing import Dict, List, Optional, Tuple

import httpx

from backend.core.config import settings
from backend.services import audio_vad
from backend.services.config_service import config_service
from backend.services.llm_service import llm_service

logger = logging.getLogger(__name__)

# 角色映射：内部标识 -> 展示名
ROLE_MAP = {
    "agent": ("agent", "坐席"),
    "customer": ("customer", "客户"),
}


class ASRService:
    """ASR转写服务 - FunASR API"""

    def __init__(self):
        self.api_url = None
        self.api_key = None
        self.timeout = 600  # 10分钟超时

        # 声道 / 回合切分配置（_load_config 会覆盖）
        self.channel_mode = "channel"
        self.left_channel_role = "agent"
        self.right_channel_role = "customer"
        self.turn_split = settings.ASR_CHANNEL_TURN_SPLIT
        self.turn_max_requests = settings.ASR_TURN_MAX_REQUESTS
        self.turn_concurrency = settings.ASR_TURN_CONCURRENCY
        self.vad_noise_db = settings.ASR_VAD_NOISE_DB
        self.vad_min_silence = settings.ASR_VAD_MIN_SILENCE
        self.vad_dominance_db = settings.ASR_VAD_DOMINANCE_DB
        self.trim_overlap = settings.ASR_TRIM_OVERLAP

    async def _load_config(self):
        """从数据库加载配置"""
        config = await config_service.get_asr_config()
        self.api_url = config["api_url"]
        self.api_key = config["api_key"]

        # 声道模式配置
        self.channel_mode = config.get("channel_mode", "channel")  # "channel" | "llm"
        self.left_channel_role = config.get("left_channel_role", "agent")
        self.right_channel_role = config.get("right_channel_role", "customer")

        # 回合切分配置（数据库可覆盖 env 默认值）
        self.turn_split = config.get("turn_split", self.turn_split)
        self.turn_max_requests = config.get("turn_max_requests", self.turn_max_requests)
        self.turn_concurrency = config.get("turn_concurrency", self.turn_concurrency)
        self.vad_noise_db = config.get("vad_noise_db", self.vad_noise_db)
        self.vad_min_silence = config.get("vad_min_silence", self.vad_min_silence)
        self.vad_dominance_db = config.get("vad_dominance_db", self.vad_dominance_db)
        self.trim_overlap = config.get("trim_overlap", self.trim_overlap)

        # 加载LLM配置（用于角色检测）
        llm_config = await config_service.get_llm_config()
        self.llm_api_url = llm_config["api_endpoint"]
        self.llm_api_key = llm_config["api_key"]
        self.llm_model = llm_config["model"]

        # 加载Prompt模板
        prompts = await config_service.get_all_prompts()
        self.prompt_speaker_system = prompts["prompt_speaker_detection"].get("system_prompt", "")
        self.prompt_speaker_user = prompts["prompt_speaker_detection"].get("user_prompt", "")

    async def transcribe(
        self,
        file_content: bytes,
        filename: str = "audio.wav",
        duration: Optional[float] = None,
    ) -> Dict:
        """
        调用ASR接口进行转写（文件上传方式）

        Args:
            file_content: 音频文件内容（bytes）
            filename: 文件名（用于识别格式）
            duration: 音频时长（秒），仅用于判断返回的时间戳单位是秒还是毫秒

        Returns:
            转写结果，包含全文和分片段
        """
        await self._load_config()
        return await self._transcribe_with_loaded_config(file_content, filename, duration)

    async def _transcribe_with_loaded_config(
        self,
        file_content: bytes,
        filename: str = "audio.wav",
        duration: Optional[float] = None,
    ) -> Dict:
        """同 transcribe()，但假定配置已加载。

        逐回合重转会对同一通电话发起多次请求，不能每次都查一遍配置
        （_load_config 有 3 次 DB 查询）。
        """
        if not self.api_url:
            raise Exception("ASR API URL 未配置")

        try:
            async with httpx.AsyncClient(timeout=self.timeout) as client:
                files = {
                    "upload_file": (filename, file_content, self._get_content_type(filename))
                }

                response = await client.post(
                    f"{self.api_url}/transcribe_upload/",
                    headers=self._get_headers(),
                    files=files,
                )
                response.raise_for_status()
                result = response.json()
                return self._parse_transcript_result(result, duration)
        except httpx.TimeoutException:
            raise Exception("ASR转写超时")
        except httpx.HTTPStatusError as e:
            raise Exception(f"ASR转写失败: {e.response.text}")
        except Exception as e:
            raise Exception(f"ASR转写异常: {str(e)}")

    async def transcribe_with_role(
        self,
        file_content: bytes,
        filename: str = "audio.wav",
        force_method: str = None,
        left_channel_role: str = None,
        right_channel_role: str = None,
    ) -> Dict:
        """转写并判断说话人角色（根据配置自动选择方式）

        Args:
            file_content: 音频文件内容
            filename: 文件名
            force_method: 强制使用的方法 "channel" | "llm"，默认为None（根据配置）
            left_channel_role: 左声道角色覆盖（可选）
            right_channel_role: 右声道角色覆盖（可选）
        """
        await self._load_config()

        if force_method is None:
            method = self.channel_mode
        else:
            method = force_method

        # 使用传入的覆盖值，否则使用配置值
        left_role = left_channel_role or self.left_channel_role
        right_role = right_channel_role or self.right_channel_role

        if method == "llm":
            return await self._transcribe_with_role_llm(file_content, filename)
        else:
            return await self._transcribe_with_channel(file_content, filename, left_role, right_role)

    # ———————————————————— 声道模式 ————————————————————

    async def _transcribe_with_channel(
        self,
        file_content: bytes,
        filename: str = "audio.wav",
        left_channel_role: str = "agent",
        right_channel_role: str = "customer",
    ) -> Dict:
        """使用声道分离进行转写（不依赖LLM判断角色）"""
        try:
            # 1. 分离左右声道
            left_audio, right_audio = self._split_stereo_channels(file_content)
            logger.info(
                "[ASR] 声道分离完成，左声道: %.1fs，右声道: %.1fs",
                len(left_audio) / 1000.0, len(right_audio) / 1000.0,
            )
        except _MonoAudioError:
            logger.warning("[ASR] 检测到单声道音频，无法使用声道分离，降级到LLM模式")
            result = await self._transcribe_with_role_llm(file_content, filename)
            result["mono_warn"] = True
            return result
        except Exception as e:
            logger.warning("[ASR] 声道分离失败，降级到LLM模式: %s", e)
            return await self._transcribe_with_role_llm(file_content, filename)

        left_dur = len(left_audio) / 1000.0
        right_dur = len(right_audio) / 1000.0

        # 2. 并行：整条声道转写 + 双声道联合 VAD（能量仲裁掉串音）
        try:
            (left_result, right_result), (left_intervals, right_intervals) = await asyncio.gather(
                asyncio.gather(
                    self._transcribe_single_channel(left_audio, "left.wav", left_dur),
                    self._transcribe_single_channel(right_audio, "right.wav", right_dur),
                ),
                self._detect_pair_intervals(left_audio, right_audio),
            )
        except Exception as e:
            logger.warning("[ASR] 声道转写失败，降级到LLM模式: %s", e)
            return await self._transcribe_with_role_llm(file_content, filename)

        # 3. 自适应：整条结果把多个来回揉在一起时，按 VAD 回合重转
        turn_split_used = False
        if self.turn_split:
            left_result, left_split = await self._maybe_resplit(
                left_audio, left_result, left_intervals, "left"
            )
            right_result, right_split = await self._maybe_resplit(
                right_audio, right_result, right_intervals, "right"
            )
            turn_split_used = left_split or right_split

        # 4. 合并结果，按时间排序
        segments = self._merge_channel_segments(
            left_result, right_result,
            left_channel_role, right_channel_role
        )

        full_text = "\n".join([
            seg["speaker_name"] + ": " + seg["text"]
            for seg in segments
        ])

        return {
            "full_text": full_text,
            "segments": segments,
            "speaker_cnt": 2,
            "channel_mode": True,
            "turn_split": turn_split_used,
            "mono_warn": False,
        }

    async def _detect_pair_intervals(
        self, left_audio, right_audio
    ) -> Tuple[List[Tuple[float, float]], List[Tuple[float, float]]]:
        """左右声道联合 VAD：先按能量仲裁掉串音，再各自切回合。失败返回 ([], [])。"""
        try:
            left_iv, right_iv, _diag = await asyncio.to_thread(
                audio_vad.pair_turn_intervals,
                left_audio,
                right_audio,
                dominance_db=self.vad_dominance_db,
                noise_db=self.vad_noise_db or None,
                min_silence=self.vad_min_silence,
            )
            return left_iv, right_iv
        except Exception as e:  # noqa: BLE001 - VAD 失败只影响切分精度
            logger.warning("[ASR] 双声道 VAD 失败，跳过回合切分: %r", e)
            return [], []

    async def _maybe_resplit(
        self,
        audio,
        result: Dict,
        intervals: List[Tuple[float, float]],
        tag: str,
    ) -> Tuple[Dict, bool]:
        """把「一段里含多个真实开口回合」的片段，按 VAD 回合重切成逐句片段。

        典型场景：坐席说完一句 → 客户插一句 → 坐席接着说。上游 ASR 常把坐席前后
        两句并成一段，合并后对话顺序就乱了。这里只对有问题的片段开刀，
        其余片段原样保留。

        子块边界直接取本声道的 VAD 语音区间（不加重叠 padding），
        因为它们就是这一侧真实发声的位置。

        Returns:
            (result, 是否发生了重切)
        """
        segments = result.get("segments") or []
        if not intervals or not segments:
            return result, False

        targets = self._find_split_targets(segments, intervals)
        if not targets:
            return result, False

        split_points = sum(len(pt) for _, pt in targets)
        if split_points > self.turn_max_requests:
            logger.warning(
                "[ASR] %s 声道需重切的片段过多（%d 个分界点，上限 %d），放弃重切",
                tag, split_points, self.turn_max_requests,
            )
            return result, False

        logger.info("[ASR] %s 声道有 %d 段跨越了内部停顿，开始按 VAD 回合重切", tag, len(targets))

        pieces: List[Dict] = []
        replaced = 0
        try:
            for idx, seg in enumerate(segments):
                cuts = next((pt for ti, pt in targets if ti == idx), None)
                if not cuts:
                    pieces.append(seg)
                    continue
                sub = await self._split_one_segment(audio, seg, intervals, tag, idx)
                if sub is None:
                    pieces.append(seg)
                    continue
                pieces.extend(sub)
                replaced += 1
        except Exception as e:  # noqa: BLE001
            logger.warning("[ASR] %s 声道重切异常，沿用整条结果: %r", tag, e)
            return result, False

        if replaced == 0:
            return result, False

        pieces.sort(key=lambda x: float(x.get("start_time") or 0.0))
        if self.trim_overlap:
            pieces = self._trim_overlaps(pieces)
        return {"segments": pieces, "full_text": "", "speaker_cnt": 1}, True

    def _find_split_targets(
        self,
        segments: List[Dict],
        intervals: List[Tuple[float, float]],
    ) -> List[Tuple[int, List[Tuple[float, float]]]]:
        """找出「内部含有多个本声道开口回合」的片段。

        Returns:
            [(片段下标, 落入该片段内的 VAD 区间列表)]
        """
        if len(intervals) < 2:
            return []

        min_gap = max(0.4, self.vad_min_silence * 1.2)
        targets: List[Tuple[int, List[Tuple[float, float]]]] = []
        for idx, seg in enumerate(segments):
            start = float(seg.get("start_time") or 0.0)
            end = float(seg.get("end_time") or start)
            if end - start < 0.8:
                continue
            # 落在该片段内部（允许 0.25s 容差）的语音区间
            inner = [
                (a, b) for a, b in intervals
                if a >= start - 0.25 and b <= end + 0.25
            ]
            if len(inner) < 2:
                continue
            # 确认它们之间是真的停顿，而不是连续语音被切成两块
            has_gap = any(
                inner[i + 1][0] - inner[i][1] >= min_gap
                for i in range(len(inner) - 1)
            )
            if has_gap:
                targets.append((idx, inner))
        return targets

    async def _split_one_segment(
        self,
        audio,
        seg: Dict,
        intervals: List[Tuple[float, float]],
        tag: str,
        idx: int,
    ) -> Optional[List[Dict]]:
        """把一个含多回合的片段，按落入其中的 VAD 区间拆开分别转写。

        失败或文本明显丢失时返回 None（调用方保留原段）。
        """
        start = float(seg.get("start_time") or 0.0)
        end = float(seg.get("end_time") or start)
        inner = [
            (max(start, a), min(end, b)) for a, b in intervals
            if a >= start - 0.25 and b <= end + 0.25
        ]
        inner = [(a, b) for a, b in inner if b - a >= 0.2]
        if len(inner) < 2:
            return None

        sem = asyncio.Semaphore(max(1, self.turn_concurrency))

        async def _run(i: int, a: float, b: float) -> Optional[Dict]:
            async with sem:
                slice_audio = audio[int(a * 1000):int(b * 1000)]
                if len(slice_audio) < 100:
                    return None
                try:
                    res = await self._transcribe_with_loaded_config(
                        self._export_wav(slice_audio),
                        f"{tag}_s{idx}_p{i}.wav",
                        duration=b - a,
                    )
                except Exception as e:  # noqa: BLE001 - 单块失败降级为保留原文
                    logger.warning("[ASR] %s 片段%d 子块%d 转写失败: %r", tag, idx, i, e)
                    return None
                text = (res.get("full_text") or "").strip()
                if not text:
                    return None
                return {"start_time": round(a, 3), "end_time": round(b, 3), "text": text}

        results = await asyncio.gather(*[_run(i, a, b) for i, (a, b) in enumerate(inner)])
        if any(r is None for r in results):
            return None

        # 文本明显丢失（切片截断）时保留原段
        old_len = self._speech_char_count(seg.get("text") or "")
        new_len = sum(self._speech_char_count(r["text"]) for r in results)
        if old_len and new_len < old_len * 0.6:
            logger.warning(
                "[ASR] %s 片段%d 重切后文本偏少（%d vs %d 有效字），保留原段",
                tag, idx, new_len, old_len,
            )
            return None

        out = []
        for r in results:
            out.append({
                "speaker": seg.get("speaker", "unknown"),
                "speaker_name": seg.get("speaker_name", "unknown"),
                "start_time": r["start_time"],
                "end_time": r["end_time"],
                "text": r["text"],
                "confidence": seg.get("confidence", 0.95),
            })
        return out

    @staticmethod
    def _speech_char_count(text: str) -> int:
        """统计有效字符数（忽略空白与标点），用于比较重切前后有没有丢内容。"""
        return len(re.findall(r"[\w\u4e00-\u9fff]", text or ""))

    async def _transcribe_turns(
        self,
        audio,
        intervals: List[Tuple[float, float]],
        tag: str,
    ) -> List[Dict]:
        """按 VAD 语音区间切片，逐回合转写，返回带绝对时间戳的片段。"""
        pad = 0.15  # 向两侧留一点余量，避免切掉字头/字尾
        total_ms = len(audio)

        chunks: List[Tuple[float, float]] = []
        for start, end in intervals:
            c_start = max(0.0, start - pad)
            c_end = min(total_ms / 1000.0, end + pad)
            if chunks and c_start <= chunks[-1][1]:
                # 与上一块重叠（留余量导致），合并成一块
                chunks[-1] = (chunks[-1][0], max(chunks[-1][1], c_end))
            else:
                chunks.append((c_start, c_end))

        sem = asyncio.Semaphore(max(1, self.turn_concurrency))

        async def _run(idx: int, c_start: float, c_end: float) -> Optional[Dict]:
            async with sem:
                piece = audio[int(c_start * 1000):int(c_end * 1000)]
                if len(piece) < 100:  # 少于 0.1s，跳过
                    return None
                wav_bytes = self._export_wav(piece)
                try:
                    res = await self._transcribe_with_loaded_config(
                        wav_bytes, f"{tag}_turn{idx}.wav", duration=c_end - c_start
                    )
                except Exception as e:  # noqa: BLE001 - 单块失败不拖垮整条
                    logger.warning("[ASR] %s 第 %d 回合转写失败: %r", tag, idx, e)
                    return None
                text = (res.get("full_text") or "").strip()
                if not text:
                    return None
                segs = res.get("segments") or []
                # 用块内 ASR 自身的时间戳收窄边界；拿不到就退回块边界
                local_start = c_start
                local_end = c_end
                if segs:
                    local_start = c_start + float(segs[0].get("start_time") or 0.0)
                    local_end = min(c_end, c_start + float(segs[-1].get("end_time") or 0.0))
                    if local_end <= local_start:
                        local_end = c_end
                return {
                    "speaker": "unknown",
                    "speaker_name": "unknown",
                    "start_time": round(local_start, 3),
                    "end_time": round(local_end, 3),
                    "text": text,
                    "confidence": 0.95,
                }

        results = await asyncio.gather(*[
            _run(i, s, e) for i, (s, e) in enumerate(chunks)
        ])
        return [r for r in results if r]

    def _split_stereo_channels(self, file_content: bytes) -> Tuple["object", "object"]:
        """分离立体声音频的左右声道

        Returns:
            (left_audio, right_audio): pydub AudioSegment

        Raises:
            _MonoAudioError: 音频为单声道
        """
        from pydub import AudioSegment

        audio = AudioSegment.from_file(io.BytesIO(file_content))

        if audio.channels < 2:
            raise _MonoAudioError()

        channels = audio.split_to_mono()
        return channels[0], channels[1]

    @staticmethod
    def _export_wav(audio) -> bytes:
        buf = io.BytesIO()
        audio.export(buf, format="wav")
        return buf.getvalue()

    async def _transcribe_single_channel(
        self,
        audio,
        filename: str,
        duration: float,
    ) -> Dict:
        """转写单个声道音频"""
        return await self.transcribe(self._export_wav(audio), filename, duration=duration)

    def _merge_channel_segments(
        self,
        left_result: Dict,
        right_result: Dict,
        left_role: str,
        right_role: str
    ) -> List[Dict]:
        """合并左右声道转写结果，按时间排序"""
        left_segments = left_result.get("segments", [])
        right_segments = right_result.get("segments", [])

        # 角色映射
        left_speaker, left_name = ROLE_MAP.get(left_role, ("unknown", f"未知-{left_role}"))
        right_speaker, right_name = ROLE_MAP.get(right_role, ("unknown", f"未知-{right_role}"))

        for seg in left_segments:
            seg["speaker"] = left_speaker
            seg["speaker_name"] = left_name

        for seg in right_segments:
            seg["speaker"] = right_speaker
            seg["speaker_name"] = right_name

        # 合并并按开始时间排序（同一时刻时坐席优先，避免次序抖动）
        all_segments = left_segments + right_segments
        all_segments.sort(key=lambda x: (
            float(x.get("start_time") or 0.0),
            0 if x.get("speaker") == "agent" else 1,
        ))
        all_segments = self._drop_empty_segments(all_segments)
        if self.trim_overlap:
            all_segments = self._trim_overlaps(all_segments)
        return all_segments

    @staticmethod
    def _trim_overlaps(segments: List[Dict], min_keep: float = 0.05) -> List[Dict]:
        """消除片段之间交叉的时间范围（文本不动，只收窄时间边界）。

        两侧同时开口（抢话/回声）时，两个声道的片段会互相覆盖。时间范围一旦重叠，
        前端按时间轴展示就会串位。规则：后一段的开始不得早于前一段的结束；
        若被压到比 min_keep 还短，说明是纯噪声片段，直接丢弃。
        """
        cleaned: List[Dict] = []
        prev_end = 0.0
        for seg in segments:
            start = float(seg.get("start_time") or 0.0)
            end = float(seg.get("end_time") or start)
            if start < prev_end:
                start = prev_end
            if end - start < min_keep:
                continue
            seg["start_time"] = round(start, 3)
            seg["end_time"] = round(end, 3)
            prev_end = end
            cleaned.append(seg)
        return cleaned

    @staticmethod
    def _drop_empty_segments(segments: List[Dict]) -> List[Dict]:
        """丢弃无文本或纯标点的片段，避免对话里出现空行"""
        cleaned = []
        for seg in segments:
            text = (seg.get("text") or "").strip()
            if not text or not re.search(r"[\w一-鿿]", text):
                continue
            seg["text"] = text
            cleaned.append(seg)
        return cleaned

    # ———————————————————— LLM 角色判断模式 ————————————————————

    async def _transcribe_with_role_llm(
        self,
        file_content: bytes,
        filename: str = "audio.wav",
    ) -> Dict:
        """使用LLM判断说话人角色（原有逻辑）"""
        result = await self.transcribe(file_content, filename)
        result["segments"] = await self._detect_speaker_roles(result["segments"])
        result["full_text"] = "\n".join([
            seg["speaker_name"] + ": " + seg["text"]
            for seg in result["segments"]
        ])
        result["channel_mode"] = False
        return result

    async def _detect_speaker_roles(self, segments, db=None):
        """使用LLM判断说话人角色"""
        if not segments:
            return segments
        speakers = {}
        for seg in segments:
            speaker = seg.get("speaker", "unknown")
            if speaker not in speakers:
                speakers[speaker] = []
            speakers[speaker].append(seg.get("text", "")[:100])
        if len(speakers) == 1:
            for seg in segments:
                seg["speaker"] = "agent"
                seg["speaker_name"] = "坐席"
            return segments
        dialogue_lines = []
        for seg in segments:
            speaker = seg.get("speaker", "?")
            text = seg.get("text", "")
            dialogue_lines.append("[" + speaker + "]: " + text)
        dialogue_text = "\n".join(dialogue_lines)
        prompt = self.prompt_speaker_user.format(
            speaker_count=len(speakers),
            dialogue_text=dialogue_text,
        )
        system_message = self.prompt_speaker_system
        def _try_parse_json(text: str):
            """尝试解析JSON，自动修复常见格式错误"""
            try:
                return json.loads(text)
            except json.JSONDecodeError:
                # 尝试修复常见格式错误
                # 1. 移除尾随逗号
                text = re.sub(r',(\s*[}\]])', r'\1', text)
                # 2. 修复中文引号
                text = text.replace('""', '"')
                try:
                    return json.loads(text)
                except json.JSONDecodeError:
                    return None

        try:
            role_result = await llm_service.call(
                prompt=prompt, 
                system_message=system_message
            )
            role_info = _try_parse_json(role_result)
            if role_info is None:
                raise Exception("JSON解析失败")
            speaker_roles = role_info.get("speaker_roles", {})
            customer_map = {}
            customer_counter = 0
            unknown_map = {}
            unknown_counter = 0
            for seg in segments:
                original_speaker = seg.get("speaker", "unknown")
                role = speaker_roles.get(original_speaker, "customer")
                if role == "agent":
                    seg["speaker"] = "agent"
                    seg["speaker_name"] = "坐席"
                elif role == "unknown":
                    if original_speaker not in unknown_map:
                        unknown_counter += 1
                        unknown_map[original_speaker] = unknown_counter
                    unknown_num = unknown_map[original_speaker]
                    seg["speaker"] = "unknown_" + str(unknown_num)
                    seg["speaker_name"] = "未知" + str(unknown_num)
                else:
                    if original_speaker not in customer_map:
                        customer_counter += 1
                        customer_map[original_speaker] = customer_counter
                    customer_num = customer_map[original_speaker]
                    seg["speaker"] = "customer_" + str(customer_num)
                    seg["speaker_name"] = "客户" + str(customer_num)
            return segments
        except Exception as e:
            # 区分不同错误类型，提供更详细的调试信息
            error_msg = str(e)
            error_type = type(e).__name__
            if "LLM API Endpoint 未配置" in error_msg:
                logger.warning("LLM角色判断跳过：LLM API未配置 (%s: %s)", error_type, error_msg)
            elif "LLM返回内容为空" in error_msg:
                logger.warning("LLM角色判断失败：LLM返回内容为空 (%s: %s)", error_type, error_msg)
            elif isinstance(e, httpx.HTTPStatusError):
                logger.warning("LLM角色判断失败：HTTP错误 %s (%s: %s)", e.response.status_code, error_type, error_msg)
            elif isinstance(e, httpx.TimeoutException):
                logger.warning("LLM角色判断失败：LLM请求超时 (%s: %s)", error_type, error_msg)
            elif isinstance(e, json.JSONDecodeError) or "JSON解析失败" in error_msg:
                logger.warning("LLM角色判断失败：LLM返回格式无效JSON (%s: %s)", error_type, error_msg)
            else:
                logger.warning("LLM角色判断失败：%s: %s", error_type, error_msg)
            # Fallback: speaker_0 -> 坐席，其余 -> 客户
            logger.info("Speaker role fallback applied: speaker_0=agent, others numbered as customers")
            customer_map = {}
            customer_counter = 0
            for seg in segments:
                if seg.get("speaker") == "speaker_0":
                    seg["speaker"] = "agent"
                    seg["speaker_name"] = "坐席"
                else:
                    original_speaker = seg.get("speaker", "unknown")
                    if original_speaker not in customer_map:
                        customer_counter += 1
                        customer_map[original_speaker] = customer_counter
                    customer_num = customer_map[original_speaker]
                    seg["speaker"] = "customer_" + str(customer_num)
                    seg["speaker_name"] = "客户" + str(customer_num)
            return segments

    # ———————————————————— 结果解析 ————————————————————

    def _parse_transcript_result(
        self,
        result: Dict,
        duration: Optional[float] = None,
    ) -> Dict:
        """解析ASR返回结果

        优先使用结构化的 segments（毫秒级时间戳），仅有 markdown 时再退回解析
        markdown —— markdown 的时间戳只精确到秒，粒度也粗。
        """
        structured = self._parse_structured_segments(result.get("segments"), duration)
        if structured:
            segments = structured
        else:
            markdown_text = result.get("markdown", "")
            if not markdown_text:
                logger.warning("[ASR] API响应中既无 segments 也无 markdown，完整响应: %s", result)
            segments = self._parse_markdown(markdown_text)

        full_text = "\n".join([seg["text"] for seg in segments])

        return {
            "full_text": full_text,
            "segments": segments,
            "speaker_cnt": result.get("speaker_cnt", 0),
        }

    @staticmethod
    def _looks_like_ms(rows, duration: Optional[float]) -> bool:
        """判断结构化 segments 的时间戳单位是否为毫秒。

        上游契约（FunASR）是毫秒，所以默认按毫秒；只有出现「按毫秒解释明显不合理」
        的证据时才改判为秒：
          - 末端时间超过总时长 1.25 倍；
          - 全部内容只占总时长的 1% 以内（时间戳太小，不可能是整通电话的范围）；
          - 中位语速超过 12 字/秒（毫秒下相当于话都说不完）。
        """
        if not duration or duration <= 0:
            return True

        max_end = max(r[3] for r in rows)
        coverage = max_end / 1000.0 / duration
        if coverage > 1.25:
            return False
        if coverage < 0.01:
            return False

        rates = []
        for _, text, start, end in rows:
            dur_s = (end - start) / 1000.0
            if dur_s > 0.05:
                rates.append(len(text) / dur_s)
        if rates:
            rates.sort()
            if rates[len(rates) // 2] > 12:
                return False
        return True

    def _parse_structured_segments(
        self,
        raw_segments,
        duration: Optional[float] = None,
    ) -> List[Dict]:
        """解析 ASR 返回的结构化 segments。

        上游契约里 start/end 是毫秒（FunASR 口径），但不同部署实现可能给秒，
        这里用总时长做尺度判断：谁和时长对得上就用谁。
        """
        if not isinstance(raw_segments, list) or not raw_segments:
            return []

        rows = []
        for item in raw_segments:
            if not isinstance(item, dict):
                continue
            text = (item.get("text") or "").strip()
            if not text:
                continue
            start = item.get("start", item.get("start_time", item.get("start_ms", 0)))
            end = item.get("end", item.get("end_time", item.get("end_ms", 0)))
            try:
                start = float(start or 0.0)
                end = float(end or 0.0)
            except (TypeError, ValueError):
                continue
            speaker = item.get("speaker", item.get("spk", 0))
            rows.append((speaker, text, start, end))

        if not rows:
            return []

        scale = 1000.0 if self._looks_like_ms(rows, duration) else 1.0

        segments = []
        for speaker, text, start, end in rows:
            s = round(start / scale, 3)
            e = round(end / scale, 3)
            if e < s:
                s, e = e, s
            segments.append({
                "speaker": f"speaker_{speaker}" if isinstance(speaker, int) else str(speaker),
                "speaker_name": f"speaker_{speaker}" if isinstance(speaker, int) else str(speaker),
                "start_time": s,
                "end_time": e,
                "text": text,
                "confidence": 0.95,
            })
        segments.sort(key=lambda x: x["start_time"])
        return segments

    def _parse_markdown(self, markdown: str) -> List[Dict]:
        """解析Markdown格式的转写结果"""
        segments = []
        markdown = re.sub(r"^#.*$", "", markdown, flags=re.MULTILINE)

        # 匹配 **说话人0** `00:00 - 00:08` 文本内容（兼容 hh:mm:ss）
        pattern = (
            r"\*\*说话人(\d+)\*\*\s+`(\d{1,2}:\d{2}(?::\d{2})?)\s+-\s+"
            r"(\d{1,2}:\d{2}(?::\d{2})?)`\s*(.+?)(?=\*\*说话人|$)"
        )
        matches = re.findall(pattern, markdown, re.DOTALL)

        if not matches:
            logger.warning("[ASR] markdown解析无匹配结果，原始内容: %.500s", markdown)

        for match in matches:
            speaker_id = f"speaker_{match[0]}"
            start_time = self._parse_time(match[1])
            end_time = self._parse_time(match[2])
            text = self._clean_markdown_text(match[3])

            if not text:
                continue

            segments.append({
                "speaker": speaker_id,
                "speaker_name": speaker_id,
                "start_time": start_time,
                "end_time": end_time,
                "text": text,
                "confidence": 0.95,
            })

        return segments

    @staticmethod
    def _clean_markdown_text(text: str) -> str:
        """去掉 markdown 块里的引用符/空行/多余空白"""
        lines = []
        for line in text.splitlines():
            line = line.strip()
            if not line:
                continue
            line = re.sub(r"^>+\s*", "", line)
            lines.append(line)
        return " ".join(lines).strip()

    def _parse_time(self, time_str: str) -> float:
        """解析时间字符串 (mm:ss / hh:mm:ss) 为秒数"""
        parts = time_str.split(":")
        try:
            nums = [int(p) for p in parts]
        except ValueError:
            return 0.0
        if len(nums) == 3:
            return nums[0] * 3600 + nums[1] * 60 + nums[2]
        if len(nums) == 2:
            return nums[0] * 60 + nums[1]
        return 0.0

    def _get_headers(self) -> dict:
        """获取请求头"""
        headers = {}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        return headers

    def _get_content_type(self, filename: str) -> str:
        """根据文件名获取Content-Type"""
        ext = filename.lower().split(".")[-1]
        content_types = {
            "wav": "audio/wav",
            "mp3": "audio/mpeg",
            "mp4": "audio/mp4",
            "m4a": "audio/mp4",
            "flac": "audio/flac",
            "ogg": "audio/ogg",
            "webm": "audio/webm",
            "amr": "audio/amr",
        }
        return content_types.get(ext, "audio/wav")


class _MonoAudioError(Exception):
    """音频是单声道，无法做声道分离"""


# 始终使用ASRService，当ASR_API_URL未配置时会显式报错
asr_service = ASRService()
