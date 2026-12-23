"""Voiceover, original music and sound effects for a Reel."""
import asyncio
import hashlib
import os
import subprocess

import numpy as np
import requests
import soundfile as sf

MODEL_DIR = "models"
MODEL_BASE = "https://github.com/thewh1teagle/kokoro-onnx/releases/download/model-files-v1.0/"
MODEL_FILES = {
    "kokoro-v1.0.onnx": "7d5df8ecf7d4b1878015a32686053fd0eebe2bc377234608764cc0ef3636a6c5",
    "voices-v1.0.bin": "bca610b8308e8d99f32e6fe4197e7ec01679264efed0cac9140fe9c29f1fbf7d",
}
KOKORO_VOICE = "am_michael"
KOKORO_SPEED = 1.08
EDGE_VOICES = ["en-US-AndrewNeural", "en-US-GuyNeural", "en-US-ChristopherNeural"]
VOICE_SR = 24000
SR = 44100
LEAD_IN = 0.1


def _model_path(name):
    os.makedirs(MODEL_DIR, exist_ok=True)
    path = os.path.join(MODEL_DIR, name)
    if not os.path.exists(path):
        print(f"    Downloading {name}...")
        digest = hashlib.sha256()
        with requests.get(MODEL_BASE + name, stream=True, timeout=60) as resp:
            resp.raise_for_status()
            with open(path + ".part", "wb") as f:
                for chunk in resp.iter_content(1 << 20):
                    digest.update(chunk)
                    f.write(chunk)
        if digest.hexdigest() != MODEL_FILES[name]:
            os.remove(path + ".part")
            raise RuntimeError(f"{name} failed its checksum")
        os.replace(path + ".part", path)
    return path


def _kokoro_lines(lines):
    from kokoro_onnx import Kokoro

    engine = Kokoro(_model_path("kokoro-v1.0.onnx"), _model_path("voices-v1.0.bin"))
    clips = [engine.create(t, voice=KOKORO_VOICE, speed=KOKORO_SPEED, lang="en-us")[0] for t in lines]
    return clips, lambda word: len(engine.tokenizer.phonemize(word, "en-us").strip())


async def _edge_line(text, voice, path):
    import edge_tts

    await edge_tts.Communicate(text, voice=voice, rate="+6%").save(path)


def _edge_lines(lines):
    """Fallback. One voice is used for the whole Reel, so it never changes midway."""
    last_error = None
    for voice in EDGE_VOICES:
        try:
            clips = []
            for text in lines:
                for attempt in range(3):
                    try:
                        asyncio.run(_edge_line(text, voice, "build/line.mp3"))
                        break
                    except Exception:
                        if attempt == 2:
                            raise
                raw = subprocess.check_output(
                    ["ffmpeg", "-v", "error", "-i", "build/line.mp3", "-f", "f32le", "-ac", "1", "-ar", str(VOICE_SR), "-"])
                clips.append(np.frombuffer(raw, dtype=np.float32))
            return clips, len
        except Exception as exc:
            last_error = exc
            print(f"    ⚠️ edge-tts {voice} failed: {exc}")
    raise RuntimeError(f"No voice engine worked: {last_error}")


def _trim(clip):
    loud = np.flatnonzero(np.abs(clip) > 0.012)
    if not len(loud):
        raise RuntimeError("Voice engine returned silence")
    return clip[max(0, loud[0] - 400):loud[-1] + 1200]


def synthesize_voice(scenes, out_path):
    """Voice every scene and add start, end and word times to it. Returns the total length."""
    lines = [s["voice"] for s in scenes]
    try:
        clips, spoken_length = _kokoro_lines(lines)
    except Exception as exc:
        print(f"    ⚠️ Kokoro voice unavailable ({exc}); using edge-tts.")
        clips, spoken_length = _edge_lines(lines)

    parts, t = [np.zeros(int(LEAD_IN * VOICE_SR))], LEAD_IN
    for scene, clip in zip(scenes, clips):
        clip = _trim(clip)
        length = len(clip) / VOICE_SR
        words = scene["voice"].split()
        # Share the line's length between its words by how long each is to say,
        # with a little extra after punctuation inside the line.
        weights = [spoken_length(w) + 1.2 + (2.5 if w[-1] in ".,?!" and i < len(words) - 1 else 0)
                   for i, w in enumerate(words)]
        edges = np.concatenate([[0], np.cumsum(weights)]) / sum(weights) * (length - 0.06) + t
        scene["start"], scene["end"] = round(t, 3), round(t + length, 3)
        scene["words"] = [{"t": w, "s": round(edges[i], 3), "e": round(edges[i + 1], 3)} for i, w in enumerate(words)]
        parts += [clip, np.zeros(int(scene["gap"] * VOICE_SR))]
        t += length + scene["gap"]
    sf.write(out_path, np.concatenate(parts), VOICE_SR)
    return round(t, 3)


def _filter(x, freq, high=False):
    spectrum = np.fft.rfft(x)
    ratio = (np.fft.rfftfreq(len(x), 1 / SR) / freq) ** 4
    return np.fft.irfft(spectrum * ((ratio if high else 1) / (1 + ratio)), len(x))


def _add(buf, sound, at, gain=1.0):
    i = max(0, int(at * SR))
    if i < len(buf):
        sound = sound[:len(buf) - i]
        buf[i:i + len(sound)] += gain * sound


def write_music(total, drop, pause, resume, path):
    """Original beat: starts at `drop`, stops for the turn at `pause`, returns at `resume`."""
    n = int(total * SR)
    t = np.arange(n) / SR
    rng = np.random.default_rng(3)
    beats = max(4, round((resume - drop) / (60 / 112)))
    beat = (resume - drop) / beats
    drums, kicks, side, pad = np.zeros(n), np.zeros(n), np.ones(n), np.zeros((2, n))

    k = np.arange(int(0.32 * SR)) / SR
    kick = np.sin(2 * np.pi * (46 * k + 22 * (1 - np.exp(-k * 32)) / 3.2)) * np.exp(-k * 9)
    h = np.arange(int(0.09 * SR)) / SR
    hat = _filter(rng.standard_normal(len(h)), 7000, high=True) * np.exp(-h * 60)
    c = np.arange(int(0.25 * SR)) / SR
    clap = _filter(_filter(rng.standard_normal(len(c)), 6000), 900, high=True) * np.exp(-c * 18)

    def bass(freq, dur):
        x = np.arange(int(dur * SR)) / SR
        saw = sum(np.sin(2 * np.pi * freq * j * x) / j for j in range(1, 9))
        return np.tanh(_filter(saw, 320) * 1.4) * np.minimum(x / 0.008, 1) * np.minimum((dur - x) / 0.03, 1)

    roots = [55, 55, 43.65, 49]
    for start, stop in ((drop, pause), (resume, total - 0.6)):
        for b in range(int((stop - start) / beat)):
            at, root = start + b * beat, roots[(b // 4) % 4]
            if b % 2 == 0 or b % 8 == 7:
                _add(kicks, kick, at, 0.9)
            if b % 2:
                _add(drums, clap, at, 0.32)
            else:
                i = int(at * SR)
                duck = np.linspace(0.25, 1, int(0.3 * SR))[:n - i]
                side[i:i + len(duck)] = np.minimum(side[i:i + len(duck)], duck)
            for q, gain in enumerate((0.10, 0.05, 0.13, 0.05)):
                _add(drums, hat, at + q * beat / 4, gain)
            for q, octave, gain in ((1.5, 1, 1), (2.5, 2, 0.8), (3, 1, 1)):
                _add(drums, bass(root * octave, beat / 4 * 1.1), at + q * beat / 4, 0.26 * gain)

    chords = [[220, 261.63, 329.63], [220, 261.63, 392], [174.61, 261.63, 349.23], [196, 246.94, 293.66]]
    bar = 4 * beat
    x = np.arange(int((bar + 0.4) * SR)) / SR
    env = np.minimum(x / 0.25, 1) * np.minimum((bar + 0.4 - x) / 0.4, 1)
    for i in range(int(total / bar) + 2):
        at = drop + (i - 1) * bar
        for phase, freq in enumerate(chords[i % 4]):
            for channel, detune in ((0, 0.997), (1, 1.003)):
                wave = sum(np.sin(2 * np.pi * freq * detune * j * x + phase) / j for j in range(1, 7))
                _add(pad[channel], _filter(wave, 1400) * env, at, 0.05)

    mix = np.stack([kicks * 0.55 + (drums + pad[ch]) * side for ch in (0, 1)])
    fade = np.clip((total - t) / 0.5, 0, 1)
    sf.write(path, (np.tanh(mix * 0.9) * fade).T, SR)


def write_effects(total, cuts, hits, pops, path):
    """Whooshes on cuts, low hits on the big moments, clicks when labels appear."""
    n = int(total * SR)
    fx = np.zeros(n)
    rng = np.random.default_rng(5)

    def whoosh(dur, rising):
        x = np.arange(int(dur * SR)) / SR
        noise = rng.standard_normal(len(x))
        env = (x / dur) ** 2.5 if rising else np.sin(np.pi * x / dur) ** 2
        return (_filter(noise, 3500) - _filter(noise, 500)) * env

    b = np.arange(int(1.1 * SR)) / SR
    boom = np.sin(2 * np.pi * (38 * b + 9 * (1 - np.exp(-b * 9)))) * np.exp(-b * 3.6)
    p = np.arange(int(0.05 * SR)) / SR
    pop = np.sin(2 * np.pi * (700 * p + 3000 * p * p)) * np.exp(-p * 90)
    for at in cuts:
        _add(fx, whoosh(0.3, False), at - 0.17, 0.30)
    for at in hits:
        _add(fx, boom, at, 0.75)
        if at > 0.9:
            _add(fx, whoosh(0.9, True), at - 0.9, 0.38)
    for at in pops:
        _add(fx, pop, at, 0.28)
    sf.write(path, np.tanh(fx * 0.8), SR)


def mix_command(video, voice, music, effects, out, total):
    """ffmpeg call that ducks music under the voice and levels the result for Instagram."""
    graph = (
        "[1]aresample=44100,highpass=f=75,equalizer=f=180:t=q:w=1:g=1.5,equalizer=f=3800:t=q:w=1.2:g=2.5,"
        "acompressor=threshold=-20dB:ratio=3:attack=6:release=120:makeup=2,pan=stereo|c0=c0|c1=c0,"
        f"apad=whole_dur={total},asplit[v][key];"
        "[2]volume=-9dB[m];[m][key]sidechaincompress=threshold=0.03:ratio=5:attack=15:release=260[md];"
        "[3]volume=-11dB,pan=stereo|c0=c0|c1=c0[s];"
        "[v][md][s]amix=inputs=3:normalize=0:duration=longest,loudnorm=I=-14:TP=-1.5:LRA=8,aresample=48000[a]"
    )
    return [
        "ffmpeg", "-v", "error", "-y", "-i", video, "-i", voice, "-i", music, "-i", effects,
        "-filter_complex", graph, "-map", "0:v", "-map", "[a]",
        "-vf", "scale=out_range=tv,format=yuv420p", "-c:v", "libx264", "-preset", "fast", "-crf", "18",
        "-color_range", "tv", "-r", "30", "-c:a", "aac", "-b:a", "192k", "-t", str(total), "-movflags", "+faststart", out,
    ]
