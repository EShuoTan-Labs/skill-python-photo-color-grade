"""Grade the embedded clip in a JPEG Motion Photo, retaining its camera tracks."""
import io
import bisect
import json
import re
import shutil
import struct
import subprocess
import tempfile
import xml.etree.ElementTree as ET
from pathlib import Path

import numpy as np
from PIL import Image

XMP = b"http://ns.adobe.com/xap/1.0/\0"
ITEM = "{http://ns.google.com/photos/1.0/container/item/}"
CAMERA = "{http://ns.google.com/photos/1.0/camera/}"
HDR = "{http://ns.adobe.com/hdr-gain-map/1.0/}"


# Keep the conventional namespace prefixes used by camera gallery software.
for prefix, uri in {
    "x": "adobe:ns:meta/",
    "rdf": "http://www.w3.org/1999/02/22-rdf-syntax-ns#",
    "Container": "http://ns.google.com/photos/1.0/container/",
    "Item": ITEM[1:-1],
    "GCamera": CAMERA[1:-1],
    "VCamera": "http://ns.vivo.com/photos/1.0/camera/",
}.items():
    ET.register_namespace(prefix, uri)


def boxes(data):
    pos = 0
    while pos < len(data):
        size, kind = struct.unpack_from(">I4s", data, pos)
        header = 8
        if size == 1:
            size = struct.unpack_from(">Q", data, pos + 8)[0]
            header = 16
        if size == 0:
            size = len(data) - pos
        if size < header or pos + size > len(data):
            raise ValueError("Invalid MP4 box size")
        yield kind, data[pos + header:pos + size], pos + header
        pos += size


def box(kind, payload):
    return struct.pack(">I4s", len(payload) + 8, kind) + payload


def probe(path):
    return json.loads(subprocess.check_output([
        "ffprobe", "-v", "error", "-select_streams", "v:0", "-show_packets",
        "-show_entries", "stream=width,height,color_transfer,id,r_frame_rate:packet=pos,size,pts,dts",
        "-of", "json", str(path),
    ], stderr=subprocess.DEVNULL))


def render_clip(original, directory, grade):
    src, encoded = directory / "source.mp4", directory / "encoded.mp4"
    src.write_bytes(original)
    info = probe(src)
    stream, = info["streams"]
    width, height = stream["width"], stream["height"]
    common = ["ffmpeg", "-nostdin", "-v", "error", "-filter_threads", "1"]
    decode = common + ["-noautorotate", "-i", str(src), "-map", "0:v:0"]
    if stream.get("color_transfer") in {"arib-std-b67", "smpte2084"}:
        decode += ["-vf", "zscale=t=linear:npl=100,format=gbrpf32le,zscale=p=bt709,"
                   "tonemap=tonemap=mobius,zscale=t=iec61966-2-1:m=gbr:r=full"]
    decode += ["-fps_mode", "passthrough", "-pix_fmt", "rgb24", "-f", "rawvideo", "-"]
    encode = common + ["-f", "rawvideo", "-pixel_format", "rgb24", "-video_size",
                       f"{width}x{height}", "-framerate", stream["r_frame_rate"], "-i", "-", "-vf", "scale=out_color_matrix=bt709",
                       "-c:v", "libx264", "-threads", "2", "-g", "1", "-crf", "17",
                       "-pix_fmt", "yuv420p", "-colorspace", "bt709", "-color_primaries",
                       "bt709", "-color_trc", "iec61966-2-1", str(encoded)]
    with subprocess.Popen(decode, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as reader:
        try:
            with subprocess.Popen(encode, stdin=subprocess.PIPE, stderr=subprocess.DEVNULL) as writer:
                try:
                    while frame := reader.stdout.read(width * height * 3):
                        rgb = np.frombuffer(frame, np.uint8).reshape(height, width, 3)
                        result = grade(rgb.astype(np.float32) / 255)
                        writer.stdin.write(np.rint(np.clip(result, 0, 1) * 255).astype(np.uint8).tobytes())
                finally:
                    writer.stdin.close()
            if writer.returncode or reader.wait():
                raise ValueError("Motion Photo video conversion failed")
        finally:
            reader.stdout.close()
            if reader.poll() is None:
                reader.kill()
    return replace_samples(original, info, encoded.read_bytes(), probe(encoded)["packets"])


def replace_samples(original, info, encoded, frames):
    """Retain original timing/chunk grouping, including non-video sample payloads."""
    packets = info["packets"]
    if len(frames) != len(packets) or not frames:
        raise ValueError("Motion Photo video frame count changed")
    replacements = {}
    for packet, frame in zip(packets, frames):
        start, length = int(frame["pos"]), int(frame["size"])
        replacements[int(packet["pos"])] = (int(packet["size"]), encoded[start:start + length])
    sizes = [len(replacements[int(p["pos"])][1]) for p in packets]
    descendants = (b"moov", b"trak", b"mdia", b"minf", b"stbl")

    def sample_description(data):
        for kind, payload, _ in boxes(data):
            if kind == b"stsd":
                return payload
            if kind in descendants:
                found = sample_description(payload)
                if found:
                    return found

    # Intra frames decode in presentation order. Preserve the source presentation
    # timeline even when its original inter-frame codec used B-frame reordering.
    presentation_times = sorted(int(p["pts"]) for p in packets)
    composition_offsets = [pts - int(p["dts"]) for pts, p in zip(presentation_times, packets)]
    description = sample_description(encoded)
    video_id = int(info["streams"][0]["id"], 0)
    old_positions, new_positions = [], []

    def rewrite(data, in_video=False, adjust=False):
        result = bytearray()
        for kind, payload, _ in boxes(data):
            if kind == b"trak":
                tkhd = next(p for k, p, _ in boxes(payload) if k == b"tkhd")
                track_id = struct.unpack_from(">I", tkhd, 20 if tkhd[0] else 12)[0]
                payload = rewrite(payload, track_id == video_id, adjust)
            elif kind in descendants:
                payload = rewrite(payload, in_video, adjust)
            elif kind in {b"stco", b"co64"} and adjust:
                fmt = ">I" if kind == b"stco" else ">Q"
                offsets = bytearray(payload[:8])
                for (offset,) in struct.iter_unpack(fmt, payload[8:]):
                    i = bisect.bisect_right(old_positions, offset) - 1
                    if i < 0:
                        raise ValueError("Invalid MP4 chunk offset")
                    offsets.extend(struct.pack(fmt, new_positions[i] + offset - old_positions[i]))
                payload = offsets
            elif in_video:
                if kind == b"stsd":
                    payload = description
                elif kind == b"ctts":
                    payload = struct.pack(">II", int(min(composition_offsets) < 0) << 24, len(sizes))
                    payload += b"".join(struct.pack(">Ii", 1, offset) for offset in composition_offsets)
                elif kind == b"stsz":
                    payload = struct.pack(">III", 0, 0, len(sizes)) + struct.pack(f">{len(sizes)}I", *sizes)
                elif kind in {b"stss", b"sdtp", b"sgpd", b"sbgp"}:
                    continue  # Every replacement frame is independently decodable.
            result.extend(box(kind, payload))
        return bytes(result)

    parts = []
    size = 0
    for kind, payload, start in boxes(original):
        if kind == b"mdat":
            content = bytearray()
            cursor = start
            for pos in sorted(p for p in replacements if start <= p < start + len(payload)):
                length, replacement = replacements[pos]
                old_positions.extend([cursor, pos])
                new_positions.extend([size + 8 + len(content), size + 8 + len(content) + pos - cursor])
                content.extend(original[cursor:pos])
                content.extend(replacement)
                cursor = pos + length
            old_positions.append(cursor)
            new_positions.append(size + 8 + len(content))
            content.extend(original[cursor:start + len(payload)])
            payload = content
        parts.append((kind, payload))
        size += 8 + (len(rewrite(payload)) if kind == b"moov" else len(payload))
    return b"".join(box(k, rewrite(p, adjust=True) if k == b"moov" else p) for k, p in parts)


def sdr_xmp(packet, expected, length):
    """Keep the camera XML spelling when the edits match the intended SDR tree."""
    raw = packet[len(XMP):]
    item = rb"[ \t]*<rdf:li\b[^>]*>(?:(?!</?rdf:li\b)[\s\S])*?</rdf:li>"
    raw = re.sub(item, lambda m: b"" if b'Item:Semantic="GainMap"' in m[0] else m[0], raw)
    raw = re.sub(rb'\bhdrgm:[\w.-]+="[^"]*"', b"", raw)
    digits = str(length).encode()

    def update_item(match):
        tag = match[0]
        if b'Item:Semantic="MotionPhoto"' in tag:
            tag = re.sub(rb'(Item:Length=")\d+(")', lambda m: m[1] + digits + m[2], tag)
        return tag

    raw = re.sub(rb"<Container:Item\b[^>]*>", update_item, raw)
    raw = re.sub(rb'(GCamera:MicroVideoOffset=")\d+(")', lambda m: m[1] + digits + m[2], raw)
    # Other cameras can use different prefixes or RDF layouts. Keep the
    # existing serializer for layouts the surgical edits do not cover.
    def signature(node):
        return (node.tag, node.attrib, (node.text or "").strip(), (node.tail or "").strip(),
                [signature(child) for child in node])

    if signature(ET.fromstring(raw)) == signature(expected):
        return XMP + raw
    return XMP + ET.tostring(expected, encoding="utf-8")


def split_cover(data):
    """Collect APP/COM anywhere before the first scan, keeping coding bytes intact."""
    if not data.startswith(b"\xff\xd8"):
        raise ValueError("Invalid JPEG cover")
    pos = 2
    segments = []
    coding = []
    while pos < len(data) and data[pos] == 255:
        start = pos
        while pos < len(data) and data[pos] == 255:
            pos += 1
        if pos >= len(data):
            raise ValueError("Truncated JPEG marker")
        marker = data[pos]
        if marker == 0xda:  # SOS: never interpret compressed data or the appended MP4.
            return segments, b"".join(coding) + data[start:]
        if marker in (0x00, 0x01) or 0xd0 <= marker <= 0xd9:
            raise ValueError("Unexpected JPEG marker before first scan")
        size = int.from_bytes(data[pos + 1:pos + 3], "big")
        end = pos + 1 + size
        if size < 2 or end > len(data):
            raise ValueError("Invalid JPEG segment length")
        if 0xe0 <= marker <= 0xef or marker == 0xfe:
            segments.append((data[pos + 3:end], data[start:end]))
        else:
            # vivo Gallery may place MPF and APP11 after the Huffman tables.
            coding.append(data[start:end])
        pos = end
    raise ValueError("Missing JPEG coding stream")


def refresh_thumbnail(exif, graded):
    """Replace a JPEG IFD1 preview without relocating camera metadata."""
    tiff = exif[6:]
    order = {b"II": "<", b"MM": ">"}.get(tiff[:2])
    if not order or len(tiff) < 8 or struct.unpack_from(order + "H", tiff, 2)[0] != 42:
        return exif

    def directory(offset):
        if not offset or offset + 2 > len(tiff):
            return None
        count, = struct.unpack_from(order + "H", tiff, offset)
        end = offset + 2 + 12 * count
        return (range(offset + 2, end, 12), end) if end + 4 <= len(tiff) else None

    main = directory(struct.unpack_from(order + "I", tiff, 4)[0])
    if not main:
        return exif
    preview = directory(struct.unpack_from(order + "I", tiff, main[1])[0])
    if not preview:
        return exif
    fields = {}
    for pos in preview[0]:
        tag, kind, count, value = struct.unpack_from(order + "HHII", tiff, pos)
        if kind == 4 and count == 1:
            fields[tag] = (pos + 8, value)
    if not {513, 514} <= fields.keys():
        return exif
    offset_field, start = fields[513]
    length_field, size = fields[514]
    if start + size > len(tiff) or tiff[start:start + 2] != b"\xff\xd8":
        return exif
    with Image.open(io.BytesIO(tiff[start:start + size])) as old:
        dimensions = old.size
    with Image.open(io.BytesIO(graded)) as cover:
        thumb = cover.convert("RGB").resize(dimensions, Image.Resampling.LANCZOS)
    data = bytearray(tiff)
    for quality in (90, 80, 65, 45, 25):
        buffer = io.BytesIO()
        thumb.save(buffer, "JPEG", quality=quality, optimize=True)
        jpeg = buffer.getvalue()
        if len(jpeg) <= size:
            data[start:start + size] = jpeg.ljust(size, b"\0")
            break
        if len(exif) + len(jpeg) <= 65533:
            struct.pack_into(order + "I", data, offset_field, len(data))
            data.extend(jpeg)
            break
    else:
        raise ValueError("Cannot fit the graded EXIF thumbnail in APP1")
    struct.pack_into(order + "I", data, length_field, len(jpeg))
    return exif[:6] + data


def assemble_sdr_cover(source, graded, packet, updated):
    original, _ = split_cover(source)
    encoded, pixels = split_cover(graded)
    profile = b"ICC_PROFILE\0"
    icc = [raw for payload, raw in encoded if payload.startswith(profile)]
    result = bytearray(b"\xff\xd8")
    replaced = False
    for payload, raw in original:
        if payload == packet:
            result.extend(raw[:-len(payload)-2] + struct.pack(">H", len(updated)+2) + updated)
            replaced = True
        elif payload.startswith(b"Exif\0\0"):
            exif = refresh_thumbnail(payload, graded)
            result.extend(raw[:-len(payload)-2] + struct.pack(">H", len(exif)+2) + exif)
        elif payload.startswith(profile):
            result.extend(b"".join(icc))
            icc.clear()
        elif not payload.startswith((b"MPF\0", b"urn:iso:std:iso:ts:21496:")):
            result.extend(raw)
    if not replaced:
        raise ValueError("Motion XMP outside the supported JPEG header")
    return bytes(result) + b"".join(icc) + pixels


def finish_motion_photo(source, output, grade):
    with Image.open(source) as image:
        markers = getattr(image, "applist", ())
        packet = next((p for _, p in markers if p.startswith(XMP)), None)
    if not packet or not any(name in packet for name in (b"MotionPhoto", b"MicroVideo")):
        return
    root = ET.fromstring(packet[len(XMP):])
    attributes = [e.attrib for e in root.iter()]
    if not any(a.get(CAMERA + key) == "1" for a in attributes for key in ("MotionPhoto", "MicroVideo")):
        return
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        raise ValueError("Grading Motion Photos requires ffmpeg and ffprobe on PATH")
    items = [e for e in root.iter() if ITEM + "Semantic" in e.attrib]
    motion = next((e for e in items if e.get(ITEM + "Semantic") == "MotionPhoto"), None)
    legacy = next((a for a in attributes if CAMERA + "MicroVideoOffset" in a), None)
    if any(e.get(ITEM + "Semantic") not in {"Primary", "GainMap", "MotionPhoto"} for e in items):
        raise ValueError("Unsupported auxiliary Motion Photo item")
    if motion is not None and (items[-1] is not motion or int(motion.get(ITEM + "Padding", 0))):
        raise ValueError("Unsupported Motion Photo video layout")
    length = int(motion.attrib[ITEM + "Length"] if motion is not None else
                 (legacy or {}).get(CAMERA + "MicroVideoOffset", 0))
    with source.open("rb") as handle:
        if length < 12 or length > source.stat().st_size:
            raise ValueError("Invalid Motion Photo video length")
        handle.seek(-length, 2)
        clip = handle.read()
    if clip[4:8] != b"ftyp":
        raise ValueError("Invalid Motion Photo video offset")
    original = source.read_bytes()
    if len(split_cover(original)[0]) != len(markers):
        raise ValueError("Incomplete JPEG metadata")
    temp_dir = Path.cwd() / "tmp"
    temp_dir.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(dir=temp_dir) as tmp:
        clip = render_clip(clip, Path(tmp), grade)
    if motion is not None:
        motion.set(ITEM + "Length", str(len(clip)))
    if legacy is not None:
        legacy[CAMERA + "MicroVideoOffset"] = str(len(clip))
    for element in root.iter():
        for key in list(element.attrib):
            if key.startswith(HDR):
                del element.attrib[key]
        for child in list(element):
            if any(e.get(ITEM + "Semantic") == "GainMap" for e in child) or child.tag.startswith(HDR):
                element.remove(child)
    updated = sdr_xmp(packet, root, len(clip))
    cover = assemble_sdr_cover(original, output.read_bytes(), packet, updated)
    output.write_bytes(cover + clip)
