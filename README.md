# Sensywave — AI Mix & Master

Kullanıcı vokal ve beat'i ayrı yükler. Sensywave:

1. **Vokali temizler:** low-cut (90 Hz), çamur kesme (300 Hz), kompresör, de-esser ("sss" azaltma)
2. **Vokali parlatır:** netlik (3.5 kHz) ve hava (10 kHz) EQ'su, seviyeleme kompresörü
3. **Efekt ekler:** reverb ve delay (BPM girilirse 1/8 nota delay)
4. **Beat'e oturtur:** vokal seviyesi beat'e göre LUFS ile ayarlanır. Vokal çalarken beat'in 1–5 kHz bandı hafifçe kısılır (ducking), böylece vokal öne çıkar.
5. **Master'lar:** glue kompresör, hafif EQ, hedef ses yüksekliği (−14 / −11 / −9 LUFS) ve −1 dBTP true-peak tavanı

Sonuçta "Önce / Sonra" karşılaştırması yapılır ve MP3 (320 kbps) ile WAV (24-bit) olarak indirilir.
"Önce" kaydı da aynı ses yüksekliğine getirilir ki karşılaştırma adil olsun.

```
sensywave/
├── backend/
│   ├── app.py        ← API (FastAPI) + siteyi servis eder
│   └── mixer.py      ← mix & master motoru
├── frontend/
│   └── index.html    ← site (tek dosya)
├── requirements.txt
└── Dockerfile
```

---

## 1. Kendi bilgisayarında çalıştır

Gerekenler: **Python 3.10+** ve **ffmpeg**.

- ffmpeg kurulumu: macOS `brew install ffmpeg` · Ubuntu `sudo apt install ffmpeg` · Windows: https://ffmpeg.org/download.html (sonra PATH'e ekle)

```bash
cd sensywave
python -m venv .venv
source .venv/bin/activate        # Windows: .venv\Scripts\activate
pip install -r requirements.txt

cd backend
uvicorn app:app --reload --port 8000
```

Tarayıcıda **http://localhost:8000** adresini aç.

## 2. Docker ile çalıştır

```bash
docker build -t sensywave .
docker run -p 8000:8000 sensywave
```

## 3. İnternette yayına al

**Kolay yol: Railway veya Render**
1. Projeyi GitHub'a yükle.
2. Railway (railway.app) veya Render (render.com) üzerinde "New Project → GitHub repo" seç.
3. Dockerfile otomatik algılanır. `PORT` değişkeni platform tarafından verilir.
4. En az **2 GB RAM** seç. 3 dakikalık bir şarkı işlenirken yaklaşık 0.9 GB bellek kullanılır ve aynı anda iki iş çalışabilir.

**Ucuz ve güçlü yol: VPS (Hetzner, DigitalOcean vb.)**
```bash
# sunucuda
git clone <repo> && cd sensywave
docker build -t sensywave .
docker run -d --restart always -p 8000:8000 sensywave
```
Önüne Caddy veya Nginx koyarak HTTPS ve alan adı (ör. sensywave.com) bağla. Caddy ile tek satır yeter:
```
sensywave.com {
    reverse_proxy localhost:8000
}
```

## Ayarlar (ortam değişkenleri)

| Değişken | Varsayılan | Açıklama |
|---|---|---|
| `SENSYWAVE_MAX_MB` | 80 | Dosya başına yükleme sınırı |
| `SENSYWAVE_KEEP_MINUTES` | 60 | Sonuç dosyaları kaç dakika sonra silinsin |
| `SENSYWAVE_JOBS` | sistem temp | Dosyaların geçici klasörü |

## API

`POST /api/mix` (multipart form)

| Alan | Açıklama |
|---|---|
| `vocal`, `beat` | Ses dosyaları (wav, mp3, flac, m4a, aac, ogg, aiff) |
| `preset` | `rap`, `pop`, `rnb`, `akustik` |
| `target_lufs` | −20 … −7 (ör. −14 Spotify, −9 çok yüksek) |
| `vocal_offset_db`, `reverb`, `delay`, `presence_db`, `air_db`, `deess`, `duck_db` | İnce ayarlar (opsiyonel, preseti ezer) |
| `bpm` | Delay'i tempoya oturtur (opsiyonel) |
| `vocal_offset_ms` | Vokali kaydırır (+ geciktirir) |

Dönüş: `{ id, stats: {lufs, true_peak_db, duration_s}, files: {before, mp3, wav} }`

## Sınırlar ve sonraki adımlar

- **Vokal ve beat aynı noktadan başlamalı** (DAW'dan aynı başlangıçla export). Kaydırma gerekirse "Vokali kaydır (ms)" alanı var.
- 3 dakikalık bir şarkının işlenmesi yaklaşık 15 saniye sürer (test sunucusunda ölçüldü). Çok kullanıcı olursa işleri bir kuyruğa (Redis + RQ/Celery) almak gerekir.
- Bu bir **kural tabanlı akıllı zincir**dir. Her şarkıyı ölçüp ses seviyesini, de-esser eşiğini ve ducking'i otomatik ayarlar, ama makine öğrenmesi modeli içermez. İleride eklenebilecekler:
  - Tek parça şarkıdan vokal ve beat ayırmak için **Demucs**
  - Referans şarkıya göre master için **Matchering** (lisansı GPL, ticari kullanımdan önce kontrol et)
  - Üyelik ve ödeme (Supabase Auth, Stripe veya Iyzico) ve ücretsiz önizleme ile ücretli indirme modeli
