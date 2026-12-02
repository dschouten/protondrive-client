import time
from datetime import datetime

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")

from protondrive_client.ui.items import NodeItem, format_time, natural_key  # noqa: E402
from protondrive_client.ui.window import section_trail, trail_from_text  # noqa: E402


def test_trail_from_text_variants():
    assert trail_from_text("/my-files/A/B") == [
        ("My files", "/my-files"),
        ("A", "/my-files/A"),
        ("B", "/my-files/A/B"),
    ]
    # Relative paths are inside My files
    assert trail_from_text("A") == [("My files", "/my-files"), ("A", "/my-files/A")]
    assert trail_from_text("/trash") == section_trail("trash")
    # Escaped slash stays inside one name
    assert trail_from_text("/my-files/a\\/b")[-1] == ("a/b", "/my-files/a\\/b")
    assert trail_from_text("/") is None


def test_natural_sort_key():
    names = ["file10", "File2", "file1", "apple"]
    assert sorted(names, key=natural_key) == ["apple", "file1", "File2", "file10"]


def test_format_time_relative():
    now = datetime(2026, 12, 1, 15, 0).timestamp()
    assert format_time(datetime(2026, 12, 1, 9, 5).timestamp(), now) == "09:05"
    assert format_time(datetime(2026, 11, 30, 9, 5).timestamp(), now) == "Yesterday"
    assert format_time(datetime(2026, 11, 27, 9, 5).timestamp(), now) == "Fri"
    assert format_time(datetime(2026, 2, 3).timestamp(), now) == "3 Feb"
    assert format_time(datetime(2023, 2, 3).timestamp(), now) == "3 Feb 2023"
    assert format_time(0) == ""


def test_node_item_formatting_and_icons():
    f = NodeItem(
        {
            "uid": "u",
            "name": "Report.pdf",
            "type": "file",
            "size": 20000,
            "media_type": "application/pdf",
            "mtime": time.time(),
        }
    )
    assert f.size_text.replace("\xa0", " ") == "20.0 kB" and not f.is_folder
    assert f.gicon() is not None
    d = NodeItem({"uid": "d", "name": "Docs", "type": "folder", "size": -1})
    assert d.size_text == "" and "pdc-folder" in d.gicon().get_names()
    unknown = NodeItem({"uid": "x", "name": "notes.md", "type": "file", "media_type": ""})
    assert unknown.gicon() is not None
