#!/usr/bin/env python3
"""Берёт следующие N ещё не обработанных видео из папки и делает из каждого несколько разных копий.

    python3 uniq/uniq.py ПАПКА_С_ВИДЕО ПАПКА_ДЛЯ_КОПИЙ [--count 3] [--total 10]

Что уже сделано, хранится в uniq/state.json: только хэши имён, самих имён там нет.
"""
import argparse, hashlib, json, math, random, re, subprocess, sys
from fractions import Fraction
from pathlib import Path

EXT = {".mp4", ".mov", ".m4v", ".mkv", ".webm"}
STATE = Path(__file__).with_name("state.json")
MIN_FPS, MAX_FPS = 23.04, 60.0  # Reels принимает 23-60 кадров/с

# speed - скорость, vol - громкость, zoom - приближение, rot - наклон в градусах, dx/dy - сдвиг кадра
# (доля запаса), pitch - высота голоса, eq - (частота, дБ), остальное - лёгкая цветокоррекция и зерно.
PROFILES = [
    dict(speed=0.95, vol=1.05, zoom=1.030, rot=0.25, dx=-0.5, dy=-0.3, bright=0.012, contrast=1.02,
         sat=1.05, hue=1.5, noise=2, pitch=0.990, eq=(220, 1.0), gop=48, crf=19),
    dict(speed=1.05, vol=0.95, zoom=1.045, rot=-0.30, dx=0.5, dy=-0.5, bright=-0.010, contrast=1.04,
         sat=0.95, hue=-1.5, noise=3, pitch=1.010, eq=(3000, 1.0), gop=60, crf=20),
    dict(speed=1.025, vol=1.03, zoom=1.060, rot=0.0, dx=0.0, dy=-0.8, bright=0.004, contrast=0.97,
         sat=1.09, hue=3.0, noise=2, pitch=0.996, eq=(1200, -1.0), gop=72, crf=19),
    dict(speed=0.975, vol=0.97, zoom=1.052, rot=0.35, dx=0.2, dy=-0.6, bright=-0.004, contrast=1.0,
         sat=1.0, hue=-3.0, noise=3, pitch=1.005, eq=(600, 1.0), gop=90, crf=20),
]


def run(cmd, **kw):
    r = subprocess.run([str(c) for c in cmd], capture_output=True, **kw)
    if r.returncode:
        sys.exit(f"Ошибка {cmd[0]}:\n{r.stderr.decode(errors='replace')[-2000:]}")
    return r


def key(path):
    return hashlib.sha256(path.name.encode()).hexdigest()[:16]


def natural(path):
    return [int(p) if p.isdigit() else p.lower() for p in re.split(r"(\d+)", path.name)]


def probe(path):
    d = json.loads(run(["ffprobe", "-v", "error", "-show_streams", "-show_format", "-of", "json", path]).stdout)
    v = next(s for s in d["streams"] if s["codec_type"] == "video")
    if v.get("color_transfer") in ("arib-std-b67", "smpte2084"):
        sys.exit(f"{path.name}: видео в HDR, без перевода в SDR цвета поплывут. Остановился.")
    w, h = int(v["width"]), int(v["height"])
    if any(abs(int(s.get("rotation", 0))) % 180 == 90 for s in v.get("side_data_list", [])):
        w, h = h, w
    return dict(w=w // 2 * 2, h=h // 2 * 2, fps=float(Fraction(v["avg_frame_rate"])),
                dur=float(d["format"]["duration"]), audio=any(s["codec_type"] == "audio" for s in d["streams"]))


def params(path, i, fps):
    """Профиль копии плюс небольшой разброс, свой у каждого видео, но одинаковый при повторном запуске."""
    p = dict(PROFILES[i % len(PROFILES)])
    r = random.Random(f"{key(path)}-{i}")
    p["speed"] += r.uniform(-0.004, 0.004)
    p["vol"] += r.uniform(-0.005, 0.005)
    p["zoom"] += r.uniform(-0.004, 0.004)
    p["hue"] += r.uniform(-0.5, 0.5)
    p["sat"] += r.uniform(-0.01, 0.01)
    p["speed"] = max(p["speed"], MIN_FPS / fps) if fps >= MIN_FPS else p["speed"]
    return p


def rms(path, af="anull"):
    """Средний уровень звука в дБ."""
    err = run(["ffmpeg", "-hide_banner", "-nostats", "-i", path, "-map", "0:a:0", "-af",
               f"{af},astats=measure_perchannel=none:measure_overall=RMS_level", "-f", "null", "-"]).stderr.decode()
    return float(re.findall(r"RMS level dB: (\S+)", err)[-1])


def render(src, dst, info, p):
    w, h, fps = info["w"], info["h"], info["fps"]
    zw, zh = round(w * p["zoom"] / 2) * 2, round(h * p["zoom"] / 2) * 2
    # сдвиг не больше запаса, который остаётся после наклона: чёрных углов быть не должно
    tilt = abs(p["rot"]) * 3.14159 / 180
    mx, my = (zw - w) / 2 - tilt * h / 2 - 2, (zh - h) / 2 - tilt * w / 2 - 2
    x, y = (zw - w) / 2 + p["dx"] * max(mx, 0), (zh - h) / 2 + p["dy"] * max(my, 0)
    out_fps = min(fps * p["speed"], MAX_FPS)
    vf = [f"fps={fps:.5f}", f"scale={zw}:{zh}:flags=lanczos"]
    if p["rot"]:
        vf.append(f"rotate={p['rot']}*PI/180:ow=iw:oh=ih:bilinear=1")
    vf += [f"crop={w}:{h}:{x:.0f}:{y:.0f}",
           f"eq=brightness={p['bright']}:contrast={p['contrast']}:saturation={p['sat']:.4f}",
           f"hue=h={p['hue']:.3f}", f"noise=alls={p['noise']}:allf=t",
           f"setpts=PTS/{p['speed']:.6f}", f"fps={out_fps:.5f}", "setsar=1", "format=yuv420p"]
    cmd = ["ffmpeg", "-v", "error", "-y", "-i", src, "-map", "0:v:0", "-vf", ",".join(vf)]
    if info["audio"]:
        f, g = p["eq"]
        af = (f"aresample=48000,asetrate={48000 * p['pitch']:.0f},aresample=48000,"
              f"atempo={p['speed'] / p['pitch']:.6f},equalizer=f={f}:t=q:w=1:g={g}")
        # эквалайзер сам меняет громкость, поэтому добираем ровно до заданных процентов
        lost = rms(src) - rms(src, af)
        gain = p["vol"] * 10 ** (lost / 20) if math.isfinite(lost) else p["vol"]
        af += f",volume={gain:.4f},alimiter=limit=0.95:level=disabled"
        cmd += ["-map", "0:a:0", "-af", af, "-c:a", "aac", "-b:a", "192k", "-ar", "48000"]
    cmd += ["-c:v", "libx264", "-preset", "fast", "-crf", p["crf"], "-maxrate", "16M", "-bufsize", "32M",
            "-g", p["gop"], "-colorspace", "bt709", "-color_primaries", "bt709", "-color_trc", "bt709",
            "-map_metadata", "-1", "-map_chapters", "-1", "-movflags", "+faststart", dst]
    run(cmd)


def hashes(path, rate):
    raw = run(["ffmpeg", "-v", "error", "-i", path, "-an", "-vf", f"fps={rate:.6f},scale=9:8:flags=area,format=gray",
               "-f", "rawvideo", "-"]).stdout
    return [[f[r * 9 + c] > f[r * 9 + c + 1] for r in range(8) for c in range(8)]
            for f in (raw[i:i + 72] for i in range(0, len(raw) - 71, 72))]


def distance(a, b):
    """Средняя разница кадров по dHash: 0 - одинаковые, около 32 из 64 - ничего общего."""
    n = min(len(a), len(b))
    return sum(sum(x != y for x, y in zip(a[k], b[k])) for k in range(n)) / max(n, 1)


def check(dst, info, p):
    out = probe(dst)
    want = info["dur"] / p["speed"]
    if (out["w"], out["h"]) != (info["w"], info["h"]) or abs(out["dur"] - want) > 0.25 or out["audio"] != info["audio"]:
        sys.exit(f"{dst.name}: проверка не прошла, ждал {want:.2f} с, получил {out}")
    return out


def main():
    a = argparse.ArgumentParser()
    a.add_argument("src", type=Path)
    a.add_argument("out", type=Path)
    a.add_argument("--count", type=int, default=3)
    a.add_argument("--total", type=int, default=10, help="всего копий на партию, лишние достаются самым длинным видео")
    a.add_argument("--state", type=Path, default=STATE)
    o = a.parse_args()
    done = json.loads(o.state.read_text())["done"] if o.state.exists() else []
    videos = sorted((f for f in o.src.iterdir() if f.suffix.lower() in EXT), key=natural)
    todo = [f for f in videos if key(f) not in done][:o.count]
    base_n, extra = divmod(o.total, o.count)
    if not 1 <= base_n + bool(extra) <= len(PROFILES):
        sys.exit(f"На одно видео можно сделать от 1 до {len(PROFILES)} копий")
    longest = sorted(todo, key=lambda f: -probe(f)["dur"])[:extra]
    copies = {f: base_n + (f in longest) for f in todo}
    print(f"Всего видео: {len(videos)}, беру: {', '.join(f'{f.name} x{copies[f]}' for f in todo) or 'новых нет'}", flush=True)
    for src in todo:
        info, made = probe(src), []
        folder = o.out / src.stem
        folder.mkdir(parents=True, exist_ok=True)
        base, level = hashes(src, 1), rms(src) if info["audio"] else None
        for i in range(copies[src]):
            p, dst = params(src, i, info["fps"]), folder / f"{src.stem}_копия_{i + 1}.mp4"
            render(src, dst, info, p)
            out, h = check(dst, info, p), hashes(dst, p["speed"])
            near = " ".join(f"к{n + 1}:{distance(h, m):.1f}" for n, m in enumerate(made))
            made.append(h)
            loud = f"{10 ** ((rms(dst) - level) / 20) * 100 - 100:+.1f}% (замер)" if info["audio"] else "нет звука"
            print(f"{dst.name}: скорость {p['speed'] * 100 - 100:+.1f}%, громкость {loud}, "
                  f"{info['dur']:.1f} -> {out['dur']:.1f} с, {out['fps']:.2f} к/с, "
                  f"{dst.stat().st_size / 1e6:.0f} МБ, отличие кадра от оригинала {distance(base, h):.1f}/64 {near}", flush=True)
        done.append(key(src))
        o.state.write_text(json.dumps({"done": done}, indent=1) + "\n")


if __name__ == "__main__":
    main()
