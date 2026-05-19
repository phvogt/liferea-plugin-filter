r"""
Liferea Plugin Filter

A Liferea plugin for filtering feeds and articles.
Removes articles matching configured regex filter patterns.
Filter patterns are read from ~/.config/liferea-plugin-filter/patterns.txt

Format:
  - Lines starting with # are comments
  - Empty lines are skipped
  - Each line is a regex pattern (compiled with re.IGNORECASE)
  - Global patterns (apply to all feeds) go at the top
  - Feed-specific sections use [Feed Name] headers:

    # Global patterns
    breaking\s+news
    press\s+release

    [Feed Name]
    feed_specific_pattern

    [Another Feed]
    another_pattern
"""

import gi
import datetime
import os
import re
from typing import Any, Dict, List, Optional, Tuple
gi.require_version('Gtk', '3.0')
gi.require_version('Liferea', '3.0')
from gi.repository import GObject, Gtk, Liferea, GLib

# Configuration file path
CONFIG_DIR = os.path.expanduser('~/.config/liferea-plugin-filter')
CONFIG_FILE = os.path.join(CONFIG_DIR, 'patterns.txt')

# How often to re-scan for missed items (ms)
SCAN_INTERVAL = 2000

class LifereaPluginFilter (GObject.Object, Liferea.ShellActivatable):
    __gtype_name__ = 'LifereaPluginFilter'

    shell = GObject.property(type=Liferea.Shell)

    global_regex = []
    feed_regex = {}

    itemlist = None
    current_model = None
    current_feed_name = None

    row_inserted_id = None
    scan_timeout_id = None
    feed_list_handler_id = None

    def do_activate(self) -> None:
        """Called when the plugin is enabled.

        Loads filter patterns and schedules UI initialization.
        """
        self._log('liferea-plugin-filter: Plugin activated')
        self.global_regex, self.feed_regex = self._load_filter_patterns()
        if self.global_regex:
            self._log(f'  Global regex patterns ({len(self.global_regex)}): {[p.pattern for p in self.global_regex]}')
        if self.feed_regex:
            for feed, patterns in self.feed_regex.items():
                self._log(f'  Feed-specific regex for "{feed}" ({len(patterns)}): {[p.pattern for p in patterns]}')
        GLib.idle_add(self._on_ui_ready)

    def do_deactivate(self) -> None:
        """Called when the plugin is disabled.

        Cleans up all signal handlers and periodic scan timers.
        """
        self._log('liferea-plugin-filter: Plugin deactivated')

        # Stop periodic scan
        if self.scan_timeout_id is not None:
            GLib.source_remove(self.scan_timeout_id)
            self.scan_timeout_id = None

        # Disconnect model signal
        if self.current_model is not None and self.row_inserted_id is not None:
            try:
                self.current_model.disconnect(self.row_inserted_id)
            except Exception:
                pass
            self.row_inserted_id = None
            self.current_model = None

        # Disconnect feed list signal
        try:
            feedlist_treeview = self.shell.lookup('feedlist')
            if feedlist_treeview and self.feed_list_handler_id:
                selection = feedlist_treeview.get_selection()
                if selection:
                    selection.disconnect(self.feed_list_handler_id)
                    self.feed_list_handler_id = None
        except Exception:
            pass

    def _on_ui_ready(self) -> bool:
        """Called when the UI is ready.

        Initializes the item list filter, connects to feed selection changes,
        and starts periodic scanning.

        Returns:
            False to indicate this callback should only run once.
        """
        itemlist = self._find_itemlist_treeview()

        if itemlist is None:
            self._log('  itemlist TreeView not found')
            return False

        self.itemlist = itemlist
        model = itemlist.get_model()
        if model is None:
            self._log('  no model yet (select a feed first)')
            return True  # Keep trying

        self._setup_model(model)

        # Connect to feed selection changes via GTK TreeView selection
        try:
            feedlist_treeview = self.shell.lookup('feedlist')
            if feedlist_treeview:
                selection = feedlist_treeview.get_selection()
                if selection:
                    self.feed_list_handler_id = selection.connect(
                        'changed', self._on_feed_selection_changed
                    )
                    # Get initial feed name
                    self.current_feed_name = self._get_selected_feed_name()
                    self._log(f'  Connected to feed selection changes, current feed: "{self.current_feed_name}"')
        except Exception as e:
            self._log(f'  Warning: could not connect to feed selection: {e}')

        removed = self._filter_items(model)
        if removed > 0:
            self._log(f'  Removed {removed} item(s) matching filter')
        else:
            self._log('  No matching items to remove')

        # Start periodic re-scan to catch late-arriving items
        if self.scan_timeout_id is None:
            self.scan_timeout_id = GLib.timeout_add(SCAN_INTERVAL, self._periodic_scan)
            self._log(f'  Filter active - scanning every {SCAN_INTERVAL}ms')

        return False  # Only run once

    def _find_itemlist_treeview(self) -> Optional[Gtk.TreeView]:
        """Find the item list TreeView by traversing the widget hierarchy.

        Returns:
            The TreeView widget for the item list, or None if not found.
        """
        for viewport_name in ["normalViewItems", "wideViewItems"]:
            viewport = self.shell.lookup(viewport_name)
            if viewport is None:
                continue
            for child in viewport.get_children():
                if isinstance(child, Gtk.ScrolledWindow):
                    for sc_child in child.get_children():
                        if isinstance(sc_child, Gtk.TreeView):
                            return sc_child
                elif isinstance(child, Gtk.TreeView):
                    return child
        return None

    def _setup_model(self, model: Gtk.TreeModel) -> None:
        """Set up signal handlers on a model. Disconnects old model if needed.

        Args:
            model: The GTK tree model to connect signals to.
        """
        # Disconnect old model if different
        if self.current_model is not None and self.current_model is not model:
            if self.row_inserted_id is not None:
                try:
                    self.current_model.disconnect(self.row_inserted_id)
                except Exception:
                    pass
            self.row_inserted_id = None
            self._log(f'  Model changed, reconnected filter')

        self.current_model = model
        self.row_inserted_id = model.connect('row-inserted', self._on_row_inserted)

    def _on_feed_selection_changed(self, selection: Gtk.TreeSelection) -> None:
        """Called when the feed selection changes in the feed list TreeView.

        Args:
            selection: The GTK tree selection that changed.
        """
        feed_name = self._get_selected_feed_name()
        if feed_name:
            old_feed = self.current_feed_name
            self.current_feed_name = feed_name
            if old_feed != self.current_feed_name:
                active = self._get_active_patterns()
                self._log(f'  Feed changed: "{old_feed}" -> "{self.current_feed_name}"')
                self._log(f'  Active patterns ({len(active)}): {[p.pattern for p in active]}')
                self._log(f'  calling periodic scan now')
                self._periodic_scan()

    def _on_row_inserted(self, model: Gtk.TreeModel, path: Gtk.TreePath, iterator: Gtk.TreeIter) -> None:
        """Called when a new row is inserted into the model.

        Args:
            model: The GTK tree model.
            path: The tree path of the inserted row.
            iterator: The tree iterator pointing to the inserted row.
        """
        try:
            matched, title = self._item_matches_filter(model, iterator)
            if matched:
                model.remove(iterator)
                self._log(f'  REMOVED (live): {title}')
        except Exception as e:
            self._log(f'  Warning: could not filter new item: {e}')

    def _periodic_scan(self) -> bool:
        """Periodically re-scan for items that arrived after initial filter.

        Returns:
            True to keep the timeout active.
        """

        if self.itemlist is None:
            return False

        model = self.itemlist.get_model()
        if model is None:
            return True  # Keep trying, no model yet

        # Detect model change (feed switch)
        if model is not self.current_model:
            self._setup_model(model)
            self._log(f'  Detected model change (feed switch?), filtering...')

        removed = self._filter_items(model)
        if removed > 0:
            self._log(f'  Periodic scan: removed {removed} item(s)')

        return True  # Keep repeating

    def _load_filter_patterns(self) -> Tuple[List[re.Pattern], Dict[str, List[re.Pattern]]]:
        """Load regex filter patterns from the configuration file.

        Lines starting with # are treated as comments and skipped.
        Empty lines are skipped.
        Sections are denoted by [Feed Name] headers.
        Each line is compiled as a case-insensitive regex.

        Returns:
            A tuple (global_regex, feed_regex) where:
                global_regex: List of compiled regex patterns applying to all feeds.
                feed_regex: Dict mapping feed name to list of compiled regex patterns.
        """
        global_regex = []
        feed_regex = {}
        current_section = None  # None = global section

        if not os.path.exists(CONFIG_FILE):
            self._log(f'  Warning: Filter config file not found: {CONFIG_FILE}')
            self._log(f'  Please create it with one regex pattern per line.')
            self._log(f'  Lines starting with # are comments.')
            self._log(f'  Use [Feed Name] sections for feed-specific patterns.')
            return global_regex, feed_regex

        try:
            with open(CONFIG_FILE, 'r', encoding='utf-8') as f:
                for line in f:
                    line = line.strip()
                    if not line or line.startswith('#'):
                        continue
                    # Check for section header
                    if line.startswith('[') and line.endswith(']'):
                        current_section = line[1:-1]
                        if current_section not in feed_regex:
                            feed_regex[current_section] = []
                        continue
                    # Compile as regex
                    try:
                        compiled = re.compile(line, re.IGNORECASE)
                    except re.error as e:
                        self._log(f'  Warning: invalid regex "{line}": {e}')
                        continue
                    # Add pattern to current section
                    if current_section is None:
                        global_regex.append(compiled)
                    else:
                        feed_regex[current_section].append(compiled)
        except Exception as e:
            self._log(f'  Error reading filter config file: {e}')

        return global_regex, feed_regex

    def _get_active_patterns(self) -> List[re.Pattern]:
        """Get all active regex patterns for the current feed.

        Returns:
            Combined list of global and feed-specific compiled regex patterns.
        """
        regex = list(self.global_regex)
        if self.current_feed_name and self.current_feed_name in self.feed_regex:
            regex.extend(self.feed_regex[self.current_feed_name])
        return regex

    def _filter_items(self, model: Gtk.TreeModel) -> int:
        """Remove items from the model matching filter patterns.

        Args:
            model: The GTK tree model to filter.

        Returns:
            The number of items removed.
        """

        if model is None:
            return 0
        
        # Collect iterators to remove (can't modify model while iterating)
        to_remove = []
        iterator = model.get_iter_first()
        while iterator:
            matched, title = self._item_matches_filter(model, iterator)
            if matched:
                to_remove.append((iterator.copy(), title))
            iterator = model.iter_next(iterator)

        # Remove collected items and log each one
        for iter_copy, title in to_remove:
            self._log(f'  REMOVED: {title}')
            try:
                model.remove(iter_copy)
            except Exception as e:
                self._log(f'  Warning: could not remove item: {e}')
        
        return len(to_remove)

    def _item_matches_filter(self, model: Gtk.TreeModel, iterator: Gtk.TreeIter) -> Tuple[bool, str]:
        """Check title against active patterns.

        Args:
            model: The GTK tree model containing the item.
            iterator: The tree iterator pointing to the item.

        Returns:
            A tuple (matched, title) where matched indicates whether the
            item title matches any active filter pattern, and title is
            the item's title string.
        """
        try:
            title = self._to_str(model.get(iterator, 2)[0])
        except Exception as e:
            self._log(f'  Warning: model column read failed: {e}')
            return False, ""

        patterns = self._get_active_patterns()
        matched = any(rx.search(title) for rx in patterns)
        return matched, title

    def _get_selected_feed_name(self) -> Optional[str]:
        """Get the name of the currently selected feed from the feed list TreeView.

        Returns:
            The plain text feed name with Pango markup stripped, or None
            if no feed is selected or an error occurs.
        """
        try:
            feedlist_treeview = self.shell.lookup('feedlist')
            if not feedlist_treeview:
                return None
            selection = feedlist_treeview.get_selection()
            if not selection:
                return None
            model, treeiter = selection.get_selected()
            if not model or not treeiter:
                return None
            # Column 0 is FS_LABEL (feed name, may contain markup)
            feed_label = model.get(treeiter, 0)[0]
            if not feed_label:
                return None
            # Strip Pango markup to get plain text feed name
            feed_name = re.sub(r'<[^>]+>', '', feed_label)
            return feed_name
        except Exception as e:
            self._log(f'  Warning: could not get feed name: {e}')
            return None

    def _log(self, msg: str) -> None:
        """Print a message with a timestamp prefix.

        Args:
            msg: The message to print.
        """
        print(f'[{datetime.datetime.now().astimezone().isoformat()}] {msg}')

    def _to_str(self, val: Any) -> str:
        """Safely convert a model column value to a string.

        Args:
            val: The value to convert.

        Returns:
            The string representation of the value, or an empty string if
            conversion fails or the value is a GObject pointer.
        """
        if val is None:
            return ""
        if isinstance(val, str):
            return val
        try:
            s = str(val)
            if "object at" in s or "GPointer" in s:
                return ""
            return s
        except Exception:
            return ""





