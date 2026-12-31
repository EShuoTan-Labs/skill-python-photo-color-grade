import json
import shutil
import subprocess
import xml.etree.ElementTree as ET

import pytest
from PIL import Image

from test_cli import run_cli, write_inputs


@pytest.mark.skipif(not all(shutil.which(t) for t in ("ffmpeg", "ffprobe")),
                    reason="Motion Photo integration requires FFmpeg")
@pytest.mark.parametrize("late_metadata", [False, True], ids=["standard", "vivo-gallery"])
def test_grade_embedded_clip_and_preserve_audio(tmp_path, late_metadata):
    source, output, recipe = write_inputs(tmp_path, ".jpg")
    ordinary = run_cli("grade", str(source), str(output), "--recipe", str(recipe))
    assert ordinary.returncode == 0, ordinary.stderr
    first_line = ordinary.stderr.splitlines()[0]
    assert first_line.startswith("Rendering 1/1.")
    assert "Wait for the command to finish" in first_line
    video = tmp_path / "video.mp4"
    subprocess.run([
        "ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=64x48:r=10",
        "-f", "lavfi", "-i", "sine=frequency=440", "-t", "0.6",
        "-c:v", "libx264", "-c:a", "aac", "-movflags", "+faststart", str(video)
    ], check=True)
    clip = video.read_bytes()
    camera = "http://ns.google.com/photos/1.0/camera/"
    xmp = (f'<x xmlns:c="{camera}" c:MicroVideo="1" '
           f'c:MicroVideoOffset="{len(clip)}"/>').encode()
    image = Image.open(source).copy()
    image.save(source, xmp=xmp)
    if late_metadata:
        # Simulate Gallery placing APP2 and APP11 after the coding tables.
        jpeg = source.read_bytes()
        scan = jpeg.index(b"\xff\xda")
        assert jpeg.index(b"\xff\xc4") < scan
        app11 = b"\xff\xeb\x00\x09JP\x00test"
        hdr = b"urn:iso:std:iso:ts:21496:-1\x00\x00\x00\x00\x00"
        app2 = b"\xff\xe2" + (len(hdr) + 2).to_bytes(2, "big") + hdr
        source.write_bytes(jpeg[:scan] + app2 + app11 + jpeg[scan:])
    with source.open("ab") as handle:
        handle.write(clip)
    preview = run_cli("grade", str(source), str(output), "--recipe", str(recipe))
    assert preview.returncode == 0, preview.stderr
    assert output.read_bytes().endswith(b"\xff\xd9")
    result = run_cli("grade", str(source), str(output), "--recipe", str(recipe), "--finalize")
    assert result.returncode == 0, result.stderr
    progress = result.stderr.splitlines()
    assert progress[0] == first_line
    assert all(line == "Rendering 1/1" for line in progress[1:])
    json.loads(result.stdout)
    with Image.open(output) as cover:
        cover.load()
        if late_metadata:
            assert cover.applist.count(("APP11", app11[4:])) == 1
            assert ("APP2", hdr) not in cover.applist
        length = int(ET.fromstring(cover.info["xmp"]).get(f"{{{camera}}}MicroVideoOffset"))
    graded = tmp_path / "graded.mp4"
    graded.write_bytes(output.read_bytes()[-length:])

    def packets(path, stream):
        raw = subprocess.check_output([
            "ffprobe", "-v", "error", "-select_streams", stream, "-show_packets",
            "-show_entries", "packet=pts,dts,duration,data_hash", "-show_data_hash",
            "sha256", "-of", "json", str(path),
        ])
        return json.loads(raw)["packets"]

    assert packets(video, "a") == packets(graded, "a")
    before, after = packets(video, "v"), packets(graded, "v")
    assert len(before) == len(after) == 6
    assert sorted(p.pop("pts") for p in before) == [p.pop("pts") for p in after]
    for original, rendered in zip(before, after):
        assert original.pop("data_hash") != rendered.pop("data_hash")
        assert original == rendered
    subprocess.run(["ffmpeg", "-v", "error", "-xerror", "-i", str(graded),
                    "-f", "null", "-"], check=True)

    source.write_bytes(source.read_bytes()[:-len(clip)] + bytes(len(clip)))
    failed = run_cli("grade", str(source), str(output), "--recipe", str(recipe), "--finalize")
    assert failed.returncode == 2
    assert failed.stdout == ""
    assert failed.stderr.splitlines()[-1].startswith("error: Could not complete JPEG rendering.")
    assert not any(term in failed.stderr.lower() for term in ("motion", "video", "mp4", "ffmpeg"))
