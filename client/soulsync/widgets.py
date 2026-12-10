"""Reusable GTK widgets and helpers."""

import threading

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gio, GLib, GObject, Gtk, Pango  # noqa: E402


def run_async(func, on_done=None, on_error=None):
    """Run *func* in a thread; deliver the result/exception on the GTK main loop."""

    def worker():
        try:
            result = func()
        except Exception as error:  # pylint: disable=broad-except
            if on_error is not None:
                GLib.idle_add(_call, on_error, error)
            return
        if on_done is not None:
            GLib.idle_add(_call, on_done, result)

    threading.Thread(target=worker, daemon=True).start()


def _call(func, arg):
    func(arg)
    return False


# Quality badge #

QUALITY_CLASSES = {"dsd": "q-dsd", "hires": "q-hires", "lossless": "q-lossless", "lossy": "q-lossy",
                   "video": "q-bad", "other": "q-bad"}


def quality_css(quality):
    if not quality:
        return ["q-unknown"]
    classes = [QUALITY_CLASSES.get(quality.get("kind"), "q-unknown")]
    if quality.get("flags"):
        classes.append("q-flagged")
    return classes


# Table #

class Row(GObject.Object):
    __gtype_name__ = "SoulSyncTableRow"
    __gsignals__ = {"changed": (GObject.SignalFlags.RUN_FIRST, None, ())}

    def __init__(self, key, data):
        super().__init__()
        self.key = key
        self.data = data

    def update(self, data):
        self.data = data
        self.emit("changed")


class Column:
    """Column spec.

    kind: text | progress | badge | check
    text(data) -> str; sort(data) -> comparable; css(data) -> [classes]; tooltip(data) -> str
    """

    def __init__(self, title, text=None, sort=None, kind="text", expand=False, width=None, xalign=0.0,
                 css=None, tooltip=None, on_toggle=None, monospace=False, resizable=True):
        self.title = title
        self.text = text or (lambda data: "")
        self.sort = sort
        self.kind = kind
        self.expand = expand
        self.width = width
        self.xalign = xalign
        self.css = css
        self.tooltip = tooltip
        self.on_toggle = on_toggle
        self.monospace = monospace
        self.resizable = resizable


def _cmp(left, right):
    if left is None and right is None:
        return 0
    if left is None:
        return -1
    if right is None:
        return 1
    try:
        return (left > right) - (left < right)
    except TypeError:
        left, right = str(left), str(right)
        return (left > right) - (left < right)


class DataTable(Gtk.ScrolledWindow):

    def __init__(self, columns, multi=True, on_activate=None, on_selection_changed=None, filter_func=None):
        super().__init__(vexpand=True, hexpand=True)
        self.columns = columns
        self._filter_func = filter_func
        self._rows = {}
        self._bindings = {}

        self.store = Gio.ListStore(item_type=Row)
        self.filter = Gtk.CustomFilter.new(self._match, None)
        self.filter_model = Gtk.FilterListModel(model=self.store, filter=self.filter)
        self.view = Gtk.ColumnView(show_row_separators=False, show_column_separators=False,
                                   reorderable=True)
        self.view.add_css_class("data-table")
        self.sort_model = Gtk.SortListModel(model=self.filter_model, sorter=self.view.get_sorter())
        self.selection = (Gtk.MultiSelection if multi else Gtk.SingleSelection)(model=self.sort_model)
        if not multi:
            self.selection.set_autoselect(False)
            self.selection.set_can_unselect(True)
        self.view.set_model(self.selection)
        if multi:
            self.view.set_enable_rubberband(True)

        self.view_columns = []
        for column in columns:
            factory = Gtk.SignalListItemFactory()
            factory.connect("setup", self._setup, column)
            factory.connect("bind", self._bind, column)
            factory.connect("unbind", self._unbind, column)
            view_column = Gtk.ColumnViewColumn(title=column.title, factory=factory)
            view_column.set_expand(column.expand)
            view_column.set_resizable(column.resizable)
            if column.width:
                view_column.set_fixed_width(column.width)
            if column.sort is not None:
                key = column.sort
                view_column.set_sorter(Gtk.CustomSorter.new(
                    lambda a, b, _data, key=key: _cmp(key(a.data), key(b.data)), None))
            self.view.append_column(view_column)
            self.view_columns.append(view_column)

        if on_activate is not None:
            self.view.connect("activate", lambda _view, position: on_activate(self.sort_model.get_item(position).data))
        if on_selection_changed is not None:
            self.selection.connect("selection-changed", lambda *_args: on_selection_changed())

        self.set_child(self.view)

    # Cells #

    def _setup(self, _factory, cell, column):
        if column.kind == "progress":
            widget = Gtk.ProgressBar(show_text=True, valign=Gtk.Align.CENTER)
            widget.add_css_class("cell-progress")
        elif column.kind == "check":
            widget = Gtk.CheckButton(halign=Gtk.Align.CENTER)
            widget._handler = None
        elif column.kind == "badge":
            widget = Gtk.Label(xalign=0.5, halign=Gtk.Align.START, valign=Gtk.Align.CENTER)
            widget.add_css_class("badge")
            widget.set_ellipsize(Pango.EllipsizeMode.END)
        else:
            widget = Gtk.Label(xalign=column.xalign)
            widget.set_ellipsize(Pango.EllipsizeMode.END)
            if column.monospace:
                widget.add_css_class("numeric")
        widget._css = []
        cell.set_child(widget)

    def _render(self, widget, row, column):
        data = row.data
        if column.kind == "progress":
            raw = column.text(data)
            widget.set_visible(raw is not None)
            value = max(0.0, min(1.0, float(raw or 0)))
            widget.set_fraction(value)
            widget.set_text(f"{value * 100:.0f}%")
        elif column.kind == "check":
            if widget._handler is not None:
                widget.handler_block(widget._handler)
            widget.set_active(bool(column.text(data)))
            if widget._handler is not None:
                widget.handler_unblock(widget._handler)
        else:
            text = str(column.text(data) or "")
            widget.set_text(text)
            if column.kind == "badge":
                widget.set_visible(bool(text))
        for css in widget._css:
            widget.remove_css_class(css)
        widget._css = list(column.css(data)) if column.css else []
        for css in widget._css:
            widget.add_css_class(css)
        if column.tooltip:
            widget.set_tooltip_text(column.tooltip(data) or None)

    def _bind(self, _factory, cell, column):
        widget = cell.get_child()
        row = cell.get_item()
        handler = row.connect("changed", lambda r: self._render(widget, r, column))
        self._bindings[widget] = (row, handler)
        if column.kind == "check" and column.on_toggle:
            widget._handler = widget.connect("toggled", lambda w: column.on_toggle(row.data, w.get_active()))
        self._render(widget, row, column)

    def _unbind(self, _factory, cell, column):
        widget = cell.get_child()
        binding = self._bindings.pop(widget, None)
        if binding is not None:
            row, handler = binding
            row.disconnect(handler)
        if column.kind == "check" and getattr(widget, "_handler", None) is not None:
            widget.disconnect(widget._handler)
            widget._handler = None

    # Data #

    def _match(self, row, _data):
        return self._filter_func(row.data) if self._filter_func else True

    def set_filter(self, func):
        self._filter_func = func
        self.refilter()

    def refilter(self):
        self.filter.changed(Gtk.FilterChange.DIFFERENT)

    def resort(self):
        sorter = self.view.get_sorter()
        if sorter is not None:
            sorter.changed(Gtk.SorterChange.DIFFERENT)

    def clear(self):
        self._rows.clear()
        self.store.remove_all()

    def append(self, items):
        """items: iterable of (key, data); existing keys are updated."""
        new = []
        for key, data in items:
            row = self._rows.get(key)
            if row is None:
                row = Row(key, data)
                self._rows[key] = row
                new.append(row)
            else:
                row.update(data)
        if new:
            self.store.splice(self.store.get_n_items(), 0, new)

    def set_rows(self, items):
        """Replace contents, keeping row objects (and selection) for unchanged keys."""
        items = list(items)
        keys = {key for key, _data in items}
        removed = [key for key in self._rows if key not in keys]
        if removed:
            removed_set = set(removed)
            for key in removed:
                self._rows.pop(key, None)
            for index in range(self.store.get_n_items() - 1, -1, -1):
                if self.store.get_item(index).key in removed_set:
                    self.store.remove(index)
        self.append(items)

    def update_row(self, key, data):
        row = self._rows.get(key)
        if row is not None:
            row.update(data)

    def get(self, key):
        row = self._rows.get(key)
        return row.data if row else None

    def all_data(self):
        return [self.store.get_item(index).data for index in range(self.store.get_n_items())]

    def visible_count(self):
        return self.sort_model.get_n_items()

    def selected(self):
        bitset = self.selection.get_selection()
        result = []
        for index in range(bitset.get_size()):
            position = bitset.get_nth(index)
            item = self.sort_model.get_item(position)
            if item is not None:
                result.append(item.data)
        return result

    def select_all(self):
        if isinstance(self.selection, Gtk.MultiSelection):
            self.selection.select_all()

    def unselect_all(self):
        self.selection.unselect_all()

    def sort_by(self, column_index, descending=True):
        self.view.sort_by_column(self.view_columns[column_index],
                                 Gtk.SortType.DESCENDING if descending else Gtk.SortType.ASCENDING)


# Cards #

class StatCard(Gtk.Box):
    """Big number + label, used on Dashboard and Playlist pages."""

    def __init__(self, label, value="—", css=None):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        self.add_css_class("stat-card")
        if css:
            self.add_css_class(css)
        self.value = Gtk.Label(label=value, xalign=0)
        self.value.add_css_class("stat-value")
        self.label = Gtk.Label(label=label, xalign=0)
        self.label.add_css_class("stat-label")
        self.append(self.value)
        self.append(self.label)

    def set_value(self, value):
        self.value.set_text(str(value))


class InfoCard(Gtk.Box):
    """Card with a title, an icon and arbitrary content."""

    def __init__(self, title, icon_name=None):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        self.add_css_class("card")
        self.add_css_class("info-card")
        header = Gtk.Box(spacing=8)
        if icon_name:
            icon = Gtk.Image.new_from_icon_name(icon_name)
            icon.add_css_class("card-icon")
            header.append(icon)
        label = Gtk.Label(label=title, xalign=0, hexpand=True)
        label.add_css_class("heading")
        header.append(label)
        self.header = header
        self.append(header)
        self.body = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        self.append(self.body)


def kv_row(key, value=""):
    box = Gtk.Box(spacing=12)
    key_label = Gtk.Label(label=key, xalign=0, hexpand=True)
    key_label.add_css_class("dim-label")
    value_label = Gtk.Label(label=value, xalign=1, selectable=True, max_width_chars=30)
    value_label.set_ellipsize(Pango.EllipsizeMode.MIDDLE)
    value_label.set_tooltip_text(value or None)
    box.append(key_label)
    box.append(value_label)
    box.value = value_label
    return box


def load_image_async(picture, url, size=None):
    """Load a remote image (artwork) into a Gtk.Picture."""
    if not url:
        return
    import urllib.request  # pylint: disable=import-outside-toplevel
    from gi.repository import Gdk  # pylint: disable=import-outside-toplevel

    def fetch():
        request = urllib.request.Request(url, headers={"User-Agent": "SoulSync"})
        with urllib.request.urlopen(request, timeout=20) as response:
            return response.read()

    def done(data):
        try:
            texture = Gdk.Texture.new_from_bytes(GLib.Bytes.new(data))
            picture.set_paintable(texture)
        except GLib.Error:
            pass

    run_async(fetch, done, lambda _error: None)


def empty_state(icon, title, description=""):
    page = Adw.StatusPage(icon_name=icon, title=title, description=description, vexpand=True)
    page.add_css_class("compact")
    return page
