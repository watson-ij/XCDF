"""Faults of the read path found in December 2026: each test fails, or dies, on the reader before the mend."""
import struct
import subprocess
import sys
import zlib
from pathlib import Path

import numpy as np
import pytest

import xcdf
from xcdf import File

ROOT = str(Path(xcdf.__file__).parents[1 if Path(xcdf.__file__).name == "__init__.py" else 0])

HEADER, BLOCK_DATA, DEFLATED = 0x436FC8A4, 0x37DF239D, 0x7E4A26B7
PIECE = 1 << 17


def frames(raw):
    """[type, payload as stored, deflated] of every frame."""
    out, p = [], 0
    while p < len(raw):
        kind, size, _ = struct.unpack_from("<3I", raw, p)
        p += 12
        deflated = kind == DEFLATED
        if deflated:
            kind = struct.unpack_from("<I", raw, p)[0]
            p += 4
        out.append([kind, raw[p:p + size], deflated])
        p += size
    return out


def pack(frame_list):
    raw = b""
    for kind, payload, deflated in frame_list:
        head = [DEFLATED if deflated else kind, len(payload), zlib.adler32(payload)] + ([kind] if deflated else [])
        raw += struct.pack(f"<{len(head)}I", *head) + payload
    return raw


def write(path, events, block=None):
    """n, v[n] (0-255) and row number per event; v takes 8 bits each, so a block is v's bytes and the row bits."""
    with File(str(path), "w") as f:
        n, v, row = f.allocate_uint_field("n", 1, ""), f.allocate_uint_field("v", 1, "n"), f.allocate_uint_field("row", 1, "")
        for i, e in enumerate(events):
            n.add(len(e))
            if len(e):
                v.add(np.asarray(e).tolist())
            row.add(i)
            f.write()


def small(path, n):
    rng = np.random.default_rng(1)
    ev = [rng.integers(0, 256, 5) for _ in range(n)]
    write(path, ev)
    return ev


def without_pointer(path):
    """Take the pointer to the trailer out of the file header, as in files written to a stream (HAWC's raw data)."""
    fr = frames(path.read_bytes())
    assert fr[0][0] == HEADER
    fr[0][1] = fr[0][1][:4] + bytes(8) + fr[0][1][12:]
    path.write_bytes(pack(fr))


def without_table(path):
    """As without_pointer, and the trailer empty (no count, no blocks): the layout of HAWC's trig_ files."""
    without_pointer(path)
    fr = frames(path.read_bytes())
    fr[-1][1:] = [bytes(24), False]  # count, blocks, comments, globals, aliases
    path.write_bytes(pack(fr))


def check(got, ev, rows):
    np.testing.assert_array_equal(got["row"][0], [r % 100000 for r in rows])
    np.testing.assert_array_equal(got["v"][0], np.concatenate([ev[r] for r in rows]))


def test_block_whose_input_piece_ends_with_a_full_output_piece(tmp_path):
    """The first 128 KiB of the deflated block give exactly 256 KiB: inflation used to stop there."""
    path, noise, zeros = tmp_path / "a.xcd", np.random.default_rng(0).integers(0, 256, 3 * PIECE), PIECE
    for _ in range(200):
        event = np.concatenate([np.zeros(zeros, int), noise])
        write(path, [event])
        data = [p for k, p, d in frames(path.read_bytes()) if k == BLOCK_DATA][0]
        got = len(zlib.decompressobj().decompress(data[:PIECE]))
        if got == 2 * PIECE:
            break
        zeros += 2 * PIECE - got
    assert got == 2 * PIECE and len(data) > PIECE
    np.testing.assert_array_equal(next(File(str(path), "r"))["v"], event)


def test_incomplete_deflated_block_is_refused(tmp_path):
    path = tmp_path / "a.xcd"
    write(path, [np.random.default_rng(0).integers(0, 256, 1000)])
    fr = frames(path.read_bytes())
    i = [k for k, _, _ in fr].index(BLOCK_DATA)
    fr[i][1] = fr[i][1][:-100]
    path.write_bytes(pack(fr))
    without_pointer(path)  # the trailer has moved
    with pytest.raises(RuntimeError, match="decompressing"):
        next(File(str(path), "r"))


def test_block_shorter_than_its_events_is_refused(tmp_path):
    path = tmp_path / "a.xcd"
    write(path, [np.random.default_rng(0).integers(0, 256, 1000)])
    fr = frames(path.read_bytes())
    i = [k for k, _, _ in fr].index(BLOCK_DATA)
    fr[i][1] = zlib.compress(zlib.decompress(fr[i][1])[:500])
    path.write_bytes(pack(fr))
    without_pointer(path)  # the trailer has moved
    with pytest.raises(RuntimeError, match="too short"):
        next(File(str(path), "r"))


@pytest.mark.parametrize("strip", [without_pointer, without_table])
@pytest.mark.parametrize("read_first", [0, 1, 1500, 2300])
def test_count_without_trailer_pointer(tmp_path, read_first, strip):
    """The count is the same each time, and the last block stays readable (it was left out of the second count)."""
    path = tmp_path / "a.xcd"
    ev = small(path, 2486)
    strip(path)
    f = File(str(path), "r")
    for i in range(read_first):
        assert next(f)["row"] == i
    assert [len(f), len(f), len(f)] == [2486] * 3
    for i in range(read_first, 2486):
        r = next(f)
        assert r["row"] == i
        np.testing.assert_array_equal(r["v"], ev[i])
    assert list(f) == list(f) == []
    assert len(f) == 2486
    rows = [2485, 3, 1999, 2000]
    check(f.read_fields(rows, ["v", "row"]), ev, rows)


@pytest.mark.parametrize("pointer", [True, False])
@pytest.mark.parametrize("gap", [0, 1 << 40])
def test_rows_outside_the_file(tmp_path, pointer, gap):
    path = tmp_path / "a.xcd"
    ev = small(path, 1500)
    if not pointer:
        without_pointer(path)
    for bad in ([1499, 1500], [1500], [1501], [99999], [5, 99999], [-1], [3, -5]):
        f = File(str(path), "r")
        with pytest.raises(IndexError):
            f.read_fields(bad, ["row"], max_gap=gap)
        for rows in ([1499], [1200, 1100, 1498]):
            check(f.read_fields(rows, ["v", "row"], max_gap=gap), ev, rows)


@pytest.mark.parametrize("what", ["next(f); del f", "\ntry:\n  list(f)\nexcept RuntimeError: pass\ndel f"])
def test_damage_in_a_prefetched_block_does_not_abort(tmp_path, what):
    path = tmp_path / "a.xcd"
    rng = np.random.default_rng(0)
    write(path, [rng.integers(0, 256, 300) for _ in range(2500)])
    raw = bytearray(path.read_bytes())
    raw[len(raw) // 2] ^= 255  # in the second of three blocks
    path.write_bytes(raw)
    code = f"import sys; sys.path.insert(0, {ROOT!r}); from xcdf import File; f = File({str(path)!r}, 'r'); {what}; print('alive')"
    p = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
    assert p.returncode == 0 and "alive" in p.stdout, p.stderr


@pytest.mark.parametrize("pointers", [(False, False), (True, False), (False, True)])
def test_concatenated_files_without_all_pointers(tmp_path, pointers):
    """Going back before the end of the file entered the first file's blocks twice into the block table."""
    a, b, path = tmp_path / "a.xcd", tmp_path / "b.xcd", tmp_path / "c.xcd"
    ev = small(a, 1500) + small(b, 1300)
    for p, has in zip((a, b), pointers):
        if not has:
            without_pointer(p)
    path.write_bytes(a.read_bytes() + b.read_bytes())
    f = File(str(path), "r")
    for _ in range(1600):
        next(f)
    f.rewind()
    assert len(f) == 2800
    for r in (1700, 2799, 10, 1499, 1500, 2600):
        got = f.read_fields([r], ["v", "row"])
        np.testing.assert_array_equal(got["v"][0], ev[r])
        assert got["row"][0][0] == (r if r < 1500 else r - 1500)


@pytest.mark.parametrize("a_like", [None, without_pointer, without_table])
@pytest.mark.parametrize("b_like", [None, without_pointer, without_table])
@pytest.mark.parametrize("count_first", [True, False])
def test_concatenated_files_of_mixed_layout(tmp_path, a_like, b_like, count_first):
    """A block table that lacks the blocks of one part gave rows of another block, or refused rows that exist."""
    a, b, path = tmp_path / "a.xcd", tmp_path / "b.xcd", tmp_path / "c.xcd"
    ev = small(a, 1500) + small(b, 1300)
    for p, like in ((a, a_like), (b, b_like)):
        if like:
            like(p)
    path.write_bytes(a.read_bytes() + b.read_bytes())
    f = File(str(path), "r")
    if count_first:
        assert len(f) == 2800
    for r in np.random.default_rng(3).permutation(np.arange(0, 2800, 37)).tolist() + [2799]:
        got = f.read_fields([r], ["v", "row"])
        np.testing.assert_array_equal(got["v"][0], ev[r])
        assert got["row"][0][0] == (r if r < 1500 else r - 1500)
    assert len(f) == 2800


def test_truncated_file_stays_an_error(tmp_path):
    """After the first error the file must not look like a shorter, healthy one."""
    path = tmp_path / "a.xcd"
    small(path, 2486)
    without_pointer(path)
    path.write_bytes(path.read_bytes()[:-3000])
    f = File(str(path), "r")
    for _ in range(3):
        with pytest.raises(RuntimeError):
            list(f)
        with pytest.raises(RuntimeError):
            len(f)


def test_event_numbers_after_a_damaged_block(tmp_path):
    """Reading on after an error gives the events of the next block under their own numbers, nothing from the damaged one."""
    path = tmp_path / "a.xcd"
    ev = small(path, 2486)
    without_table(path)  # the damaged block below has another size: a table would be out of date
    fr = frames(path.read_bytes())
    i = [k for k, f in enumerate(fr) if f[0] == BLOCK_DATA][1]  # rows 1000-1999
    for payload in (fr[i][1][:-50], zlib.compress(zlib.decompress(fr[i][1])[:500])):
        path.write_bytes(pack(fr[:i] + [[BLOCK_DATA, payload, True]] + fr[i + 1:]))
        f, rows = File(str(path), "r"), []
        for _ in range(3000):
            try:
                rows.append(next(f)["row"])
            except RuntimeError:
                continue
            except StopIteration:
                break
        assert rows[:1000] == list(range(1000)) and rows[-486:] == list(range(2000, 2486)) and len(rows) < 1600
        f = File(str(path), "r")
        with pytest.raises(RuntimeError):
            list(f)
        check(f.read_fields([2100, 2400], ["v", "row"], max_gap=0), ev, [2100, 2400])


def test_seek_after_an_error_met_by_seek(tmp_path):
    """read_fields into a damaged block raised; the next call then gave row 3000 for row 1000."""
    path = tmp_path / "a.xcd"
    ev = small(path, 4500)
    fr = frames(path.read_bytes())
    i = [k for k, f in enumerate(fr) if f[0] == BLOCK_DATA][2]  # rows 2000-2999
    damaged = bytearray(fr[i][1])
    damaged[len(damaged) // 2:] = bytes(len(damaged) - len(damaged) // 2)  # same size, checksum made valid by pack()
    fr[i][1] = bytes(damaged)
    path.write_bytes(pack(fr))
    f = File(str(path), "r")
    for row in (1000, 500, 3500, 4499):
        with pytest.raises((RuntimeError, IndexError)):
            f.read_fields([2500], ["row"])
        check(f.read_fields([row], ["v", "row"]), ev, [row])
