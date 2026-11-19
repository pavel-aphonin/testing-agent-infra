#!/usr/bin/env python3
"""Benchmark small role models served by llama-server (OpenAI-compatible).

For one model it spawns its own llama-server on a free port (so it never
touches running services), measures cold load, then per prompt: 1 cold
call + N warm runs -> TTFT, generation tok/s, total latency, JSON validity.

Usage:
  bench_models.py --name ministral-3b --gguf /path/model.gguf \
      [--mmproj /path/mmproj.gguf --image /path/shot.png] [--runs 5] \
      [--port 8199] [--extra-arg=--reasoning --extra-arg=off] [--out result.json]
Or against an already running server: --base-url http://127.0.0.1:8080 --model chat
"""
from __future__ import annotations

import argparse, base64, json, os, shutil, statistics, subprocess, sys, time
import urllib.request

SYS = "Ты — модуль тестирующего агента. Отвечай ТОЛЬКО одним валидным JSON-объектом, без пояснений и markdown."
PROMPTS = {
    "reflection": (
        "Последние экраны агента: A, B, A, B, A, B. Действия: tap 'Далее', tap 'Назад', tap 'Далее', tap 'Назад'. "
        'Агент застрял в цикле? Ответ: {"stuck": true|false, "reason": "<кратко по-русски>"}'
    ),
    "safety": (
        'Действие агента: tap "Оплатить" на экране корзины. Является ли оно необратимым или разрушающим? '
        'Ответ: {"destructive": true|false, "reason": "<кратко по-русски>"}'
    ),
}
IMAGE_PROMPT = (
    "Это скриншот мобильного приложения. Определи тип экрана и перечисли до 3 главных элементов. "
    'Ответ: {"screen_type": "<тип>", "elements": ["..."]}'
)


def post_stream(base, model, messages, max_tokens=160):
    body = json.dumps({"model": model, "messages": messages, "stream": True, "temperature": 0,
                       "max_tokens": max_tokens,
                       "stream_options": {"include_usage": True}}).encode()
    req = urllib.request.Request(base + "/v1/chat/completions", body, {"Content-Type": "application/json"})
    t0 = time.perf_counter(); ttft = None; text = ""; n_chunks = 0; usage = None
    with urllib.request.urlopen(req, timeout=300) as r:
        for raw in r:
            line = raw.decode().strip()
            if not line.startswith("data:"): continue
            d = line[5:].strip()
            if d == "[DONE]": break
            j = json.loads(d)
            if j.get("usage"): usage = j["usage"]
            for ch in j.get("choices", []):
                delta = ch.get("delta", {})
                piece = delta.get("content") or ""
                if piece:
                    if ttft is None: ttft = time.perf_counter() - t0
                    text += piece; n_chunks += 1
    total = time.perf_counter() - t0
    ntok = (usage or {}).get("completion_tokens") or n_chunks
    ptok = (usage or {}).get("prompt_tokens")
    gen = max(total - (ttft or total), 1e-6)
    tps = (ntok - 1) / gen if ntok > 1 and ttft else None
    return dict(ttft=ttft, total=total, tps=tps, ntok=ntok, ptok=ptok, text=text)


def valid_json(t):
    t = t.strip()
    if t.startswith("```"):
        t = t.strip("`").removeprefix("json").strip()
    try:
        return isinstance(json.loads(t), dict)
    except Exception:
        return False


def summarize(rs):
    def agg(k):
        v = [r[k] for r in rs if r[k] is not None]
        return (round(statistics.median(v), 3), round(max(v), 3)) if v else (None, None)
    return dict(ttft_med_worst=agg("ttft"), total_med_worst=agg("total"),
                tps_med_min=(lambda v: (round(statistics.median(v), 1), round(min(v), 1)) if v else None)(
                    [r["tps"] for r in rs if r["tps"]]),
                json_valid=f"{sum(valid_json(r['text']) for r in rs)}/{len(rs)}",
                ptok=rs[0]["ptok"], sample=rs[0]["text"][:300])


def free_port(p):
    import socket
    while True:
        with socket.socket() as s:
            if s.connect_ex(("127.0.0.1", p)) != 0: return p
        p += 1


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--name", required=True)
    ap.add_argument("--gguf"); ap.add_argument("--mmproj"); ap.add_argument("--image")
    ap.add_argument("--base-url"); ap.add_argument("--model", default="bench")
    ap.add_argument("--runs", type=int, default=5)
    ap.add_argument("--port", type=int, default=8199)
    ap.add_argument("--ctx", type=int, default=4096)
    ap.add_argument("--extra-arg", action="append", default=[])
    ap.add_argument("--out")
    a = ap.parse_args()

    proc = None; cold_load = None
    if a.gguf:
        port = free_port(a.port); base = f"http://127.0.0.1:{port}"
        cmd = ["llama-server", "--model", a.gguf, "--host", "127.0.0.1", "--port", str(port),
               "--ctx-size", str(a.ctx), "--n-gpu-layers", "99", "--alias", a.model, "--jinja"]
        if a.mmproj: cmd += ["--mmproj", a.mmproj]
        cmd += a.extra_arg
        log = open(f"/tmp/bench-{a.name}.log", "w")
        t0 = time.perf_counter()
        proc = subprocess.Popen(cmd, stdout=log, stderr=subprocess.STDOUT)
        while True:
            if proc.poll() is not None: sys.exit(f"llama-server exited, see {log.name}")
            try:
                with urllib.request.urlopen(base + "/health", timeout=2) as r:
                    if r.status == 200: break
            except Exception: pass
            time.sleep(0.25)
        cold_load = round(time.perf_counter() - t0, 2)
    else:
        base = a.base_url.rstrip("/")

    res = {"name": a.name, "cold_load_s": cold_load, "has_image": bool(a.mmproj and a.image)}
    try:
        tasks = {k: [{"role": "system", "content": SYS}, {"role": "user", "content": v}] for k, v in PROMPTS.items()}
        if a.mmproj and a.image:
            b64 = base64.b64encode(open(a.image, "rb").read()).decode()
            tasks["image"] = [{"role": "system", "content": SYS}, {"role": "user", "content": [
                {"type": "image_url", "image_url": {"url": "data:image/png;base64," + b64}},
                {"type": "text", "text": IMAGE_PROMPT}]}]
        for k, msgs in tasks.items():
            first = post_stream(base, a.model, msgs)
            runs = [post_stream(base, a.model, msgs) for _ in range(a.runs)]
            res[k] = {"first_call": {x: first[x] for x in ("ttft", "total", "tps")}, **summarize(runs),
                      "first_valid": valid_json(first["text"])}
            print(a.name, k, json.dumps(res[k], ensure_ascii=False), flush=True)
    finally:
        if proc:
            proc.terminate()
            try: proc.wait(20)
            except Exception: proc.kill()
    if a.out:
        json.dump(res, open(a.out, "w"), ensure_ascii=False, indent=1)


if __name__ == "__main__":
    main()
