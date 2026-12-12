"""Mandarin speech for the Learn Chinese page.

The phrases already carry their pinyin, so the sounds come straight from it: no Chinese
word guessing. Piper (open source, GPL) reads them with the chaowen voice (CC0), which takes
pinyin units (initial, final, tone). Audio is WAV, cached in memory.
"""
import io
import os
import re
import threading
import unicodedata
import wave
from functools import lru_cache

VOICE_PATH = os.getenv("CHINESE_VOICE", "/opt/voices/zh_CN-chaowen-medium.onnx")

INITIALS = ["zh", "ch", "sh", "b", "p", "m", "f", "d", "t", "n", "l", "g", "k", "h", "j", "q", "x", "r", "z", "c", "s", "y", "w"]

# Every syllable of standard Mandarin, toneless (ü written v).
SYLLABLES = set("""
a ai an ang ao ba bai ban bang bao bei ben beng bi bian biao bie bin bing bo bu ca cai can cang cao ce cen ceng
cha chai chan chang chao che chen cheng chi chong chou chu chua chuai chuan chuang chui chun chuo ci cong cou cu
cuan cui cun cuo da dai dan dang dao de dei den deng di dia dian diao die ding diu dong dou du duan dui dun duo
e ei en eng er fa fan fang fei fen feng fo fou fu ga gai gan gang gao ge gei gen geng gong gou gu gua guai guan
guang gui gun guo ha hai han hang hao he hei hen heng hong hou hu hua huai huan huang hui hun huo ji jia jian
jiang jiao jie jin jing jiong jiu ju juan jue jun ka kai kan kang kao ke kei ken keng kong kou ku kua kuai kuan
kuang kui kun kuo la lai lan lang lao le lei leng li lia lian liang liao lie lin ling liu long lou lu luan lun
luo lv lve ma mai man mang mao me mei men meng mi mian miao mie min ming miu mo mou mu na nai nan nang nao ne nei
nen neng ni nian niang niao nie nin ning niu nong nou nu nuan nuo nv nve o ou pa pai pan pang pao pei pen peng
pi pian piao pie pin ping po pou pu qi qia qian qiang qiao qie qin qing qiong qiu qu quan que qun ran rang rao
re ren reng ri rong rou ru rua ruan rui run ruo sa sai san sang sao se sen seng sha shai shan shang shao she
shei shen sheng shi shou shu shua shuai shuan shuang shui shun shuo si song sou su suan sui sun suo ta tai tan
tang tao te teng ti tian tiao tie ting tong tou tu tuan tui tun tuo wa wai wan wang wei wen weng wo wu xi xia
xian xiang xiao xie xin xing xiong xiu xu xuan xue xun ya yan yang yao ye yi yin ying yo yong you yu yuan yue
yun za zai zan zang zao ze zei zen zeng zha zhai zhan zhang zhao zhe zhei zhen zheng zhi zhong zhou zhu zhua
zhuai zhuan zhuang zhui zhun zhuo zi zong zou zu zuan zui zun zuo
""".split())
LONGEST = max(map(len, SYLLABLES))
TONE_MARKS = {"̄": "1", "́": "2", "̌": "3", "̀": "4"}
LONG_PAUSE = "。"
SHORT_PAUSE = "，"


def _plain(word: str) -> tuple[str, list[str]]:
    """Letters without marks (ü → v) and, per letter, the tone mark it carried ('' if none)."""
    letters, tones = [], []
    for ch in unicodedata.normalize("NFD", word.lower()):
        if ch in TONE_MARKS:
            if tones:
                tones[-1] = TONE_MARKS[ch]
        elif ch == "̈":  # the dots of ü
            if letters and letters[-1] == "u":
                letters[-1] = "v"
        elif "a" <= ch <= "z":
            letters.append(ch)
            tones.append("")
    return "".join(letters), tones


def _split(letters: str) -> list[tuple[int, int]] | None:
    """Cut a run of pinyin letters into syllables (fewest pieces wins). None if impossible."""
    n = len(letters)
    best: list[list[tuple[int, int]] | None] = [None] * (n + 1)
    best[0] = []
    for i in range(n):
        if best[i] is None:
            continue
        for j in range(min(n, i + LONGEST), i, -1):
            if letters[i:j] in SYLLABLES:
                cand = best[i] + [(i, j)]
                # Prefer fewer syllables; on a tie, the longer first syllable (xian, not xi'an).
                if best[j] is None or len(cand) < len(best[j]):
                    best[j] = cand
    return best[n]


def pinyin_units(pinyin: str) -> list[str]:
    """'nǐ hǎo！' → ['n','i','3','h','ao','3','。']; words that are not pinyin (Wi-Fi, logo) are skipped."""
    units: list[str] = []
    for token in re.findall(r"[^\s,，.。!！?？;；:：、'’-]+|[,，.。!！?？;；:：、]", pinyin):
        if re.fullmatch(r"[,，;；:：、]", token):
            units.append(SHORT_PAUSE)
            continue
        if re.fullmatch(r"[.。!！?？]", token):
            units.append(LONG_PAUSE)
            continue
        letters, tones = _plain(token)
        if not letters:
            continue
        parts = _split(letters)
        erhua = False
        if parts is None and letters.endswith("r") and len(letters) > 1:
            parts = _split(letters[:-1])  # nǎr = nǎ + 儿 er
            erhua = parts is not None
        if parts is None:
            continue  # an English word or brand: the voice cannot say it
        for a, b in parts:
            syl = letters[a:b]
            tone = next((t for t in tones[a:b] if t), "5")
            ini = next((c for c in INITIALS if syl.startswith(c)), "")
            fin = syl[len(ini):]
            if ini in ("j", "q", "x") and fin.startswith("u"):
                fin = "v" + fin[1:]  # ju = jü: the voice was trained on j + van, x + ve…; y stays yu, yue
            units += [ini or "Ø", fin, tone]
        if erhua:
            units += ["Ø", "er", "5"]
    while units and units[-1] in (SHORT_PAUSE, LONG_PAUSE):
        units.pop()
    return units + [LONG_PAUSE] if units else []


GROUP_END = {"1", "2", "3", "4", "5", LONG_PAUSE, SHORT_PAUSE}


def _ids(units: list[str], id_map) -> list[int]:
    """Same as piper_tts.phonemize_chinese.phonemes_to_ids (that module pulls in g2pW/transformers):
    start, the units with a pad after each syllable or pause, end."""
    ids = list(id_map["^"])
    for u in units:
        if u in id_map:
            ids += id_map[u]
            if u in GROUP_END:
                ids += id_map["_"]
    return ids + list(id_map["$"])


_lock = threading.Lock()


@lru_cache(maxsize=1)
def _voice():
    from piper_tts import PiperVoice  # loaded on first use: keeps startup fast
    return PiperVoice.load(VOICE_PATH)


@lru_cache(maxsize=3000)
def speak_wav(pinyin: str, slow: bool = False) -> bytes:
    units = pinyin_units(pinyin)
    if not units:
        raise ValueError("no pinyin to read")
    from piper_tts import SynthesisConfig
    voice = _voice()
    ids = _ids(units, voice.config.phoneme_id_map)
    cfg = SynthesisConfig(length_scale=1.6 if slow else 1.15)
    with _lock:  # one synthesis at a time on a small server
        audio = voice.phoneme_ids_to_audio(ids, cfg)
    import numpy as np
    peak = float(np.max(np.abs(audio))) or 1.0
    pcm = (np.clip(audio / peak * 0.9, -1, 1) * 32767).astype(np.int16)
    pad = np.zeros(int(voice.config.sample_rate * 0.15), dtype=np.int16)
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(voice.config.sample_rate)
        w.writeframes(np.concatenate([pad, pcm, pad]).tobytes())
    return buf.getvalue()
