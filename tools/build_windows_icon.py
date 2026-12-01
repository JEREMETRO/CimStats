"""Expose the executable icon under the name Qt's Windows class loader uses."""
from pathlib import Path


def qt_icon_resource(icon_path: Path, output: Path) -> str:
    from PyInstaller.utils.win32.icon import IconFile

    # CopyIcons_FromIco assigns the first ICO's image resources IDs 1..N.
    # Reuse those images for both Explorer's numeric group and Qt's named group.
    icon = IconFile(str(icon_path))
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_bytes(icon.grp_icon_dir() + icon.grp_icondir_entries(1))
    return f'{output},14,IDI_ICON1,0'
