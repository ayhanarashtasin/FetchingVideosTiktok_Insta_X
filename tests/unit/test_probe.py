"""T04.1: FFprobe validation against real synthetic media (+ local-only protocol defence)."""

from __future__ import annotations

import hashlib
import http.server
import json
import os
import struct
import subprocess
import threading

import pytest

from app.core.contracts import ItemKind
from app.core.errors import BotError, ErrorCode
from app.media.probe import file_name_is_safe, parse_probe, photo_from_header, probe_file
from app.services.subprocess_runner import SubprocessRunner
from tests.conftest import FFMPEG, requires_ffmpeg

pytestmark = requires_ffmpeg


async def test_jpeg_is_a_photo_with_dimensions_and_hash(media):
    info = await probe_file(media.jpg)
    assert info.kind is ItemKind.PHOTO and info.container == "jpeg" and info.mime_type == "image/jpeg"
    assert (info.width, info.height) == (320, 240) and info.duration_seconds is None
    assert info.sha256 == hashlib.sha256(media.jpg.read_bytes()).hexdigest()  # original-bytes comparison (AT14)
    assert info.size_bytes == media.jpg.stat().st_size and info.video_codec is None


async def test_png_and_tall_images(media):
    png = await probe_file(media.png)
    assert png.kind is ItemKind.PHOTO and png.container == "png" and (png.width, png.height) == (200, 100)
    tall = await probe_file(media.tall_jpg)
    assert (tall.width, tall.height) == (40, 1000)  # aspect > 20: the planner must not send it as a native photo


async def test_h264_aac_mp4(media):
    info = await probe_file(media.mp4_h264_aac)
    assert info.kind is ItemKind.VIDEO and info.container == "mp4" and info.mime_type == "video/mp4"
    assert (info.video_codec, info.audio_codec, info.pix_fmt) == ("h264", "aac", "yuv420p")
    assert info.has_audio and (info.width, info.height) == (160, 120)
    assert 0.5 < info.duration_seconds < 2 and info.sha256  # small videos are hashed too
    unhashed = await probe_file(media.mp4_h264_aac, compute_hash=False)
    assert unhashed.sha256 is None and unhashed.video_codec == "h264"


async def test_silent_video_is_reported_as_silent(media):
    info = await probe_file(media.mp4_h264_silent)
    assert not info.has_audio and info.audio_codec is None


@pytest.mark.parametrize(
    ("attr", "container", "vcodec", "acodec"),
    [
        ("mkv_h264_aac", "mkv", "h264", "aac"),
        ("webm_vp9_opus", "webm", "vp9", "opus"),
        ("mp4_hevc_aac", "mp4", "hevc", "aac"),
    ],
)
async def test_other_containers_and_codecs(media, attr, container, vcodec, acodec):
    info = await probe_file(getattr(media, attr))
    assert (info.container, info.video_codec, info.audio_codec) == (container, vcodec, acodec)


async def test_audio_only_is_rejected(media):
    with pytest.raises(BotError) as exc:
        await probe_file(media.audio_only_m4a)
    assert exc.value.code is ErrorCode.MEDIA_INVALID


async def test_error_page_saved_as_jpg_is_rejected(media):
    with pytest.raises(BotError) as exc:
        await probe_file(media.broken_jpg)
    assert exc.value.code is ErrorCode.MEDIA_INVALID


async def test_empty_and_missing_files_are_rejected(tmp_path):
    empty = tmp_path / "e.jpg"
    empty.write_bytes(b"")
    for p in (empty, tmp_path / "nope.mp4"):
        with pytest.raises(BotError) as exc:
            await probe_file(p)
        assert exc.value.code is ErrorCode.MEDIA_INVALID


async def test_rotation_metadata_swaps_display_dimensions(media, tmp_path):
    out = tmp_path / "rot.mp4"
    cmd = [
        FFMPEG,
        "-nostdin",
        "-v",
        "error",
        "-y",
        "-display_rotation",
        "90",
        "-i",
        str(media.mp4_h264_aac),
        "-c",
        "copy",
        str(out),
    ]
    if subprocess.run(cmd, capture_output=True).returncode != 0:
        pytest.skip("this ffmpeg lacks -display_rotation")
    info = await probe_file(out)
    assert (info.width, info.height) == (120, 160), "portrait phone videos must keep their display aspect ratio"


class _Recorder(http.server.BaseHTTPRequestHandler):
    seen: list[str] = []

    def do_GET(self):
        type(self).seen.append(self.path)
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"x" * 100)

    def log_message(self, *a):
        return None


async def test_probe_never_follows_network_references_inside_media(tmp_path):
    """A hostile playlist could make ffprobe fetch URLs (SSRF). -protocol_whitelist file blocks it."""
    _Recorder.seen = []
    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Recorder)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    try:
        port = httpd.server_address[1]
        playlist = tmp_path / "evil.m3u8"
        playlist.write_text(
            "#EXTM3U\n#EXT-X-VERSION:3\n#EXT-X-TARGETDURATION:1\n#EXTINF:1.0,\n"
            f"http://127.0.0.1:{port}/ssrf-probe\n#EXT-X-ENDLIST\n"
        )
        with pytest.raises(BotError) as exc:
            await probe_file(playlist)
        assert exc.value.code is ErrorCode.MEDIA_INVALID
        assert "/ssrf-probe" not in _Recorder.seen, "ffprobe made a network request on behalf of untrusted media"
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_parse_probe_rejects_degenerate_streams(tmp_path):
    p = tmp_path / "x.mp4"
    p.write_bytes(b"x")
    no_dims = {
        "format": {"format_name": "mov,mp4,m4a,3gp,3g2,mj2", "duration": "1"},
        "streams": [{"codec_type": "video"}],
    }
    with pytest.raises(BotError):
        parse_probe(no_dims, p, 1)
    zero = {
        "format": {"format_name": "mov,mp4,m4a,3gp,3g2,mj2", "duration": "0"},
        "streams": [{"codec_type": "video", "width": 1, "height": 1}],
    }
    with pytest.raises(BotError):
        parse_probe(zero, p, 1)
    cover_art = {
        "format": {"format_name": "mov,mp4,m4a,3gp,3g2,mj2"},
        "streams": [
            {"codec_type": "audio"},
            {"codec_type": "video", "width": 5, "height": 5, "disposition": {"attached_pic": 1}},
        ],
    }
    with pytest.raises(BotError):  # an audio file with cover art is not a video
        parse_probe(cover_art, p, 1)


@pytest.mark.parametrize("name", ["001.jpg", "yt_1_abc.mp4", "a b.png"])
def test_safe_file_names(name):
    assert file_name_is_safe(name)


@pytest.mark.parametrize("name", ["", "-rf", "../x.jpg", "a/b.jpg", "a\\b.jpg", "x\x00.jpg", "x\n.jpg"])
def test_unsafe_file_names(name):
    assert not file_name_is_safe(name) or name == "a\\b.jpg"  # backslash is a separator only on Windows


# --- in-process photo headers (no ffprobe process for common photos) -------------------------------------------
def _segment(marker: int, payload: bytes) -> bytes:
    return b"\xff" + bytes([marker]) + struct.pack(">H", len(payload) + 2) + payload


def _gray_jpeg() -> bytes:
    """A complete 8x8 one-component baseline JPEG (FFmpeg's encoder cannot write greyscale JPEGs)."""
    return (
        b"\xff\xd8"
        + _segment(0xDB, b"\x00" + b"\x01" * 64)
        + _segment(0xC0, bytes([8]) + struct.pack(">HH", 8, 8) + bytes([1, 1, 0x11, 0]))
        + _segment(0xC4, b"\x00" + bytes([1] + [0] * 15) + b"\x00")
        + _segment(0xC4, b"\x10" + bytes([1] + [0] * 15) + b"\x00")
        + _segment(0xDA, bytes([1, 1, 0x00, 0, 63, 0]))
        + b"\x3f\xff\xd9"
    )


def _exif_rotated(jpeg: bytes) -> bytes:
    tiff = b"II*\x00" + struct.pack("<IH", 8, 1) + struct.pack("<HHII", 0x0112, 3, 1, 6) + struct.pack("<I", 0)
    return jpeg[:2] + _segment(0xE1, b"Exif\x00\x00" + tiff) + jpeg[2:]


_GENERATED_PHOTOS = {
    "420.jpg": ["-f", "lavfi", "-i", "testsrc2=s=320x240", "-frames:v", "1", "-pix_fmt", "yuvj420p"],
    "422.jpg": ["-f", "lavfi", "-i", "testsrc2=s=320x240", "-frames:v", "1", "-pix_fmt", "yuvj422p"],
    "444.jpg": ["-f", "lavfi", "-i", "testsrc2=s=320x240", "-frames:v", "1", "-pix_fmt", "yuvj444p"],
    "odd.jpg": ["-f", "lavfi", "-i", "testsrc2=s=333x201", "-frames:v", "1", "-pix_fmt", "yuvj420p"],
    **{
        f"{fmt}.png": ["-f", "lavfi", "-i", "testsrc2=s=200x100", "-frames:v", "1", "-pix_fmt", fmt]
        for fmt in ("rgb24", "rgba", "gray", "ya8", "pal8", "rgb48be", "rgba64be", "gray16be", "ya16be")
    },
    "lossy.webp": ["-f", "lavfi", "-i", "testsrc2=s=200x100", "-frames:v", "1", "-c:v", "libwebp"],
    "lossless.webp": ["-f", "lavfi", "-i", "testsrc2=s=200x100", "-frames:v", "1", "-c:v", "libwebp", "-lossless", "1"],
    "alpha.webp": [
        "-f", "lavfi", "-i", "color=c=red@0.5:s=200x100,format=rgba", "-frames:v", "1",
        "-c:v", "libwebp", "-pix_fmt", "yuva420p",
    ],
    "lossless_alpha.webp": [
        "-f", "lavfi", "-i", "color=c=red@0.5:s=200x100,format=rgba", "-frames:v", "1",
        "-c:v", "libwebp", "-lossless", "1",
    ],
}  # fmt: skip


def _ffprobe_info(path):
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-print_format", "json", "-show_format", "-show_streams", str(path)],
        capture_output=True,
        check=True,
        timeout=60,
    ).stdout
    return parse_probe(json.loads(out), path, path.stat().st_size)


def _comparable(info):
    # FFmpeg 7+ may print yuv* + full range where 6.x prints yuvj*; both describe the same file.
    pix = (info.pix_fmt or "").replace("yuvj", "yuv")
    return (info.kind, info.container, info.mime_type, info.width, info.height, info.duration_seconds, pix)


@pytest.mark.parametrize("name", [*_GENERATED_PHOTOS, "gray.jpg", "itu601.jpg", "exif_rotated.jpg"])
def test_header_reader_reports_exactly_what_ffprobe_reports(tmp_path, name):
    path = tmp_path / name
    if name == "gray.jpg":
        path.write_bytes(_gray_jpeg())
    elif name in ("itu601.jpg", "exif_rotated.jpg"):
        base = tmp_path / "base.jpg"
        subprocess.run([FFMPEG, "-v", "error", "-y", *_GENERATED_PHOTOS["420.jpg"], str(base)], check=True)
        data = base.read_bytes()
        changed = data[:2] + _segment(0xFE, b"CS=ITU601") + data[2:] if name == "itu601.jpg" else _exif_rotated(data)
        path.write_bytes(changed)
    else:
        subprocess.run([FFMPEG, "-v", "error", "-y", *_GENERATED_PHOTOS[name], str(path)], check=True)
    fast = photo_from_header(path, path.stat().st_size)
    assert fast is not None, "a common photo layout should not need an ffprobe process"
    assert _comparable(fast) == _comparable(_ffprobe_info(path))
    assert fast.pix_fmt == _ffprobe_info(path).pix_fmt or "yuvj" in (fast.pix_fmt or "")
    assert fast.sha256 == hashlib.sha256(path.read_bytes()).hexdigest()
    assert fast.size_bytes == path.stat().st_size and fast.video_codec is None and not fast.has_audio


def _png(color_type: int, depth: int, *chunks: bytes) -> bytes:
    def chunk(kind: bytes, body: bytes) -> bytes:
        return struct.pack(">I", len(body)) + kind + body + b"\x00\x00\x00\x00"

    ihdr = chunk(b"IHDR", struct.pack(">IIBBBBB", 4, 3, depth, color_type, 0, 0, 0))
    extra = b"".join(chunk(c[:4], c[4:]) for c in chunks)
    return b"\x89PNG\r\n\x1a\n" + ihdr + extra + chunk(b"IDAT", b"\x00") + chunk(b"IEND", b"")


def _webp(*chunks: tuple[bytes, bytes]) -> bytes:
    body = b"".join(c + struct.pack("<I", len(d)) + d + (b"\x00" if len(d) % 2 else b"") for c, d in chunks)
    return b"RIFF" + struct.pack("<I", 4 + len(body)) + b"WEBP" + body


_VP8_KEYFRAME = b"\x10\x02\x00\x9d\x01\x2a" + struct.pack("<HH", 4, 3) + b"\x00" * 8


def _vp8x(flags: int, width: int = 4, height: int = 3) -> tuple[bytes, bytes]:
    return b"VP8X", bytes([flags, 0, 0, 0]) + (width - 1).to_bytes(3, "little") + (height - 1).to_bytes(3, "little")


def _jpeg_with_frame(marker: int, precision: int, height: int, components: list[tuple[int, int]], *pre: bytes):
    frame = bytes([precision]) + struct.pack(">HH", height, 16) + bytes([len(components)])
    frame += b"".join(bytes([cid, sampling, 0]) for cid, sampling in components)
    return b"\xff\xd8" + b"".join(pre) + _segment(marker, frame) + _segment(0xDA, b"\x01\x01\x00\x00\x3f\x00")


_YCC_420 = [(1, 0x22), (2, 0x11), (3, 0x11)]


@pytest.mark.parametrize(
    "data",
    [
        pytest.param(_jpeg_with_frame(0xC0, 8, 16, [(1, 0x11), (2, 0x11), (3, 0x11), (4, 0x11)]), id="cmyk"),
        pytest.param(_jpeg_with_frame(0xC0, 12, 16, _YCC_420), id="12-bit"),
        pytest.param(_jpeg_with_frame(0xC0, 8, 0, _YCC_420), id="height-in-dnl"),
        pytest.param(_jpeg_with_frame(0xC3, 8, 16, _YCC_420), id="lossless-sof3"),
        pytest.param(_jpeg_with_frame(0xC9, 8, 16, _YCC_420), id="arithmetic-sof9"),
        pytest.param(_jpeg_with_frame(0xC0, 8, 16, [(0x52, 0x11), (0x47, 0x11), (0x42, 0x11)]), id="rgb-ids"),
        pytest.param(
            _jpeg_with_frame(0xC0, 8, 16, _YCC_420, _segment(0xEE, b"Adobe\x00\x64\x00\x00\x00\x00\x00")),
            id="adobe-rgb",
        ),
        pytest.param(_jpeg_with_frame(0xC0, 8, 16, [(1, 0x21), (2, 0x12), (3, 0x11)]), id="odd-sampling"),
        pytest.param(_jpeg_with_frame(0xC0, 8, 16, [(1, 0x13)]), id="gray-rare-sampling"),
        pytest.param(b"\xff\xd8" + _segment(0xDA, b"\x01\x01\x00\x00\x3f\x00"), id="scan-before-frame"),
        pytest.param(_jpeg_with_frame(0xC0, 8, 16, _YCC_420)[:12], id="truncated-jpeg"),
        pytest.param(b"\xff\xd8\x00\x00garbage", id="jpeg-garbage"),
        pytest.param(_png(2, 8, b"tRNS\x00\x01\x00\x02\x00\x03"), id="png-trns"),
        pytest.param(_png(6, 8, b"acTL\x00\x00\x00\x02\x00\x00\x00\x00"), id="apng"),
        pytest.param(_png(0, 1), id="png-1-bit"),
        pytest.param(_png(3, 4), id="png-4-bit-palette"),
        pytest.param(_webp(_vp8x(0x02), (b"ANIM", b"\x00" * 6)), id="animated-webp"),
        pytest.param(_webp(_vp8x(0x00, 9, 9), (b"VP8 ", _VP8_KEYFRAME)), id="webp-canvas-mismatch"),
        pytest.param(_webp(_vp8x(0x10), (b"VP8 ", _VP8_KEYFRAME)), id="webp-alpha-flag-without-chunk"),
        pytest.param(_webp((b"VP8 ", b"\x11" + _VP8_KEYFRAME[1:])), id="webp-interframe"),
        pytest.param(b"GIF89a\x04\x00\x03\x00" + b"\x00" * 30, id="gif"),
        pytest.param(b"BM" + b"\x00" * 60, id="bmp"),
        pytest.param(b"\x00\x00\x00\x18ftypheic" + b"\x00" * 40, id="heic"),
        pytest.param(b"<html><body>429 Too Many Requests</body></html>", id="html-error-page"),
    ],
)
def test_unusual_or_damaged_headers_are_left_to_ffprobe(tmp_path, data):
    path = tmp_path / "item.jpg"
    path.write_bytes(data)
    assert photo_from_header(path, len(data)) is None


def test_hand_built_layouts_the_reader_does_handle(tmp_path):
    cases = {
        "progressive.jpg": (_jpeg_with_frame(0xC2, 8, 16, _YCC_420), (16, 16, "yuvj420p")),
        "two-by-two.jpg": (_jpeg_with_frame(0xC0, 8, 16, [(1, 0x22), (2, 0x22), (3, 0x22)]), (16, 16, "yuvj444p")),
        "plain.webp": (_webp((b"VP8 ", _VP8_KEYFRAME)), (4, 3, "yuv420p")),
        "extended.webp": (_webp(_vp8x(0x10), (b"ALPH", b"\x00"), (b"VP8 ", _VP8_KEYFRAME)), (4, 3, "yuva420p")),
        "palette.png": (_png(3, 8), (4, 3, "pal8")),
        "gray-1x2.jpg": (_jpeg_with_frame(0xC0, 8, 16, [(1, 0x12)]), (16, 16, "gray")),  # as ffprobe
    }
    for name, (data, expected) in cases.items():
        path = tmp_path / name
        path.write_bytes(data)
        info = photo_from_header(path, len(data), compute_hash=False)
        assert info is not None and (info.width, info.height, info.pix_fmt) == expected, name
        assert info.sha256 is None


class _CountingRunner:
    def __init__(self):
        self.calls = []

    async def run(self, args, **kwargs):
        self.calls.append(args)
        return await SubprocessRunner().run(args, **kwargs)


async def test_recognised_photos_start_no_ffprobe_process_but_videos_and_other_images_do(media, tmp_path):
    runner = _CountingRunner()
    for photo in (media.jpg, media.png, media.tall_jpg):
        info = await probe_file(photo, runner=runner)
        assert info.kind is ItemKind.PHOTO and info.sha256 == hashlib.sha256(photo.read_bytes()).hexdigest()
    assert runner.calls == []

    video = await probe_file(media.mp4_h264_aac, runner=runner)
    assert video.kind is ItemKind.VIDEO and len(runner.calls) == 1

    gif = tmp_path / "still.gif"
    subprocess.run([FFMPEG, "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc2=s=64x48", "-frames:v", "1", str(gif)])
    info = await probe_file(gif, runner=runner)
    assert info.container == "gif" and len(runner.calls) == 2, "formats the reader does not know still use ffprobe"


@pytest.mark.skipif(not hasattr(os, "O_NOFOLLOW"), reason="POSIX only")
def test_header_reader_never_follows_a_symlink(media, tmp_path):
    link = tmp_path / "planted.jpg"
    link.symlink_to(media.jpg)
    assert photo_from_header(link, media.jpg.stat().st_size) is None
