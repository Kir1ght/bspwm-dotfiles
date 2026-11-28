"""Shared launch arguments for the local and online wallpaper grid."""


def grid_args(count: int, *, online: bool = False) -> list[str]:
    # Rofi 2.x caps dynamic height by item count, not ceil(items / columns).
    # Supply a row cap for the data actually sent, without fixing pixel height.
    rows = max(1, min(3, (count + 3) // 4))
    theme = "wallpaper-online.rasi" if online else "wallpaper.rasi"
    return ["-theme", theme, "-theme-str",
            f"* {{ grid-rows: {rows}; grid-short-rows: {min(rows, 2)}; }}"]
