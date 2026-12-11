"""Inspect Spine JSON/Atlas and cross-check against Cocos Studio CSD/CSI files.

Pure Python standard library (no Pillow required). Supports both legacy dict skins
(Spine <= 3.7) and list skins (Spine 3.8+).
"""
import argparse
import json
import math
import struct
import xml.etree.ElementTree as ET
from pathlib import Path

VISUAL_ATTACHMENT_TYPES = {"region", "mesh", "linkedmesh"}
FILE_DATA_TAGS = (
    "FileData",
    "NormalFileData",
    "PressedFileData",
    "DisabledFileData",
    "ImageFileData",
    "TextureFileData",
)


def read_png_size(path: Path):
    with path.open("rb") as fh:
        header = fh.read(24)
    if len(header) < 24 or header[:8] != b"\x89PNG\r\n\x1a\n":
        raise ValueError(f"不是有效的 PNG 文件: {path}")
    return struct.unpack(">II", header[16:24])


def parse_atlas(atlas_path: Path):
    """Parse Spine .atlas into pages and region names without external deps."""
    lines = atlas_path.read_text(encoding="utf-8", errors="replace").splitlines()
    pages = []
    regions = {}
    current_page = None
    current_region = None
    expect_page = True

    for raw in lines:
        line = raw.rstrip("\r\n")
        if not line.strip():
            expect_page = True
            current_region = None
            continue
        if expect_page:
            current_page = {
                "file": line.strip(),
                "declared_size": None,
                "actual_size": None,
                "exists": False,
                "size_match": None,
            }
            img_path = atlas_path.parent / current_page["file"]
            if img_path.exists():
                current_page["exists"] = True
                try:
                    current_page["actual_size"] = list(read_png_size(img_path))
                except ValueError:
                    current_page["actual_size"] = None
            pages.append(current_page)
            expect_page = False
            current_region = None
            continue

        if ":" in line and (line.startswith(" ") or line.startswith("\t") or current_region is None):
            key, val = [part.strip() for part in line.split(":", 1)]
            if current_region is None and current_page is not None:
                if key == "size":
                    parts = [int(x.strip()) for x in val.split(",")[:2]]
                    current_page["declared_size"] = parts
                    if current_page["actual_size"] is not None:
                        current_page["size_match"] = current_page["actual_size"] == parts
            elif current_region is not None:
                regions[current_region][key] = val
        else:
            current_region = line.strip()
            regions[current_region] = {"page": current_page["file"] if current_page else None}

    return {"atlas": str(atlas_path), "pages": pages, "regions": regions}


def normalize_skins(data):
    """Return {skin_name: {slot_name: {att_name: att_dict}}} for both Spine 3.7 and 3.8+."""
    raw = data.get("skins", {})
    if isinstance(raw, list):
        result = {}
        for item in raw:
            if isinstance(item, dict) and "name" in item:
                result[item["name"]] = item.get("attachments", {}) or {}
        return result
    if isinstance(raw, dict):
        return {k: (v or {}) for k, v in raw.items()}
    return {}


def compute_bone_world(bones):
    """Compute setup-pose world transform (x, y, rotation, scaleX, scaleY) per bone."""
    world = {}
    for bone in bones or []:
        name = bone["name"]
        lx = float(bone.get("x", 0))
        ly = float(bone.get("y", 0))
        lrot = float(bone.get("rotation", 0))
        lsx = float(bone.get("scaleX", 1))
        lsy = float(bone.get("scaleY", 1))
        parent_name = bone.get("parent")
        if parent_name and parent_name in world:
            p = world[parent_name]
            rad = math.radians(p["rotation"])
            cos_r, sin_r = math.cos(rad), math.sin(rad)
            px = lx * p["scaleX"]
            py = ly * p["scaleY"]
            wx = p["x"] + px * cos_r - py * sin_r
            wy = p["y"] + px * sin_r + py * cos_r
            world[name] = {
                "x": round(wx, 2),
                "y": round(wy, 2),
                "rotation": round(p["rotation"] + lrot, 2),
                "scaleX": round(p["scaleX"] * lsx, 4),
                "scaleY": round(p["scaleY"] * lsy, 4),
            }
        else:
            world[name] = {
                "x": round(lx, 2),
                "y": round(ly, 2),
                "rotation": round(lrot, 2),
                "scaleX": round(lsx, 4),
                "scaleY": round(lsy, 4),
            }
    return world


def attachment_region_name(att_name, att_data):
    """Region lookup in Spine uses attachment 'path' first, falling back to attachment key."""
    if isinstance(att_data, dict):
        return att_data.get("path") or att_data.get("name") or att_name
    return att_name


def animation_duration(anim_data):
    max_t = 0.0
    if not isinstance(anim_data, dict):
        return 0.0
    for ev in anim_data.get("events", []) or []:
        max_t = max(max_t, float(ev.get("time", 0)))
    for item in anim_data.get("drawOrder", []) or []:
        max_t = max(max_t, float(item.get("time", 0)))
    for group in ("bones", "slots", "ik", "transform", "path"):
        for tracks in (anim_data.get(group) or {}).values():
            if not isinstance(tracks, dict):
                continue
            for frames in tracks.values():
                if isinstance(frames, list) and frames:
                    max_t = max(max_t, float(frames[-1].get("time", 0)))
    for skin_deforms in (anim_data.get("deform") or {}).values():
        if not isinstance(skin_deforms, dict):
            continue
        for slot_deforms in skin_deforms.values():
            if not isinstance(slot_deforms, dict):
                continue
            for frames in slot_deforms.values():
                if isinstance(frames, list) and frames:
                    max_t = max(max_t, float(frames[-1].get("time", 0)))
    return round(max_t, 4)


def inspect_summary(spine_json: Path, atlas_path: Path | None = None):
    data = json.loads(spine_json.read_text(encoding="utf-8"))
    skeleton = data.get("skeleton", {})
    bones = data.get("bones", []) or []
    slots = data.get("slots", []) or []
    skins = normalize_skins(data)
    animations = data.get("animations", {}) or {}
    bone_world = compute_bone_world(bones)

    skin_summary = {}
    referenced_regions = set()
    slot_attachments = {}
    for skin_name, skin_slots in skins.items():
        entries = {}
        for slot_name, atts in skin_slots.items():
            att_list = []
            for att_name, att_data in (atts or {}).items():
                att_data = att_data or {}
                att_type = att_data.get("type", "region")
                region = attachment_region_name(att_name, att_data)
                if att_type in VISUAL_ATTACHMENT_TYPES:
                    referenced_regions.add(region)
                item = {
                    "name": att_name,
                    "type": att_type,
                    "region": region,
                    "size": [att_data.get("width"), att_data.get("height")],
                    "offset": [att_data.get("x", 0), att_data.get("y", 0)],
                }
                if att_data.get("scaleX", 1) != 1 or att_data.get("scaleY", 1) != 1:
                    item["scale"] = [att_data.get("scaleX", 1), att_data.get("scaleY", 1)]
                att_list.append(item)
                slot_attachments.setdefault(slot_name, []).append((skin_name, item))
            entries[slot_name] = att_list
        skin_summary[skin_name] = entries

    non_default_skins = [k for k in skins if k != "default"]
    localized_skins = [k for k in non_default_skins if k.lower() in {"cn", "en", "tw", "zh", "jp", "kr", "vn", "th"}]

    slot_positions = []
    for slot in slots:
        sname = slot["name"]
        bname = slot.get("bone")
        bw = bone_world.get(bname, {"x": 0, "y": 0, "scaleX": 1, "scaleY": 1, "rotation": 0})
        default_att = slot.get("attachment")
        att_info = None
        for sk_name, item in slot_attachments.get(sname, []):
            if default_att and item["name"] == default_att:
                att_info = item
                break
        if att_info is None and slot_attachments.get(sname):
            att_info = slot_attachments[sname][0][1]
        wx, wy = bw["x"], bw["y"]
        if att_info:
            rad = math.radians(bw["rotation"])
            ox = float(att_info["offset"][0] or 0) * bw["scaleX"]
            oy = float(att_info["offset"][1] or 0) * bw["scaleY"]
            wx = round(wx + ox * math.cos(rad) - oy * math.sin(rad), 1)
            wy = round(wy + ox * math.sin(rad) + oy * math.cos(rad), 1)
        slot_positions.append({
            "slot": sname,
            "bone": bname,
            "default_attachment": default_att,
            "color": slot.get("color"),
            "blend": slot.get("blend"),
            "world_pos": [wx, wy],
            "size": att_info["size"] if att_info else None,
            "region": att_info["region"] if att_info else None,
        })

    if atlas_path is None:
        candidate = spine_json.with_suffix(".atlas")
        if candidate.exists():
            atlas_path = candidate

    atlas_check = None
    if atlas_path and atlas_path.exists():
        parsed = parse_atlas(atlas_path)
        atlas_regions = set(parsed["regions"].keys())
        missing_regions = sorted(referenced_regions - atlas_regions)
        unused_regions = sorted(atlas_regions - referenced_regions)
        atlas_check = {
            "atlas": str(atlas_path),
            "pages": parsed["pages"],
            "region_count": len(atlas_regions),
            "missing_regions": missing_regions,
            "unused_regions": unused_regions,
        }

    anim_durations = {name: animation_duration(ad) for name, ad in animations.items()}

    return {
        "spine": str(spine_json),
        "skeleton": {
            "version": skeleton.get("spine"),
            "x": skeleton.get("x"),
            "y": skeleton.get("y"),
            "width": skeleton.get("width"),
            "height": skeleton.get("height"),
        },
        "counts": {
            "bones": len(bones),
            "slots": len(slots),
            "skins": len(skins),
            "animations": len(animations),
        },
        "animations": anim_durations,
        "skins": list(skins.keys()),
        "localized_skins": localized_skins,
        "skin_attachments": skin_summary,
        "slots": slot_positions,
        "atlas_check": atlas_check,
    }


def _alpha_from_color(color_hex):
    if not color_hex or len(color_hex) < 8:
        return 255
    return int(color_hex[6:8], 16)


def inspect_timeline(spine_json: Path, anim_name: str | None = None, window: float = 0.08):
    data = json.loads(spine_json.read_text(encoding="utf-8"))
    animations = data.get("animations", {}) or {}
    if anim_name:
        if anim_name not in animations:
            raise ValueError(f"动画不存在: {anim_name}，可用动画: {list(animations.keys())}")
        targets = [anim_name]
    elif "in" in animations:
        targets = ["in"]
    else:
        targets = list(animations.keys())

    result = {"spine": str(spine_json), "all_animations": {k: animation_duration(v) for k, v in animations.items()}, "details": {}}

    for name in targets:
        anim = animations[name] or {}
        events = []
        for ev in sorted(anim.get("events", []) or [], key=lambda x: float(x.get("time", 0))):
            entry = {"time": round(float(ev.get("time", 0)), 4), "name": ev.get("name")}
            for field in ("string", "int", "float"):
                if field in ev:
                    entry[field] = ev[field]
            events.append(entry)

        slot_tracks = []
        for slot_name, props in (anim.get("slots") or {}).items():
            if not isinstance(props, dict):
                continue
            track = {"slot": slot_name}
            if "color" in props and props["color"]:
                color_keys = [
                    {
                        "time": round(float(f.get("time", 0)), 4),
                        "color": f.get("color", "ffffffff"),
                        "alpha": _alpha_from_color(f.get("color", "ffffffff")),
                    }
                    for f in props["color"]
                ]
                track["color"] = color_keys
                first_vis = next((k["time"] for k in color_keys if k["alpha"] > 0), None)
                track["first_visible_time"] = first_vis
                fade_start = None
                for idx, key in enumerate(color_keys):
                    if key["alpha"] > 0:
                        if idx > 0 and color_keys[idx - 1]["alpha"] == 0:
                            fade_start = color_keys[idx - 1]["time"]
                        else:
                            fade_start = key["time"]
                        break
                track["fade_in_start"] = fade_start
            if "attachment" in props and props["attachment"]:
                track["attachment"] = [
                    {"time": round(float(f.get("time", 0)), 4), "name": f.get("name")}
                    for f in props["attachment"]
                ]
            if len(track) > 1:
                slot_tracks.append(track)

        slot_tracks.sort(key=lambda t: (t.get("fade_in_start") is None, t.get("fade_in_start") or 0.0, t["slot"]))

        event_alignment = []
        for ev in events:
            t = ev["time"]
            near_slots = [
                tr["slot"]
                for tr in slot_tracks
                if tr.get("fade_in_start") is not None and abs(tr["fade_in_start"] - t) <= window
            ]
            event_alignment.append({
                "time": t,
                "label": ev.get("string") or ev.get("name"),
                "event": ev,
                "nearby_visible_slots": near_slots,
            })

        result["details"][name] = {
            "duration": animation_duration(anim),
            "events": events,
            "slot_tracks": slot_tracks,
            "event_alignment": event_alignment,
        }

    return result


def _parse_csd_refs(csd_path: Path):
    raw = csd_path.read_bytes()
    crlf = raw.count(b"\r\n")
    root = ET.fromstring(raw)
    spine_holders = []
    image_nodes = []
    all_referenced_paths = set()

    for node in root.iter("AbstractNodeData"):
        name = node.get("Name", "")
        ctype = node.get("ctype", "")
        pos_el = node.find("Position")
        size_el = node.find("Size")
        pos = [float(pos_el.get("X", 0)), float(pos_el.get("Y", 0))] if pos_el is not None else None
        size = [float(size_el.get("X", 0)), float(size_el.get("Y", 0))] if size_el is not None else None

        if "spine" in name.lower():
            spine_holders.append({"name": name, "ctype": ctype, "pos": pos, "size": size})

        refs = []
        for tag in FILE_DATA_TAGS:
            el = node.find(tag)
            if el is not None and el.get("Path"):
                p = el.get("Path")
                all_referenced_paths.add(p)
                refs.append({"tag": tag, "path": p, "plist": el.get("Plist", ""), "type": el.get("Type", "")})
        if refs:
            image_nodes.append({"name": name, "ctype": ctype, "pos": pos, "size": size, "refs": refs})

    return {
        "csd": str(csd_path),
        "line_ending": "CRLF" if crlf > 0 else "LF",
        "spine_holders": spine_holders,
        "image_nodes": image_nodes,
        "referenced_paths": all_referenced_paths,
    }


def _parse_csi_files(csi_path: Path):
    root = ET.parse(csi_path).getroot()
    files = [el.get("Path") for el in root.findall(".//ImageFiles/FilePathData") if el.get("Path")]
    max_el = root.find(".//MaxSize")
    max_size = [int(max_el.get("Width", 0)), int(max_el.get("Height", 0))] if max_el is not None else None
    return {"csi": str(csi_path), "max_size": max_size, "files": files}


def inspect_diff_csd(spine_json: Path, csd_paths: list[Path], csi_paths: list[Path]):
    summary = inspect_summary(spine_json)
    spine_stems = {}
    for sk_slots in summary["skin_attachments"].values():
        for slot_name, atts in sk_slots.items():
            for att in atts:
                region = att["region"]
                stem = Path(region).stem.lower()
                spine_stems.setdefault(stem, []).append({"slot": slot_name, "region": region})

    csd_reports = []
    all_csd_paths = set()
    overlaps = []

    for csd_path in csd_paths:
        info = _parse_csd_refs(csd_path)
        all_csd_paths.update(info["referenced_paths"])
        for node in info["image_nodes"]:
            for ref in node["refs"]:
                stem = Path(ref["path"]).stem.lower()
                if stem in spine_stems:
                    overlaps.append({
                        "csd": csd_path.name,
                        "node": node["name"],
                        "ctype": node["ctype"],
                        "csd_path": ref["path"],
                        "csd_plist": ref["plist"],
                        "spine_matches": spine_stems[stem],
                    })
        csd_reports.append({
            "csd": info["csd"],
            "line_ending": info["line_ending"],
            "spine_holders": info["spine_holders"],
            "image_node_count": len(info["image_nodes"]),
        })

    csi_reports = []
    for csi_path in csi_paths:
        csi_info = _parse_csi_files(csi_path)
        unused = [p for p in csi_info["files"] if p not in all_csd_paths]
        overlap_csi = [p for p in csi_info["files"] if Path(p).stem.lower() in spine_stems]
        csi_reports.append({
            "csi": csi_info["csi"],
            "max_size": csi_info["max_size"],
            "total_files": len(csi_info["files"]),
            "overlap_with_spine": overlap_csi,
            "unused_by_given_csds": unused,
        })

    return {
        "spine": str(spine_json),
        "csds": csd_reports,
        "overlap_with_csd": overlaps,
        "csis": csi_reports,
    }


def format_text(command, result):
    lines = []
    if command == "summary":
        sk = result["skeleton"]
        cnt = result["counts"]
        lines.append(f"Spine: {result['spine']} (v{sk['version']}, {sk['width']}x{sk['height']})")
        lines.append(f"Counts: bones={cnt['bones']} slots={cnt['slots']} skins={cnt['skins']} anims={cnt['animations']}")
        lines.append("Animations: " + ", ".join(f"{k}({v}s)" for k, v in result["animations"].items()))
        lines.append("Skins: " + ", ".join(result["skins"]) + (f" [localized: {','.join(result['localized_skins'])}]" if result["localized_skins"] else ""))
        ac = result["atlas_check"]
        if ac:
            pages_desc = ", ".join(
                f"{p['file']}({p['actual_size']} match={p['size_match']})" for p in ac["pages"]
            )
            lines.append(f"Atlas: {ac['region_count']} regions | pages: {pages_desc}")
            if ac["missing_regions"]:
                lines.append("  MISSING regions: " + ", ".join(ac["missing_regions"]))
            if ac["unused_regions"]:
                lines.append(f"  Unused atlas regions ({len(ac['unused_regions'])}): " + ", ".join(ac["unused_regions"][:10]))
        with_art = [s for s in result["slots"] if s["region"] is not None]
        empty = [s for s in result["slots"] if s["region"] is None]
        lines.append(f"Visual slots ({len(with_art)}):")
        for s in with_art:
            lines.append(f"  - {s['slot']} @ {s['world_pos']} size={s['size']} region={s['region']}")
        if empty:
            lines.append(f"Reference/empty slots ({len(empty)}):")
            for s in empty:
                lines.append(f"  - {s['slot']} @ {s['world_pos']}")
        if result["localized_skins"]:
            lines.append("Localized skin overrides:")
            for sk in result["localized_skins"]:
                sk_slots = result["skin_attachments"].get(sk, {})
                desc = ", ".join(f"{sl}->{[a['region'] for a in atts]}" for sl, atts in sk_slots.items())
                lines.append(f"  [{sk}] {desc}")
    elif command == "timeline":
        lines.append(f"Spine: {result['spine']}")
        for aname, detail in result["details"].items():
            lines.append(f"=== Animation '{aname}' ({detail['duration']}s) ===")
            lines.append("Events:")
            for al in detail["event_alignment"]:
                near = ", ".join(al["nearby_visible_slots"]) if al["nearby_visible_slots"] else "-"
                lines.append(f"  {al['time']:6.3f}s  {al['label']}  | nearby slots: {near}")
            lines.append("Slot visibility (color):")
            for tr in detail["slot_tracks"]:
                if "color" in tr:
                    pts = " -> ".join(f"{k['time']}s(a={k['alpha']})" for k in tr["color"][:4])
                    lines.append(f"  {tr['slot']}: {pts}")
    elif command == "diff-csd":
        lines.append(f"Spine: {result['spine']}")
        for c in result["csds"]:
            holders = ", ".join(h["name"] for h in c["spine_holders"]) or "NONE"
            lines.append(f"CSD: {c['csd']} [{c['line_ending']}] spine_holders=[{holders}] image_nodes={c['image_node_count']}")
        if result["overlap_with_csd"]:
            lines.append("Overlapping image nodes (CSD vs Spine):")
            for ov in result["overlap_with_csd"]:
                lines.append(f"  {ov['csd']}:{ov['node']} ({ov['csd_path']}) <-> {[m['slot'] for m in ov['spine_matches']]}")
        for ci in result["csis"]:
            lines.append(f"CSI: {ci['csi']} max={ci['max_size']} total={ci['total_files']} overlap={len(ci['overlap_with_spine'])} unused={len(ci['unused_by_given_csds'])}")
            if ci["overlap_with_spine"]:
                lines.append("  CSI overlap with Spine: " + ", ".join(ci["overlap_with_spine"]))
            if ci["unused_by_given_csds"]:
                lines.append("  CSI unused by given CSDs: " + ", ".join(ci["unused_by_given_csds"]))
    return "\n".join(lines)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    p_sum = sub.add_parser("summary", help="汇总 Spine 骨骼/皮肤/插槽坐标并校验 Atlas")
    p_sum.add_argument("spine", type=Path)
    p_sum.add_argument("--atlas", type=Path)
    p_sum.add_argument("--text", action="store_true")

    p_tl = sub.add_parser("timeline", help="分析动画时长、事件时间点及插槽显隐对应关系")
    p_tl.add_argument("spine", type=Path)
    p_tl.add_argument("--anim", help="指定动画名；省略时优先分析 in，否则全部分析")
    p_tl.add_argument("--window", type=float, default=0.08, help="事件与插槽显隐对齐的时间窗口(秒)")
    p_tl.add_argument("--text", action="store_true")

    p_diff = sub.add_parser("diff-csd", help="将 Spine 附件与现有 CSD/CSI 对比，定位重复节点与冗余图集帧")
    p_diff.add_argument("spine", type=Path)
    p_diff.add_argument("--csd", type=Path, action="append", required=True)
    p_diff.add_argument("--csi", type=Path, action="append", default=[])
    p_diff.add_argument("--text", action="store_true")

    args = parser.parse_args()
    if args.command == "summary":
        result = inspect_summary(args.spine, args.atlas)
    elif args.command == "timeline":
        result = inspect_timeline(args.spine, args.anim, args.window)
    else:
        result = inspect_diff_csd(args.spine, args.csd, args.csi)

    if args.text:
        print(format_text(args.command, result))
    else:
        print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
