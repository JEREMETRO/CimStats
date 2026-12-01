"""The Qt class icon aliases the same image IDs used by the EXE icon."""
import struct
from pathlib import Path

from build_windows_icon import qt_icon_resource


def test_qt_group_reuses_all_executable_icon_sizes(tmp_path):
    source = Path(__file__).resolve().parents[1] / 'frontend/static/branding/cimstats/cimstats.ico'
    output = tmp_path / 'qt-icon-group.bin'
    assert qt_icon_resource(source, output) == f'{output},14,IDI_ICON1,0'
    ico, group = source.read_bytes(), output.read_bytes()
    assert group[:6] == ico[:6]
    count = struct.unpack_from('<H', ico, 4)[0]
    assert len(group) == 6 + count * 14
    for index in range(count):
        assert group[6 + index * 14:18 + index * 14] == ico[6 + index * 16:18 + index * 16]
        assert struct.unpack_from('<H', group, 18 + index * 14)[0] == index + 1
