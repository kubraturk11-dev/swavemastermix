"""
Sensywave mix + master motoru.

Akış:
  1. Vokal ve beat dosyalarını ffmpeg ile 44.1 kHz stereo float'a çöz
  2. Vokal zinciri: low-cut, çamur kesme, de-esser, kompresör, presence/air EQ
  3. Efekt gönderileri: reverb + delay (vokale)
  4. Ses seviyesi dengesi: vokal LUFS'u beat'e göre ayarlanır
  5. Ducking: vokal varken beat'in orta frekansları hafifçe kısılır (vokal öne çıkar)
  6. Master: glue kompresör, hafif EQ, hedef LUFS'a limiter, -1 dBTP tavan
"""
from __future__ import annotations

import subprocess
from dataclasses import dataclass, asdict

import numpy as np
import pyloudnorm as pyln
from pedalboard import (
    Compressor,
    HighpassFilter,
    HighShelfFilter,
    LowpassFilter,
    PeakFilter,
    Pedalboard,
    Reverb,
)
from scipy.signal import butter, resample_poly, sosfiltfilt

SR = 44100


# --------------------------------------------------------------------------- #
# Ayarlar / presetler
# --------------------------------------------------------------------------- #
@dataclass
class MixSettings:
    vocal_offset_db: float = 1.0   # vokal, beat'e göre kaç dB önde (LUFS farkı)
    reverb: float = 0.18           # 0..1 reverb gönderi miktarı
    delay: float = 0.10            # 0..1 delay gönderi miktarı
    presence_db: float = 2.5       # 3.5 kHz netlik
    air_db: float = 2.5            # 10 kHz "hava"
    comp_ratio: float = 3.0        # vokal kompresör oranı
    deess: float = 0.6             # 0..1 de-esser gücü
    duck_db: float = 2.5           # vokal varken beat ortalarını kısma (dB)
    target_lufs: float = -14.0     # master ses yüksekliği hedefi
    bpm: float | None = None       # delay'i tempoya oturtmak için (opsiyonel)
    vocal_offset_ms: float = 0.0   # vokali kaydırma (+ geciktirir, - öne alır)


PRESETS: dict[str, dict] = {
    "rap":     dict(vocal_offset_db=1.5, reverb=0.10, delay=0.08, presence_db=3.0, air_db=2.5, comp_ratio=4.0, deess=0.6, duck_db=3.0),
    "pop":     dict(vocal_offset_db=0.5, reverb=0.22, delay=0.12, presence_db=2.5, air_db=3.0, comp_ratio=3.0, deess=0.6, duck_db=2.5),
    "rnb":     dict(vocal_offset_db=0.0, reverb=0.30, delay=0.18, presence_db=2.0, air_db=3.5, comp_ratio=2.5, deess=0.5, duck_db=2.0),
    "akustik": dict(vocal_offset_db=0.5, reverb=0.25, delay=0.05, presence_db=1.5, air_db=2.0, comp_ratio=2.0, deess=0.4, duck_db=1.5),
}


def settings_from(preset: str | None, **overrides) -> MixSettings:
    base = asdict(MixSettings())
    if preset and preset in PRESETS:
        base.update(PRESETS[preset])
    base.update({k: v for k, v in overrides.items() if v is not None})
    return MixSettings(**base)


# --------------------------------------------------------------------------- #
# Yardımcılar
# --------------------------------------------------------------------------- #
def db2lin(db):
    return (10.0 ** (np.asarray(db, dtype=np.float32) / 20.0)).astype(np.float32)


def load_audio(path: str) -> np.ndarray:
    """Her formatı (wav, mp3, m4a, flac...) ffmpeg ile (n, 2) float32'ye çöz."""
    cmd = ["ffmpeg", "-v", "error", "-i", path, "-f", "f32le", "-ac", "2", "-ar", str(SR), "pipe:1"]
    try:
        raw = subprocess.run(cmd, capture_output=True, check=True).stdout
    except subprocess.CalledProcessError:
        raise ValueError("Ses dosyası okunamadı. Dosya bozuk olabilir ya da gerçek bir ses dosyası değil.")
    audio = np.frombuffer(raw, dtype=np.float32).reshape(-1, 2).copy()
    if audio.shape[0] < SR:  # 1 saniyeden kısa
        raise ValueError("Ses dosyası çok kısa ya da okunamadı.")
    return audio


def save_wav(path: str, audio: np.ndarray):
    import soundfile as sf
    sf.write(path, audio, SR, subtype="PCM_24")


def save_mp3(path: str, audio: np.ndarray, bitrate: str = "320k"):
    cmd = ["ffmpeg", "-v", "error", "-y", "-f", "f32le", "-ac", "2", "-ar", str(SR),
           "-i", "pipe:0", "-codec:a", "libmp3lame", "-b:a", bitrate, path]
    subprocess.run(cmd, input=audio.astype(np.float32).tobytes(), check=True)


_meter = pyln.Meter(SR)


def lufs(audio: np.ndarray) -> float:
    val = _meter.integrated_loudness(audio)
    return float(val) if np.isfinite(val) else -70.0


def normalize_lufs(audio: np.ndarray, target: float) -> np.ndarray:
    return audio * db2lin(target - lufs(audio))


def oversampled_peaks(audio: np.ndarray, chunk_s: float = 10.0) -> np.ndarray:
    """
    Her örnek için 4x örneklenmiş sinyaldeki tepe değeri (n,).
    Bellek dostu olsun diye 10 sn'lik parçalarla, kanal kanal hesaplanır.
    """
    n = len(audio)
    out = np.zeros(n, dtype=np.float32)
    step, pad = int(chunk_s * SR), 256
    for start in range(0, n, step):
        a, b = max(0, start - pad), min(n, start + step + pad)
        for ch in range(audio.shape[1]):
            up = np.abs(resample_poly(audio[a:b, ch].astype(np.float32), 4, 1)).astype(np.float32)
            pk = up[: (b - a) * 4].reshape(-1, 4).max(axis=1)
            seg = pk[start - a : start - a + min(step, n - start)]
            np.maximum(out[start : start + len(seg)], seg, out=out[start : start + len(seg)])
    return out


def true_peak_db(audio: np.ndarray) -> float:
    peak = float(oversampled_peaks(audio).max())
    return float(20 * np.log10(max(peak, 1e-9)))


def envelope(mono: np.ndarray, attack_ms: float, release_ms: float) -> np.ndarray:
    """Basit attack/release takipçisi (vektörize olmayan ama blok bazlı hızlı)."""
    block = 64
    n = len(mono) // block * block
    rect = np.abs(mono[:n]).reshape(-1, block).max(axis=1)
    a = np.exp(-block / (SR * attack_ms / 1000))
    r = np.exp(-block / (SR * release_ms / 1000))
    env = np.empty_like(rect)
    prev = 0.0
    for i, x in enumerate(rect):
        coef = a if x > prev else r
        prev = coef * prev + (1 - coef) * x
        env[i] = prev
    full = np.repeat(env, block)
    if len(full) < len(mono):
        full = np.pad(full, (0, len(mono) - len(full)), mode="edge")
    return full


def split_band(audio: np.ndarray, sos) -> tuple[np.ndarray, np.ndarray]:
    """Bandı ayır; band + kalan == orijinal (birebir geri birleşir)."""
    band = sosfiltfilt(sos, audio, axis=0).astype(np.float32)  # faz kaydırmaz, kalan kısım gerçekten tamamlayıcı
    return band, audio - band


def pad_to(audio: np.ndarray, n: int) -> np.ndarray:
    if len(audio) >= n:
        return audio[:n]
    return np.pad(audio, ((0, n - len(audio)), (0, 0)))


# --------------------------------------------------------------------------- #
# Vokal
# --------------------------------------------------------------------------- #
def de_ess(vocal: np.ndarray, strength: float) -> np.ndarray:
    if strength <= 0:
        return vocal
    sos = butter(4, 5500, btype="highpass", fs=SR, output="sos")
    high, low = split_band(vocal, sos)
    env = envelope(high.mean(axis=1), attack_ms=1, release_ms=40)
    env_db = 20 * np.log10(env + 1e-9)
    active = env_db > (env_db.max() - 50)
    if not active.any():
        return vocal
    thresh = np.median(env_db[active]) + 6.0          # tipik seviyenin 6 dB üstü = "sss"
    over = np.clip(env_db - thresh, 0, None)
    reduction_db = -np.minimum(over * strength, 10.0)  # en fazla 10 dB kıs
    return low + high * db2lin(reduction_db)[:, None]


def process_vocal(vocal: np.ndarray, s: MixSettings) -> np.ndarray:
    vocal = normalize_lufs(vocal, -18.0)  # kompresör eşiklerinin anlamlı olması için
    pre = Pedalboard([
        HighpassFilter(cutoff_frequency_hz=90),
        PeakFilter(cutoff_frequency_hz=300, gain_db=-2.5, q=1.0),       # çamur
        Compressor(threshold_db=-22, ratio=s.comp_ratio, attack_ms=5, release_ms=80),
    ])
    vocal = pre(vocal.T, SR).T
    vocal = de_ess(vocal, s.deess)
    post = Pedalboard([
        PeakFilter(cutoff_frequency_hz=3500, gain_db=s.presence_db, q=0.8),
        HighShelfFilter(cutoff_frequency_hz=10000, gain_db=s.air_db),
        Compressor(threshold_db=-16, ratio=2.0, attack_ms=15, release_ms=150),  # seviyeleme
    ])
    return post(vocal.T, SR).T


def vocal_sends(vocal: np.ndarray, s: MixSettings) -> np.ndarray:
    out = np.zeros_like(vocal)
    if s.reverb > 0:
        verb = Pedalboard([
            Reverb(room_size=0.55, damping=0.5, wet_level=1.0, dry_level=0.0, width=1.0),
            HighpassFilter(cutoff_frequency_hz=300),
            LowpassFilter(cutoff_frequency_hz=8000),
        ])
        out += verb(vocal.T, SR).T * (s.reverb * 0.6)
    if s.delay > 0:
        # 1/8 nota delay (BPM verilmişse), yoksa 250 ms
        dt = 60.0 / s.bpm / 2 if s.bpm else 0.25
        d = int(dt * SR)
        tap = np.zeros_like(vocal)
        fb, g = 0.35, 1.0
        for k in range(1, 5):  # 4 tekrar, her biri azalan
            g *= fb if k > 1 else 1.0
            shift = d * k
            if shift >= len(vocal):
                break
            tap[shift:] += vocal[:-shift] * g
        tone = Pedalboard([HighpassFilter(cutoff_frequency_hz=400), LowpassFilter(cutoff_frequency_hz=5000)])
        tap = tone(tap.T, SR).T
        # tekrarları hafif sağ-sol ayır
        tap[:, 0] *= 1.15
        tap[:, 1] *= 0.85
        out += tap * (s.delay * 0.5)
    return out


# --------------------------------------------------------------------------- #
# Beat
# --------------------------------------------------------------------------- #
def duck_beat(beat: np.ndarray, vocal: np.ndarray, duck_db: float) -> np.ndarray:
    """Vokal çalarken beat'in 1–5 kHz bandını kıs (vokale yer aç)."""
    if duck_db <= 0:
        return beat
    sos = butter(2, [1000, 5000], btype="bandpass", fs=SR, output="sos")
    mid, rest = split_band(beat, sos)
    env = envelope(vocal.mean(axis=1), attack_ms=20, release_ms=250)
    ref = np.percentile(env, 95)
    amount = np.clip(env / (ref + 1e-9), 0, 1)
    return rest + mid * db2lin(-duck_db * amount)[:, None]


# --------------------------------------------------------------------------- #
# Master
# --------------------------------------------------------------------------- #
def limit(audio: np.ndarray, ceiling_db: float, lookahead_ms: float = 5.0, release_ms: float = 120.0) -> np.ndarray:
    """
    Lookahead brickwall limiter. Tepe değerleri 4x örneklenmiş sinyalden ölçer,
    böylece örnekler arası (true-peak) taşmaları da yakalar.
    """
    from scipy.ndimage import minimum_filter1d, uniform_filter1d

    ceiling = db2lin(ceiling_db)
    n = len(audio)
    peak = oversampled_peaks(audio)
    g_req = np.minimum(1.0, ceiling / np.maximum(peak, 1e-9))

    L = max(1, int(lookahead_ms / 1000 * SR))
    # İleriye bakan minimum: g_hold[m] = min(g_req[m : m+L])
    g_hold = minimum_filter1d(g_req, size=L, origin=-(L // 2), mode="nearest")

    # Release: blok bazında yavaş geri dönüş
    blk = 32
    m = int(np.ceil(n / blk))
    gb = np.pad(g_hold, (0, m * blk - n), mode="edge").reshape(m, blk).min(axis=1)
    r = np.exp(-blk / (SR * release_ms / 1000))
    out_b = np.empty_like(gb)
    prev = 1.0
    for i, g in enumerate(gb):
        prev = g if g < prev else r * prev + (1 - r) * g
        out_b[i] = prev
    g_rel = np.repeat(out_b, blk)[:n]

    # Attack yumuşatma: L uzunluğunda geriye dönük ortalama (her örnek için güvenli)
    g_smooth = uniform_filter1d(g_rel, size=L, origin=(L - 1) // 2, mode="nearest")
    return (audio * g_smooth[:, None]).astype(np.float32)


def loudness_to_target(mix: np.ndarray, target_lufs: float, ceiling_dbtp: float = -1.0) -> np.ndarray:
    """Hedef LUFS'a ulaşana kadar kazanç + limiter (limiter biraz ses yüksekliği yer, o yüzden birkaç tur)."""
    gain_db = target_lufs - lufs(mix)
    out = mix
    for _ in range(8):
        out = limit(mix * db2lin(gain_db), ceiling_dbtp - 0.1)
        err = target_lufs - lufs(out)
        if abs(err) < 0.15:
            break
        gain_db += err * (1.5 if err > 0 else 1.0)  # limiter yükselmeyi yuttuğu için yukarı adım büyük
    tp = true_peak_db(out)
    if tp > ceiling_dbtp:  # nadir kalan taşmalar için güvenlik
        out = out * db2lin(ceiling_dbtp - tp)
    return out.astype(np.float32)


def master(mix: np.ndarray, target_lufs: float, ceiling_dbtp: float = -1.0) -> np.ndarray:
    mix = normalize_lufs(mix, -18.0)
    glue = Pedalboard([
        HighpassFilter(cutoff_frequency_hz=25),
        Compressor(threshold_db=-20, ratio=2.0, attack_ms=30, release_ms=150),
        HighShelfFilter(cutoff_frequency_hz=12000, gain_db=1.0),
    ])
    mix = glue(mix.T, SR).T
    return loudness_to_target(mix, target_lufs, ceiling_dbtp)


# --------------------------------------------------------------------------- #
# Ana fonksiyon
# --------------------------------------------------------------------------- #
def mix_and_master(vocal_path: str, beat_path: str, s: MixSettings) -> dict:
    vocal = load_audio(vocal_path)
    beat = load_audio(beat_path)

    if s.vocal_offset_ms:
        shift = int(abs(s.vocal_offset_ms) / 1000 * SR)
        if s.vocal_offset_ms > 0:
            vocal = np.pad(vocal, ((shift, 0), (0, 0)))
        else:
            vocal = vocal[shift:]

    n = max(len(vocal), len(beat))
    vocal, beat = pad_to(vocal, n), pad_to(beat, n)

    # "Önce": işlenmemiş toplam. Aynı ses yüksekliğine getirilir ki karşılaştırma adil olsun
    # (daha yüksek ses kulağa her zaman "daha iyi" gelir).
    raw_sum = normalize_lufs(beat, -18) + normalize_lufs(vocal, -18)
    before = loudness_to_target(raw_sum, s.target_lufs)

    beat = normalize_lufs(beat, -18.0)
    vocal = process_vocal(vocal, s)
    vocal = normalize_lufs(vocal, -18.0 + s.vocal_offset_db)
    sends = vocal_sends(vocal, s)
    beat = duck_beat(beat, vocal, s.duck_db)

    mix = beat + vocal + sends
    final = master(mix, s.target_lufs)

    return {
        "final": final,
        "before": before,
        "stats": {
            "lufs": round(lufs(final), 1),
            "true_peak_db": round(true_peak_db(final), 2),
            "duration_s": round(len(final) / SR, 1),
            "settings": asdict(s),
        },
    }
