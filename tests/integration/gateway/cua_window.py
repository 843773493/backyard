"""隔离 Xvfb 中的 GTK 表单，只在真实按钮事件到达后生成回执。"""

import secrets
import sys
from pathlib import Path

# Debian 系的 PyGObject 由系统 GTK 提供，项目 Python 默认不搜索其安装目录。
sys.path.append("/usr/lib/python3/dist-packages")
import gi

gi.require_version("Gtk", "3.0")
from gi.repository import Gtk

window = Gtk.Window(title=sys.argv[1])
window.set_default_size(340, 180)
box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
entry = Gtk.Entry()
entry.get_accessible().set_name("Message")
if len(sys.argv) == 4:
    entry.set_max_length(int(sys.argv[3]))

    def changed(field):
        with Path(sys.argv[2]).with_suffix(".changes").open("a", encoding="utf-8") as out:
            print(field.get_text(), file=out)

    entry.connect("changed", changed)
button = Gtk.Button(label="Submit")
label = Gtk.Label(label="Waiting")


def submit(_button):
    recipe = Path(sys.argv[2]).with_suffix(".seed")
    if recipe.exists():
        seed = int(recipe.read_text())
        receipt = ("orange", "yellow", "purple", "silver")[seed % 4] + " " + ("apple", "garden", "river", "window")[seed // 4]
    else:
        receipt = "Receipt-" + secrets.token_hex(6)
    label.set_text(receipt)
    with Path(sys.argv[2]).open("a", encoding="utf-8") as out:
        print(entry.get_text(), receipt, file=out)


button.connect("clicked", submit)
window.connect("focus-out-event", lambda *_: print("focus-out", flush=True))
window.connect("key-press-event", lambda *_: print("key-press", flush=True))
window.connect("focus-in-event", lambda *_: print("focus-in", flush=True))
for widget in (entry, button, label):
    box.pack_start(widget, True, True, 0)
window.add(box)
window.show_all()
Gtk.main()
