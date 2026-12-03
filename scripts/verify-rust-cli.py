#!/usr/bin/env python3
"""Exercise the Rust binaries through real local PTYs and optional impaired UDP."""

import argparse
import fcntl
import heapq
import hashlib
import json
import locale
import os
from pathlib import Path
import pty
import random
import re
import resource
import shlex
import select
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import termios
import time
import tty
import platform
import zlib
import shutil


RAW_NETWORK_INPUT = b"impaired-" + b"x" * 8192 + b"\r"
ATOMIC_SECOND_PASTE_BYTES = 128 * 1024 - 24 - 98
DIAGNOSTIC_FILES = set()
GRANT_BEGIN = b"\x1eMOSH-RS-GRANT\n"
GRANT_END = b"\x1eMOSH-RS-GRANT-END\n"
RELAY_SEED = 12345
SSH_LITERAL_ARG = "literal ' quotes \" $HOME $(printf unsafe) ; &\nsecond line"
LEGACY_SHIFT_KEYS = [
    ("LEFT", b"\x1b[1;2D|END!", b"\x1b[d|END!"),
    ("RIGHT", b"\x1b[1;2C|END!", b"\x1b[c|END!"),
    ("DELETE", b"\x1b[3;2~|END!", b"\x1b[3$|END!"),
    ("INSERT", b"\x1b[2;2~|END!", b"\x1b[2$|END!"),
    ("HOME", b"\x1b[1;2H|END!", b"\x1b[7$|END!"),
    ("END", b"\x1b[1;2F|END!", b"\x1b[8$|END!"),
    ("PAGE_DOWN", b"\x1b[6;2~|END!", b"\x1b[6$|END!"),
    ("PAGE_UP", b"\x1b[5;2~|END!", b"\x1b[5$|END!"),
]
LEGACY_RXVT_DELAYED = [
    ("RXVT_LATE", b"\x1b[3", b"$", b"|late-rxvt\r"),
    ("RXVT_REPLY_PARAMS", b"\x1b[3", b";1$y", b"|reply-params\r"),
    ("RXVT_REPLY_PRIVATE", b"\x1b[?3", b"$y", b"|reply-private\r"),
    ("RXVT_REPLY_SPLIT", b"\x1b[4;", b"1$y", b"|reply-split\r"),
]
LEGACY_KITTY_END = b"\x1b[124;1:1u\x1b[69;1:1u\x1b[78;1:1u\x1b[68;1:1u\x1b[33;1:1u"
LEGACY_INPUT_EXPECTED = [
    ("ESCAPE", b"\x1b"),
    ("BRACKET", b"\x1b["),
    ("SS3", b"\x1bO"),
    ("LATE", b"\x1b[x"),
    ("FUNCTIONS", b"\x1b[42~\x1b[43~\x1b[44~\x1b[45~\x1bOP\x1bOQ\x1bOR\x1bOS\x1b[15~"),
    ("KEYPAD", b"\x1b[E\x1b[E="),
] + [
    (f"{profile}_{name}", expected)
    for profile in ("XTERM", "RXVT")
    for name, expected, _ in LEGACY_SHIFT_KEYS
] + [
    ("RXVT_CTRL", b"\x1b[1;5A|\x1b[1;5D|"),
    ("RXVT_FUNCTIONS", b"\x1b[23;2~|\x1b[24;2~|\x1b[1;5P|\x1b[23;6~|"),
    ("RXVT_REPLY", b"|live-reply\r"),
] + [(name, expected) for name, _, _, expected in LEGACY_RXVT_DELAYED] + [
    ("UTF8", "中".encode()),
    ("PHASES", b"aa"),
    ("TIMEOUT", b"after-timeout\r"),
    ("RECOVERY", b"after-recovery\r"),
    ("KITTY_RECOVERY", b"after-kitty\r"),
    ("FILTERED", b"filtered\r"),
    ("SUSPEND", b"after-suspend\r"),
    ("APPLICATION", b"\x1bOX\x1b[E"),
    ("KITTY", b"\x1b[57384;1:1u\x1b[1;1:1P\x1b[57415;1:1u\x1b[97;1:1u\x1b[97;1:2u\x1b[97;1:3u"),
    ("RXVT_KITTY", b"\x1b[1;2:1D" + LEGACY_KITTY_END
                   + b"\x1b[1;2:1C" + LEGACY_KITTY_END
                   + b"\x1b[3;2:1~" + LEGACY_KITTY_END
                   + b"\x1b[2;2:1~" + LEGACY_KITTY_END
                   + b"\x1b[1;2:1H" + LEGACY_KITTY_END
                   + b"\x1b[1;2:1F" + LEGACY_KITTY_END
                   + b"\x1b[6;2:1~" + LEGACY_KITTY_END
                   + b"\x1b[5;2:1~" + LEGACY_KITTY_END
                   + b"\x1b[1;5:1A\x1b[124;1:1u\x1b[1;5:1D\x1b[124;1:1u"
                     b"\x1b[23;2:1~\x1b[124;1:1u\x1b[24;2:1~\x1b[124;1:1u"
                     b"\x1b[1;5:1P\x1b[124;1:1u\x1b[23;6:1~\x1b[124;1:1u"),
]
COMBINING_CASES = [
    ("leading", [b"\x1b[2J\x1b[H\xcc\x82X"]),
    ("erase", [b"\x1b[2J\x1b[HA\r\x1b[2K\xcc\x82X"]),
    ("newline", [b"\x1b[2J\x1b[He\r\n\xcc\x82X"]),
    ("split-utf8", [b"\x1b[2J\x1b[H", b"\xcc", b"\x82", b"X"]),
    ("repeated", [b"\x1b[2J\x1b[H\xcc\x82", b"\xcc\x81X"]),
    ("normal-base", [b"\x1b[2J\x1b[He", b"\xcc\x82X"]),
    ("filtered", [b"\x1b[2J\x1b[H" + "\u2068\u200c\u200d\u034f\ufe0fX".encode()]),
    ("tail-di", [b"\x1b[2J\x1b[H\xcc\x82", "\ufe0fX".encode()]),
    ("enclosing", [b"\x1b[2J\x1b[H" + "\u20ddX".encode()]),
]


def decode_grant(output):
    assert len(output) <= 512 * 1024 + 64 * 1024 + len(GRANT_BEGIN) + len(GRANT_END)
    assert output.count(GRANT_BEGIN) == output.count(GRANT_END) == 1, "missing or duplicate grant frame"
    _, framed = output.split(GRANT_BEGIN)
    body, _ = framed.split(GRANT_END)
    assert body.endswith(b"\n") and body.count(b"\n") == 1 and len(body) <= 512 * 1024
    return json.loads(body)


def encode_grant(grant):
    return GRANT_BEGIN + json.dumps(grant).encode() + b"\n" + GRANT_END


def exact(data, timeout=5):
    received = bytearray()
    while len(received) < len(data):
        assert select.select([0], [], [], timeout)[0], ("remote input timed out", bytes(received), data)
        chunk = os.read(0, len(data) - len(received))
        if not chunk:
            raise RuntimeError("remote input ended early")
        received.extend(chunk)
    assert bytes(received) == data, (bytes(received), data)


def image_png(width=2, height=2, seed=1):
    pixels = random.Random(seed).randbytes(width * height * 4)
    rows = b"".join(b"\0" + pixels[start:start + width * 4]
                    for start in range(0, len(pixels), width * 4))

    def chunk(kind, body):
        return (struct.pack("!I", len(body)) + kind + body
                + struct.pack("!I", zlib.crc32(kind + body)))

    return (b"\x89PNG\r\n\x1a\n"
            + chunk(b"IHDR", struct.pack("!2I5B", width, height, 8, 6, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(rows)) + chunk(b"IEND", b""))


def image_png_dimensions(data):
    assert data.startswith(b"\x89PNG\r\n\x1a\n"), "image is not PNG"
    offset = 8
    compressed = bytearray()
    dimensions = None
    ended = False
    while offset < len(data):
        length = struct.unpack("!I", data[offset:offset + 4])[0]
        kind = data[offset + 4:offset + 8]
        body = data[offset + 8:offset + 8 + length]
        checksum = data[offset + 8 + length:offset + 12 + length]
        assert len(body) == length and len(checksum) == 4, "truncated PNG chunk"
        assert zlib.crc32(kind + body) == struct.unpack("!I", checksum)[0], "PNG checksum mismatch"
        offset += 12 + length
        if kind == b"IHDR":
            dimensions = struct.unpack("!2I5B", body)
        elif kind == b"IDAT":
            compressed.extend(body)
        elif kind == b"IEND":
            ended = True
            break
    assert dimensions and ended and offset == len(data), "incomplete PNG"
    width, height, depth, color, compression, filtering, interlace = dimensions
    assert width and height and compression == filtering == 0
    pixels = zlib.decompress(compressed)
    if interlace == 0:
        channels = {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}[color]
        row_bytes = (width * channels * depth + 7) // 8
        assert len(pixels) == height * (row_bytes + 1), "PNG pixel data length mismatch"
        assert all(pixels[start] <= 4 for start in range(0, len(pixels), row_bytes + 1))
    return [width, height]


def remote_fixture(mode, state):
    tty.setraw(0, termios.TCSANOW if mode in ["redraw", "combining", "soft-wrap"] else termios.TCSAFLUSH)
    Path(state).write_text(json.dumps({"command": os.getpid(), "worker": os.getppid()}))
    if mode == "image-paste":
        received = Path(state + ".received")
        received.write_bytes(b"")
        observed = []
        Path(state + ".observed").write_text("[]")
        pending = bytearray()
        line = bytearray()
        kitty_enabled = False
        last_input = time.monotonic()
        os.write(1, b"\x1b[?2004h\x1b[2J\x1b[HIMAGE_PASTE_READY\r\n")
        while True:
            kitty_wanted = Path(state + ".kitty").exists()
            if kitty_wanted != kitty_enabled:
                os.write(1, b"\x1b[>31uIMAGE_PASTE_KITTY_READY\r\n" if kitty_wanted
                         else b"\x1b[<uIMAGE_PASTE_LEGACY_READY\r\n")
                kitty_enabled = kitty_wanted
            if not select.select([0], [], [], 0.02)[0]:
                assert time.monotonic() - last_input < 90, "image fixture input timed out"
                continue
            last_input = time.monotonic()
            chunk = os.read(0, 4096)
            assert chunk, "image fixture input ended early"
            with received.open("ab") as output:
                output.write(chunk)
            pending.extend(chunk)
            while pending:
                if b"\x1b[200~".startswith(pending):
                    break
                if pending.startswith(b"\x1b[200~"):
                    end = pending.find(b"\x1b[201~", 6)
                    if end < 0:
                        break
                    text = bytes(pending[6:end]).decode()
                    del pending[:end + 6]
                    record = {"text": text, "files": []}
                    try:
                        paths = shlex.split(text)
                    except ValueError:
                        paths = []
                    if paths and all(Path(path).is_absolute() for path in paths):
                        for path in paths:
                            item = {"path": path}
                            try:
                                with Path(path).open("rb") as image:
                                    data = image.read(16 * 1024 * 1024 + 1)
                                assert len(data) <= 16 * 1024 * 1024, "image fixture read limit exceeded"
                                item.update(sha256=hashlib.sha256(data).hexdigest(), bytes=len(data),
                                            mode=Path(path).stat().st_mode & 0o777,
                                            directory_mode=Path(path).parent.stat().st_mode & 0o777)
                                if data.startswith(b"\x89PNG"):
                                    item["dimensions"] = image_png_dimensions(data)
                            except (OSError, AssertionError) as error:
                                item["error"] = str(error)
                            record["files"].append(item)
                    observed.append(record)
                    updated = Path(state + ".observed.new")
                    updated.write_text(json.dumps(observed))
                    updated.replace(state + ".observed")
                    os.write(1, f"\r\nIMAGE_PASTE_{len(observed)}_OK\r\n".encode())
                    continue
                byte = pending.pop(0)
                if byte == 13:
                    if line == b"finish":
                        os.write(1, b"\r\nIMAGE_PASTE_DONE\r\n")
                        return 9
                    line.clear()
                else:
                    line.append(byte)
    if mode == "soft-wrap":
        observed = []
        updated = Path(state + ".chunks.new")
        received = Path(state + ".received")
        received.write_bytes(b"")
        Path(state + ".raw").write_bytes(b"")
        for index, kind in enumerate(["soft", "soft", "hard", "wide", "regional", "soft"]):
            rows, cols, _, _ = struct.unpack("HHHH", fcntl.ioctl(0, termios.TIOCGWINSZ, bytes(8)))
            url = ("https://example.test/" + "x" * (cols * 3))[:cols * 2 + 3]
            text = url
            if kind == "hard":
                text = "\r\n".join(url[start:start + cols] for start in range(0, len(url), cols))
            elif kind == "wide":
                text = "w" * (cols - 2) + "界Z"
            elif kind == "regional":
                text = "r" * (cols - 1) + "🇦X\x1b[3;1H🇧"
            chunks = [b"\x1b[0m\x1b[2J\x1b[2;1H", text.encode(),
                      b"\x1b[6;1H\x1b]2;SOFT_WRAP_" + str(index).encode() + b"\x1b\\"]
            Path(state + f".{index}.raw").write_bytes(b"".join(chunks))
            for chunk in chunks:
                observed.append({"case": index, "kind": kind, "cols": cols, "rows": rows, "hex": chunk.hex()})
                with Path(state + ".raw").open("ab") as output:
                    output.write(chunk)
                updated.write_text(json.dumps(observed))
                updated.replace(state + ".chunks")
                # The reader uses the case title as its signal that replay data is ready.
                assert os.write(1, chunk) == len(chunk)
            if index != 5:
                exact(b"next\r", timeout=30)
                with received.open("ab") as output:
                    output.write(b"next\r")
        sizes = []
        while True:
            current = os.get_terminal_size(0)
            measured = {"cols": current.columns, "rows": current.lines}
            if not sizes or sizes[-1] != measured:
                sizes.append(measured)
                pending = Path(state + ".sizes.new")
                pending.write_text(json.dumps(sizes))
                pending.replace(state + ".sizes")
            if not select.select([0], [], [], 0.02)[0]:
                continue
            chunk = os.read(0, 65536)
            if not chunk:
                return 0
            with received.open("ab") as output:
                output.write(chunk)
    if mode == "combining":
        observed = []
        updated = Path(state + ".chunks.new")
        received = Path(state + ".received")
        received.write_bytes(b"")
        Path(state + ".raw").write_bytes(b"")
        for name, chunks in COMBINING_CASES:
            title = b"\x1b]2;COMBINING_" + name.encode() + b"\x1b\\"
            for chunk in [*chunks, title]:
                observed.append({"case": name, "hex": chunk.hex()})
                with Path(state + ".raw").open("ab") as output:
                    output.write(chunk)
                updated.write_text(json.dumps(observed))
                updated.replace(state + ".chunks")
                assert os.write(1, chunk) == len(chunk)
                time.sleep(0.04)
            exact(b"next\r", timeout=15)
            with received.open("ab") as output:
                output.write(b"next\r")
        return 9
    if mode == "redraw":
        received = Path(state + ".received")
        received.write_bytes(b"")
        os.write(1, b"\x1b[2J\x1b[4;1H\x1b[38;2;11;22;33;48;2;44;55;66mREDRAW_BASE\x1b[0m"
                    b"\x1b[6;3H\x1b_Ga=T,f=32,s=1,v=1,i=9,c=1,r=1,C=1,q=2;/wAA/w==\x1b\\"
                    b"\x1b]2;REDRAW_TITLE\x1b\\\x1b]7;file:///tmp/mosh-redraw\x1b\\"
                    b"\x1b]133;A\x1b\\\x07\x1b]52;c;cmVkcmF3\x1b\\"
                    b"\x1b]9;redraw once\x1b\\\x1b[9;6H")
        kitty_enabled = False
        while True:
            if not kitty_enabled and Path(state + ".kitty").exists():
                os.write(1, b"\x1b[>31u\x1b[10;1HREDRAW_KITTY\x1b[9;6H")
                kitty_enabled = True
            if select.select([0], [], [], 0.02)[0]:
                chunk = os.read(0, 65536)
                if not chunk:
                    return 0
                with received.open("ab") as output:
                    output.write(chunk)
    if mode == "legacy-input":
        received = Path(state + ".received")
        received.write_bytes(b"")
        os.write(1, b"\x1b[2J\x1b[HLEGACY_INPUT_READY\r\n")
        for name, expected in LEGACY_INPUT_EXPECTED:
            if name == "APPLICATION":
                os.write(1, b"\x1b=\r\nLEGACY_APPLICATION_READY\r\n")
            elif name == "KITTY":
                os.write(1, b"\x1b[>31u\r\nLEGACY_KITTY_READY\r\n")
            observed = bytearray()
            while len(observed) < len(expected):
                assert select.select([0], [], [], 15)[0], (name, bytes(observed), expected)
                chunk = os.read(0, len(expected) - len(observed))
                assert chunk, (name, "legacy fixture input ended")
                observed.extend(chunk)
                with received.open("ab") as output:
                    output.write(chunk)
            assert bytes(observed) == expected, (name, bytes(observed), expected)
            os.write(1, b"\r\nLEGACY_" + name.encode() + b"_OK\r\n")
        os.write(1, b"\x1b[<u\r\nLEGACY_INPUT_DONE\r\n")
        return 9
    if mode == "locale":
        locale.setlocale(locale.LC_CTYPE, "")
        observed = {key: os.environ.get(key) for key in ["LC_ALL", "LC_CTYPE", "LANG"]}
        observed["codeset"] = locale.nl_langinfo(locale.CODESET)
        Path(state + ".locale").write_text(json.dumps(observed))
        os.write(1, "\x1b[2J\x1b[HLOCALE_CLI_READY 中文é".encode())
        exact(b"finish\r")
        return 0
    if mode == "startup":
        with Path(state + ".starts").open("a") as marker:
            marker.write(str(os.getpid()) + "\n")
        os.write(1, b"\x1b[2J\x1b[HSTARTUP_READY")
        exact(b"finish\r")
        os.write(1, b"\r\nSTARTUP_DONE")
        return 0
    if mode == "prediction":
        os.write(1, b"\x1b[2J\x1b[HPREDICTION_READY\x1b[3;1H")
        for glyph in b"abc":
            exact(bytes([glyph]))
            os.write(1, bytes([glyph]))
        exact(b"d")
        exact(bytes.fromhex(sys.argv[4]))
        exact(b"S")
        Path(state + ".hidden").touch()
        exact(b"\r")
        os.write(1, b"\r\nPREDICTION_DONE")
        return 0
    if mode in ["wait", "ssh-argv"]:
        if mode == "ssh-argv":
            assert sys.argv[4] == SSH_LITERAL_ARG, "SSH changed structured argv"
        os.write(1, b"\x1b[2J\x1b[HWAIT_READY")
        while os.read(0, 1):
            pass
        return 0
    if mode == "diagnostic-idle":
        os.write(1, b"DIAGNOSTIC_IDLE_READY\r\n")
        exact(b"finish\r")
        return 0
    if mode == "diagnostic-flood":
        os.write(1, b"DIAGNOSTIC_FLOOD_READY\r\n")
        exact(b"start\r")
        received = bytearray()
        counter = 0
        while b"stop\r" not in received:
            if select.select([0], [], [], 0)[0]:
                received.extend(os.read(0, 4096))
            os.write(1, (f"{counter:016x} " + "D" * 64 + "\r\n").encode() * 8)
            counter += 1
            time.sleep(0.001)
        os.write(1, b"\r\nDIAGNOSTIC_FLOOD_DONE\r\n")
        return 0
    if mode == "job":
        os.write(1, b"\x1b[2J\x1b[H\x1b[?5h\x1b]2;JOB_TITLE\x1b\\\x1b]7;file:///tmp/mosh-job\x1b\\"
                    b"\x1b]133;A\x1b\\\x07\x1b]52;c;am9i\x1b\\"
                    b"JOB_CACHED_TEXT\r\n\x1b_Ga=T,f=32,s=1,v=1,i=9,c=1,r=1,C=1,q=2;/wAA/w==\x1b\\\r\nJOB_READY")
        exact(b"\x1a")
        os.write(1, b"\r\nREMOTE_CTRL_Z_OK")
        for stage in [b"first", b"second", b"third", b"external", b"final"]:
            exact(stage + b"\r", timeout=60)
            os.write(1, b"\r\nJOB_" + stage.upper() + b"_OK")
        return 9
    if mode == "network":
        os.write(1, b"\x1b[2J\x1b[HNETWORK_READY\r\n")
        exact(b"baseline\r")
        os.write(1, b"NETWORK_BASELINE_OK\r\n")
        for index, offset in enumerate(range(0, len(RAW_NETWORK_INPUT), 256)):
            exact(RAW_NETWORK_INPUT[offset:offset + 256], timeout=60)
            os.write(1, f"NETWORK_CHUNK_{index}_OK\r\n".encode())
        os.write(1, b"NETWORK_BURST_OK\r\n")
        exact(b"resume-once\r", timeout=60)
        os.write(1, b"\r\nNETWORK_ONCE_OK\r\n")
        return 9
    if mode == "baseline":
        os.write(1, b"\x1b[2J\x1b[HBASELINE_READY\r\n")
        received = bytearray()
        while True:
            if not select.select([0], [], [], 0.05)[0]:
                continue
            chunk = os.read(0, 4096)
            assert chunk, "baseline fixture input ended early"
            received.extend(chunk)
            while b"\r" in received:
                line, _, tail = received.partition(b"\r")
                received[:] = tail
                if line == b"baseline":
                    os.write(1, b"BASELINE_BASELINE_OK\r\n")
                elif line == b"frames":
                    for index in range(8):
                        frame = f"BASELINE_FRAME_{index:04d} ".encode() + b"F" * 256
                        os.write(1, b"\x1b[4;1H" + frame + b"\r\n"
                                 + b"\x1b]2;BASELINE_FRAME_" + f"{index:04d}".encode() + b"\x1b\\")
                        Path(state + f".frame-{index}").touch()
                        if index != 7:
                            exact(b"next\r", timeout=15)
                    os.write(1, b"BASELINE_FRAMES_DONE\r\n\x1b]2;BASELINE_FRAMES_DONE\x1b\\")
                    Path(state + ".frames-done").touch()
                    image = b"BASELINE_RESOURCE_CHUNK_" + b"R" * 512 + b"\r\n"
                    Path(state + ".resource-start").write_text(f"{time.monotonic():.9f}")
                    for index in range(2):
                        os.write(1, b"\x1b[6;1HBASELINE_RESOURCE_" + str(index).encode() + b"\r\n")
                        os.write(1, image)
                        Path(state + f".resource-{index}").touch()
                        time.sleep(0.05)
                    os.write(1, b"BASELINE_RESOURCE_DONE\r\n\x1b]2;BASELINE_RESOURCE_DONE\x1b\\")
                    Path(state + ".resource-done").write_text(f"{time.monotonic():.9f}")
                elif line == b"one-way-up":
                    os.write(1, b"BASELINE_ONE_WAY_UP_OK\r\n")
                elif line == b"one-way-down":
                    os.write(1, b"BASELINE_ONE_WAY_DOWN_OK\r\n")
                elif line == b"mtu":
                    os.write(1, b"BASELINE_MTU_OK\r\n")
                elif line == b"finish":
                    os.write(1, b"BASELINE_DONE\r\n")
                    return 9
    if mode == "liveness":
        os.write(1, b"\x1b[2J\x1b[HLIVENESS_READY\r\n")
        received = bytearray()
        inputs = []
        traffic = 0
        next_output = 0
        while True:
            now = time.monotonic()
            if Path(state + ".traffic").exists() and now >= next_output:
                traffic += 1
                os.write(1, f"\x1b[3;1HLIVENESS_TRAFFIC_{traffic}".encode())
                next_output = now + 0.5
            if not select.select([0], [], [], 0.05)[0]:
                continue
            chunk = os.read(0, 4096)
            assert chunk, "liveness fixture input ended early"
            received.extend(chunk)
            while b"\r" in received:
                line, _, tail = received.partition(b"\r")
                received[:] = tail
                if line == b"finish":
                    assert inputs == ["pending-up", "pending-down"], inputs
                    os.write(1, b"\r\nLIVENESS_DONE\r\n")
                    return 9
                assert line.decode() == ["pending-up", "pending-down"][len(inputs)], inputs
                inputs.append(line.decode())
                Path(state + ".inputs").write_text(json.dumps(inputs))
                os.write(1, b"\r\nLIVENESS_" + line.upper().replace(b"-", b"_") + b"_ONCE\r\n")
    if mode in ["saturation", "atomic-admission", "paste-refusal"]:
        os.write(1, b"\x1b[2J\x1b[HSATURATION_READY\r\n")
        if mode in ["saturation", "atomic-admission"]:
            exact(b"A" * (128 * 1024), timeout=60)
            if mode == "atomic-admission":
                exact(b"D" * ATOMIC_SECOND_PASTE_BYTES, timeout=60)
            Path(state + ".accepted").write_text(str(128 * 1024))
            os.write(1, b"\r\nSATURATION_ACCEPTED_ONCE\r\n")
        else:
            exact(b"v", timeout=60)
            Path(state + ".tail").write_text("v")
            os.write(1, b"\r\nPASTE_TAIL_OK\r\n")
        exact(b"finish\r", timeout=60)
        assert not select.select([0], [], [], 0.2)[0], "refused input was sent later"
        os.write(1, b"\r\nSATURATION_DONE\r\n")
        return 9
    if mode == "close-after-input":
        os.write(1, b"\x1b[2J\x1b[HCLOSE_INPUT_READY\r\n")
        deadline = time.monotonic() + 30
        while not Path(state + ".read").exists():
            assert time.monotonic() < deadline, "close fixture was not released"
            time.sleep(0.01)
        count = 0
        while count < 128 * 1024:
            chunk = os.read(0, min(4096, 128 * 1024 - count))
            assert chunk and chunk == b"A" * len(chunk), "accepted close input was changed"
            count += len(chunk)
            progress = Path(state + ".progress.new")
            progress.write_text(str(count))
            progress.replace(state + ".progress")
            time.sleep(0.005)
        while True:
            time.sleep(0.01)
    assert sys.argv[4] == "literal ' quotes $HOME $(printf unsafe) ; &"
    os.write(1, b"\x1b[2J\x1b[HDEFAULT_COLOR_CLI\x1b[40mBLACK_COLOR_CLI\x1b[49mRESTORED_COLOR_CLI\r\n"
                b"\x1b[?1h\x1b[?2004h\x1b[?1003h\x1b[?1006h\x1b[?1004h\x1b[>31u\x1b[38;2;12;34;56mREADY_CLI\x1b[0m " + "e\u0301中文".encode())
    exact(b"\x1b[200~paste \xe4\xb8\xad\xe6\x96\x87\x1b[201~")
    os.write(1, b"\r\nPASTE_CLI_OK\r\n")
    exact(b"\x1b[97:65:97;5:2;65:98u")
    os.write(1, b"KEY_CLI_OK\r\n")
    exact(b"\x1b[1;1:1A\x1b[1;1:2A\x1b[1;1:3A")
    os.write(1, b"ARROW_CLI_OK\r\n")
    exact(b"\x1b[<0;3;2M")
    exact(b"\x1b[<0;3;2m")
    exact(b"\x1b[<0;1;1M\x1b[<0;1;1m")
    exact(b"\x1b[<66;3;2M")
    exact(b"\x1b[O\x1b[I")
    os.write(1, b"\x1b[<u\r\nINPUT_CLI_OK\r\n")
    exact(b"\n\x08")
    exact(b"\r")
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        rows, cols, _, _ = struct.unpack("HHHH", fcntl.ioctl(0, termios.TIOCGWINSZ, bytes(8)))
        if (rows, cols) == (12, 60):
            break
        time.sleep(0.01)
    assert (rows, cols) == (12, 60), (rows, cols)
    os.write(1, b"RESIZE_CLI_OK\r\n\x1b]52;c;cmVtb3Rl\x1b\\\x1b]52;c;?\x1b\\")
    exact(b"\x1b]52;c;bG9jYWw=\x1b\\")
    os.write(1, b"CLIPBOARD_CLI_OK\r\n")
    return 7


def proxy_bootstrap(server, state):
    request = json.loads(sys.stdin.buffer.readline())
    request["bind"] = "127.0.0.1"
    request = (json.dumps(request) + "\n").encode()
    diagnostic_args = ["--diagnostics"] if "--diagnostics" in sys.argv else []
    result = subprocess.run([server, "bootstrap", *diagnostic_args], input=request,
                            stdout=subprocess.PIPE, check=True)
    grant = decode_grant(result.stdout)
    if Path(state + ".drop").exists():
        assert not Path(state).exists(), "server bootstrap spawned a command before publishing its grant"
        assert not Path(state + ".starts").exists(), "server bootstrap created a command marker"
        Path(state + ".prepared").touch()
    front = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    front.bind(("127.0.0.1", 0))
    back = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    back.bind(("127.0.0.1", 0))
    destination = ("127.0.0.1", grant["port"])
    grant["address"] = "127.0.0.1"
    grant["port"] = front.getsockname()[1]
    pid = os.fork()
    if pid == 0:
        os.setsid()
        null = os.open(os.devnull, os.O_RDWR)
        for fd in (0, 1, 2):
            os.dup2(null, fd)
        peer = None
        rng = random.Random(RELAY_SEED)
        queue = []
        queued_bytes = 0
        queued_packets = [0, 0]
        directional_bytes = [0, 0]
        next_send = [0.0, 0.0]
        serial = 0
        last_forwarded = [0, 0]
        profile = {}
        refresh = 0
        stats = {"received": 0, "dropped": 0, "duplicated": 0, "forwarded": 0,
                 "reordered": 0, "overflow": 0, "received_bytes": 0,
                 "dropped_bytes": 0, "forwarded_bytes": 0, "mtu_dropped": 0,
                 "seed": RELAY_SEED}
        directional_stats = dict(stats, peak_queued=0, peak_bytes=0)
        stats["up"] = directional_stats.copy()
        stats["down"] = directional_stats.copy()

        def count(field, to_front, amount=1):
            stats[field] += amount
            stats["down" if to_front else "up"][field] += amount

        def dropping(to_front):
            return Path(state + ".drop").exists() or profile.get("drop_down" if to_front else "drop_up", False)

        while True:
            now = time.monotonic()
            if now >= refresh:
                try:
                    profile = json.loads(Path(state + ".profile").read_text())
                except FileNotFoundError:
                    profile = {}
                stats["profile"] = profile
                stats["queued"] = len(queue)
                for index, direction in enumerate(["up", "down"]):
                    stats[direction]["queued"] = queued_packets[index]
                updated = Path(state + ".stats.new")
                updated.write_text(json.dumps(stats))
                updated.replace(state + ".stats")
                refresh = now + 0.05
            while queue and queue[0][0] <= now:
                _, order, to_front, packet, target = heapq.heappop(queue)
                queued_bytes -= len(packet)
                direction = int(to_front)
                queued_packets[direction] -= 1
                directional_bytes[direction] -= len(packet)
                if dropping(to_front):
                    count("dropped", to_front)
                    stats["dropped_bytes"] += len(packet)
                    stats["down" if to_front else "up"]["dropped_bytes"] += len(packet)
                    continue
                (front if to_front else back).sendto(packet, target)
                count("forwarded", to_front)
                stats["forwarded_bytes"] += len(packet)
                stats["down" if to_front else "up"]["forwarded_bytes"] += len(packet)
                count("reordered", to_front, int(order < last_forwarded[direction]))
                last_forwarded[direction] = max(order, last_forwarded[direction])
            for source in select.select([front, back], [], [], 0.01)[0]:
                packet, address = source.recvfrom(65536)
                to_front = source is back
                direction = int(to_front)
                count("received", to_front)
                stats["received_bytes"] += len(packet)
                stats["down" if to_front else "up"]["received_bytes"] += len(packet)
                if source is front:
                    peer = address
                target = peer if source is back else destination
                if target is None:
                    continue
                mtu = profile.get("mtu")
                if mtu is not None and len(packet) > mtu:
                    count("dropped", to_front)
                    stats["mtu_dropped"] += 1
                    stats["dropped_bytes"] += len(packet)
                    stats["down" if to_front else "up"]["dropped_bytes"] += len(packet)
                    stats["down" if to_front else "up"]["mtu_dropped"] += 1
                    continue
                if dropping(to_front) or rng.random() < profile.get("loss", 0):
                    count("dropped", to_front)
                    stats["dropped_bytes"] += len(packet)
                    stats["down" if to_front else "up"]["dropped_bytes"] += len(packet)
                    continue
                delay = max(0, profile.get("delay_ms", 0)
                            + rng.uniform(-profile.get("jitter_ms", 0), profile.get("jitter_ms", 0))) / 1000
                duplicate = rng.random() < profile.get("duplicate", 0)
                for copy in range(1 + int(duplicate)):
                    if len(queue) >= 4096 or queued_bytes + len(packet) > 8 * 1024 * 1024:
                        count("overflow", to_front)
                        stats["dropped_bytes"] += len(packet)
                        stats["down" if to_front else "up"]["dropped_bytes"] += len(packet)
                        continue
                    serial += 1
                    bandwidth = profile.get("bandwidth_bps", 0)
                    rate_delay = 0
                    if bandwidth:
                        rate_delay = max(0, next_send[direction] - now)
                        next_send[direction] = max(now, next_send[direction]) + len(packet) * 8 / bandwidth
                    heapq.heappush(queue, (now + delay + rate_delay + copy * 0.007, serial,
                                           to_front, packet, target))
                    queued_bytes += len(packet)
                    queued_packets[direction] += 1
                    directional_bytes[direction] += len(packet)
                    directional = stats["down" if to_front else "up"]
                    directional["peak_queued"] = max(directional["peak_queued"], queued_packets[direction])
                    directional["peak_bytes"] = max(directional["peak_bytes"], directional_bytes[direction])
                    count("duplicated", to_front, copy)
    Path(state + ".proxy").write_text(str(pid))
    sys.stdout.buffer.write(encode_grant(grant))
    sys.stdout.buffer.flush()


class TerminalProcess:
    def __init__(self, command, extra_env=None):
        self.master, self.slave = pty.openpty()
        fcntl.ioctl(self.slave, termios.TIOCSWINSZ, struct.pack("HHHH", 24, 80, 800, 480))
        self.saved = termios.tcgetattr(self.slave)
        self.output = bytearray()
        self.input_bytes = 0
        self.tty_bytes = 0
        self.started_at = time.monotonic()
        self.rusage_before = resource.getrusage(resource.RUSAGE_CHILDREN)
        self.process_metrics = None
        self.closing = False
        self.diagnostic_files = set()
        self.diagnostic_snapshot_dir = tempfile.TemporaryDirectory(prefix="mosh-rs-diagnostic-snapshots-")
        self.diagnostic_snapshots = {}
        environment = dict(os.environ, TERM="xterm-kitty", COLORTERM="truecolor")
        environment.update(extra_env or {})

        def session():
            os.setsid()
            fcntl.ioctl(0, termios.TIOCSCTTY, 0)

        self.process = subprocess.Popen(command, stdin=self.slave, stdout=self.slave,
                                        stderr=self.slave, env=environment, preexec_fn=session)

    def send(self, data):
        self.input_bytes += len(data)
        pending = memoryview(data)
        deadline = time.monotonic() + 30
        os.set_blocking(self.master, False)
        try:
            while pending:
                try:
                    written = os.write(self.master, pending[:4096])
                    pending = pending[written:]
                except BlockingIOError:
                    pass
                self.pump(0.01)
                if pending:
                    assert self.process.poll() is None, (self.process.returncode, bytes(self.output[-4000:]))
                    assert time.monotonic() < deadline, "terminal input remained blocked"
        finally:
            os.set_blocking(self.master, True)

    def pump(self, duration=0.05):
        if select.select([self.master], [], [], duration)[0]:
            try:
                data = os.read(self.master, 65536)
            except OSError:
                data = b""
            self.tty_bytes += len(data)
            self.output.extend(data)
            for match in re.finditer(rb"mosh-rs(?:-server)?: diagnostics: ([^\r\n]+)[\r\n]", self.output[-8192:]):
                self.diagnostic_files.add(Path(os.fsdecode(match[1])))
            DIAGNOSTIC_FILES.update(self.diagnostic_files)
            for path in self.diagnostic_files:
                if path.exists():
                    snapshot = Path(self.diagnostic_snapshot_dir.name) / (path.parent.name + "-" + path.name)
                    shutil.copyfile(path, snapshot)
                    self.diagnostic_snapshots[path] = snapshot
        if self.closing:
            self.output = self.output[-4096:]
        else:
            assert len(self.output) < 4 * 1024 * 1024, f"CLI output exceeded fixture limit: {bytes(self.output[-1000:])!r}"

    def until(self, marker, timeout=15, start=0):
        deadline = time.monotonic() + timeout
        while marker not in self.output[start:]:
            self.pump()
            if self.process.poll() is not None:
                raise AssertionError(f"CLI exited {self.process.returncode} before {marker!r}: {bytes(self.output[-4000:])!r}")
            if time.monotonic() > deadline:
                raise AssertionError(f"CLI timed out before {marker!r}: {bytes(self.output[-4000:])!r}")

    def until_timed(self, marker, timeout=15, start=0):
        started = time.monotonic()
        self.until(marker, timeout=timeout, start=start)
        return round((time.monotonic() - started) * 1000, 3)

    def finish(self, code, timeout=10):
        deadline = time.monotonic() + timeout
        while self.process.poll() is None:
            self.pump()
            assert time.monotonic() < deadline, bytes(self.output[-4000:])
        drain_deadline = time.monotonic() + 0.25
        while time.monotonic() < drain_deadline:
            self.pump(0.01)
        assert self.process.returncode == code, (self.process.returncode, bytes(self.output[-4000:]))
        assert termios.tcgetattr(self.master) == self.saved, "local termios was not restored"
        assert b"\x1b[?1049l" in self.output, "alternate screen was not restored"
        self.process_metrics = self.metrics()

    def metrics(self):
        after = resource.getrusage(resource.RUSAGE_CHILDREN)
        return {
            "pid": self.process.pid,
            "returncode": self.process.returncode,
            "wall_ms": round((time.monotonic() - self.started_at) * 1000, 3),
            "user_cpu_ms": round((after.ru_utime - self.rusage_before.ru_utime) * 1000, 3),
            "system_cpu_ms": round((after.ru_stime - self.rusage_before.ru_stime) * 1000, 3),
            "max_rss_delta": max(0, after.ru_maxrss - self.rusage_before.ru_maxrss),
            "max_rss_unit": "bytes" if sys.platform == "darwin" else "kilobytes",
            "input_bytes": self.input_bytes,
            "tty_bytes": self.tty_bytes,
            "window": {"rows": 24, "cols": 80},
        }

    def close(self):
        self.closing = True
        if self.process.poll() is None:
            self.process.terminate()
            deadline = time.monotonic() + 3
            while self.process.poll() is None and time.monotonic() < deadline:
                self.pump()
            if self.process.poll() is None:
                self.process.kill()
                deadline = time.monotonic() + 3
                while self.process.poll() is None and time.monotonic() < deadline:
                    self.pump()
        os.close(self.master)
        os.close(self.slave)
        self.diagnostic_snapshot_dir.cleanup()


def cleanup(state):
    if Path(state).exists():
        for pid in json.loads(Path(state).read_text()).values():
            try:
                os.kill(pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
    if Path(state + ".proxy").exists():
        try:
            os.kill(int(Path(state + ".proxy").read_text()), signal.SIGTERM)
        except ProcessLookupError:
            pass


def verify_image_paste(bin_dir, temporary, network=True, evidence_dir=None):
    script = str(Path(__file__).resolve())
    client = str(bin_dir / "mosh-rs")
    server = str(bin_dir / "mosh-rs-server")
    fixtures = Path(temporary) / "image sources"
    fixtures.mkdir()
    simple = Path(temporary) / "single.png"
    first = fixtures / "中文 单'图.png"
    second = fixtures / "second image.png"
    data = image_png(seed=74)
    other = image_png(3, 2, seed=75)
    simple.write_bytes(data)
    first.write_bytes(data)
    second.write_bytes(other)
    literal_directory = Path(temporary) / "literal-paths"
    literal_directory.mkdir()
    literal_sources = []
    for filename, alias in [("rock'n'roll.png", "rocknroll.png"), ('say"hello".png', "sayhello.png"),
                            ("slash\\name.png", "slashname.png"), ("cost$5(1)&semi;.png", None)]:
        source = literal_directory / filename
        source.write_bytes(data)
        if alias is not None:
            (literal_directory / alias).write_bytes(other)
        literal_sources.append(source)
    long_expected = []
    for index in range(8):
        directory = Path(temporary) / "long-paths" / str(index)
        filename = f"image-{index}.png"
        padding = 750 - len(os.fsencode(directory)) - len(filename) - 5
        lengths = [padding // 4 + int(part < padding % 4) for part in range(4)]
        assert all(2 <= length < 255 for length in lengths), "temporary directory is too long for the path fixture"
        for part, length in enumerate(lengths):
            directory /= str(part) + "-" + "d" * (length - 2)
        directory.mkdir(parents=True)
        source = directory / filename
        assert len(os.fsencode(source)) == 750
        content = image_png(index + 2, 2, seed=index + 120)
        source.write_bytes(content)
        long_expected.append((source, content, [index + 2, 2]))
    long_expression = " ".join(str(source) for source, _, _ in long_expected)
    assert len(os.fsencode(long_expression)) > 4096
    long_command = " && ".join(str(source) for source, _, _ in long_expected)
    facts = {"cases": [], "rejections": [], "native_clipboard": "not exercised by this automated PTY matrix"}

    def session(name, proxy=False, options=None, extra_env=None, kitty=False):
        state = str(Path(temporary) / ("image-" + name + ".json"))
        if kitty:
            Path(state + ".kitty").touch()
        target = server
        if proxy:
            wrapper = Path(temporary) / ("image-proxy-" + name)
            wrapper.write_text(f"#!{sys.executable}\nimport runpy,sys\nsys.argv={[script, '--proxy', server, state]!r}\nrunpy.run_path({script!r},run_name='__main__')\n")
            wrapper.chmod(0o700)
            target = str(wrapper)
        process = TerminalProcess([client, "--local", "--server", target, "--predict", "never",
                                   *(options or []), "--", sys.executable, script, "--remote", "image-paste", state],
                                  extra_env)
        try:
            process.until(b"IMAGE_PASTE_READY")
            if kitty:
                process.until(b"IMAGE_PASTE_KITTY_READY")
        except BaseException:
            process.close()
            cleanup(state)
            raise
        return process, state

    def paste(text):
        return b"\x1b[200~" + text.encode() + b"\x1b[201~"

    def received(state):
        return Path(state + ".received").read_bytes()

    def observed(state):
        return json.loads(Path(state + ".observed").read_text())

    def wait_received(process, state, expected, timeout=15):
        deadline = time.monotonic() + timeout
        while received(state) != expected:
            actual = received(state)
            assert expected.startswith(actual), ("image input order/content changed", actual[-1500:], expected[-1500:])
            process.pump(0.02)
            assert process.process.poll() is None, bytes(process.output[-4000:])
            assert time.monotonic() < deadline, ("image input did not arrive", actual[-1500:], expected[-1500:])

    def uploaded(process, state, expression, expected, tail=b"\r", timeout=20):
        before = received(state)
        index = len(observed(state)) + 1
        process.send(paste(expression) + tail)
        process.until(f"IMAGE_PASTE_{index}_OK".encode(), timeout=timeout)
        record = observed(state)[-1]
        assert record["text"] != expression, ("local image paste reached the server without uploading", record)
        paths = shlex.split(record["text"])
        assert len(record["files"]) == len(expected), record
        for item, (source, content, dimensions) in zip(record["files"], expected):
            assert item["path"] != str(source), ("local image path reached the server without uploading", item)
            assert item["path"] not in [str(simple), str(first), str(second)], item
            assert "error" not in item, item
            assert item["sha256"] == hashlib.sha256(content).hexdigest(), item
            assert item["bytes"] == len(content) and item["dimensions"] == dimensions, item
            assert item["mode"] & 0o077 == 0 and item["directory_mode"] & 0o077 == 0, item
            assert Path(item["path"]).is_file(), item
        assert paths == [item["path"] for item in record["files"]], record
        wait_received(process, state, before + paste(record["text"]) + tail, timeout=timeout)
        facts["cases"].append({"case": expression, "remote": record})
        return paths

    def finish(process, state, paths):
        process.send(b"finish\r")
        process.until(b"IMAGE_PASTE_DONE")
        process.finish(9)
        deadline = time.monotonic() + 5
        while any(Path(path).exists() for path in paths):
            process.pump(0.02)
            assert time.monotonic() < deadline, ("session exit kept uploaded images", paths)

    process, state = session("paths")
    paths = set()
    try:
        uploaded_simple = uploaded(process, state, str(simple), [(simple, data, [2, 2])], tail=b"\rafter-image\r")
        paths.update(uploaded_simple)
        multiple = uploaded(process, state, shlex.quote(str(first)) + " " + shlex.quote(str(second)),
                            [(first, data, [2, 2]), (second, other, [3, 2])])
        assert multiple[0] == uploaded_simple[0], "identical image bytes created a second remote path"
        paths.update(multiple)
        escaped = "".join("\\" + char if char in " \t\\'\"" else char for char in str(first))
        assert uploaded(process, state, escaped, [(first, data, [2, 2])]) == uploaded_simple
        assert uploaded(process, state, first.as_uri(), [(first, data, [2, 2])]) == uploaded_simple
        assert uploaded(process, state, str(first), [(first, data, [2, 2])]) == uploaded_simple
        for source in literal_sources:
            assert uploaded(process, state, str(source), [(source, data, [2, 2])]) == uploaded_simple
            assert uploaded(process, state, shlex.quote(str(source)), [(source, data, [2, 2])]) == uploaded_simple
        paths.update(uploaded(process, state, long_expression, long_expected))
        ordinary = fixtures / "notes.txt"
        ordinary.write_text("ordinary file")
        for text in ["ordinary text with /tmp/example.png inside", str(ordinary), "/not-a-local-file/document.txt",
                     str(simple) + " && " + str(second), long_command]:
            before = received(state)
            index = len(observed(state)) + 1
            process.send(paste(text) + b"\r")
            process.until(f"IMAGE_PASTE_{index}_OK".encode())
            assert observed(state)[-1]["text"] == text, "ordinary paste was rewritten"
            wait_received(process, state, before + paste(text) + b"\r")
        missing = fixtures / "missing.png"
        damaged = fixtures / "damaged.png"
        damaged.write_bytes(b"not a PNG image")
        oversized = fixtures / "oversized.png"
        with oversized.open("wb") as output:
            output.write(data)
            output.seek(16 * 1024 * 1024)
            output.write(b"x")
        directory = fixtures / "directory.png"
        directory.mkdir()
        symlink = fixtures / "symlink.png"
        symlink.symlink_to(simple)
        rejected_expressions = [shlex.quote(str(path)) for path in [missing, damaged, oversized, directory, symlink]]
        rejected_expressions.extend([str(fixtures / "missing'quote.png"), str(fixtures / 'missing"quote.png')])
        rejected_expressions.append(" ".join([shlex.quote(str(simple))] * 9))
        for expression in rejected_expressions:
            before = received(state)
            count = len(observed(state))
            start = len(process.output)
            process.send(paste(expression) + b"\r")
            process.until(b"Image paste failed", start=start)
            deadline = time.monotonic() + 0.2
            while time.monotonic() < deadline:
                process.pump(0.02)
            assert received(state) == before and len(observed(state)) == count, "failed image leaked input or Enter"
            process.send(b"\x1b")
            deadline = time.monotonic() + 0.15
            while time.monotonic() < deadline:
                process.pump(0.02)
            process.send(b"after-failure\r")
            wait_received(process, state, before + b"after-failure\r")
            facts["rejections"].append(expression)
        finish(process, state, paths)
    finally:
        process.close()
        cleanup(state)
    print("CLI image paths: single/multiple PNG, Chinese/spaces/quotes, escaped path, file URI, exact pixels/hash, ordered Enter, digest reuse, text passthrough, failure recovery and session cleanup passed", flush=True)

    process, state = session("disabled", options=["--no-image-paste"])
    try:
        expression = shlex.quote(str(first))
        process.send(paste(expression) + b"\r")
        process.until(b"IMAGE_PASTE_1_OK")
        assert observed(state)[0]["text"] == expression
        wait_received(process, state, paste(expression) + b"\r")
        finish(process, state, [])
    finally:
        process.close()
        cleanup(state)
    print("CLI --no-image-paste preserved the original local path bytes", flush=True)

    process, state = session("kitty-recovery", kitty=True)
    try:
        x_press = b"\x1b[88;1:1u"
        for modifiers in [1, 65, 129, 193]:
            before = received(state)
            start = len(process.output)
            process.send(paste(shlex.quote(str(missing))) + b"\r")
            process.until(b"Image paste failed", start=start)
            assert received(state) == before, "failed image leaked input with Kitty enabled"
            recovery = b"".join(f"\x1b[27;{modifiers}:{phase}u".encode() for phase in [1, 2, 3])
            process.send(recovery + x_press)
            wait_received(process, state, before + x_press)
        Path(state + ".kitty").unlink()
        process.until(b"IMAGE_PASTE_LEGACY_READY")
        process.send(b"\r")
        finish(process, state, [])
        facts["kitty_recovery"] = {"escape_modifiers": [1, 65, 129, 193], "remote_press": x_press.hex()}
    finally:
        process.close()
        cleanup(state)
    print("CLI Kitty image failure recovery consumed Escape press/repeat/release with Caps Lock and Num Lock; only the following X press reached the PTY", flush=True)

    if sys.platform.startswith("linux"):
        shim_dir = Path(temporary) / "image-clipboard-shim"
        shim_dir.mkdir()
        clipboard = shim_dir / "clipboard.json"
        shim = shim_dir / "wl-paste"
        shim.write_text(f"""#!{sys.executable}
import json,sys
from pathlib import Path
item=json.loads(Path({str(clipboard)!r}).read_text())
types={{'png':'image/png','files':'text/uri-list','text':'text/plain'}}
if '--list-types' in sys.argv:
    print(types[item['kind']])
elif item['kind']=='png':
    sys.stdout.buffer.write(Path(item['path']).read_bytes())
elif item['kind']=='files':
    print(Path(item['path']).as_uri())
else:
    print('ordinary clipboard text')
""")
        shim.chmod(0o700)
        clipboard.write_text(json.dumps({"kind": "png", "path": str(simple)}))
        process, state = session("clipboard-shim", extra_env={"PATH": str(shim_dir) + os.pathsep + os.environ["PATH"],
                                                            "WAYLAND_DISPLAY": "mosh-image-test"})
        local_paths = set()
        try:
            for kind, source, content, dimensions in [("png", simple, data, [2, 2]), ("files", second, other, [3, 2])]:
                clipboard.write_text(json.dumps({"kind": kind, "path": str(source)}))
                before = received(state)
                index = len(observed(state)) + 1
                process.send(b"\x16\r")
                process.until(f"IMAGE_PASTE_{index}_OK".encode())
                record = observed(state)[-1]
                assert len(record["files"]) == 1, record
                item = record["files"][0]
                assert item["path"] != str(source) and "error" not in item, item
                assert item["sha256"] == hashlib.sha256(content).hexdigest() and item["dimensions"] == dimensions, item
                wait_received(process, state, before + paste(record["text"]) + b"\r")
                local_paths.add(item["path"])
            clipboard.write_text(json.dumps({"kind": "text"}))
            before = received(state)
            process.send(b"\x16text-clipboard\r")
            wait_received(process, state, before + b"\x16text-clipboard\r")
            finish(process, state, local_paths)
        finally:
            process.close()
            cleanup(state)
        facts["clipboard_simulation"] = "wl-paste PATH shim, not native clipboard"
        print("CLI simulated Wayland clipboard: PNG, file URI and non-image Ctrl-V passthrough passed; native clipboard not tested here", flush=True)

    if network:
        def relay_profile(state, profile):
            updated = Path(state + ".profile.new")
            updated.write_text(json.dumps(profile))
            updated.replace(state + ".profile")

        large = Path(temporary) / "reconnect.png"
        large_data = image_png(512, 512, seed=91)
        large.write_bytes(large_data)
        process, state = session("reconnect", proxy=True)
        try:
            original_processes = json.loads(Path(state).read_text())
            profile = {"bandwidth_bps": 512_000, "delay_ms": 10}
            relay_profile(state, profile)
            deadline = time.monotonic() + 5
            while True:
                process.pump(0.02)
                stats = json.loads(Path(state + ".stats").read_text()) if Path(state + ".stats").exists() else {}
                if stats.get("profile") == profile:
                    break
                assert time.monotonic() < deadline, "image relay did not install bandwidth limit"
            sent_before = stats["up"]["forwarded_bytes"]
            process.send(paste(str(large)) + b"\r")
            deadline = time.monotonic() + 10
            while True:
                process.pump(0.02)
                stats = json.loads(Path(state + ".stats").read_text())
                if stats["up"]["forwarded_bytes"] - sent_before >= 64 * 1024:
                    break
                assert process.process.poll() is None, bytes(process.output[-4000:])
                assert time.monotonic() < deadline, "image upload did not start through the relay"
            assert received(state) == b"", "image was committed before the mid-upload outage"
            Path(state + ".drop").touch()
            large.write_bytes(other)
            relay_profile(state, {})
            deadline = time.monotonic() + 22
            while time.monotonic() < deadline:
                process.pump(0.05)
                assert process.process.poll() is None, bytes(process.output[-4000:])
                assert received(state) == b"", "image input crossed a UDP blackout"
            Path(state + ".drop").unlink()
            process.until(b"IMAGE_PASTE_1_OK", timeout=45)
            record = observed(state)[0]
            item, = record["files"]
            assert item["path"] != str(large) and "error" not in item, item
            assert item["sha256"] == hashlib.sha256(large_data).hexdigest() and item["dimensions"] == [512, 512], item
            wait_received(process, state, paste(record["text"]) + b"\r", timeout=30)
            assert json.loads(Path(state).read_text()) == original_processes, "image reconnect replaced the remote command"
            assert len(observed(state)) == 1, "image paste repeated after reconnect"
            large.write_bytes(large_data)
            assert uploaded(process, state, str(large), [(large, large_data, [512, 512])], timeout=30) == [item["path"]]
            finish(process, state, [item["path"]])
            facts["reconnect"] = {"original_processes": original_processes, "remote": record,
                                  "forwarded_before_blackout": stats["up"]["forwarded_bytes"] - sent_before,
                                  "source_changed_during_blackout": True}
        finally:
            process.close()
            cleanup(state)
        print("CLI mid-upload UDP blackout recovered with original command/image bytes, one ordered paste and stable digest path", flush=True)

        process, state = session("cancel", proxy=True)
        try:
            Path(state + ".drop").touch()
            process.send(paste(str(simple)) + b"\r")
            process.send(b"\x1e.")
            process.finish(0)
            assert received(state) == b"", "detached image upload sent a path or Enter"
            os.kill(json.loads(Path(state).read_text())["command"], 0)
        finally:
            process.close()
            cleanup(state)
        print("CLI local detach remained available while image upload was blocked", flush=True)

    if evidence_dir:
        evidence = Path(evidence_dir)
        evidence.mkdir(parents=True, exist_ok=True)
        (evidence / "image-paste.json").write_text(json.dumps(facts, indent=2, ensure_ascii=False) + "\n")


def verify_saturated_input(bin_dir, temporary):
    script = str(Path(__file__).resolve())
    client = str(bin_dir / "mosh-rs")
    server = str(bin_dir / "mosh-rs-server")

    def session(name, mode="wait", proxy=True):
        state = str(Path(temporary) / (name + ".json"))
        target = server
        if proxy:
            wrapper = Path(temporary) / ("proxy-" + name)
            wrapper.write_text(f"#!{sys.executable}\nimport runpy,sys\nsys.argv={[script, '--proxy', server, state]!r}\nrunpy.run_path({script!r},run_name='__main__')\n")
            wrapper.chmod(0o700)
            target = str(wrapper)
        process = TerminalProcess([client, "--local", "--server", target, "--predict", "never", "--",
                                   sys.executable, script, "--remote", mode, state])
        return process, state

    def saturate(process, state):
        Path(state + ".drop").touch()
        for glyph in [b"A", b"B"]:
            process.send(b"\x1b[200~" + glyph * (128 * 1024) + b"\x1b[201~")
        process.until(b"Input not accepted")

    def reclaimed(process, remote):
        deadline = time.monotonic() + 5
        while True:
            living = []
            for pid in remote.values():
                try:
                    os.kill(pid, 0)
                    living.append(pid)
                except ProcessLookupError:
                    pass
            if not living:
                return
            process.pump(0.02)
            assert time.monotonic() < deadline, ("healthy q left a remote process", living)

    for action in ["help", "detach", "suspend", "close", "signal"]:
        process, state = session(action)
        try:
            process.until(b"WAIT_READY")
            saturate(process, state)
            start = len(process.output)
            if action == "help":
                process.send(b"\x1e?")
                process.until(b"q close", start=start)
                assert b"Input not accepted" in process.output[start:], "help hid the refusal"
            elif action == "suspend":
                process.send(b"\x1e\x1a")
                deadline = time.monotonic() + 5
                while True:
                    status = subprocess.run(["ps", "-o", "stat=", "-p", str(process.process.pid)],
                                            text=True, capture_output=True).stdout
                    if "T" in status:
                        break
                    process.pump(0.01)
                    assert time.monotonic() < deadline, "saturated client did not suspend"
                modes = termios.tcgetattr(process.master)
                saved = process.saved.copy()
                modes[3] &= ~getattr(termios, "PENDIN", 0)
                saved[3] &= ~getattr(termios, "PENDIN", 0)
                assert modes == saved, (modes, saved)
                os.kill(process.process.pid, signal.SIGCONT)
            elif action in ["close", "signal"]:
                process.send(b"\x1eq")
                process.until(b"Close unconfirmed", start=start)
                assert process.process.poll() is None, "q must preserve the writer until remote confirmation"
            if action == "signal":
                os.kill(process.process.pid, signal.SIGTERM)
            else:
                process.send(b"\x1e.")
            process.finish(0)
            os.kill(json.loads(Path(state).read_text())["command"], 0)
            if action in ["close", "signal"]:
                restored = process.output.rfind(b"\x1b[?1049l")
                assert b"remote close is unconfirmed" in process.output[restored:], "missing main-screen close warning"
        finally:
            try:
                os.kill(process.process.pid, signal.SIGCONT)
            except ProcessLookupError:
                pass
            process.close()
            cleanup(state)
        print(f"CLI saturated input: {action} preserved local control", flush=True)

    process, state = session("admission", "saturation")
    try:
        process.until(b"SATURATION_READY")
        original = json.loads(Path(state).read_text())
        saturate(process, state)
        process.send(b"REJECTED_CANARY\r\x1e?")
        process.until(b"q close")
        Path(state + ".drop").unlink()
        process.until(b"Input ready", timeout=30)
        process.until(b"SATURATION_ACCEPTED_ONCE", timeout=30)
        assert Path(state + ".accepted").read_text() == str(128 * 1024)
        process.send(b"finish\r")
        process.until(b"SATURATION_DONE")
        process.finish(9)
        assert json.loads(Path(state).read_text()) == original, "recovery replaced the remote process"
    finally:
        process.close()
        cleanup(state)
    print("CLI admission: accepted A arrived exactly once; B/canary were refused and never replayed; low-water resume required fresh finish input", flush=True)

    process, state = session("atomic", "atomic-admission")
    try:
        process.until(b"SATURATION_READY")
        Path(state + ".drop").touch()
        process.send(b"\x1b[200~" + b"A" * (128 * 1024) + b"\x1b[201~")
        process.send(b"\x1b[200~" + b"D" * ATOMIC_SECOND_PASTE_BYTES + b"\x1b[201~")
        process.send(b"\x1ez")
        process.until(b"Input not accepted")
        Path(state + ".drop").unlink()
        process.until(b"Input ready", timeout=30)
        process.until(b"SATURATION_ACCEPTED_ONCE", timeout=30)
        process.send(b"finish\r")
        process.until(b"SATURATION_DONE")
        process.finish(9)
    finally:
        process.close()
        cleanup(state)
    print("CLI atomic escape admission: neither prefix nor unknown suffix reached the remote at a one-key budget boundary", flush=True)

    process, state = session("paste", "paste-refusal", proxy=False)
    try:
        process.until(b"SATURATION_READY")
        process.send(b"\x1b[200~" + b"a" * (128 * 1024) + b"\x1e.\x1eq\x1e\x1a\x1b[201~")
        process.until(b"Input not accepted: too large")
        process.send(b"\x1b[200~\xff\x1b[201~v")
        process.until(b"Paste not accepted: invalid UTF-8")
        process.until(b"PASTE_TAIL_OK")
        assert Path(state + ".tail").read_text() == "v"
        start = len(process.output)
        process.send(b"\x1b[200~" + b"\x00" * (128 * 1024) + b"\x1b[201~")
        process.until(b"Input not accepted: too large", start=start)
        process.send(b"finish\r")
        process.until(b"SATURATION_DONE")
        process.finish(9)
    finally:
        process.close()
        cleanup(state)
    print("CLI paste: oversized, invalid UTF-8 and JSON-expanded paste refused without body controls; same-send valid tail arrived and rejection remained visible", flush=True)

    process, state = session("unfinished-paste", proxy=False)
    try:
        process.until(b"WAIT_READY")
        process.send(b"\x1b[200~" + b"a" * (128 * 1024 + 1) + b"\x1e.\x1eq")
        process.until(b"Input not accepted: too large")
        assert process.process.poll() is None
        os.kill(process.process.pid, signal.SIGTERM)
        process.finish(0)
        os.kill(json.loads(Path(state).read_text())["command"], 0)
    finally:
        process.close()
        cleanup(state)
    print("CLI unfinished oversized paste ignored body escapes and remained locally interruptible by TERM", flush=True)

    process, state = session("healthy-close", proxy=False)
    try:
        process.until(b"WAIT_READY")
        remote = json.loads(Path(state).read_text())
        process.send(b"\x1eq")
        process.finish(129)
        assert b"remote close is unconfirmed" not in process.output
        reclaimed(process, remote)
    finally:
        process.close()
        cleanup(state)
    print("CLI healthy q confirmed Exit, restored the terminal, and reclaimed worker/command", flush=True)

    process, state = session("close-after-input", "close-after-input", proxy=False)
    try:
        process.until(b"CLOSE_INPUT_READY")
        remote = json.loads(Path(state).read_text())
        process.send(b"\x1b[200~" + b"A" * (128 * 1024) + b"\x1b[201~\x1eq")
        process.until(b"Close unconfirmed")
        deadline = time.monotonic() + 0.5
        while time.monotonic() < deadline:
            process.pump(0.02)
            assert process.process.poll() is None, "q closed before accepted PTY writes could commit"
            os.kill(remote["command"], 0)
        assert not Path(state + ".progress").exists()
        Path(state + ".read").touch()
        process.finish(129)
        assert int(Path(state + ".progress").read_text()) >= 64 * 1024
        reclaimed(process, remote)
    finally:
        process.close()
        cleanup(state)
    print("CLI q waited for accepted input's PTY commit before confirming Exit and reclaiming worker/command", flush=True)


def verify_job_control(command, state, inspect_session=None, cleanup_session=cleanup):
    shell_path = "/bin/zsh" if Path("/bin/zsh").exists() else "/bin/bash"
    shell = TerminalProcess([shell_path, "-f", "-i"] if shell_path.endswith("zsh")
                            else [shell_path, "--noprofile", "--norc", "-i"])
    prompt = b"LOCAL_JOB_PROMPT> "
    client_pid = None
    if inspect_session is None:
        inspect_session = lambda: json.loads(Path(state).read_text())
    try:
        shell.send(b"PS1='LOCAL_JOB_''PROMPT> '; unset PROMPT_COMMAND\n")
        shell.until(prompt)
        shell.pump(0.05)
        prompt_modes = termios.tcgetattr(shell.master)
        start = len(shell.output)
        shell.send(shlex.join(command).encode() + b"\n")
        shell.until(b"JOB_READY", start=start)
        client_pid = os.tcgetpgrp(shell.master)
        assert client_pid != shell.process.pid
        original_processes = inspect_session()
        shell.send(b"\x1a")
        shell.until(b"REMOTE_CTRL_Z_OK")
        for stage, prefix, pause in [(b"first", b"\x1e\x1a", 0),
                                     (b"second", b"\x1b[94;5u\x1b[94;5:3u\x1b[122;5u", 22),
                                     (b"third", b"\x1e\x1a", 0),
                                     (b"external", None, 0)]:
            start = len(shell.output)
            if prefix is None:
                os.kill(client_pid, signal.SIGSTOP)
            else:
                shell.send(stage + b"\r" + prefix)
            shell.until(prompt, start=start)
            assert os.tcgetpgrp(shell.master) == shell.process.pid
            modes = termios.tcgetattr(shell.master)
            assert modes == prompt_modes, (modes, prompt_modes)
            if stage in [b"first", b"external"]:
                start = len(shell.output)
                shell.send(b"bg\n")
                shell.until(prompt, start=start)
                start = len(shell.output)
                for _ in range(2):
                    os.kill(client_pid, signal.SIGCONT)
                deadline = time.monotonic() + 0.3
                while time.monotonic() < deadline:
                    shell.pump(0.02)
                assert b"\x1b[?1049h" not in shell.output[start:]
                assert b"\x1b_G" not in shell.output[start:]
                assert termios.tcgetattr(shell.master) == prompt_modes
            deadline = time.monotonic() + pause
            while time.monotonic() < deadline:
                shell.pump(0.05)
            if stage == b"third":
                fcntl.ioctl(shell.master, termios.TIOCSWINSZ, struct.pack("HHHH", 12, 60, 600, 240))
            start = len(shell.output)
            shell.send(b"fg\n")
            shell.until(b"JOB_CACHED_TEXT", start=start)
            if prefix is None:
                shell.send(stage + b"\r")
            shell.until(b"JOB_" + stage.upper() + b"_OK", start=start)
            assert os.tcgetpgrp(shell.master) == client_pid
            assert b"\x1b]2;JOB_TITLE\x1b\\" in shell.output[start:]
            assert b"\x1b]7;file:///tmp/mosh-job\x1b\\" in shell.output[start:]
            assert b"\x1b_Ga=t," in shell.output[start:]
            assert b"\x1b[?5h" in shell.output[start:]
            assert shell.output.count(b"\x1b]52;c;am9i\x1b\\") == 1
            assert shell.output.count(b"\x1b]133;A\x1b\\") == 1
            assert inspect_session() == original_processes
            print(f"CLI job-control {stage.decode()} passed with the original session", flush=True)
        start = len(shell.output)
        shell.send(b"final\r")
        shell.until(prompt, start=start)
        assert b"JOB_FINAL_OK" in shell.output[start:]
        assert shell.output.count(b"\x1b[22;0t") == shell.output.count(b"\x1b[23;0t")
        assert shell.output.count(b"\x1b[>31u") == shell.output.count(b"\x1b[<u")
        shell.send(b"exit\n")
        shell.finish(9)
    finally:
        if client_pid is not None:
            try:
                os.kill(client_pid, signal.SIGTERM)
                os.kill(client_pid, signal.SIGCONT)
            except ProcessLookupError:
                pass
        shell.close()
        cleanup_session(state)
    print("CLI suspend/bg/fg, long suspension, cached graphics/metadata, effects once, queued keys once, resize and termios passed", flush=True)


def verify_background_exit(command, state, termination):
    shell_path = "/bin/zsh" if Path("/bin/zsh").exists() else "/bin/bash"
    shell = TerminalProcess([shell_path, "-f", "-i"] if shell_path.endswith("zsh")
                            else [shell_path, "--noprofile", "--norc", "-i"])
    prompt = b"LOCAL_BACKGROUND_PROMPT> "
    client_pid = None
    try:
        shell.send(b"PS1='LOCAL_BACKGROUND_''PROMPT> '; unset PROMPT_COMMAND\n")
        shell.until(prompt)
        shell.send(shlex.join(command).encode() + b"\n")
        shell.until(b"WAIT_READY")
        client_pid = os.tcgetpgrp(shell.master)
        original_processes = json.loads(Path(state).read_text())
        start = len(shell.output)
        shell.send(b"\x1e\x1a")
        shell.until(prompt, start=start)
        start = len(shell.output)
        shell.send(b"bg\n")
        shell.until(prompt, start=start)
        start = len(shell.output)
        os.kill(client_pid, termination)
        deadline = time.monotonic() + 5
        while True:
            shell.pump(0.02)
            try:
                os.kill(client_pid, 0)
            except ProcessLookupError:
                break
            assert time.monotonic() < deadline, "background client did not exit"
        assert b"\x1b[?1049h" not in shell.output[start:]
        assert b"\x1b[23;0t" not in shell.output[start:]
        for pid in original_processes.values():
            os.kill(pid, 0)
        shell.send(b"exit 0\n")
        shell.finish(0)
    finally:
        if client_pid is not None:
            try:
                os.kill(client_pid, signal.SIGTERM)
                os.kill(client_pid, signal.SIGCONT)
            except ProcessLookupError:
                pass
        shell.close()
        cleanup(state)


def verify_legacy_input(bin_dir, temporary, evidence_dir=None):
    script = str(Path(__file__).resolve())
    client, server = str(bin_dir / "mosh-rs"), str(bin_dir / "mosh-rs-server")
    state = str(Path(temporary) / "legacy-input.json")
    process = TerminalProcess([client, "--local", "--server", server, "--predict", "never", "--",
                               sys.executable, script, "--remote", "legacy-input", state])
    facts = []
    observed = Path(state + ".received")

    def pump_for(duration):
        deadline = time.monotonic() + duration
        while time.monotonic() < deadline:
            process.pump(min(0.01, max(0, deadline - time.monotonic())))
            assert process.process.poll() is None, bytes(process.output[-4000:])

    def confirmed(name):
        process.until(b"LEGACY_" + name.encode() + b"_OK")
        facts.append({"case": name, "received_bytes": observed.stat().st_size,
                      "tty_bytes": len(process.output)})

    def timeout():
        start = len(process.output)
        process.send(b"\x1b[12;")
        process.until(b"Input sequence timed out", timeout=3, start=start)

    try:
        process.until(b"LEGACY_INPUT_READY")
        original = json.loads(Path(state).read_text())
        for name, key in [("ESCAPE", b"\x1b"), ("BRACKET", b"\x1b["), ("SS3", b"\x1bO")]:
            process.send(key)
            confirmed(name)
        process.send(b"\x1b[")
        pump_for(0.08)
        process.send(b"x")
        confirmed("LATE")
        process.send(b"\x1b[42~\x1b[43~\x1b[44~\x1b[45~\x1b[[A\x1b[[B\x1b[[C\x1b[[D\x1b[[E")
        confirmed("FUNCTIONS")
        process.send(b"\x1b[E\x1bOE\x1bOX")
        confirmed("KEYPAD")
        for profile in ("XTERM", "RXVT"):
            for name, xterm, rxvt in LEGACY_SHIFT_KEYS:
                process.send(xterm if profile == "XTERM" else rxvt)
                confirmed(f"{profile}_{name}")
        process.send(b"\x1bOa|\x1bOd|")
        confirmed("RXVT_CTRL")
        process.send(b"\x1b[23$|\x1b[24$|\x1b[11^|\x1b[23@|")
        confirmed("RXVT_FUNCTIONS")
        process.send(b"\x1b[4;1$")
        process.send(b"y\x1b[?4;1$y|live-reply\r")
        confirmed("RXVT_REPLY")
        for name, prefix, tail, expected in LEGACY_RXVT_DELAYED:
            before = observed.read_bytes()
            assert expected.startswith(b"|")
            process.send(expected[:1])
            deadline = time.monotonic() + 3
            while observed.read_bytes() != before + expected[:1]:
                process.pump(0.01)
                assert process.process.poll() is None
                assert time.monotonic() < deadline, "accepted input did not clear the prior notice"
            before += expected[:1]
            start = len(process.output)
            process.send(prefix)
            process.until(b"Input sequence timed out", timeout=3, start=start)
            process.send(tail)
            pump_for(0.05)
            assert observed.read_bytes() == before, (name, "late prefix or reply reached the PTY")
            process.send(expected[1:])
            confirmed(name)
        process.send(b"\xe4")
        pump_for(0.08)
        process.send(b"\xb8\xad")
        confirmed("UTF8")
        process.send(b"\x1b[97;1:1u\x1b[97;1:2u\x1b[97;1:3u")
        confirmed("PHASES")
        before = observed.read_bytes()
        timeout()
        process.send(b"R")
        pump_for(0.05)
        assert observed.read_bytes() == before, "late CSI final escaped rejection"
        process.send(b"after-timeout\r")
        confirmed("TIMEOUT")
        before = observed.read_bytes()
        timeout()
        process.send(b"1" * 8192)
        start = len(process.output)
        process.send(b"\x1e?")
        process.until(b"Ctrl-^ then . detach", start=start)
        assert observed.read_bytes() == before, "discarded CSI or management key reached the PTY"
        process.send(b"after-recovery\r")
        confirmed("RECOVERY")
        before = observed.read_bytes()
        timeout()
        start = len(process.output)
        process.send(b"\x1b[94;5u\x1b[63u")
        process.until(b"Ctrl-^ then . detach", start=start)
        assert observed.read_bytes() == before, "Kitty recovery escaped local management"
        process.send(b"after-kitty\r")
        confirmed("KITTY_RECOVERY")
        process.send(b"\x1b[24;12R\x1b[?1;2c\x1b[4;1$y\x1b]52;c;YQ==\x1b\\"
                     b"\x1bP\x1eq\x1b\\\x1b_\x1e.\x1b\\filtered\r")
        confirmed("FILTERED")
        start = len(process.output)
        process.send(b"\x1b[12;")
        os.kill(process.process.pid, signal.SIGSTOP)
        time.sleep(0.2)
        resumed_at = time.monotonic()
        os.kill(process.process.pid, signal.SIGCONT)
        process.until(b"Input sequence timed out", timeout=3, start=start)
        facts.append({"case": "SIGCONT", "notice_after_resume": time.monotonic() - resumed_at})
        process.send(b"Rafter-suspend\r")
        confirmed("SUSPEND")
        process.until(b"LEGACY_APPLICATION_READY")
        process.send(b"\x1bOX\x1bOE")
        confirmed("APPLICATION")
        process.until(b"LEGACY_KITTY_READY")
        process.send(b"\x1b[42~\x1b[[A\x1bOX\x1b[97;1:1u\x1b[97;1:2u\x1b[97;1:3u")
        confirmed("KITTY")
        process.send(b"".join(rxvt for _, _, rxvt in LEGACY_SHIFT_KEYS)
                     + b"\x1bOa|\x1bOd|\x1b[23$|\x1b[24$|\x1b[11^|\x1b[23@|")
        confirmed("RXVT_KITTY")
        process.until(b"LEGACY_INPUT_DONE")
        process.finish(9)
        assert observed.read_bytes() == b"".join(expected for _, expected in LEGACY_INPUT_EXPECTED)
        assert json.loads(Path(state).read_text()) == original, "legacy input replaced the command"
        print("CLI legacy input exact bytes, rxvt modifiers, deadlines, late tails, Linux/F21/keypad, UTF-8, Kitty, filters, management recovery and SIGCONT passed "
              + json.dumps({"received_bytes": observed.stat().st_size, "cases": facts}, sort_keys=True), flush=True)
    finally:
        if evidence_dir is not None:
            output = evidence_dir / "legacy-input"
            output.mkdir(parents=True, exist_ok=True)
            (output / "complete.tty").write_bytes(process.output)
            (output / "cases.json").write_text(json.dumps(facts, indent=2) + "\n")
            if observed.exists():
                (output / "received.bin").write_bytes(observed.read_bytes())
        process.close()
        cleanup(state)


def verify_combining(bin_dir, temporary, evidence_dir=None, core_example=None):
    script = str(Path(__file__).resolve())
    client, server = str(bin_dir / "mosh-rs"), str(bin_dir / "mosh-rs-server")
    replay = core_example or (bin_dir / "examples" / "verify_core")
    assert replay.is_file(), "build the verify_core example before CLI combining verification"
    run = evidence_dir / "combining" if evidence_dir is not None else Path(temporary) / "combining-evidence"
    run.mkdir(parents=True, exist_ok=True)
    state = str(Path(temporary) / "combining.json")
    process = TerminalProcess([client, "--local", "--server", server, "--predict", "never", "--",
                               sys.executable, script, "--remote", "combining", state])
    facts = {"client": process.process.pid, "cases": [],
             "limits": "Actual PTY and CLI transcript roundtrip; native font/terminal visuals unverified"}
    try:
        start = 0
        for name, _ in COMBINING_CASES:
            process.until(b"\x1b]2;COMBINING_" + name.encode() + b"\x1b\\", start=start)
            deadline = time.monotonic() + 0.1
            while time.monotonic() < deadline:
                process.pump(0.01)
            remote = json.loads(Path(state).read_text())
            if "remote" not in facts:
                facts["remote"] = remote
            assert remote == facts["remote"], "combining replaced the remote command"
            transcript = run / (name + ".tty")
            transcript.write_bytes(process.output)
            result = subprocess.run([str(replay), "--combining-transcript", str(transcript), name],
                                    text=True, capture_output=True)
            (run / (name + ".replay.log")).write_text(result.stdout + result.stderr)
            assert result.returncode == 0, (name, result.stdout, result.stderr)
            facts["cases"].append(json.loads(result.stdout))
            start = len(process.output)
            process.send(b"next\r")
        process.finish(9)
        expected = [{"case": name, "hex": chunk.hex()} for name, chunks in COMBINING_CASES
                    for chunk in [*chunks, b"\x1b]2;COMBINING_" + name.encode() + b"\x1b\\"]]
        assert json.loads(Path(state + ".chunks").read_text()) == expected
        assert Path(state + ".raw").read_bytes() == b"".join(bytes.fromhex(chunk["hex"]) for chunk in expected)
        assert Path(state + ".received").read_bytes() == b"next\r" * len(COMBINING_CASES)
        facts["passed"] = True
        print("CLI combining: nine exact cell/width/cursor roundtrips, raw UTF-8 chunks and stable remote PID passed; native visuals unverified", flush=True)
    except Exception as error:
        facts["error"] = str(error)
        raise
    finally:
        (run / "complete.tty").write_bytes(process.output)
        (run / "cases.json").write_text(json.dumps(facts, indent=2) + "\n")
        for suffix, filename in [("", "pids.json"), (".raw", "remote.raw"), (".chunks", "remote-chunks.json"),
                                 (".received", "received.bin")]:
            path = Path(state + suffix)
            if path.exists():
                (run / filename).write_bytes(path.read_bytes())
        process.close()
        cleanup(state)


def verify_soft_wrap(bin_dir, temporary, evidence_dir=None, display_example=None):
    script = str(Path(__file__).resolve())
    client, server = str(bin_dir / "mosh-rs"), str(bin_dir / "mosh-rs-server")
    replay = display_example or (bin_dir / "examples" / "verify_display")
    assert replay.is_file(), "build verify_display before CLI soft-wrap verification"
    run = evidence_dir / "soft-wrap" if evidence_dir is not None else Path(temporary) / "soft-wrap-evidence"
    run.mkdir(parents=True, exist_ok=True)
    state = str(Path(temporary) / "soft-wrap.json")
    wrapper = Path(temporary) / "soft-wrap-proxy"
    wrapper.write_text(f"#!{sys.executable}\nimport runpy,sys\nsys.argv={[script, '--proxy', server, state]!r}\nrunpy.run_path({script!r},run_name='__main__')\n")
    wrapper.chmod(0o700)
    process = TerminalProcess([client, "--local", "--server", str(wrapper), "--predict", "never", "--graphics", "none",
                               "--", sys.executable, script, "--remote", "soft-wrap", state])
    facts = {"client": process.process.pid, "cases": [], "native_selection_clipboard": "unverified"}
    resizes = []
    source_resizes = []
    source_cols, source_rows = 80, 24
    viewport_cols, viewport_rows = 80, 24
    stage = 0

    def pump_for(duration):
        deadline = time.monotonic() + duration
        while time.monotonic() < deadline:
            process.pump(0.01)
            assert process.process.poll() is None, bytes(process.output[-2000:])

    def size(cols, rows):
        return {"cols": cols, "rows": rows, "pixel_width": cols * 10, "pixel_height": rows * 20}

    def resize(cols, rows):
        nonlocal viewport_cols, viewport_rows
        resizes.append({"offset": len(process.output), "size": size(cols, rows)})
        viewport_cols, viewport_rows = cols, rows
        fcntl.ioctl(process.slave, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, cols * 10, rows * 20))
        pump_for(0.2)

    def wait_remote_size(cols, rows):
        deadline = time.monotonic() + 15
        while True:
            path = Path(state + ".sizes")
            measured = json.loads(path.read_text()) if path.exists() else []
            if measured and measured[-1] == {"cols": cols, "rows": rows}:
                return measured
            process.pump(0.02)
            assert time.monotonic() < deadline, ("remote resize did not arrive", cols, measured)

    def inspect(name, outgoing, start=0, status=False):
        raw = run / (name + ".remote.raw")
        raw.write_bytes(Path(state + f".{stage}.raw").read_bytes())
        chunks = json.loads(Path(state + ".chunks").read_text())
        source_steps = []
        for source_stage in range(stage + 1):
            recorded = [chunk for chunk in chunks if chunk["case"] == source_stage]
            dimensions = {(chunk["cols"], chunk["rows"]) for chunk in recorded}
            assert len(dimensions) == 1, (source_stage, dimensions)
            cols, rows = dimensions.pop()
            source_file = run / f"source-{source_stage}.raw"
            source_file.write_bytes(Path(state + f".{source_stage}.raw").read_bytes())
            source_steps.append({"size": size(cols, rows), "source_file": str(source_file)})
        source_steps.extend({"size": dimensions} for dimensions in source_resizes)
        transcript = run / (name + ".tty")
        transcript.write_bytes(process.output)
        wraps = [False] * viewport_rows
        if viewport_cols == source_cols:
            for y in outgoing:
                if y + 1 < min(source_rows, viewport_rows):
                    wraps[y] = True
        spec = {"source_steps": source_steps, "resizes": resizes,
                "wraps": wraps, "status": status}
        spec_path = run / (name + ".spec.json")
        spec_path.write_text(json.dumps(spec, indent=2) + "\n")
        result = subprocess.run([str(replay), "--soft-wrap-transcript", str(transcript), str(spec_path)],
                                text=True, capture_output=True)
        (run / (name + ".replay.log")).write_text(result.stdout + result.stderr)
        assert result.returncode == 0, (name, result.stdout, result.stderr)
        measured = json.loads(result.stdout)
        facts["cases"].append({"case": name, "offset": start, "end": len(process.output),
                               "tty_bytes": len(process.output) - start, "reconstructed_frame_bytes": measured["reconstructed_frame_bytes"],
                               "reconstructed_row_metadata_bytes": measured["reconstructed_row_metadata_bytes"], "wraps": wraps})
        assert json.loads(Path(state).read_text()) == facts["remote"], "soft-wrap replaced the remote command"

    try:
        process.until(b"\x1b]2;SOFT_WRAP_0\x1b\\")
        pump_for(0.1)
        facts["remote"] = json.loads(Path(state).read_text())
        inspect("initial", [1, 2])
        for stage, cols, kind, outgoing in [(1, 8, "soft", [1, 2]), (2, 8, "hard", []),
                                             (3, 16, "wide", [1]), (4, 2, "regional", [1]), (5, 32, "soft", [1, 2])]:
            start = len(process.output)
            resize(cols, 8)
            pump_for(0.15)
            source_cols, source_rows = cols, 8
            process.send(b"next\r")
            process.until(b"\x1b]2;SOFT_WRAP_" + str(stage).encode() + b"\x1b\\", start=start)
            pump_for(0.1)
            inspect(f"{kind}-{cols}", outgoing, start)
        wait_remote_size(32, 8)
        Path(state + ".drop").touch()
        pump_for(0.1)
        start = len(process.output)
        process.send(b"\x0c")
        process.until(b"\x1b[2J", start=start)
        pump_for(0.1)
        inspect("outage-ctrl-l", [1, 2], start, True)
        assert Path(state + ".received").read_bytes() == b"next\r" * 5
        start = len(process.output)
        resize(20, 8)
        inspect("outage-resize", [], start, True)
        start = len(process.output)
        os.write(process.slave, b"\x1b[?69h\x1b[2;10s\x1b[2;6r\x1b[?6h")
        process.pump(0.05)
        os.kill(process.process.pid, signal.SIGCONT)
        pump_for(0.2)
        inspect("sigcont-modes", [], start, True)
        Path(state + ".drop").unlink()
        for cols in [20, 32]:
            if cols == 32:
                resize(cols, 8)
            measured = wait_remote_size(cols, 8)
            source_resizes.append(size(cols, 8))
        assert measured == [{"cols": 32, "rows": 8}, {"cols": 20, "rows": 8}, {"cols": 32, "rows": 8}], measured
        deadline = time.monotonic() + 15
        while Path(state + ".received").read_bytes() != b"next\r" * 5 + b"\x0c":
            process.pump(0.02)
            assert time.monotonic() < deadline, "Ctrl-L did not reach original PTY exactly once"
        pump_for(0.2)
        inspect("recovered", [2, 3], status=True)
        facts["passed"] = True
        process.send(b"\x1e.")
        process.finish(0)
        print("CLI soft-wrap: production PTY/UDP, exact cells/styles/cursor/wrap, cached Ctrl-L, resize, SIGCONT modes and original PID passed; native selection/clipboard unverified", flush=True)
    except Exception as error:
        facts["error"] = str(error)
        raise
    finally:
        (run / "complete.tty").write_bytes(process.output)
        (run / "cases.json").write_text(json.dumps(facts, indent=2) + "\n")
        for suffix, name in [("", "pids.json"), (".raw", "remote.raw"), (".chunks", "remote-chunks.json"),
                              (".received", "received.bin"), (".stats", "relay.json"), (".sizes", "remote-sizes.json")]:
            path = Path(state + suffix)
            if path.exists():
                (run / name).write_bytes(path.read_bytes())
        process.close()
        cleanup(state)


def verify_redraw(bin_dir, temporary, evidence_dir=None, display_example=None):
    script = str(Path(__file__).resolve())
    client, server = str(bin_dir / "mosh-rs"), str(bin_dir / "mosh-rs-server")
    replay = display_example or (bin_dir / "examples" / "verify_display")
    assert replay.is_file(), "build the verify_display example before CLI redraw verification"

    def session(name, before_attach=False):
        state = str(Path(temporary) / ("redraw-" + name + ".json"))
        wrapper = Path(temporary) / ("redraw-proxy-" + name)
        wrapper.write_text(f"#!{sys.executable}\nimport runpy,sys\nsys.argv={[script, '--proxy', server, state]!r}\nrunpy.run_path({script!r},run_name='__main__')\n")
        wrapper.chmod(0o700)
        if before_attach:
            Path(state + ".drop").touch()
        process = TerminalProcess([client, "--local", "--server", str(wrapper), "--predict", "never",
                                   "--graphics", "kitty", "--", sys.executable, script, "--remote", "redraw", state])
        return process, state

    def pump_for(process, duration):
        deadline = time.monotonic() + duration
        while time.monotonic() < deadline:
            process.pump(min(0.01, max(0, deadline - time.monotonic())))
            assert process.process.poll() is None, bytes(process.output[-4000:])

    def ready(process):
        for marker in [b"REDRAW_BASE", b"\x1b]52;c;cmVkcmF3", b"\x1b]777;notify;;redraw once", b"\x1b]133;"]:
            process.until(marker)
        pump_for(process, 0.1)

    def inspect(process, run, name, fixed, resized=None):
        transcript = run / (name + ".tty")
        transcript.write_bytes(process.output)
        command = [str(replay), "--redraw-transcript", str(transcript), "fixed" if fixed else "broken"]
        if resized is not None:
            command.extend(map(str, resized))
        result = subprocess.run(command, text=True, capture_output=True)
        (run / (name + ".replay.log")).write_text(result.stdout + result.stderr)
        assert result.returncode == 0, (name, result.stdout, result.stderr)

    def damage(process):
        start = len(process.output)
        os.write(process.slave, b"\x1b_Ga=d,d=A,q=2\x1b\\\x1b[4;1H\x1b[0;38;2;99;88;77mBROKEN!!!!!\x1b[0m\x1b[9;6H")
        process.until(b"BROKEN!!!!!", start=start)

    def local_action(process, run, facts, name, payload, redraws, resized=None):
        damage(process)
        inspect(process, run, name + "-damaged", False, resized)
        start = len(process.output)
        process.send(payload)
        if redraws:
            deadline = time.monotonic() + 5
            while bytes(process.output[start:]).count(b"\x1b[2J") < redraws:
                process.pump(0.01)
                assert process.process.poll() is None, bytes(process.output[-4000:])
                assert time.monotonic() < deadline, (name, "local redraw did not occur")
        pump_for(process, 0.1)
        delta = bytes(process.output[start:])
        assert delta.count(b"\x1b[2J") == redraws, (name, delta)
        for effect in [b"\x07", b"\x1b]52;", b"\x1b]777;", b"\x1b]133;"]:
            assert effect not in delta, (name, "redraw repeated effect", effect)
        if redraws:
            assert b"\x1b]2;REDRAW_TITLE" in delta and b"\x1b]7;file:///tmp/mosh-redraw" in delta
        inspect(process, run, name, bool(redraws), resized)
        facts.append({"case": name, "offset": start, "end": len(process.output), "tty_bytes": len(delta),
                      "full_redraws": redraws, "input_hex": payload.hex(), "effects_replayed": 0})

    def received(process, state, expected):
        path = Path(state + ".received")
        deadline = time.monotonic() + 15
        while not path.exists() or path.read_bytes() != expected:
            process.pump(0.01)
            assert process.process.poll() is None, bytes(process.output[-4000:])
            actual = path.read_bytes() if path.exists() else b""
            assert expected.startswith(actual), ("unexpected remote redraw input", actual, expected)
            assert time.monotonic() < deadline, ("remote redraw input timed out", actual, expected)
        pump_for(process, 0.1)
        assert path.read_bytes() == expected, "redraw input arrived more than once"

    def finish_evidence(process, state, run, facts):
        (run / "complete.tty").write_bytes(process.output)
        (run / "cases.json").write_text(json.dumps(facts, indent=2) + "\n")
        for suffix in [".received", ".stats"]:
            path = Path(state + suffix)
            if path.exists():
                (run / ("received.bin" if suffix == ".received" else "relay.json")).write_bytes(path.read_bytes())
        process.close()
        cleanup(state)

    output = evidence_dir / "redraw" if evidence_dir is not None else Path(temporary) / "redraw-evidence"
    output.mkdir(parents=True, exist_ok=True)
    run = output / "identity"
    run.mkdir(exist_ok=True)
    process, state = session("identity")
    facts = []
    try:
        ready(process)
        original = json.loads(Path(state).read_text())
        inspect(process, run, "initial", True)
        Path(state + ".drop").touch()
        pump_for(process, 0.1)
        relay_before = json.loads(Path(state + ".stats").read_text())
        local_action(process, run, facts, "legacy", b"\x0c", 1)
        assert Path(state + ".received").read_bytes() == b""
        relay_after = json.loads(Path(state + ".stats").read_text())
        assert relay_after["forwarded"] == relay_before["forwarded"]
        assert relay_after["dropped"] > relay_before["dropped"]
        Path(state + ".drop").unlink()
        received(process, state, b"\x0c")
        Path(state + ".kitty").touch()
        process.until(b"REDRAW_KITTY")
        pump_for(process, 0.1)
        Path(state + ".drop").touch()
        pump_for(process, 0.1)
        expected = bytearray(b"\x0c")
        cases = [
            ("press", b"\x1b[108;5:1u", 1, b"\x1b[108;5:1u"),
            ("repeat", b"\x1b[108;5:2u", 1, b"\x1b[108;5:2u"),
            ("release", b"\x1b[108;5:3u", 0, b"\x1b[108;5:3u"),
            ("uppercase", b"\x1b[76;5u", 1, b"\x1b[76;5:1u"),
            ("shift", b"\x1b[108;6u", 1, b"\x1b[108;6:1u"),
            ("caps", b"\x1b[108;69u", 1, b"\x1b[108;69:1u"),
            ("num", b"\x1b[108;133u", 1, b"\x1b[108;133:1u"),
            ("shift-locks", b"\x1b[108;198u", 1, b"\x1b[108;198:1u"),
            ("alt", b"\x1b[108;7u", 0, b"\x1b[108;7:1u"),
            ("super", b"\x1b[108;13u", 0, b"\x1b[108;13:1u"),
            ("hyper", b"\x1b[108;21u", 0, b"\x1b[108;21:1u"),
            ("meta", b"\x1b[108;37u", 0, b"\x1b[108;37:1u"),
            ("plain", b"\x1b[108;1u", 0, b"\x1b[108;1:1u"),
            ("base-only", b"\x1b[120::108;5u", 0, b"\x1b[120::108;5:1u"),
            ("primary-and-text", b"\x1b[108:76:120;5;12:65u", 1, b"\x1b[108:76:120;5:1;12:65u"),
            ("shifted-only", b"\x1b[120:108;5u", 0, b"\x1b[120:108;5:1u"),
            ("text-only", b"\x1b[120;5;12u", 0, b"\x1b[120;5:1;12u"),
            ("paste", b"\x1b[200~\x0c\x1b[201~", 0, b"\x0c"),
            ("unknown-suffix", b"\x1e\x0c", 1, b"\x1b[94;5:1u\x1b[108;5:1u"),
            ("independent", b"\x1b[108;5:1u\x1b[108;5:2u", 2, b"\x1b[108;5:1u\x1b[108;5:2u"),
            ("same-group", b"\x1b[94::108;5u\x1b[108::108;5:2u\x1b[108::108;5:2u\x1b[120;1u", 1,
             b"\x1b[94::108;5:1u\x1b[108::108;5:2u\x1b[108::108;5:2u\x1b[120;1:1u"),
            ("help-empty", b"\x1e?\x1b[94;5:3u\x1b[63;1:3u", 0, b""),
        ]
        for name, payload, redraws, remote in cases:
            local_action(process, run, facts, name, payload, redraws)
            expected.extend(remote)
            assert Path(state + ".received").read_bytes() == b"\x0c", "input crossed blocked UDP relay"
        resize_offset = len(process.output)
        fcntl.ioctl(process.slave, termios.TIOCSWINSZ, struct.pack("HHHH", 12, 64, 640, 240))
        process.until(b"\x1b[?2026l", start=resize_offset)
        pump_for(process, 0.1)
        delta = bytes(process.output[resize_offset:])
        assert delta.count(b"\x1b[2J") == 1, ("sigwinch", delta)
        for effect in [b"\x07", b"\x1b]52;", b"\x1b]777;", b"\x1b]133;"]:
            assert effect not in delta, ("sigwinch repeated effect", effect)
        inspect(process, run, "sigwinch", True, (64, 12, resize_offset))
        facts.append({"case": "sigwinch", "offset": resize_offset, "end": len(process.output),
                      "tty_bytes": len(delta), "full_redraws": 1, "input_hex": "", "effects_replayed": 0})
        local_action(process, run, facts, "resize", b"\x0c", 1, (64, 12, resize_offset))
        expected.extend(b"\x1b[108;5:1u")
        Path(state + ".drop").unlink()
        received(process, state, bytes(expected))
        assert json.loads(Path(state).read_text()) == original, "redraw replaced the remote process"
        process.send(b"\x1e.")
        process.finish(0)
        print("CLI redraw identity, phase, group count, paste, resize, cached text/style/cursor/image and effects passed "
              + json.dumps({"cases": facts, "received_bytes": len(expected), "pids": original}, sort_keys=True), flush=True)
    finally:
        finish_evidence(process, state, run, facts)

    for name in ["saturated", "closing"]:
        run = output / name
        run.mkdir(exist_ok=True)
        process, state = session(name)
        facts = []
        try:
            ready(process)
            original = json.loads(Path(state).read_text())
            Path(state + ".drop").touch()
            if name == "saturated":
                for glyph in [b"A", b"B"]:
                    process.send(b"\x1b[200~" + glyph * (128 * 1024) + b"\x1b[201~")
                process.until(b"Input not accepted")
            else:
                process.send(b"\x1eq")
                process.until(b"Close unconfirmed")
            local_action(process, run, facts, name, b"\x0c", 1)
            assert Path(state + ".received").read_bytes() == b""
            Path(state + ".drop").unlink()
            if name == "saturated":
                received(process, state, b"A" * (128 * 1024))
                process.until(b"Input ready", timeout=15)
                process.send(b"\x1e.")
                process.finish(0)
            else:
                process.finish(129)
                assert Path(state + ".received").read_bytes() == b"", "closing redraw was sent remotely"
            assert json.loads(Path(state).read_text()) == original
            print(f"CLI redraw {name}: local repair passed and refused Ctrl-L was never sent", flush=True)
        finally:
            finish_evidence(process, state, run, facts)

    run = output / "no-frame"
    run.mkdir(exist_ok=True)
    process, state = session("no-frame", before_attach=True)
    facts = []
    try:
        process.until(b"Connecting.")
        assert not Path(state).exists(), "blocked Attach started the command"
        start = len(process.output)
        process.send(b"\x0c")
        pump_for(process, 0.15)
        delta = bytes(process.output[start:])
        assert b"\x1b[2K" in delta and b"\x1b[2J" not in delta, "no-frame redraw did not retain status-only behavior"
        assert not Path(state).exists()
        facts.append({"case": "no-frame", "offset": start, "tty_bytes": len(delta), "full_redraws": 0})
        Path(state + ".drop").unlink()
        ready(process)
        received(process, state, b"\x0c")
        process.send(b"\x1e.")
        process.finish(0)
        print("CLI redraw before first frame preserved status and delivered the admitted key once after Attach", flush=True)
    finally:
        finish_evidence(process, state, run, facts)


def verify_liveness(bin_dir, temporary, evidence_dir=None):
    client, server = str(bin_dir / "mosh-rs"), str(bin_dir / "mosh-rs-server")
    script = str(Path(__file__).resolve())
    state = str(Path(temporary) / "liveness.json")
    wrapper = Path(temporary) / "liveness-bootstrap-proxy"
    wrapper.write_text(f"#!{sys.executable}\nimport runpy,sys\nsys.argv={[script, '--proxy', server, state]!r}\nrunpy.run_path({script!r},run_name='__main__')\n")
    wrapper.chmod(0o700)
    process = TerminalProcess([client, "--local", "--server", str(wrapper), "--predict", "never", "--",
                               sys.executable, script, "--remote", "liveness", state])

    def set_profile(profile):
        updated = Path(state + ".profile.new")
        updated.write_text(json.dumps(profile))
        updated.replace(state + ".profile")
        deadline = time.monotonic() + 5
        while True:
            process.pump(0.01)
            if Path(state + ".stats").exists():
                stats = json.loads(Path(state + ".stats").read_text())
                if stats["profile"] == profile:
                    return stats
            assert process.process.poll() is None, bytes(process.output[-4000:])
            assert time.monotonic() < deadline, "liveness relay did not install profile"

    def pump_for(duration):
        deadline = time.monotonic() + duration
        while time.monotonic() < deadline:
            process.pump(min(0.05, max(0, deadline - time.monotonic())))
            assert process.process.poll() is None, bytes(process.output[-4000:])

    def save(name, start, facts):
        print("CLI liveness " + name + " " + json.dumps(facts, sort_keys=True), flush=True)
        if evidence_dir is not None:
            evidence_dir.mkdir(parents=True, exist_ok=True)
            (evidence_dir / (name + ".tty")).write_bytes(process.output[start:])
            (evidence_dir / (name + ".json")).write_text(json.dumps(facts, indent=2) + "\n")

    try:
        process.until(b"LIVENESS_READY")
        original_processes = json.loads(Path(state).read_text())
        pump_for(0.3)
        start = len(process.output)
        before = set_profile({})
        idle_started = time.monotonic()
        pump_for(13)
        after = set_profile({})
        assert len(process.output) == start, ("healthy idle redrew the TTY", bytes(process.output[start:]))
        save("idle", start, {"elapsed": time.monotonic() - idle_started, "tty_bytes": 0,
                              "raw_udp_up": after["up"]["forwarded"] - before["up"]["forwarded"],
                              "raw_udp_down": after["down"]["forwarded"] - before["down"]["forwarded"]})
        for direction in ["up", "down"]:
            traffic = Path(state + ".traffic")
            if direction == "up":
                traffic.touch()
                process.until(b"LIVENESS_TRAFFIC_")
            start = len(process.output)
            profile = {"drop_" + direction: True}
            before = set_profile(profile)
            dropped_at = time.monotonic()
            process.send(("pending-" + direction + "\r").encode())
            process.until(b"Reply unconfirmed", timeout=9, start=start)
            warning_after = time.monotonic() - dropped_at
            assert 3.5 <= warning_after <= 7.5, (direction, warning_after, bytes(process.output[start:]))
            process.until(b"accepted inputs waiting", timeout=4, start=start)
            assert b"Application replies resumed" not in process.output[start:], "unconfirmed traffic declared application recovery"
            if direction == "up":
                ages = re.findall(rb"Reply unconfirmed (\d+)s; traffic (\d+)s ago", process.output[start:])
                assert b"LIVENESS_TRAFFIC_" in process.output[start:] and any(int(traffic_age) < int(reply_age) for reply_age, traffic_age in ages), bytes(process.output[start:])
                assert not Path(state + ".inputs").exists(), "uplink drop accepted the pending input remotely"
                traffic.unlink()
            else:
                assert json.loads(Path(state + ".inputs").read_text()) == ["pending-up", "pending-down"], "downlink fixture did not receive exactly one copy"
            after = set_profile(profile)
            assert after[direction]["forwarded"] == before[direction]["forwarded"], (direction, before, after)
            assert after[direction]["dropped"] > before[direction]["dropped"], (direction, before, after)
            assert b"Connection interrupted" not in process.output[start:], "liveness warning waited for transport Lost"
            recovery_start = len(process.output)
            restored_at = time.monotonic()
            set_profile({})
            process.until(b"Application replies resumed", timeout=8, start=recovery_start)
            process.until(("LIVENESS_PENDING_" + direction.upper() + "_ONCE").encode(), timeout=8, start=start)
            save("drop-" + direction, start, {"warning_after": warning_after,
                 "recovery_after": time.monotonic() - restored_at, "raw_udp_before": before,
                 "raw_udp_after": after, "inputs": json.loads(Path(state + ".inputs").read_text())})
            pump_for(2.3)
        waiting_start = len(process.output)
        set_profile({"drop_up": True})
        process.send(b"\x1b[I")
        process.until(b"accepted inputs waiting", timeout=9, start=waiting_start)
        start = len(process.output)
        os.kill(process.process.pid, signal.SIGSTOP)
        time.sleep(2)
        resumed_at = time.monotonic()
        os.kill(process.process.pid, signal.SIGCONT)
        pump_for(1)
        assert b"Reply unconfirmed" not in process.output[start:], "SIGCONT reused the pre-suspend confirmation deadline"
        assert b"accepted inputs waiting" not in process.output[start:], "SIGCONT redrew the pre-suspend pending warning"
        process.until(b"Reply unconfirmed", timeout=7, start=start)
        warning_after = time.monotonic() - resumed_at
        assert 5.5 <= warning_after <= 7.5, warning_after
        recovery_start = len(process.output)
        before = json.loads(Path(state + ".stats").read_text())
        restored_at = time.monotonic()
        restored = set_profile({})
        original_timeout, recovery_cap = 8, 30
        facts = {"warning_after_resume": warning_after,
                 "unconfirmed_and_waiting_before_suspend": True,
                 "original_timeout": original_timeout, "recovery_cap": recovery_cap,
                 "original_criteria_met": False, "original_recovery_after": None,
                 "recovery_after": None, "profile_confirmed_after": time.monotonic() - restored_at,
                 "raw_udp_before": before, "raw_udp_profile_confirmed": restored}
        try:
            try:
                process.until(b"Application replies resumed",
                              timeout=max(0, original_timeout - (time.monotonic() - restored_at)),
                              start=recovery_start)
                facts["original_criteria_met"] = True
                facts["original_recovery_after"] = time.monotonic() - restored_at
            except AssertionError as error:
                timeout_message = "CLI timed out before b'Application replies resumed'"
                if not str(error).startswith(timeout_message + ":"):
                    raise
                facts["original_timeout_after"] = time.monotonic() - restored_at
                facts["original_timeout_error"] = str(error)
                facts["raw_udp_at_original_timeout"] = json.loads(Path(state + ".stats").read_text())
                if evidence_dir is not None:
                    evidence_dir.mkdir(parents=True, exist_ok=True)
                    error_path = evidence_dir / "sigcont-original-timeout.error.txt"
                    error_path.write_text(str(error) + "\n")
                    facts["original_timeout_error_path"] = str(error_path)
                save("sigcont-original-timeout", recovery_start, facts)
                process.until(b"Application replies resumed",
                              timeout=max(0, recovery_cap - (time.monotonic() - restored_at)),
                              start=recovery_start)
            facts["recovery_after"] = time.monotonic() - restored_at
        finally:
            facts["observed_after"] = time.monotonic() - restored_at
            facts["raw_udp_after"] = json.loads(Path(state + ".stats").read_text())
            facts["pids"] = json.loads(Path(state).read_text())
            facts["inputs"] = json.loads(Path(state + ".inputs").read_text())
            facts["original_command"] = facts["pids"] == original_processes
            save("sigcont", start, facts)
        assert facts["original_command"], "liveness reconnected to a replacement command"
        assert facts["inputs"] == ["pending-up", "pending-down"], "SIGCONT changed accepted input contents or counts"
        process.send(b"finish\r")
        process.until(b"LIVENESS_DONE")
        process.finish(9)
    finally:
        if evidence_dir is not None:
            evidence_dir.mkdir(parents=True, exist_ok=True)
            (evidence_dir / "complete.tty").write_bytes(process.output)
        process.close()
        cleanup(state)


def read_diagnostics(paths):
    records = []
    for path in paths:
        data = path.read_bytes()
        lines = data.splitlines(keepends=True)
        records.extend(json.loads(line) for line in lines if line.endswith(b"\n"))
    return records


def verify_diagnostics(client, server, script, temporary):
    prefix = [client, "--diagnostics", "--local", "--server", server, "--predict", "never", "--"]
    state = str(Path(temporary) / "diagnostic-idle.json")
    process = TerminalProcess(prefix + [sys.executable, script, "--remote", "diagnostic-idle", state])
    try:
        process.until(b"DIAGNOSTIC_IDLE_READY")
        assert len(process.diagnostic_files) == 2, process.diagnostic_files
        deadline = time.monotonic() + 1.7
        while time.monotonic() < deadline:
            process.pump()
        records = read_diagnostics(process.diagnostic_files)
        assert {record["role"] for record in records} == {"client", "server"}, records
        assert not any(record["event"] == "waiting" for record in records), records
        process.send(b"finish\r")
        process.finish(0)
    finally:
        process.close()
        cleanup(state)

    state = str(Path(temporary) / "diagnostic-flood.json")
    process = TerminalProcess(prefix + [sys.executable, script, "--remote", "diagnostic-flood", state])
    try:
        process.until(b"DIAGNOSTIC_FLOOD_READY")
        process.send(b"start\r")
        deadline = time.monotonic() + 10
        waiting = []
        while not waiting:
            assert process.process.poll() is None, "client exited during blocked terminal output"
            waiting = [record for record in read_diagnostics(process.diagnostic_files)
                       if record["role"] == "client" and record["event"] == "waiting"
                       and record.get("stage") in {"tty_write", "tty_flush"}]
            assert time.monotonic() < deadline, "no live diagnostic while terminal output was blocked"
            time.sleep(0.05)
        assert waiting[0]["duration_ms"] >= 1000, waiting[0]
        assert waiting[0]["progress"]["epoch"] > 0, waiting[0]
        process.send(b"stop\r")
        process.until(b"DIAGNOSTIC_FLOOD_DONE")
        process.finish(0)
        records = read_diagnostics(process.diagnostic_files)
        assert any(record["event"] == "resumed" and record.get("stage") in {"tty_write", "tty_flush"}
                   for record in records), "no recovery diagnostic after draining terminal output"
    finally:
        process.close()
        cleanup(state)
    print("CLI diagnostics observed a blocked terminal before release, recovery and healthy idle", flush=True)


def check_diagnostics(evidence_dir):
    assert DIAGNOSTIC_FILES, "no diagnostic paths were reported"
    records = read_diagnostics(DIAGNOSTIC_FILES)
    assert {record["role"] for record in records} == {"client", "server"}
    for record in records:
        assert record["schema"] == 1, record
        assert isinstance(record["pid"], int) and record["pid"] > 0, record
        assert record["elapsed_ms"] >= 0, record
        assert record["event"] in {"start", "summary", "waiting", "resumed", "transition",
                                   "slow", "queue_full", "stop", "budget_exhausted"}, record
        if "context" in record:
            assert set(record["context"]) <= {"attempt", "epoch", "sequence", "revision", "bytes"}, record
            assert all(isinstance(value, int) and value >= 0 for value in record["context"].values()), record
    forbidden = [b"DIAGNOSTIC_IDLE_READY", b"DIAGNOSTIC_FLOOD", b"NETWORK_BURST_OK",
                 b"READY_CLI", b"literal ' quotes", b"local-clipboard", b"am9i", RAW_NETWORK_INPUT[:-1]]
    for path in DIAGNOSTIC_FILES:
        data = path.read_bytes()
        assert path.stat().st_mode & 0o777 == 0o600, path
        assert path.parent.stat().st_mode & 0o777 == 0o700, path.parent
        assert len(data) <= 16 * 1024 * 1024, path
        assert all(value not in data for value in forbidden), path
        if evidence_dir is not None:
            evidence_dir.mkdir(parents=True, exist_ok=True)
            (evidence_dir / f"{path.parent.name}-{path.name}").write_bytes(data)
    print(f"CLI diagnostics schema, privacy and file bounds passed for {len(DIAGNOSTIC_FILES)} files", flush=True)


def summarize_diagnostics(paths):
    records = read_diagnostics(paths)
    stages = {}
    summaries = []
    transitions = []
    for record in records:
        if record.get("event") == "summary":
            summaries.append(record)
            for stage in record.get("stages", []):
                key = f"{record['role']}:{stage['stage']}"
                current = stages.setdefault(key, {"count": 0, "total_us": 0, "max_us": 0, "bytes": 0})
                current["count"] += stage.get("count", 0)
                current["total_us"] += stage.get("total_us", 0)
                current["max_us"] = max(current["max_us"], stage.get("max_us", 0))
                current["bytes"] += stage.get("bytes", 0)
        elif record.get("event") == "transition":
            transitions.append(record)
    return {
        "records": len(records),
        "stages": stages,
        "summary_count": len(summaries),
        "transitions": len(transitions),
        "roles": sorted({record.get("role") for record in records}),
    }


def verify_baseline(bin_dir, evidence_dir=None):
    """Run a deterministic impairment matrix and save raw, comparable metrics."""
    script = str(Path(__file__).resolve())
    client, server = str(bin_dir / "mosh-rs"), str(bin_dir / "mosh-rs-server")
    root = Path(__file__).resolve().parents[1]
    if evidence_dir is None:
        evidence_dir = Path(tempfile.mkdtemp(prefix="mosh-rs-baseline-"))
    evidence_dir = evidence_dir.resolve()
    evidence_dir.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="mosh-rs-baseline-run-") as temporary:
        state = str(Path(temporary) / "baseline.json")
        wrapper = Path(temporary) / "baseline-bootstrap-proxy"
        wrapper.write_text(
            f"#!{sys.executable}\nimport runpy,sys\n"
            f"sys.argv={[script, '--proxy', server, state, '--diagnostics']!r}\n"
            f"runpy.run_path({script!r},run_name='__main__')\n"
        )
        wrapper.chmod(0o700)
        process = TerminalProcess([
            client, "--diagnostics", "--local", "--server", str(wrapper), "--predict", "never", "--",
            sys.executable, script, "--remote", "baseline", state,
        ])
        cases = []

        def set_profile(profile):
            updated = Path(state + ".profile.new")
            updated.write_text(json.dumps(profile, sort_keys=True))
            updated.replace(state + ".profile")
            deadline = time.monotonic() + 5
            while True:
                process.pump(0.01)
                if Path(state + ".stats").exists():
                    stats = json.loads(Path(state + ".stats").read_text())
                    if stats["profile"] == profile:
                        return stats
                assert process.process.poll() is None, bytes(process.output[-4000:])
                assert time.monotonic() < deadline, "baseline relay did not install profile"

        def pump_for(duration):
            deadline = time.monotonic() + duration
            while time.monotonic() < deadline:
                process.pump(min(0.05, max(0, deadline - time.monotonic())))
                assert process.process.poll() is None, bytes(process.output[-4000:])

        def wait_for_file(path, timeout=30):
            started = time.monotonic()
            deadline = started + timeout
            while not Path(path).exists():
                process.pump(0.02)
                assert process.process.poll() is None, bytes(process.output[-4000:])
                assert time.monotonic() < deadline, f"baseline fixture did not create {path}"
            return round((time.monotonic() - started) * 1000, 3)

        def record(name, profile, input_bytes, marker, timeout=15, start=0, extra=None):
            before_input = process.input_bytes
            before_tty = process.tty_bytes
            started = time.monotonic()
            set_profile(profile)
            process.send(input_bytes)
            latency = process.until_timed(marker, timeout=timeout, start=start)
            facts = {
                "name": name,
                "profile": profile,
                "input_bytes": process.input_bytes - before_input,
                "tty_bytes": process.tty_bytes - before_tty,
                "screen_age_ms": latency,
                "elapsed_ms": round((time.monotonic() - started) * 1000, 3),
            }
            if extra:
                facts.update(extra)
            cases.append(facts)
            return facts

        try:
            process.until(b"BASELINE_READY")
            set_profile({})
            original_processes = json.loads(Path(state).read_text())
            record("healthy", {}, b"baseline\r", b"BASELINE_BASELINE_OK")
            before_input = process.input_bytes
            before_tty = process.tty_bytes
            profile = {"bandwidth_bps": 128_000, "delay_ms": 20}
            set_profile(profile)
            process.send(b"frames\r")
            frame_started = time.monotonic()
            for index in range(8):
                wait_for_file(state + f".frame-{index}")
                process.until(f"BASELINE_FRAME_{index:04d}".encode(), timeout=30)
                if index != 7:
                    process.send(b"next\r")
            wait_for_file(state + ".frames-done")
            process.until(b"BASELINE_FRAMES_DONE", timeout=30)
            frame_latency = round((time.monotonic() - frame_started) * 1000, 3)
            frame_tty_bytes = process.tty_bytes - before_tty
            wait_for_file(state + ".resource-start")
            wait_for_file(state + ".resource-done")
            resource_started_at = float(Path(state + ".resource-start").read_text())
            resource_fixture_duration = round(
                (float(Path(state + ".resource-done").read_text())
                 - resource_started_at) * 1000,
                3,
            )
            process.until(b"BASELINE_RESOURCE_DONE", timeout=30)
            resource_screen_age = round((time.monotonic() - resource_started_at) * 1000, 3)
            cases.extend([
                {
                    "name": "bandwidth-similar-frames",
                    "profile": profile,
                    "input_bytes": process.input_bytes - before_input,
                    "tty_bytes": frame_tty_bytes,
                    "screen_age_ms": frame_latency,
                },
                {
                    "name": "slow-resources",
                    "profile": profile,
                    "input_bytes": 0,
                    "tty_bytes": process.tty_bytes - before_tty - frame_tty_bytes,
                    "screen_age_ms": resource_screen_age,
                    "fixture_duration_ms": resource_fixture_duration,
                },
            ])

            start = len(process.output)
            before = process.input_bytes
            before_tty = process.tty_bytes
            set_profile({"drop_up": True})
            process.send(b"one-way-up\r")
            pump_for(1.0)
            assert b"BASELINE_ONE_WAY_UP_OK" not in process.output[start:]
            restored = time.monotonic()
            after = set_profile({})
            recovery = process.until_timed(b"BASELINE_ONE_WAY_UP_OK", timeout=10, start=start)
            cases.append({
                "name": "one-way-up",
                "profile": {"drop_up": True},
                "input_bytes": process.input_bytes - before,
                "tty_bytes": process.tty_bytes - before_tty,
                "screen_age_ms": recovery,
                "recovery_ms": round((time.monotonic() - restored) * 1000, 3),
                "relay_after": after,
            })

            start = len(process.output)
            before = process.input_bytes
            before_tty = process.tty_bytes
            set_profile({"drop_down": True})
            process.send(b"one-way-down\r")
            pump_for(1.0)
            assert b"BASELINE_ONE_WAY_DOWN_OK" not in process.output[start:]
            restored = time.monotonic()
            after = set_profile({})
            recovery = process.until_timed(b"BASELINE_ONE_WAY_DOWN_OK", timeout=10, start=start)
            cases.append({
                "name": "one-way-down",
                "profile": {"drop_down": True},
                "input_bytes": process.input_bytes - before,
                "tty_bytes": process.tty_bytes - before_tty,
                "screen_age_ms": recovery,
                "recovery_ms": round((time.monotonic() - restored) * 1000, 3),
                "relay_after": after,
            })

            start = len(process.output)
            before = process.input_bytes
            before_tty = process.tty_bytes
            set_profile({"mtu": 1})
            process.send(b"mtu\r")
            pump_for(1.0)
            assert b"BASELINE_MTU_OK" not in process.output[start:]
            blocked = json.loads(Path(state + ".stats").read_text())
            assert blocked["mtu_dropped"] > 0, blocked
            restored = set_profile({})
            process.send(b"mtu\r")
            recovery = process.until_timed(b"BASELINE_MTU_OK", timeout=10, start=start)
            cases.append({
                "name": "mtu-blackhole",
                "profile": {"mtu": 1},
                "input_bytes": process.input_bytes - before,
                "tty_bytes": process.tty_bytes - before_tty,
                "screen_age_ms": recovery,
                "blocked_relay": blocked,
                "restored_relay": restored,
            })

            process.send(b"finish\r")
            process.until(b"BASELINE_DONE")
            process.finish(9)
            relay = json.loads(Path(state + ".stats").read_text())
            diagnostic_paths = list(process.diagnostic_snapshots.values())
            diagnostics = summarize_diagnostics(diagnostic_paths)
            assert set(diagnostics["roles"]) == {"client", "server"}, diagnostics
            assert diagnostics["records"] > 0 and diagnostics["stages"], diagnostics
            metadata = {
                "schema": 1,
                "commit": subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=root, text=True).strip(),
                "platform": platform.platform(),
                "python": platform.python_version(),
                "network_path": "local IPv4 UDP relay between PTY endpoints",
                "seed": RELAY_SEED,
                "window": {"rows": 24, "cols": 80},
                "profile_matrix": [case["name"] for case in cases],
                "cases": cases,
                "process": process.process_metrics or process.metrics(),
                "relay": relay,
                "diagnostics": diagnostics,
                "original_processes": original_processes,
                "evidence_complete": True,
            }
            (evidence_dir / "baseline.json").write_text(json.dumps(metadata, indent=2, sort_keys=True) + "\n")
            (evidence_dir / "relay.json").write_text(json.dumps(relay, indent=2, sort_keys=True) + "\n")
            (evidence_dir / "terminal.tty").write_bytes(process.output)
            for path in diagnostic_paths:
                target = evidence_dir / path.name
                target.write_bytes(path.read_bytes())
        finally:
            process.close()
            cleanup(state)
    print(f"CLI deterministic baseline passed; evidence={evidence_dir}", flush=True)


def verify(bin_dir, network, diagnostics=False, evidence_dir=None, display_example=None, core_example=None, suites=True):
    DIAGNOSTIC_FILES.clear()
    script = str(Path(__file__).resolve())
    client = str(bin_dir / "mosh-rs")
    server = str(bin_dir / "mosh-rs-server")
    diagnostic_args = ["--diagnostics"] if diagnostics else []
    with tempfile.TemporaryDirectory(prefix="mosh-rs-cli-") as temporary:
        verify_delayed_spawn(bin_dir, temporary)
        verify_failed_spawn(bin_dir, temporary)
        verify_ssh_destination(bin_dir, temporary)
        verify_locale(bin_dir, temporary)
        verify_failed_locale(bin_dir, temporary)
        verify_prediction(bin_dir, temporary)
        state = str(Path(temporary) / "session.json")
        prefix = [client, *diagnostic_args, "--local", "--server", server, "--graphics", "kitty", "--clipboard-read", "--"]
        process = TerminalProcess(prefix + [sys.executable, script, "--remote", "modern", state,
                                             "literal ' quotes $HOME $(printf unsafe) ; &"])
        try:
            process.until(b"READY_CLI")
            assert b"38;2;12;34;56" in process.output and "e\u0301中文".encode() in process.output
            assert b"\x1b[0mDEFAULT_COLOR_CLI" in process.output, "default text must inherit the terminal theme"
            assert b"\x1b[0;48;2;0;0;0mBLACK_COLOR_CLI" in process.output, "explicit black must remain black"
            assert b"\x1b[0mRESTORED_COLOR_CLI" in process.output, "SGR 49 must restore the terminal theme"
            process.send(b"\x1b[200~paste \xe4\xb8\xad\xe6\x96\x87\x1b[201~")
            process.send(b"\x1b[97:65:97;5:2;65:98u\x1b[1;1A\x1b[1;1:2A\x1b[1;1:3A"
                         b"\x1b[<0;3;2M\x1b[<0;3;2m\x1b[M !!\x1b[M#!!\x1b[<66;3;2M\x1b[O\x1b[I")
            process.until(b"PASTE_CLI_OK")
            process.until(b"KEY_CLI_OK")
            process.until(b"ARROW_CLI_OK")
            process.until(b"INPUT_CLI_OK")
            fcntl.ioctl(process.master, termios.TIOCSWINSZ, struct.pack("HHHH", 12, 60, 600, 240))
            process.send(b"\n\x08\r")
            process.until(b"\x1b]52;c;?\x1b\\")
            assert b"\x1b]52;c;cmVtb3Rl\x1b\\" in process.output
            process.send(b"\x1b]52;c;bG9jYWw=\x1b\\")
            process.until(b"CLIPBOARD_CLI_OK")
            process.finish(7)
        finally:
            process.close()
            cleanup(state)
        print("CLI default colors, explicit black, arrow phases, modern input, clipboard, literal argv, resize, exit code, and termios restoration passed", flush=True)

        shim = Path(temporary) / "ssh"
        shim.write_text(f"""#!{sys.executable}
import subprocess,sys,time
if '-G' in sys.argv:
    print('hostname ::1')
else:
    print('SSH bootstrap welcome banner', flush=True)
    print('SSH stderr diagnostic', file=sys.stderr, flush=True)
    child = subprocess.Popen(['/bin/sh', '-c', sys.argv[-1]], stdin=sys.stdin.buffer, stdout=subprocess.PIPE)
    while True:
        chunk = child.stdout.read(7)
        if not chunk:
            break
        sys.stdout.buffer.write(chunk)
        sys.stdout.buffer.flush()
        time.sleep(0.001)
    print('SSH bootstrap trailing banner', flush=True)
    sys.exit(child.wait())
""")
        shim.chmod(0o700)
        state = str(Path(temporary) / "ssh-bind.json")
        process = TerminalProcess(
            [client, *diagnostic_args, "--server", server, "--bind", "127.0.0.1", "fixture", "--",
             sys.executable, script, "--remote", "ssh-argv", state, SSH_LITERAL_ARG],
            {"PATH": temporary + os.pathsep + os.environ["PATH"],
             "SSH_CONNECTION": "192.0.2.1 40000 ::1 22"})
        try:
            process.until(b"WAIT_READY")
            for diagnostic in [b"SSH bootstrap welcome banner", b"SSH stderr diagnostic",
                               b"SSH bootstrap trailing banner"]:
                assert diagnostic in process.output, "SSH lost a bootstrap diagnostic"
            process.send(b"\x1e.")
            process.finish(0)
        finally:
            process.close()
            cleanup(state)
        print("CLI explicit bind, framed grant, SSH banners/stderr, and literal multiline argv passed through a local SSH shim", flush=True)

        for suffix, prefix_bytes in [("legacy", b"\x1e"), ("kitty", b"\x1b[94;5u\x1b[94;5:3u")]:
            state = str(Path(temporary) / f"detach-{suffix}.json")
            process = TerminalProcess(prefix + [sys.executable, script, "--remote", "wait", state])
            try:
                process.until(b"WAIT_READY")
                process.send(prefix_bytes + b".")
                process.finish(0)
                os.kill(json.loads(Path(state).read_text())["command"], 0)
            finally:
                process.close()
                cleanup(state)
        print("CLI legacy and kitty release escape sequences detach without terminating the remote command", flush=True)

        state = str(Path(temporary) / "job.json")
        verify_job_control(prefix + [sys.executable, script, "--remote", "job", state], state)
        for termination in [signal.SIGTERM, signal.SIGHUP]:
            state = str(Path(temporary) / f"background-{termination}.json")
            verify_background_exit(prefix + [sys.executable, script, "--remote", "wait", state],
                                   state, termination)
        print("CLI running background clients exit on TERM/HUP without touching the terminal or ending the remote command", flush=True)

        if network and suites:
            verify_image_paste(bin_dir, temporary, evidence_dir=evidence_dir)
            verify_soft_wrap(bin_dir, temporary, evidence_dir, display_example)
            verify_combining(bin_dir, temporary, evidence_dir, core_example)
            verify_legacy_input(bin_dir, temporary, evidence_dir)
            verify_redraw(bin_dir, temporary, evidence_dir, display_example)
        if network:
            state = str(Path(temporary) / "network.json")
            wrapper = Path(temporary) / "bootstrap-proxy"
            wrapper.write_text(f"#!{sys.executable}\nimport runpy,sys\nsys.argv={[script, '--proxy', server, state]!r}+sys.argv[1:]\nrunpy.run_path({script!r},run_name='__main__')\n")
            wrapper.chmod(0o700)
            process = TerminalProcess([client, *diagnostic_args, "--local", "--server", str(wrapper), "--predict", "never", "--",
                                       sys.executable, script, "--remote", "network", state])
            try:
                def set_profile(profile):
                    updated = Path(state + ".profile.new")
                    updated.write_text(json.dumps(profile))
                    updated.replace(state + ".profile")
                    deadline = time.monotonic() + 5
                    while True:
                        process.pump(0.01)
                        if Path(state + ".stats").exists():
                            stats = json.loads(Path(state + ".stats").read_text())
                            if stats["profile"] == profile:
                                return stats
                        assert process.process.poll() is None, bytes(process.output[-4000:])
                        assert time.monotonic() < deadline, "UDP relay did not install profile"

                process.until(b"NETWORK_READY")
                original_processes = json.loads(Path(state).read_text())
                process.send(b"baseline\r")
                process.until(b"NETWORK_BASELINE_OK")
                set_profile({"delay_ms": 65, "jitter_ms": 55, "loss": 0.12, "duplicate": 0.10})
                for index, offset in enumerate(range(0, len(RAW_NETWORK_INPUT), 256)):
                    process.send(RAW_NETWORK_INPUT[offset:offset + 256])
                    process.until(f"NETWORK_CHUNK_{index}_OK".encode(), timeout=30)
                process.until(b"NETWORK_BURST_OK", timeout=45)
                stats = set_profile({})
                assert stats["dropped"] > 0 and stats["duplicated"] > 0 and stats["reordered"] > 0, stats
                assert stats["overflow"] == 0, stats
                print("CLI paced raw 8192-key input arrived byte-for-byte through UDP delay, jitter, loss, duplication, and reordering", flush=True)
                Path(state + ".drop").touch()
                process.send(b"resume-once\r")
                deadline = time.monotonic() + 22
                while time.monotonic() < deadline:
                    process.pump()
                    assert process.process.poll() is None, bytes(process.output[-4000:])
                Path(state + ".drop").unlink()
                process.until(b"NETWORK_ONCE_OK", timeout=30)
                process.finish(9)
                assert json.loads(Path(state).read_text()) == original_processes, "reconnect started a replacement command"
            finally:
                process.close()
                cleanup(state)
            print("CLI recovered through a UDP outage with queued input applied once and the original command still running", flush=True)
            if suites:
                verify_saturated_input(bin_dir, temporary)
                verify_liveness(bin_dir, temporary, evidence_dir)
        if diagnostics:
            verify_diagnostics(client, server, script, temporary)
            check_diagnostics(evidence_dir)


def verify_delayed_spawn(bin_dir, temporary):
    script = str(Path(__file__).resolve())
    state = str(Path(temporary) / "startup.json")
    wrapper = Path(temporary) / "startup-bootstrap-proxy"
    wrapper.write_text(f"#!{sys.executable}\nimport runpy,sys\nsys.argv={[script, '--proxy', str(bin_dir / 'mosh-rs-server'), state]!r}\nrunpy.run_path({script!r},run_name='__main__')\n")
    wrapper.chmod(0o700)
    Path(state + ".drop").touch()
    process = TerminalProcess([str(bin_dir / "mosh-rs"), "--local", "--server", str(wrapper),
                               "--", sys.executable, script, "--remote", "startup", state])
    try:
        deadline = time.monotonic() + 10
        while True:
            process.pump(0.01)
            if Path(state + ".stats").exists():
                stats = json.loads(Path(state + ".stats").read_text())
                if stats["dropped"] > 0:
                    break
            assert process.process.poll() is None, bytes(process.output[-4000:])
            assert time.monotonic() < deadline, "initial UDP traffic did not reach the blocking relay"
        deadline = time.monotonic() + 0.3
        while time.monotonic() < deadline:
            process.pump(0.01)
        assert not Path(state).exists(), "bootstrap started a user process before authenticated attach"
        assert not Path(state + ".starts").exists(), "UDP-blocked bootstrap created a command marker"
        assert Path(state + ".prepared").exists(), "grant publication was not checked before relay startup"
        Path(state + ".drop").unlink()
        process.until(b"STARTUP_READY")
        command = json.loads(Path(state).read_text())["command"]
        assert Path(state + ".starts").read_text() == f"{command}\n", "first attach started duplicate commands"
        process.send(b"finish\r")
        process.until(b"STARTUP_DONE")
        process.finish(0)
        assert Path(state + ".starts").read_text() == f"{command}\n", "command restarted during the session"
    finally:
        process.close()
        cleanup(state)
    print("CLI bootstrap completed with blocked UDP and no command marker; restored attach started the command once", flush=True)


def verify_failed_spawn(bin_dir, temporary):
    missing = str(Path(temporary) / "missing-command")
    process = TerminalProcess([str(bin_dir / "mosh-rs"), "--local", "--server",
                               str(bin_dir / "mosh-rs-server"), "--", missing])
    try:
        process.finish(1)
        assert b"remote command startup failed" in process.output, "spawn failure was not shown to the client"
        assert b"retrying" not in process.output, "fatal spawn failure entered the retry loop"
        assert process.output.count(b"remote command startup failed") == 1, "spawn failure was reported repeatedly"
    finally:
        process.close()
    print("CLI missing command exits with its startup error and never retries the dead session", flush=True)


def verify_ssh_destination(bin_dir, temporary):
    script = str(Path(__file__).resolve())
    folder = Path(temporary) / "ssh-destination"
    folder.mkdir()
    shim = folder / "ssh"
    shim.write_text(f"""#!{sys.executable}
import json,os,runpy,subprocess,sys,time
from pathlib import Path
state = os.environ['MOSH_DESTINATION_STATE']
assert sys.argv[sys.argv.index('-p') + 1] == '2222'
assert sys.argv[sys.argv.index('--') + 1] == 'fixture-alias'
with open(state + '.events', 'a') as events:
    events.write('query\\n' if '-G' in sys.argv else 'bootstrap\\n')
if '-G' in sys.argv:
    Path(state + '.query').write_text(str(os.getpid()))
    assert sys.stdin.buffer.read(1) == b''
    mode = os.environ.get('MOSH_DESTINATION_QUERY', 'normal')
    hostname = os.environ.get('MOSH_DESTINATION_HOSTNAME', '127.0.0.1')
    if mode == 'failure': sys.exit(42)
    if mode == 'missing':
        print('user fixture')
        sys.exit(0)
    if mode == 'timeout': time.sleep(30)
    if mode == 'invalid-utf8':
        sys.stdout.buffer.write(b'\\xff')
        sys.exit(0)
    if mode == 'duplicate':
        print('hostname ' + hostname)
    if mode in ['limit', 'oversize']:
        body = ('hostname ' + hostname + '\\n').encode()
        sys.stdout.buffer.write(body + b'x' * (512 * 1024 - len(body) + (mode == 'oversize')))
        sys.stdout.buffer.flush()
        if mode == 'oversize': time.sleep(30)
        sys.exit(0)
    print('hostname ' + hostname)
    print('hostname stderr-only.invalid', file=sys.stderr)
    sys.exit(0)
driver = runpy.run_path({script!r})
request = json.loads(sys.stdin.buffer.readline())
request['bind'] = os.environ.get('MOSH_DESTINATION_WORKER_BIND', '127.0.0.1')
worker = subprocess.Popen([{str(bin_dir / 'mosh-rs-server')!r}, 'worker'],
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                          start_new_session=True)
Path(state + '.worker').write_text(str(worker.pid))
worker.stdin.write((json.dumps(request) + '\\n').encode())
worker.stdin.close()
framed = b''.join(worker.stdout.readline() for _ in range(3))
worker.stdout.close()
grant = driver['decode_grant'](framed)
assert grant['server_cert'], 'fixture must use the real worker certificate'
grant['address'] = os.environ.get('MOSH_DESTINATION_GRANT_ADDRESS', grant['address'])
Path(state + '.grant').write_text(json.dumps({{'address': grant['address'], 'certificate_bytes': len(grant['server_cert'])}}))
sys.stdout.buffer.write(driver['encode_grant'](grant))
sys.stdout.buffer.flush()
""")
    shim.chmod(0o700)
    cases = [
        {"name": "alias", "hostname": "localhost", "grant_address": "192.0.2.20"},
        {"name": "bracket", "hostname": "[::1]", "worker_bind": "::1"},
        {"name": "bind", "bind": "127.0.0.1", "query": "failure", "expect_query": False},
        {"name": "mapped-bind", "bind": "::ffff:127.0.0.1", "query": "failure", "expect_query": False},
        {"name": "mapped-grant", "bind": "127.0.0.1", "grant_address": "::ffff:127.0.0.1", "expect_query": False},
        {"name": "mapped-wildcard", "bind": "::ffff:0.0.0.0", "hostname": "localhost"},
        {"name": "limit", "query": "limit"},
        {"name": "bind-rewrite", "bind": "127.0.0.1", "worker_bind": "::1", "expect_query": False,
         "error": b"server UDP address does not match --bind"},
        {"name": "hostname-rewrite", "hostname": "127.0.0.1", "worker_bind": "::1", "blocked": True},
    ]
    for mode, error in [
        ("failure", b"SSH configuration query exited with"),
        ("missing", b"SSH configuration is missing hostname"),
        ("timeout", b"SSH configuration query timed out"),
        ("oversize", b"SSH configuration output exceeds limit"),
        ("invalid-utf8", b"SSH configuration is not UTF-8"),
        ("duplicate", b"SSH configuration contains duplicate hostname"),
    ]:
        cases.append({"name": mode, "query": mode, "error": error})
    for name, hostname in [("empty", ""), ("whitespace", "127.0.0.1 extra"),
                           ("control", "127.0.0.1\x01"), ("long", "x" * 1025),
                           ("double-bracket", "[[::1]]"), ("unpaired-bracket", "[::1")]:
        cases.append({"name": name, "hostname": hostname, "error": b"invalid SSH hostname"})
    for case in cases:
        state = str(folder / (case["name"] + ".json"))
        environment = {"PATH": str(folder) + os.pathsep + os.environ["PATH"],
                       "MOSH_DESTINATION_STATE": state}
        for key in ["query", "hostname", "worker_bind", "grant_address"]:
            if key in case:
                environment["MOSH_DESTINATION_" + key.upper()] = case[key]
        command = [str(bin_dir / "mosh-rs"), "--server", str(bin_dir / "mosh-rs-server"), "--ssh-port", "2222"]
        if "bind" in case:
            command += ["--bind", case["bind"]]
        process = TerminalProcess(command + ["fixture-alias", "--", sys.executable, script,
                                              "--remote", "startup", state], environment)
        try:
            if "error" in case:
                process.send(b"finish\r")
                deadline = time.monotonic() + 15
                while process.process.poll() is None:
                    process.pump()
                    assert time.monotonic() < deadline, bytes(process.output[-4000:])
                process.pump(0)
                assert process.process.returncode == 1, bytes(process.output[-4000:])
                assert case["error"] in process.output, bytes(process.output[-4000:])
                assert termios.tcgetattr(process.master) == process.saved
                assert not Path(state).exists(), "rejected destination started the command"
                assert not Path(state + ".starts").exists(), "untrusted worker received application input"
            elif case.get("blocked"):
                process.until(b"mosh-rs: UDP 127.0.0.1:")
                process.send(b"finish\r")
                deadline = time.monotonic() + 1
                while time.monotonic() < deadline:
                    process.pump()
                    assert process.process.poll() is None
                assert not Path(state).exists(), "client attached to the worker-selected host"
                assert not Path(state + ".starts").exists(), "untrusted worker received application input"
                process.send(b"\x1e.")
                process.finish(0)
            else:
                process.until(b"STARTUP_READY")
                process.send(b"finish\r")
                process.until(b"STARTUP_DONE")
                process.finish(0)
                assert Path(state + ".starts").read_text().count("\n") == 1
            expected_events = ["query"] if case.get("expect_query", True) else []
            if "error" not in case or not case.get("expect_query", True):
                expected_events.append("bootstrap")
                assert json.loads(Path(state + ".grant").read_text())["certificate_bytes"] > 0
            assert Path(state + ".events").read_text().splitlines() == expected_events
            query = Path(state + ".query")
            if query.exists():
                try:
                    os.kill(int(query.read_text()), 0)
                except ProcessLookupError:
                    pass
                else:
                    raise AssertionError("SSH configuration query was not reaped")
            print(f"CLI SSH destination {case['name']} passed; unauthorized application input=0", flush=True)
        finally:
            process.close()
            cleanup(state)
            for suffix in [".worker", ".query"]:
                pid_file = Path(state + suffix)
                if pid_file.exists():
                    try:
                        os.kill(int(pid_file.read_text()), signal.SIGTERM)
                    except ProcessLookupError:
                        pass


def verify_locale(bin_dir, temporary):
    state = str(Path(temporary) / "locale.json")
    wrapper = Path(temporary) / "locale-server"
    server = str(bin_dir / "mosh-rs-server")
    wrapper.write_text(f"""#!{sys.executable}
import json,os,subprocess,sys
request = json.loads(sys.stdin.buffer.readline())
with open({state + '.candidates'!r}, 'w') as output:
    json.dump(request['locale_candidates'], output)
env = dict(os.environ, LC_ALL='C', LC_CTYPE='C', LANG='C')
result = subprocess.run([{server!r}]+sys.argv[1:], input=(json.dumps(request)+'\\n').encode(), env=env)
sys.exit(result.returncode)
""")
    wrapper.chmod(0o700)
    requested = ["mosh_missing.UTF-8", "C", "en_US.UTF-8"]
    process = TerminalProcess([str(bin_dir / "mosh-rs"), "--local", "--server", str(wrapper),
                               "--", sys.executable, str(Path(__file__).resolve()),
                               "--remote", "locale", state],
                              dict(zip(["LC_ALL", "LC_CTYPE", "LANG"], requested)))
    try:
        process.until(b"LOCALE_CLI_READY")
        assert json.loads(Path(state + ".candidates").read_text()) == requested, "client changed locale candidate order"
        observed = json.loads(Path(state + ".locale").read_text())
        assert observed["LC_ALL"] is None, observed
        assert observed["LC_CTYPE"] == observed["LANG"], observed
        assert observed["codeset"].lower().replace("-", "") == "utf8", observed
        process.send(b"finish\r")
        process.finish(0)
    finally:
        process.close()
        cleanup(state)
    print("CLI ordered client locales override a C server environment with a real UTF-8 child locale", flush=True)


def verify_failed_locale(bin_dir, temporary):
    if sys.platform not in ["darwin", "linux"]:
        return
    source = Path(temporary) / "no-locale.c"
    library = Path(temporary) / "no-locale.so"
    source.write_text("""#define _GNU_SOURCE
#include <locale.h>
#include <langinfo.h>
#include <errno.h>
#include <stdlib.h>
#include <string.h>
static locale_t missing_locale(int mask, const char *name, locale_t base) {
    (void)mask; (void)base;
    const char *allowed = getenv("MOSH_RS_TEST_DISCOVERED");
    if (allowed && strcmp(name, allowed) == 0) return duplocale(LC_GLOBAL_LOCALE);
    errno = ENOENT;
    return (locale_t)0;
}
static char *fixture_codeset(nl_item item, locale_t locale) {
    (void)item; (void)locale;
    return "UTF-8";
}
#ifdef __APPLE__
extern char *nl_langinfo_l(nl_item, locale_t);
__attribute__((used)) static const struct { const void *replacement; const void *original; }
interpose[] __attribute__((section("__DATA,__interpose"))) = {
    { (const void *)missing_locale, (const void *)newlocale },
    { (const void *)fixture_codeset, (const void *)nl_langinfo_l }
};
#else
locale_t newlocale(int mask, const char *name, locale_t base) {
    return missing_locale(mask, name, base);
}
char *nl_langinfo_l(nl_item item, locale_t locale) {
    return fixture_codeset(item, locale);
}
#endif
""")
    compiler_args = ["-dynamiclib"] if sys.platform == "darwin" else ["-shared", "-fPIC"]
    subprocess.run(["cc", *compiler_args, str(source), "-o", str(library)], check=True)
    wrapper = Path(temporary) / "no-locale-server"
    server = str(bin_dir / "mosh-rs-server")
    variable = "DYLD_INSERT_LIBRARIES" if sys.platform == "darwin" else "LD_PRELOAD"
    wrapper.write_text(f"#!{sys.executable}\nimport os,sys\nenv=dict(os.environ)\nenv[{variable!r}]={str(library)!r}\nos.execve({server!r}, [{server!r}]+sys.argv[1:], env)\n")
    wrapper.chmod(0o700)
    no_locale_tools = Path(temporary) / "no-locale-tools"
    no_locale_tools.mkdir()
    no_locale = no_locale_tools / "locale"
    no_locale.write_text(f"#!{sys.executable}\n")
    no_locale.chmod(0o700)
    state = str(Path(temporary) / "failed-locale.json")
    process = TerminalProcess([str(bin_dir / "mosh-rs"), "--local", "--server", str(wrapper),
                               "--", sys.executable, str(Path(__file__).resolve()),
                               "--remote", "startup", state],
                             {"PATH": str(no_locale_tools), "LC_ALL": "C", "LC_CTYPE": "C", "LANG": "C"})
    try:
        process.finish(1)
        assert b"no usable UTF-8 locale" in process.output, "locale startup failure was not visible"
        assert b"retrying" not in process.output, "fatal locale failure entered the retry loop"
        assert not Path(state).exists(), "failed locale selection started the command"
        assert not Path(state + ".starts").exists(), "failed locale selection created a command marker"
    finally:
        process.close()
        cleanup(state)
    print("CLI injected locale failure exits without a command marker or retry", flush=True)

    discovery = Path(temporary) / "discovery-tools"
    discovery.mkdir()
    tool = discovery / "locale"
    for mode, output, error in [
        ("missing", None, b"cannot discover server locales"),
        ("oversized", "sys.stdout.write('x' * (64 * 1024 + 1))", b"locale list exceeds"),
        ("timeout", "time.sleep(6)", b"locale discovery timed out"),
        ("discovered", "print('C.UTF-8')", None),
    ]:
        if output is not None:
            tool.write_text(f"#!{sys.executable}\nimport sys,time\n{output}\n")
            tool.chmod(0o700)
        state = str(Path(temporary) / f"locale-{mode}.json")
        environment = {"PATH": str(discovery), "LC_ALL": "C", "LC_CTYPE": "C", "LANG": "C"}
        if mode == "discovered":
            environment["MOSH_RS_TEST_DISCOVERED"] = "C.UTF-8"
        process = TerminalProcess([str(bin_dir / "mosh-rs"), "--local", "--server", str(wrapper),
                                   "--", sys.executable, str(Path(__file__).resolve()),
                                   "--remote", "startup", state], environment)
        try:
            if error is None:
                process.until(b"STARTUP_READY")
                process.send(b"finish\r")
                process.finish(0)
                assert len(Path(state + ".starts").read_text().splitlines()) == 1
            else:
                process.finish(1)
                assert error in process.output, (mode, bytes(process.output[-4000:]))
                assert b"retrying" not in process.output
                assert not Path(state).exists(), "locale discovery failure started a command"
        finally:
            process.close()
            cleanup(state)
    print("CLI injected locale discovery covers an extra locale, missing utility, bounded output and timeout", flush=True)


def verify_prediction(bin_dir, temporary):
    script = str(Path(__file__).resolve())
    for control in [b"\r", b"\x1b", b"\x1b[A"]:
        state = str(Path(temporary) / ("prediction-" + control.hex() + ".json"))
        process = TerminalProcess([str(bin_dir / "mosh-rs"), "--local", "--server",
                                   str(bin_dir / "mosh-rs-server"), "--predict", "adaptive", "--",
                                   sys.executable, script, "--remote", "prediction", state, control.hex()])
        try:
            process.until(b"PREDICTION_READY")
            for index, glyph in enumerate(b"abc", 2):
                process.send(bytes([glyph]))
                process.until(f"\x1b[3;{index}H".encode())
            start = len(process.output)
            process.send(b"d")
            process.until(b"\x1b[0;4md", start=start)
            start = len(process.output)
            process.send(control)
            if control == b"\x1b":
                deadline = time.monotonic() + 0.2
                while time.monotonic() < deadline:
                    process.pump(0.01)
            process.send(b"S")
            deadline = time.monotonic() + 5
            while not Path(state + ".hidden").exists():
                process.pump(0.01)
                assert time.monotonic() < deadline, "raw/noecho fixture did not receive hidden input"
            assert b"\x1b[0;4mS" not in process.output[start:], "hidden input reused learned prediction confidence"
            print(f"CLI raw/noecho control={control.hex()} hidden predictions=0 tty_bytes={len(process.output)}", flush=True)
            process.send(b"\r")
            process.until(b"PREDICTION_DONE")
            process.finish(0)
            assert b"\x1b[0;4mS" not in process.output[start:], "hidden prediction appeared in drained terminal output"
        finally:
            process.close()
            cleanup(state)


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "--remote":
        sys.exit(remote_fixture(sys.argv[2], sys.argv[3]))
    if len(sys.argv) > 1 and sys.argv[1] == "--proxy":
        proxy_bootstrap(sys.argv[2], sys.argv[3])
        sys.exit(0)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bin-dir", type=Path, default=Path(__file__).resolve().parents[1] / "target" / "debug")
    parser.add_argument("--display-example", type=Path, help="path to the verify_display example used by redraw verification")
    parser.add_argument("--core-example", type=Path, help="path to the verify_core example used by combining verification")
    parser.add_argument("--image-paste", action="store_true", help="exercise image uploads, path rewriting, failure recovery and UDP reconnect through real PTYs")
    parser.add_argument("--network", action="store_true", help="also exercise raw input over impaired UDP and automatic reconnect")
    parser.add_argument("--no-network-suites", action="store_true", help="with --network, skip the suites that have their own flag so CI can run them in parallel")
    parser.add_argument("--liveness", action="store_true", help="exercise idle, one-way UDP loss, pending input and SIGCONT confirmation")
    parser.add_argument("--legacy-input", action="store_true", help="exercise legacy key deadlines, exact PTY bytes and management recovery")
    parser.add_argument("--redraw", action="store_true", help="exercise cached Ctrl-L redraw, key identity, images, effects and rejected input")
    parser.add_argument("--soft-wrap", action="store_true", help="exercise soft-wrap metadata, exact cells and resize/recovery over real PTY/UDP")
    parser.add_argument("--combining", action="store_true", help="exercise orphan combining marks with exact cell and cursor transcript roundtrips")
    parser.add_argument("--evidence-dir", type=Path, help="save raw TTY and case observations")
    parser.add_argument("--saturated-input", action="store_true", help="exercise input rejection, local control and close during a UDP outage")
    parser.add_argument("--diagnostics", action="store_true", help="verify both endpoint logs, blocked terminal output and healthy idle")
    parser.add_argument("--baseline", action="store_true", help="run the deterministic impairment matrix and save comparable metrics")
    arguments = parser.parse_args()
    if arguments.image_paste:
        with tempfile.TemporaryDirectory(prefix="mosh-rs-images-") as temporary:
            verify_image_paste(arguments.bin_dir.resolve(), temporary, evidence_dir=arguments.evidence_dir)
    elif arguments.baseline:
        verify_baseline(arguments.bin_dir.resolve(), arguments.evidence_dir)
    elif arguments.soft_wrap:
        with tempfile.TemporaryDirectory(prefix="mosh-rs-soft-wrap-") as temporary:
            verify_soft_wrap(arguments.bin_dir.resolve(), temporary, arguments.evidence_dir,
                             arguments.display_example.resolve() if arguments.display_example else None)
    elif arguments.combining:
        with tempfile.TemporaryDirectory(prefix="mosh-rs-combining-") as temporary:
            verify_combining(arguments.bin_dir.resolve(), temporary, arguments.evidence_dir,
                             arguments.core_example.resolve() if arguments.core_example else None)
    elif arguments.redraw:
        with tempfile.TemporaryDirectory(prefix="mosh-rs-redraw-") as temporary:
            verify_redraw(arguments.bin_dir.resolve(), temporary, arguments.evidence_dir,
                          arguments.display_example.resolve() if arguments.display_example else None)
    elif arguments.liveness:
        with tempfile.TemporaryDirectory(prefix="mosh-rs-liveness-") as temporary:
            verify_liveness(arguments.bin_dir.resolve(), temporary, arguments.evidence_dir)
    elif arguments.legacy_input:
        with tempfile.TemporaryDirectory(prefix="mosh-rs-legacy-input-") as temporary:
            verify_legacy_input(arguments.bin_dir.resolve(), temporary, arguments.evidence_dir)
    elif arguments.saturated_input:
        with tempfile.TemporaryDirectory(prefix="mosh-rs-saturated-") as temporary:
            verify_saturated_input(arguments.bin_dir.resolve(), temporary)
    else:
        verify(arguments.bin_dir.resolve(), arguments.network, arguments.diagnostics, arguments.evidence_dir,
               arguments.display_example.resolve() if arguments.display_example else None,
               arguments.core_example.resolve() if arguments.core_example else None,
               suites=not arguments.no_network_suites)
