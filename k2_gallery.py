import asyncio
import io
import json
import os
import re
import subprocess
import sys
import threading
import time
import uuid
from datetime import datetime
from pathlib import Path

from PIL import Image

import folder_paths
from aiohttp import web
from server import PromptServer

ROOT = Path(folder_paths.get_user_directory()).resolve() / "luori_krea2"
THUMBS = ROOT / "thumbs"
UPLOADS = ROOT / "uploads"
INDEX = ROOT / "gallery.json"
LIMIT = 1000
WARN_AT = 950
THUMB_MAX = 480
MAX_UPLOAD = 20 * 1024 * 1024
LOCK = threading.Lock()
_save_lock = threading.Lock()


def _ensure():
    ROOT.mkdir(parents=True, exist_ok=True)
    THUMBS.mkdir(parents=True, exist_ok=True)
    UPLOADS.mkdir(parents=True, exist_ok=True)


def _empty():
    return {"version": 1, "items": []}


def _read():
    _ensure()
    if not INDEX.is_file():
        return _empty()
    try:
        data = json.loads(INDEX.read_text(encoding="utf-8"))
    except Exception:
        return _empty()
    if not isinstance(data, dict) or not isinstance(data.get("items"), list):
        return _empty()
    return data


def _write(data):
    _ensure()
    temp = INDEX.with_name("gallery.tmp.json")
    with open(temp, "w", encoding="utf-8", newline="\n") as handle:
        handle.write(json.dumps(data, ensure_ascii=False, indent=1))
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temp, INDEX)


def _now():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _new_id():
    return "g-" + time.strftime("%Y%m%d%H%M%S") + "-" + uuid.uuid4().hex[:6]


def _thumb(source, target):
    with Image.open(source) as image:
        image = image.convert("RGB")
        image.thumbnail((THUMB_MAX, THUMB_MAX))
        image.save(target, format="WEBP", quality=82, method=6)


def _same(path, root):
    try:
        return Path(path).resolve().is_relative_to(Path(root).resolve())
    except Exception:
        return False


def _image_base(kind):
    kind = str(kind or "output").lower()
    if kind == "temp":
        return Path(folder_paths.get_temp_directory()).resolve()
    if kind == "input":
        return Path(folder_paths.get_input_directory()).resolve()
    return Path(folder_paths.get_output_directory()).resolve()


def _open_output_dir():
    target = Path(folder_paths.get_output_directory()).resolve()
    target.mkdir(parents=True, exist_ok=True)
    if os.name == "nt":
        os.startfile(str(target))
    else:
        subprocess.Popen(["open" if sys.platform == "darwin" else "xdg-open", str(target)])
    return target


def _output_path(filename, subfolder="", kind="output"):
    base = _image_base(kind)
    target = (base / str(subfolder or "") / str(filename or "")).resolve()
    if not target.is_relative_to(base):
        return None
    return target if target.is_file() else None


def _first_image(prompt_id):
    try:
        history = PromptServer.instance.prompt_queue.get_history(prompt_id=prompt_id)
    except Exception:
        return None
    entry = (history or {}).get(prompt_id) or {}
    status = entry.get("status") or {}
    if str(status.get("status_str") or "") == "error":
        return None
    outputs = entry.get("outputs") or {}
    fallback = None
    for node_id in outputs:
        node_out = outputs.get(node_id) or {}
        images = node_out.get("images")
        if not isinstance(images, list):
            continue
        for first in images:
            if not isinstance(first, dict) or not first.get("filename"):
                continue
            if str(first.get("type") or "output").lower() == "output":
                return first
            if fallback is None:
                fallback = first
    return fallback


def _locate(row):
    image = row.get("image") or {}
    if row.get("stored"):
        target = (UPLOADS / row.get("stored")).resolve()
        return target if target.is_relative_to(UPLOADS) and target.is_file() else None
    if not image.get("filename"):
        return None
    return _output_path(image.get("filename"), image.get("subfolder"), image.get("type"))


def _public(row):
    return {
        "id": row.get("id"),
        "prompt": row.get("prompt", ""),
        "seed": row.get("seed", ""),
        "source": row.get("source", ""),
        "rarity": row.get("rarity", ""),
        "star": bool(row.get("star")),
        "created": row.get("created", ""),
        "has_image": bool(row.get("thumb") or row.get("stored") or row.get("image")),
        "thumb_url": "/luori/k2/gallery/thumb/" + row.get("id", "") if row.get("thumb") else "",
        "params": row.get("params") or {},
        "stages": row.get("stages") or [],
        "file": str((row.get("image") or {}).get("filename") or row.get("stored") or ""),
    }


def _dir_bytes(path):
    total = 0
    try:
        for entry in Path(path).iterdir():
            if entry.is_file():
                try:
                    total += entry.stat().st_size
                except OSError:
                    pass
    except OSError:
        pass
    return total


def list_payload():
    data = _read()
    items = data.get("items", [])
    counts = {}
    for row in items:
        key = str(row.get("prompt") or "").strip()
        counts[key] = counts.get(key, 0) + 1
    public_items = []
    for row in items:
        item = _public(row)
        item["dup"] = counts.get(str(row.get("prompt") or "").strip(), 1)
        public_items.append(item)
    return {
        "items": public_items,
        "total": len(items),
        "limit": LIMIT,
        "warn": WARN_AT,
        "bytes": _dir_bytes(THUMBS) + _dir_bytes(UPLOADS),
    }


_MISSING = object()
SKIP_NO_IMAGE = "no_image"
SKIP_DUPLICATE = "duplicate"
SKIP_UNUSED = "unused"


def _on_image_chain(prompt_id, node_id):
    if not prompt_id or node_id is None or str(node_id) == "":
        return True
    try:
        history = PromptServer.instance.prompt_queue.get_history(prompt_id=prompt_id)
    except Exception:
        return True
    entry = (history or {}).get(prompt_id) or {}
    item = entry.get("prompt")
    graph = item[2] if isinstance(item, (list, tuple)) and len(item) > 2 else None
    if not isinstance(graph, dict):
        return True
    roots = []
    for nid, out in (entry.get("outputs") or {}).items():
        if not isinstance(out, dict):
            continue
        for key in ("images", "gifs", "videos"):
            val = out.get(key)
            if isinstance(val, list) and val:
                roots.append(str(nid))
                break
    if not roots:
        return True
    target = str(node_id)
    seen = set()
    stack = list(roots)
    while stack:
        nid = stack.pop()
        if nid == target:
            return True
        if nid in seen:
            continue
        seen.add(nid)
        spec = graph.get(nid)
        if not isinstance(spec, dict):
            continue
        inputs = spec.get("inputs")
        if not isinstance(inputs, dict):
            continue
        for val in inputs.values():
            if isinstance(val, (list, tuple)) and len(val) == 2:
                stack.append(str(val[0]))
    return False


def _prompt_graph(prompt_id):
    if not prompt_id:
        return None, None
    try:
        history = PromptServer.instance.prompt_queue.get_history(prompt_id=prompt_id)
    except Exception:
        return None, None
    entry = (history or {}).get(prompt_id) or {}
    item = entry.get("prompt")
    graph = item[2] if isinstance(item, (list, tuple)) and len(item) > 2 else None
    if not isinstance(graph, dict):
        return None, None
    return graph, entry


def _chain_nodes(graph, entry):
    roots = []
    for nid, out in (entry.get("outputs") or {}).items():
        if not isinstance(out, dict):
            continue
        for key in ("images", "gifs", "videos"):
            val = out.get(key)
            if isinstance(val, list) and val:
                roots.append(str(nid))
                break
    if not roots:
        return None
    seen = set()
    stack = list(roots)
    while stack:
        nid = stack.pop()
        if nid in seen:
            continue
        seen.add(nid)
        spec = graph.get(nid)
        inputs = spec.get("inputs") if isinstance(spec, dict) else None
        if isinstance(inputs, dict):
            for val in inputs.values():
                if isinstance(val, (list, tuple)) and len(val) == 2:
                    stack.append(str(val[0]))
    return seen


def _resolve_value(graph, val, hops=0):
    if isinstance(val, (list, tuple)) and val:
        if hops >= 5:
            return None
        up = graph.get(str(val[0]))
        ins = up.get("inputs") if isinstance(up, dict) else None
        if isinstance(ins, dict):
            for key in ("seed", "noise_seed", "sampler_name", "scheduler", "value", "int", "number", "steps", "cfg"):
                if key in ins:
                    return _resolve_value(graph, ins[key], hops + 1)
        return None
    if isinstance(val, (dict, list, tuple)):
        return None
    return val


def _sampler_depth(graph, nid, sset, seen):
    if nid in seen:
        return 0
    seen = set(seen)
    seen.add(nid)
    spec = graph.get(nid)
    ins = spec.get("inputs") if isinstance(spec, dict) else None
    best = 0
    if isinstance(ins, dict):
        for val in ins.values():
            if isinstance(val, (list, tuple)) and val:
                up = str(val[0])
                if up in graph:
                    d = _sampler_depth(graph, up, sset, seen)
                    if up in sset:
                        d += 1
                    if d > best:
                        best = d
    return best


def _node_key(nid):
    try:
        return (0, int(nid))
    except Exception:
        return (1, str(nid))


def _build_stages(graph, ids, chain):
    if chain is not None:
        ids = [n for n in ids if n in chain]
    if not ids:
        return []
    sset = set(ids)
    depth = {n: _sampler_depth(graph, n, sset, set()) for n in ids}
    ids.sort(key=lambda n: (depth[n], _node_key(n)))
    labels = ["一采", "二采", "三采", "四采", "五采", "六采", "七采", "八采", "九采", "十采"]
    fields = [("seed", ("seed", "noise_seed")), ("steps", ("steps",)), ("cfg", ("cfg",)),
              ("sampler", ("sampler_name", "sampler")), ("scheduler", ("scheduler",)),
              ("denoise", ("denoise",)), ("start", ("start_at_step",)), ("end", ("end_at_step",))]
    out = []
    for i, nid in enumerate(ids):
        spec = graph.get(nid)
        ins = spec.get("inputs") if isinstance(spec, dict) else None
        if not isinstance(ins, dict):
            continue
        st = {"label": labels[i] if i < len(labels) else str(i + 1) + "采",
              "node": "#" + str(nid), "kind": str(spec.get("class_type") or "")}
        for key, sources in fields:
            for src in sources:
                if src not in ins:
                    continue
                val = _resolve_value(graph, ins[src])
                if val is not None and val != "" and not isinstance(val, (list, tuple, dict)):
                    st[key] = val
                    break
        out.append(st)
    return out


def _extract_from_graph(graph, entry):
    out = {}
    fields = {"steps": "steps", "cfg": "cfg", "sampler_name": "sampler",
              "scheduler": "scheduler", "denoise": "denoise"}
    loras = []
    sampler_ids = []
    for nid, spec in graph.items():
        if not isinstance(spec, dict):
            continue
        ct = str(spec.get("class_type") or "")
        ins = spec.get("inputs")
        if not isinstance(ins, dict):
            continue
        low = ct.lower()
        if "sampler" in low and "select" not in low:
            sampler_ids.append(str(nid))
        if "sampler" in low or "scheduler" in low:
            for key, field in fields.items():
                val = ins.get(key)
                if field not in out and not isinstance(val, (list, tuple, dict)) and val not in (None, ""):
                    out[field] = val
        if any(tag in ct for tag in ("CheckpointLoader", "UNETLoader", "UnetLoader", "ModelLoader")):
            for key in ("ckpt_name", "unet_name", "model_name"):
                val = ins.get(key)
                if isinstance(val, str) and val and "model" not in out:
                    out["model"] = val
        if ct.startswith("Empty") and "Latent" in ct:
            width = ins.get("width")
            height = ins.get("height")
            if isinstance(width, int) and isinstance(height, int) and "size" not in out:
                out["size"] = str(width) + "x" + str(height)
        if "LoraLoader" in ct:
            val = ins.get("lora_name")
            if isinstance(val, str) and val and val not in loras and len(loras) < 6:
                loras.append(val)
    if loras:
        out["loras"] = ", ".join(loras)
    chain = _chain_nodes(graph, entry)
    return {"params": out, "stages": _build_stages(graph, sampler_ids, chain)}


def _extract_all(prompt_id):
    graph, entry = _prompt_graph(prompt_id)
    if graph is None:
        return {"params": {}, "stages": []}
    return _extract_from_graph(graph, entry)


def _extract_params(prompt_id):
    return _extract_all(prompt_id)["params"]


def _extract_stages(prompt_id):
    return _extract_all(prompt_id)["stages"]


def _as_text(val):
    return val.strip() if isinstance(val, str) else ""


def _outputs_text(entry, chain):
    found = []
    outputs = entry.get("outputs") or {}
    for nid in sorted(outputs, key=_node_key):
        if chain is not None and str(nid) not in chain:
            continue
        spec = outputs.get(nid)
        if not isinstance(spec, dict):
            continue
        for key in ("text", "string"):
            val = spec.get(key)
            rows = val if isinstance(val, (list, tuple)) else [val]
            for row in rows:
                s = _as_text(row)
                if s and s not in found and not s.startswith("（未开启"):
                    found.append(s)
    return found


def _upstream(graph, seeds):
    seen = set()
    stack = list(seeds)
    while stack:
        nid = stack.pop()
        if nid in seen:
            continue
        seen.add(nid)
        spec = graph.get(nid)
        ins = spec.get("inputs") if isinstance(spec, dict) else None
        if isinstance(ins, dict):
            for val in ins.values():
                if isinstance(val, (list, tuple)) and len(val) == 2:
                    stack.append(str(val[0]))
    return seen


def _graph_texts(graph, chain):
    pos_seeds = []
    neg_seeds = []
    for spec in graph.values():
        ins = spec.get("inputs") if isinstance(spec, dict) else None
        if not isinstance(ins, dict):
            continue
        for key, seeds in (("positive", pos_seeds), ("negative", neg_seeds)):
            val = ins.get(key)
            if isinstance(val, (list, tuple)) and len(val) == 2:
                seeds.append(str(val[0]))
    neg = _upstream(graph, neg_seeds) - _upstream(graph, pos_seeds)
    found = []
    for nid in sorted(graph, key=_node_key):
        if chain is not None and str(nid) not in chain:
            continue
        if str(nid) in neg:
            continue
        spec = graph.get(nid)
        ct = str(spec.get("class_type") or "") if isinstance(spec, dict) else ""
        if "TextEncode" not in ct and ct not in ("PrimitiveNode", "PrimitiveString", "Text"):
            continue
        ins = spec.get("inputs")
        if not isinstance(ins, dict):
            continue
        for key in ("text", "value", "string"):
            s = _as_text(ins.get(key))
            if s and s not in found:
                found.append(s)
                break
    return found


_TEXT_WIDGETS = ("prompt", "text", "string", "value", "input_text", "text1", "text2", "text_a", "text_b")
_TEXT_LINKS = ("conditioning", "positive")


def _node_text(graph, nid, seen=None):
    """A node's own text widgets, following wired text/conditioning inputs upstream."""
    key = str(nid)
    seen = set() if seen is None else seen
    if key in seen or len(seen) > 32:
        return ""
    seen.add(key)
    spec = graph.get(key)
    ins = spec.get("inputs") if isinstance(spec, dict) else None
    if not isinstance(ins, dict):
        return ""
    parts = []
    for name in _TEXT_WIDGETS + _TEXT_LINKS:
        if name not in ins:
            continue
        val = ins.get(name)
        if isinstance(val, str):
            s = val.strip()
            if s and not s.startswith("（未开启"):
                parts.append(s)
        elif isinstance(val, (list, tuple)) and len(val) == 2:
            s = _node_text(graph, val[0], seen)
            if s:
                parts.append(s)
    return "\n".join(parts)


def _positive_texts(graph, limit=6):
    """The text that actually reached a sampler's positive conditioning."""
    found = []
    for nid in sorted(graph, key=_node_key):
        spec = graph.get(nid)
        ins = spec.get("inputs") if isinstance(spec, dict) else None
        if not isinstance(ins, dict):
            continue
        val = ins.get("positive")
        if not (isinstance(val, (list, tuple)) and len(val) == 2):
            continue
        s = _node_text(graph, val[0])
        if s and s not in found:
            found.append(s)
        if len(found) >= limit:
            break
    return found


def auto_prompt(prompt_id):
    graph, entry = _prompt_graph(prompt_id)
    if graph is None:
        return ""
    chain = _chain_nodes(graph, entry)
    rows = []
    for s in _positive_texts(graph):
        if s not in rows:
            rows.append(s)
    for s in _outputs_text(entry, chain):
        if not any(s in r for r in rows):
            rows.append(s)
    for s in _graph_texts(graph, chain):
        if not any(s in r for r in rows):
            rows.append(s)
    return "\n".join(rows[:6])[:4000]


def add_item(prompt, seed="", source="", rarity="", prompt_id="", require_image=False, image=_MISSING, node_id=""):
    pid = str(prompt_id or "")
    text = str(prompt or "").strip()
    if not text and pid:
        text = auto_prompt(pid)
    if not text:
        raise ValueError("empty_prompt")
    with _save_lock:
        data = _read()
        items = data.get("items", [])
        if len(items) >= LIMIT:
            raise OverflowError("full")
        if pid:
            for old in reversed(items[-40:]):
                if str(old.get("prompt_id") or "") == pid and old.get("prompt") == text:
                    return SKIP_DUPLICATE
        if not _on_image_chain(pid, node_id):
            return SKIP_UNUSED
        if image is _MISSING:
            image = _first_image(pid) if pid else None
        if require_image and not image:
            return SKIP_NO_IMAGE
        row = {
            "id": _new_id(),
            "prompt": text,
            "prompt_id": pid,
            "seed": str(seed or ""),
            "source": str(source or ""),
            "rarity": str(rarity or ""),
            "created": _now(),
            "star": False,
            "params": (_ext := _extract_all(pid))["params"],
            "stages": _ext["stages"],
            "image": image or {},
            "thumb": "",
            "stored": "",
        }
        if image:
            src = _output_path(image.get("filename"), image.get("subfolder"), image.get("type"))
            if src:
                name = row["id"] + ".webp"
                try:
                    _thumb(src, THUMBS / name)
                    row["thumb"] = name
                except Exception:
                    row["thumb"] = ""
        items.append(row)
        data["items"] = items
        _write(data)
        return _public(row)


def _image_graph(data_bytes):
    """ComfyUI 写进图片里的 API 格式 prompt 图；图里没元数据就返回 None。"""
    try:
        with Image.open(io.BytesIO(data_bytes)) as image:
            info = {}
            try:
                info.update(getattr(image, "text", None) or {})
            except Exception:
                pass
            for key, val in (image.info or {}).items():
                if isinstance(val, str):
                    info.setdefault(key, val)
    except Exception:
        return None
    for key in ("prompt", "Prompt", "PROMPT"):
        raw = info.get(key)
        if not isinstance(raw, str) or not raw.strip():
            continue
        try:
            data = json.loads(raw)
        except Exception:
            continue
        if isinstance(data, dict) and data:
            return data
    return None


def _replay_picker(graph):
    """从图里的数字种子把抽卡器抽到的词复现出来。

    抽卡类的提示词是**运行时输出**，不会写进 PNG 的 prompt 图（图里只有 seed 和开关）。
    既然取词是 random.Random(seed) 决定的，用同样的输入重跑一遍就能拿回同一段文字。
    """
    spec = None
    for nid in sorted(graph, key=_node_key):
        item = graph.get(nid)
        if isinstance(item, dict) and str(item.get("class_type") or "") == "Krea2PromptPicker":
            spec = item
            break
    if spec is None:
        return ""
    ins = spec.get("inputs")
    if not isinstance(ins, dict):
        return ""
    kwargs = {}
    for key, val in ins.items():
        if isinstance(val, (list, tuple, dict)):
            continue          # 连线是运行时值，复现不了
        kwargs[key] = val
    try:
        from .nodes_krea2 import Krea2PromptPicker
        out = Krea2PromptPicker().pick(**kwargs)
    except Exception:
        return ""
    if isinstance(out, dict):
        result = out.get("result")
        if isinstance(result, (list, tuple)) and result:
            return str(result[0] or "").strip()
    return ""


def meta_from_image(data_bytes):
    """手动导入的图片：读它自己带的生成参数，返回 {prompt, seed, params, stages}。

    和自动存档走同一套提取逻辑，区别只是图从哪来：
    自动存档从 ComfyUI 的运行历史拿 prompt 图，这里从图片自带的 PNG 元数据拿。
    """
    graph = _image_graph(data_bytes)
    if not graph:
        return {}
    entry = {"prompt": [0, "", graph, {}, []], "outputs": {}}
    text = ""
    try:
        rows = _positive_texts(graph)
        text = rows[0] if rows else ""
        if not text:
            rows = _graph_texts(graph, None)
            text = rows[0] if rows else ""
    except Exception:
        text = ""
    if not text:
        # 落日抽卡器抽到的词是运行时输出，图里没存；按种子复现同一段
        text = _replay_picker(graph)
    try:
        extracted = _extract_from_graph(graph, entry)
    except Exception:
        extracted = {"params": {}, "stages": []}
    stages = extracted.get("stages") or []
    seed = ""
    for st in stages:
        val = st.get("seed") if isinstance(st, dict) else None
        if val not in (None, ""):
            seed = str(val)
            break
    return {
        "prompt": text,
        "seed": seed,
        "params": extracted.get("params") or {},
        "stages": stages,
    }


def add_upload(data_bytes, prompt, filename="", source="手动"):
    if len(data_bytes) > MAX_UPLOAD:
        raise OverflowError("too_large")
    text = str(prompt or "").strip()
    meta = {}
    try:
        meta = meta_from_image(data_bytes) or {}
    except Exception:
        meta = {}
    if not text:
        text = str(meta.get("prompt") or "").strip()
    if not text and not (meta.get("params") or meta.get("stages")):
        # 图里既没文字也没参数：这才真是「没有元数据」
        raise ValueError("empty_prompt")
    with _save_lock:
        data = _read()
        items = data.get("items", [])
        if len(items) >= LIMIT:
            raise OverflowError("full")
        row = {
            "id": _new_id(),
            "prompt": text,
            "seed": str(meta.get("seed") or ""),
            "source": str(source or "手动"),
            "rarity": "",
            "created": _now(),
            "star": False,
            "params": meta.get("params") or {},
            "stages": meta.get("stages") or [],
            "image": {"filename": str(filename or "")},
            "thumb": "",
            "stored": "",
        }
        _ensure()
        suffix = Path(str(filename or "")).suffix.lower()
        if suffix not in (".png", ".jpg", ".jpeg", ".webp", ".bmp"):
            suffix = ".png"
        stored = row["id"] + suffix
        target = UPLOADS / stored
        with open(target, "wb") as handle:
            handle.write(data_bytes)
        try:
            with Image.open(target) as probe:
                probe.verify()
            row["stored"] = stored
            _thumb(target, THUMBS / (row["id"] + ".webp"))
            row["thumb"] = row["id"] + ".webp"
        except Exception:
            try:
                target.unlink()
            except OSError:
                pass
            raise ValueError("bad_image")
        items.append(row)
        data["items"] = items
        _write(data)
        return _public(row)


def toggle_star(item_id, star):
    with _save_lock:
        data = _read()
        for row in data.get("items", []):
            if row.get("id") == item_id:
                row["star"] = bool(star)
                _write(data)
                return _public(row)
    raise KeyError(item_id)


def remove_item(item_id, purge=False):
    with _save_lock:
        data = _read()
        items = data.get("items", [])
        keep = []
        found = None
        for row in items:
            if row.get("id") == item_id and found is None:
                found = row
                continue
            keep.append(row)
        if found is None:
            raise KeyError(item_id)
        purged = False
        if purge:
            target = _locate(found)
            if target and _same(target, folder_paths.get_output_directory()):
                try:
                    target.unlink()
                    purged = True
                except OSError:
                    purged = False
        thumb = found.get("thumb")
        if thumb:
            try:
                (THUMBS / thumb).unlink()
            except OSError:
                pass
        stored = found.get("stored")
        if stored:
            try:
                (UPLOADS / stored).unlink()
            except OSError:
                pass
        data["items"] = keep
        _write(data)
        return {"removed": item_id, "purged": purged}


def export_text(only_star=False):
    data = _read()
    lines = []
    for row in data.get("items", []):
        if only_star and not row.get("star"):
            continue
        lines.append(str(row.get("prompt", "")).replace("\n", " ").strip())
    return "\n".join(line for line in lines if line)


routes = PromptServer.instance.routes


@routes.get("/luori/k2/gallery")
async def gallery_list(request):
    try:
        return web.json_response(list_payload(), headers={"Cache-Control": "no-store"})
    except Exception as exc:
        return web.json_response({"error": str(exc)[:120]}, status=500)


@routes.post("/luori/k2/gallery")
async def gallery_add(request):
    try:
        body = await request.json()
    except Exception:
        return web.json_response({"error": "bad_request"}, status=400)
    if not isinstance(body, dict):
        return web.json_response({"error": "bad_request"}, status=400)
    pid = str(body.get("prompt_id") or "")
    strict = bool(body.get("require_image"))
    text = str(body.get("prompt") or "").strip()
    want_auto = not text and bool(pid)
    image = _first_image(pid) if pid else None
    if want_auto:
        text = auto_prompt(pid)
    for _ in range(12):
        if (not strict or image is not None) and not (want_auto and not text):
            break
        if not pid:
            break
        await asyncio.sleep(0.08)
        if image is None:
            image = _first_image(pid)
        if want_auto and not text:
            text = auto_prompt(pid)
    try:
        row = add_item(
            text,
            body.get("seed", ""),
            body.get("source", ""),
            body.get("rarity", ""),
            pid,
            require_image=strict,
            image=image,
            node_id=body.get("node_id", ""),
        )
        if isinstance(row, str):
            return web.json_response({"skipped": row}, status=200)
        return web.json_response({"item": row, "total": len(_read().get("items", []))}, status=201)
    except OverflowError:
        return web.json_response({"error": "full", "limit": LIMIT}, status=409)
    except ValueError:
        return web.json_response({"error": "empty_prompt"}, status=400)


@routes.post("/luori/k2/gallery/manual")
async def gallery_manual(request):
    try:
        multipart = await request.multipart()
        payload = None
        text = ""
        name = ""
        async for part in multipart:
            if part.name == "image" and part.filename is not None:
                chunks = []
                size = 0
                while True:
                    chunk = await part.read_chunk()
                    if not chunk:
                        break
                    size += len(chunk)
                    if size > MAX_UPLOAD:
                        return web.json_response({"error": "too_large"}, status=413)
                    chunks.append(chunk)
                payload = b"".join(chunks)
                name = part.filename
            elif part.name == "prompt":
                text = (await part.read()).decode("utf-8", "replace")
        if payload is None:
            return web.json_response({"error": "image_required"}, status=400)
        row = add_upload(payload, text, name)
        return web.json_response({"item": row, "total": len(_read().get("items", []))}, status=201)
    except OverflowError as exc:
        if str(exc) == "full":
            return web.json_response({"error": "full", "limit": LIMIT}, status=409)
        return web.json_response({"error": "too_large"}, status=413)
    except ValueError as exc:
        return web.json_response({"error": str(exc)}, status=400)
    except Exception as exc:
        return web.json_response({"error": str(exc)[:120]}, status=500)


@routes.post("/luori/k2/gallery/star")
async def gallery_star(request):
    try:
        body = await request.json()
    except Exception:
        return web.json_response({"error": "bad_request"}, status=400)
    try:
        row = toggle_star(str(body.get("id", "")), bool(body.get("star")))
        return web.json_response({"item": row})
    except KeyError:
        return web.json_response({"error": "not_found"}, status=404)


@routes.delete("/luori/k2/gallery/{item_id}")
async def gallery_delete(request):
    item_id = request.match_info.get("item_id", "")
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,80}", item_id or ""):
        return web.json_response({"error": "bad_id"}, status=400)
    purge = request.query.get("mode", "keep") == "purge"
    try:
        return web.json_response(remove_item(item_id, purge))
    except KeyError:
        return web.json_response({"error": "not_found"}, status=404)


@routes.get("/luori/k2/gallery/thumb/{item_id}")
async def gallery_thumb(request):
    item_id = request.match_info.get("item_id", "")
    for row in _read().get("items", []):
        if row.get("id") == item_id and row.get("thumb"):
            target = (THUMBS / row["thumb"]).resolve()
            if target.is_relative_to(THUMBS) and target.is_file():
                return web.FileResponse(target, headers={"Cache-Control": "private, max-age=86400"})
    raise web.HTTPNotFound()


@routes.get("/luori/k2/gallery/image/{item_id}")
async def gallery_image(request):
    item_id = request.match_info.get("item_id", "")
    for row in _read().get("items", []):
        if row.get("id") == item_id:
            target = _locate(row)
            if target:
                return web.FileResponse(target, headers={"Cache-Control": "private, max-age=60"})
    raise web.HTTPNotFound()


@routes.get("/luori/k2/gallery/export")
async def gallery_export(request):
    only_star = request.query.get("star", "") == "1"
    body = export_text(only_star)
    stamp = time.strftime("%Y%m%d_%H%M%S")
    return web.Response(
        text=body,
        content_type="text/plain",
        charset="utf-8",
        headers={"Content-Disposition": 'attachment; filename="luori_prompts_%s.txt"' % stamp},
    )


@routes.post("/luori/k2/gallery/open_output")
async def gallery_open_output(request):
    try:
        target = _open_output_dir()
        return web.json_response({"ok": True, "path": str(target)})
    except Exception as exc:
        return web.json_response({"ok": False, "error": str(exc)[:120]}, status=500)


# ---------------------------------------------------------------------------
# 目录浏览：直接读 ComfyUI 的 output / input 目录
# 子目录当分类（全局，跨所有出图），点一张图就存进词图库，元数据照样自动读
# ---------------------------------------------------------------------------

_BROWSE_EXT = {".png", ".jpg", ".jpeg", ".webp", ".bmp"}
_BROWSE_LIMIT = 400


def _browse_root(kind):
    if str(kind or "").strip().lower() == "input":
        return Path(folder_paths.get_input_directory()).resolve()
    return Path(folder_paths.get_output_directory()).resolve()


def _browse_dir(root, sub=""):
    try:
        target = (root / str(sub or "")).resolve()
    except (OSError, ValueError):
        return None
    if not target.is_relative_to(root):
        return None
    return target if target.is_dir() else None


def _rel_path(root, path):
    if path == root:
        return ""
    try:
        return str(path.relative_to(root)).replace("\\", "/")
    except ValueError:
        return ""


def browse_payload(kind="output", sub="", limit=_BROWSE_LIMIT):
    root = _browse_root(kind)
    target = _browse_dir(root, sub)
    if target is None:
        raise ValueError("bad_path")
    dirs = []
    files = []
    try:
        children = list(target.iterdir())
    except OSError:
        raise ValueError("read_failed")
    for entry in children:
        try:
            if entry.is_dir():
                count = 0
                try:
                    for child in entry.iterdir():
                        if child.suffix.lower() in _BROWSE_EXT:
                            count += 1
                except OSError:
                    count = 0
                dirs.append({"name": entry.name, "path": _rel_path(root, entry), "images": count})
            elif entry.suffix.lower() in _BROWSE_EXT:
                stat = entry.stat()
                files.append({
                    "filename": entry.name,
                    "subfolder": _rel_path(root, entry.parent),
                    "size": stat.st_size,
                    "mtime": int(stat.st_mtime),
                })
        except OSError:
            continue
    dirs.sort(key=lambda d: d["name"].lower())
    files.sort(key=lambda f: f["mtime"], reverse=True)
    at_root = target == root
    return {
        "kind": "input" if str(kind or "").strip().lower() == "input" else "output",
        "path": _rel_path(root, target),
        "parent": None if at_root else _rel_path(root, target.parent),
        "at_root": at_root,
        "dirs": dirs,
        "files": files[:limit],
        "total": len(files),
        "limit": limit,
    }


@routes.get("/luori/k2/browse")
async def browse_list(request):
    kind = request.query.get("kind", "output")
    sub = request.query.get("path", "")
    try:
        return web.json_response(browse_payload(kind, sub), headers={"Cache-Control": "no-store"})
    except ValueError as exc:
        return web.json_response({"error": str(exc)[:120]}, status=400)
    except Exception as exc:
        return web.json_response({"error": str(exc)[:120]}, status=500)


@routes.post("/luori/k2/browse/save")
async def browse_save(request):
    try:
        body = await request.json()
    except Exception:
        return web.json_response({"error": "bad_request"}, status=400)
    if not isinstance(body, dict):
        return web.json_response({"error": "bad_request"}, status=400)
    kind = str(body.get("kind") or "output")
    sub = str(body.get("subfolder") or "")
    name = str(body.get("filename") or "")
    if not name or name.startswith(".") or "/" in name or "\\" in name:
        return web.json_response({"error": "bad_name"}, status=400)
    root = _browse_root(kind)
    target = _browse_dir(root, sub)
    if target is None:
        return web.json_response({"error": "bad_path"}, status=400)
    source = (target / name).resolve()
    if not source.is_relative_to(target) or not source.is_file():
        return web.json_response({"error": "not_found"}, status=404)
    try:
        if source.stat().st_size > MAX_UPLOAD:
            return web.json_response({"error": "too_large"}, status=413)
        data = source.read_bytes()
    except OSError:
        return web.json_response({"error": "read_failed"}, status=500)
    try:
        row = add_upload(data, body.get("prompt", ""), name, "目录存档")
        return web.json_response({"item": row, "total": len(_read().get("items", []))}, status=201)
    except OverflowError:
        return web.json_response({"error": "full", "limit": LIMIT}, status=409)
    except ValueError as exc:
        return web.json_response({"error": str(exc)}, status=400)
