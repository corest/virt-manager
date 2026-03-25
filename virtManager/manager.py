# Copyright (C) 2006-2008, 2013-2014 Red Hat, Inc.
# Copyright (C) 2006 Daniel P. Berrange <berrange@redhat.com>
#
# This work is licensed under the GNU GPLv2 or later.
# See the COPYING file in the top-level directory.

from gi.repository import GObject
from gi.repository import Gtk
from gi.repository import Gdk
from gi.repository import GdkPixbuf

from virtinst import log
from virtinst import xmlutil

from . import vmmenu
from .lib import uiutil
from .baseclass import vmmGObjectUI
from .connmanager import vmmConnectionManager
from .engine import vmmEngine
from .folder import vmmFolder
from .lib.graphwidgets import CellRendererSparkline

# Number of data points for performance graphs
GRAPH_LEN = 40

# fields in the tree model data set
(
    ROW_HANDLE,
    ROW_SORT_KEY,
    ROW_MARKUP,
    ROW_STATUS_ICON,
    ROW_HINT,
    ROW_IS_CONN,
    ROW_IS_CONN_CONNECTED,
    ROW_IS_VM,
    ROW_IS_VM_RUNNING,
    ROW_COLOR,
    ROW_INSPECTION_OS_ICON,
    ROW_IS_FOLDER,
    ROW_FOLDER_ID,
) = range(13)

# Columns in the tree view
(COL_NAME, COL_GUEST_CPU, COL_HOST_CPU, COL_MEM, COL_DISK, COL_NETWORK) = range(6)


def _style_get_prop(widget, propname):
    value = GObject.Value()
    value.init(GObject.TYPE_INT)
    widget.style_get_property(propname, value)
    return value.get_int()


def _cmp(a, b):
    return (a > b) - (a < b)


def _get_inspection_icon_pixbuf(vm, w, h):
    # libguestfs gives us the PNG data as a string.
    png_data = vm.inspection.icon
    if png_data is None:
        return None

    try:
        pb = GdkPixbuf.PixbufLoader()
        pb.set_size(w, h)
        pb.write(png_data)
        pb.close()
        return pb.get_pixbuf()
    except Exception:  # pragma: no cover
        log.exception("Error loading inspection icon data")
        vm.inspection.icon = None
        return None


class vmmManager(vmmGObjectUI):
    @classmethod
    def get_instance(cls, parentobj):
        try:
            if not cls._instance:
                cls._instance = vmmManager()
            return cls._instance
        except Exception as e:  # pragma: no cover
            if not parentobj:
                raise
            parentobj.err.show_err(_("Error launching manager: %s") % str(e))

    def __init__(self):
        vmmGObjectUI.__init__(self, "manager.ui", "vmm-manager")
        self._cleanup_on_app_close()

        w, h = self.config.get_manager_window_size()
        self.topwin.set_default_size(w or 550, h or 550)
        self.prev_position = None
        self._window_size = None

        self.vmmenu = vmmenu.VMActionMenu(self, self.current_vm)
        self.shutdownmenu = vmmenu.VMShutdownMenu(self, self.current_vm)
        self.connmenu = Gtk.Menu()
        self.connmenu.get_accessible().set_name("conn-menu")
        self.connmenu_items = {}
        self._dnd_source_ref = None
        self._pending_vm_folder = None  # (conn_uri, folder_id) for next new VM
        self._vm_tabs = {}  # key -> vmmVMTab instances for tab mode
        self._tab_paned = None  # GtkPaned for split layout in tab mode

        self.builder.connect_signals(
            {
                "on_menu_view_guest_cpu_usage_activate": self.toggle_stats_visible_guest_cpu,
                "on_menu_view_host_cpu_usage_activate": self.toggle_stats_visible_host_cpu,
                "on_menu_view_memory_usage_activate": self.toggle_stats_visible_memory_usage,
                "on_menu_view_disk_io_activate": self.toggle_stats_visible_disk,
                "on_menu_view_network_traffic_activate": self.toggle_stats_visible_network,
                "on_vm_manager_delete_event": self.close,
                "on_vmm_manager_configure_event": self.window_resized,
                "on_menu_file_add_connection_activate": self.open_newconn,
                "on_menu_new_vm_activate": self.new_vm,
                "on_menu_file_quit_activate": self.exit_app,
                "on_menu_file_close_activate": self.close,
                "on_vmm_close_clicked": self.close,
                "on_vm_open_clicked": self.show_vm,
                "on_vm_run_clicked": self.start_vm,
                "on_vm_new_clicked": self.new_vm,
                "on_vm_shutdown_clicked": self.poweroff_vm,
                "on_vm_pause_clicked": self.pause_vm_button,
                "on_menu_edit_details_activate": self.show_vm,
                "on_menu_edit_delete_activate": self.do_delete,
                "on_menu_host_details_activate": self.show_host,
                "on_vm_list_row_activated": self.row_activated,
                "on_vm_list_button_press_event": self.popup_vm_menu_button,
                "on_vm_list_key_press_event": self.popup_vm_menu_key,
                "on_menu_edit_preferences_activate": self.show_preferences,
                "on_menu_help_about_activate": self.show_about,
            }
        )

        # There seem to be ref counting issues with calling
        # list.get_column, so avoid it
        self.diskcol = None
        self.netcol = None
        self.memcol = None
        self.guestcpucol = None
        self.hostcpucol = None
        self.spacer_txt = None
        self.init_vmlist()

        self.init_stats()
        self.init_toolbar()
        self.init_context_menus()

        self.update_current_selection()
        self.widget("vm-list").get_selection().connect("changed", self.update_current_selection)

        self.max_disk_rate = 10.0
        self.max_net_rate = 10.0

        # Initialize stat polling columns based on global polling
        # preferences (we want signal handlers for this)
        self._config_polling_change_cb(COL_GUEST_CPU)
        self._config_polling_change_cb(COL_DISK)
        self._config_polling_change_cb(COL_NETWORK)
        self._config_polling_change_cb(COL_MEM)

        # Tab mode: connect notebook switch-page for tab management
        self.widget("vm-notebook").connect(
            "switch-page", self._on_vm_notebook_switch_page)

        connmanager = vmmConnectionManager.get_instance()
        connmanager.connect("conn-added", self._conn_added)
        connmanager.connect("conn-removed", self._conn_removed)
        for conn in connmanager.conns.values():
            self._conn_added(connmanager, conn)

    ##################
    # Common methods #
    ##################

    def show(self):
        vis = self.is_visible()
        self.topwin.present()
        if vis:
            return

        log.debug("Showing manager")
        if self.prev_position:
            self.topwin.move(*self.prev_position)
            self.prev_position = None

        vmmEngine.get_instance().increment_window_counter()

    def close(self, src_ignore=None, src2_ignore=None):
        if not self.is_visible():
            return

        log.debug("Closing manager")

        # Close all VM tabs
        for key in list(self._vm_tabs.keys()):
            self._close_vm_tab_by_key(key)

        self.prev_position = self.topwin.get_position()
        self.topwin.hide()
        vmmEngine.get_instance().decrement_window_counter()

        return 1

    def _cleanup(self):
        self.diskcol = None
        self.guestcpucol = None
        self.memcol = None
        self.hostcpucol = None
        self.netcol = None

        # Clean up VM tabs
        for key in list(self._vm_tabs.keys()):
            self._close_vm_tab_by_key(key)
        self._vm_tabs = {}

        self.shutdownmenu.destroy()
        self.shutdownmenu = None
        self.vmmenu.destroy()
        self.vmmenu = None
        self.connmenu.destroy()
        self.connmenu = None
        self.connmenu_items = None
        self.foldermenu.destroy()
        self.foldermenu = None

        if self._window_size:
            self.config.set_manager_window_size(*self._window_size)

    def set_startup_error(self, msg):
        self.widget("vm-notebook").set_current_page(1)
        self.widget("startup-error-label").set_text(msg)

    ################
    # Init methods #
    ################

    def init_stats(self):
        self.add_gsettings_handle(
            self.config.on_vmlist_guest_cpu_usage_visible_changed(
                self.toggle_guest_cpu_usage_visible_widget
            )
        )
        self.add_gsettings_handle(
            self.config.on_vmlist_host_cpu_usage_visible_changed(
                self.toggle_host_cpu_usage_visible_widget
            )
        )
        self.add_gsettings_handle(
            self.config.on_vmlist_memory_usage_visible_changed(
                self.toggle_memory_usage_visible_widget
            )
        )
        self.add_gsettings_handle(
            self.config.on_vmlist_disk_io_visible_changed(self.toggle_disk_io_visible_widget)
        )
        self.add_gsettings_handle(
            self.config.on_vmlist_network_traffic_visible_changed(
                self.toggle_network_traffic_visible_widget
            )
        )

        # Register callbacks with the global stats enable/disable values
        # that disable the associated vmlist widgets if reporting is disabled
        self.add_gsettings_handle(
            self.config.on_stats_enable_cpu_poll_changed(
                self._config_polling_change_cb, COL_GUEST_CPU
            )
        )
        self.add_gsettings_handle(
            self.config.on_stats_enable_disk_poll_changed(self._config_polling_change_cb, COL_DISK)
        )
        self.add_gsettings_handle(
            self.config.on_stats_enable_net_poll_changed(
                self._config_polling_change_cb, COL_NETWORK
            )
        )
        self.add_gsettings_handle(
            self.config.on_stats_enable_memory_poll_changed(self._config_polling_change_cb, COL_MEM)
        )

        self.toggle_guest_cpu_usage_visible_widget()
        self.toggle_host_cpu_usage_visible_widget()
        self.toggle_memory_usage_visible_widget()
        self.toggle_disk_io_visible_widget()
        self.toggle_network_traffic_visible_widget()

    def init_toolbar(self):
        self.widget("vm-new").set_icon_name("vm_new")
        self.widget("vm-open").set_icon_name("icon_console")

        self.widget("vm-shutdown").set_icon_name("system-shutdown")
        self.widget("vm-shutdown").set_menu(self.shutdownmenu)

        tool = self.widget("vm-toolbar")
        tool.set_property("icon-size", Gtk.IconSize.LARGE_TOOLBAR)
        for c in tool.get_children():
            c.set_homogeneous(False)

    def init_context_menus(self):
        def add_to_menu(menu, items_dict, idx, text, cb):
            item = Gtk.MenuItem.new_with_mnemonic(text)
            if cb:
                item.connect("activate", cb)
            item.get_accessible().set_name("conn-%s" % idx)
            menu.add(item)
            if items_dict is not None:
                items_dict[idx] = item

        # Build connection context menu
        add_to_menu(self.connmenu, self.connmenu_items,
                    "create", _("_New"), self.new_vm)
        add_to_menu(self.connmenu, self.connmenu_items,
                    "newfolder", _("New _Folder"), self._new_folder_cb)
        add_to_menu(self.connmenu, self.connmenu_items,
                    "connect", _("_Connect"), self.open_conn)
        add_to_menu(self.connmenu, self.connmenu_items,
                    "disconnect", _("Dis_connect"), self.close_conn)
        self.connmenu.add(Gtk.SeparatorMenuItem())
        add_to_menu(self.connmenu, self.connmenu_items,
                    "delete", _("De_lete"), self.do_delete)
        self.connmenu.add(Gtk.SeparatorMenuItem())
        add_to_menu(self.connmenu, self.connmenu_items,
                    "details", _("_Details"), self.show_host)
        self.connmenu.show_all()

        # Build folder context menu
        self.foldermenu = Gtk.Menu()
        self.foldermenu.get_accessible().set_name("folder-menu")

        add_to_menu(self.foldermenu, None,
                    "folder-newvm", _("_New VM"),
                    self._folder_new_vm_cb)
        add_to_menu(self.foldermenu, None,
                    "folder-subfolder", _("New Sub_folder"),
                    self._new_subfolder_cb)
        self.foldermenu.add(Gtk.SeparatorMenuItem())
        add_to_menu(self.foldermenu, None,
                    "folder-rename", _("_Rename"),
                    self._rename_folder_cb)
        self.foldermenu.add(Gtk.SeparatorMenuItem())
        add_to_menu(self.foldermenu, None,
                    "folder-delete", _("_Delete Folder"),
                    self._delete_folder_cb)
        self.foldermenu.show_all()

    def init_vmlist(self):
        vmlist = self.widget("vm-list")
        self.widget("vm-notebook").set_show_tabs(False)

        rowtypes = []
        rowtypes.insert(ROW_HANDLE, object)  # backing object
        rowtypes.insert(ROW_SORT_KEY, str)  # object name
        rowtypes.insert(ROW_MARKUP, str)  # row markup text
        rowtypes.insert(ROW_STATUS_ICON, str)  # status icon name
        rowtypes.insert(ROW_HINT, str)  # row tooltip
        rowtypes.insert(ROW_IS_CONN, bool)  # if object is a connection
        rowtypes.insert(ROW_IS_CONN_CONNECTED, bool)  # if conn is connected
        rowtypes.insert(ROW_IS_VM, bool)  # if row is VM
        rowtypes.insert(ROW_IS_VM_RUNNING, bool)  # if VM is running
        rowtypes.insert(ROW_COLOR, str)  # row markup color string
        rowtypes.insert(ROW_INSPECTION_OS_ICON, GdkPixbuf.Pixbuf)  # OS icon
        rowtypes.insert(ROW_IS_FOLDER, bool)  # if row is a folder
        rowtypes.insert(ROW_FOLDER_ID, str)  # folder UUID

        model = Gtk.TreeStore(*rowtypes)
        vmlist.set_model(model)
        vmlist.set_tooltip_column(ROW_HINT)
        vmlist.set_headers_visible(True)
        vmlist.set_level_indentation(4)

        nameCol = Gtk.TreeViewColumn(_("Name"))
        nameCol.set_expand(True)
        nameCol.set_sizing(Gtk.TreeViewColumnSizing.AUTOSIZE)
        nameCol.set_spacing(6)
        nameCol.set_sort_column_id(COL_NAME)

        vmlist.append_column(nameCol)

        folder_icon = Gtk.CellRendererPixbuf()
        folder_icon.set_property("stock-size", Gtk.IconSize.DND)
        folder_icon.set_property("icon-name", "folder")
        nameCol.pack_start(folder_icon, False)
        nameCol.add_attribute(folder_icon, "visible", ROW_IS_FOLDER)

        status_icon = Gtk.CellRendererPixbuf()
        status_icon.set_property("stock-size", Gtk.IconSize.DND)
        nameCol.pack_start(status_icon, False)
        nameCol.add_attribute(status_icon, "icon-name", ROW_STATUS_ICON)
        nameCol.add_attribute(status_icon, "visible", ROW_IS_VM)

        inspection_os_icon = Gtk.CellRendererPixbuf()
        nameCol.pack_start(inspection_os_icon, False)
        nameCol.add_attribute(inspection_os_icon, "pixbuf", ROW_INSPECTION_OS_ICON)
        nameCol.add_attribute(inspection_os_icon, "visible", ROW_IS_VM)

        name_txt = Gtk.CellRendererText()
        nameCol.pack_start(name_txt, True)
        nameCol.add_attribute(name_txt, "markup", ROW_MARKUP)
        nameCol.add_attribute(name_txt, "foreground", ROW_COLOR)

        self.spacer_txt = Gtk.CellRendererText()
        self.spacer_txt.set_property("ypad", 4)
        self.spacer_txt.set_property("visible", False)
        nameCol.pack_end(self.spacer_txt, False)

        def make_stats_column(title, colnum):
            col = Gtk.TreeViewColumn(title)
            col.set_min_width(140)

            txt = Gtk.CellRendererText()
            txt.set_property("ypad", 4)
            col.pack_start(txt, True)
            col.add_attribute(txt, "visible", ROW_IS_CONN)

            img = CellRendererSparkline()
            img.set_property("xpad", 6)
            img.set_property("ypad", 12)
            img.set_property("reversed", True)
            col.pack_start(img, True)
            col.add_attribute(img, "visible", ROW_IS_VM)

            col.set_sort_column_id(colnum)
            vmlist.append_column(col)
            return col

        self.guestcpucol = make_stats_column(_("CPU usage"), COL_GUEST_CPU)
        self.hostcpucol = make_stats_column(_("Host CPU usage"), COL_HOST_CPU)
        self.memcol = make_stats_column(_("Memory usage"), COL_MEM)
        self.diskcol = make_stats_column(_("Disk I/O"), COL_DISK)
        self.netcol = make_stats_column(_("Network I/O"), COL_NETWORK)

        model.set_sort_func(COL_NAME, self.vmlist_name_sorter)
        model.set_sort_func(COL_GUEST_CPU, self.vmlist_guest_cpu_usage_sorter)
        model.set_sort_func(COL_HOST_CPU, self.vmlist_host_cpu_usage_sorter)
        model.set_sort_func(COL_MEM, self.vmlist_memory_usage_sorter)
        model.set_sort_func(COL_DISK, self.vmlist_disk_io_sorter)
        model.set_sort_func(COL_NETWORK, self.vmlist_network_usage_sorter)
        model.set_sort_column_id(COL_NAME, Gtk.SortType.ASCENDING)

        # Drag-and-drop for moving VMs/folders
        DND_TARGET_VMLIST = 0
        target_entries = [Gtk.TargetEntry.new(
            "vmlist-row", Gtk.TargetFlags.SAME_WIDGET, DND_TARGET_VMLIST)]
        vmlist.enable_model_drag_source(
            Gdk.ModifierType.BUTTON1_MASK,
            target_entries,
            Gdk.DragAction.MOVE)
        vmlist.enable_model_drag_dest(
            target_entries,
            Gdk.DragAction.MOVE)
        vmlist.connect("drag-data-get", self._dnd_data_get)
        vmlist.connect("drag-data-received", self._dnd_data_received)
        vmlist.connect("drag-motion", self._dnd_drag_motion)

    ##################
    # Helper methods #
    ##################

    @property
    def model(self):
        return self.widget("vm-list").get_model()

    def current_row(self):
        return uiutil.get_list_selected_row(self.widget("vm-list"))

    def current_vm(self):
        row = self.current_row()
        if not row or row[ROW_IS_CONN] or row[ROW_IS_FOLDER]:
            return None

        return row[ROW_HANDLE]

    def current_conn(self):
        row = self.current_row()
        if not row:
            return None
        return self._get_conn_for_row(row)

    def get_row(self, conn_or_vm):
        def _walk(model, rowiter, obj):
            while rowiter:
                row = model[rowiter]
                if row[ROW_HANDLE] == obj:
                    return row
                if model.iter_has_child(rowiter):
                    ret = _walk(model, model.iter_nth_child(rowiter, 0), obj)
                    if ret:
                        return ret
                rowiter = model.iter_next(rowiter)

        if not len(self.model):
            return None
        return _walk(self.model, self.model.get_iter_first(), conn_or_vm)

    ####################
    # Action listeners #
    ####################

    def window_resized(self, ignore, ignore2):
        if not self.is_visible():
            return
        self._window_size = self.topwin.get_size()

    def exit_app(self, src_ignore=None, src2_ignore=None):
        vmmEngine.get_instance().exit_app()

    def open_newconn(self, _src):
        from .createconn import vmmCreateConn

        vmmCreateConn.get_instance(self).show(self.topwin)

    def new_vm(self, _src):
        from .createvm import vmmCreateVM

        conn = self.current_conn()
        vmmCreateVM.show_instance(self, conn and conn.get_uri() or None)

    def show_about(self, _src):
        from .about import vmmAbout

        vmmAbout.show_instance(self)

    def show_preferences(self, src_ignore):
        from .preferences import vmmPreferences

        vmmPreferences.show_instance(self)

    def show_host(self, _src):
        from .host import vmmHost

        conn = self.current_conn()
        vmmHost.show_instance(self, conn)

    def show_vm(self, _src):
        vm = self.current_vm()
        if not vm:
            return
        if self.config.get_vm_open_in_tabs():
            self._show_vm_in_tab(vm)
        else:
            vmmenu.VMActionUI.show(self, vm)

    ###########################
    # VM Tab mode management  #
    ###########################

    def _setup_split_layout(self):
        """
        Rearrange the manager window into a split pane layout:
        Left side: VM list (always visible), Right side: VM tab notebook.
        Called once when the first VM tab is opened.
        """
        notebook = self.widget("vm-notebook")
        scrolled = self.widget("scrolledwindow1")

        # Remove extra pages (error page, etc.) from notebook
        while notebook.get_n_pages() > 0:
            notebook.remove_page(0)

        # Remove the scrolled window from the notebook
        # (it was page 0, already removed above, but it's still parented)
        parent = scrolled.get_parent()
        if parent:
            parent.remove(scrolled)

        # Remove notebook from its parent (the main vbox)
        nb_parent = notebook.get_parent()
        nb_parent.remove(notebook)

        # Create horizontal paned: left = VM list, right = tabs
        self._tab_paned = Gtk.Paned(orientation=Gtk.Orientation.HORIZONTAL)
        self._tab_paned.pack1(scrolled, resize=False, shrink=False)
        self._tab_paned.pack2(notebook, resize=True, shrink=True)
        self._tab_paned.set_position(220)
        self._tab_paned.show_all()

        # Add paned to the main vbox where notebook was
        nb_parent.pack_start(self._tab_paned, True, True, 0)

        # Notebook now only holds VM tabs — show tabs when >1
        notebook.set_show_tabs(False)

    def _teardown_split_layout(self):
        """
        Restore original layout: notebook with VM list as page 0.
        Called when the last VM tab is closed.
        """
        if not self._tab_paned:
            return

        notebook = self.widget("vm-notebook")
        scrolled = self.widget("scrolledwindow1")

        # Remove children from paned
        self._tab_paned.remove(scrolled)
        self._tab_paned.remove(notebook)

        # Remove paned from vbox
        vbox_parent = self._tab_paned.get_parent()
        vbox_parent.remove(self._tab_paned)
        self._tab_paned.destroy()
        self._tab_paned = None

        # Re-add scrolled window as page 0 of notebook
        notebook.insert_page(scrolled, Gtk.Label(label=_("Manager")), 0)
        notebook.set_show_tabs(False)
        notebook.set_current_page(0)

        # Re-add notebook to vbox
        vbox_parent.pack_start(notebook, True, True, 0)

        scrolled.show_all()

    def _show_vm_in_tab(self, vm):
        from .vmtab import vmmVMTab

        key = "%s+%s" % (vm.conn.get_uri(), vm.get_uuid())
        notebook = self.widget("vm-notebook")

        # If tab already exists, just switch to it
        if key in self._vm_tabs:
            tab = self._vm_tabs[key]
            for i in range(notebook.get_n_pages()):
                if notebook.get_nth_page(i) is tab.tab_content:
                    notebook.set_current_page(i)
                    return

        # First VM tab: set up the split layout
        if not self._vm_tabs:
            self._setup_split_layout()

        # Create new tab
        tab = vmmVMTab.get_instance(self, vm)
        if not tab:
            return
        self._vm_tabs[key] = tab

        tab.connect("tab-closed", self._on_tab_closed_cb, key)
        tab.connect("tab-title-changed", self._on_tab_title_changed_cb, key)
        tab.connect("fullscreen-changed",
                    self._on_tab_fullscreen_changed_cb)

        # Create tab label with close button
        label_box = self._create_tab_label(vm, key)

        page_num = notebook.append_page(tab.tab_content, label_box)
        notebook.set_tab_reorderable(tab.tab_content, True)
        notebook.set_current_page(page_num)

        # Always show tab bar when VM tabs are open
        notebook.set_show_tabs(True)

    def _create_tab_label(self, vm, key):
        box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=4)

        label = Gtk.Label(label=vm.get_name_or_title())
        label.set_tooltip_text(vm.get_name_or_title())
        box.pack_start(label, False, False, 0)

        close_btn = Gtk.Button()
        close_btn.set_relief(Gtk.ReliefStyle.NONE)
        close_btn.set_focus_on_click(False)
        close_image = Gtk.Image.new_from_icon_name(
            "window-close", Gtk.IconSize.MENU)
        close_btn.add(close_image)
        close_btn.connect("clicked", self._on_tab_close_clicked, key)
        box.pack_start(close_btn, False, False, 0)

        # Make the close button smaller
        css = Gtk.CssProvider()
        css.load_from_data(
            b"button { padding: 0px; min-height: 0px; min-width: 0px; }")
        close_btn.get_style_context().add_provider(
            css, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)

        box.show_all()
        return box

    def _close_vm_tab_by_key(self, key):
        if key not in self._vm_tabs:
            return

        tab = self._vm_tabs.pop(key)
        notebook = self.widget("vm-notebook")

        # Remove page from notebook
        for i in range(notebook.get_n_pages()):
            if notebook.get_nth_page(i) is tab.tab_content:
                notebook.remove_page(i)
                break

        tab.close()
        tab.cleanup()

        if not self._vm_tabs:
            # Last tab closed — restore original layout
            self._teardown_split_layout()
            self.topwin.set_title(_("Virtual Machine Manager"))
        else:
            notebook.set_show_tabs(True)

    def _get_tab_for_page(self, page_widget):
        for key, tab in self._vm_tabs.items():
            if tab.tab_content is page_widget:
                return tab
        return None

    def _on_tab_close_clicked(self, _btn, key):
        self._close_vm_tab_by_key(key)

    def _on_tab_closed_cb(self, tab, key):
        self._close_vm_tab_by_key(key)

    def _on_tab_title_changed_cb(self, tab, title, key):
        notebook = self.widget("vm-notebook")
        label_box = notebook.get_tab_label(tab.tab_content)
        if label_box:
            children = label_box.get_children()
            if children:
                children[0].set_label(tab.vm.get_name_or_title())
                children[0].set_tooltip_text(title)

    def _on_tab_fullscreen_changed_cb(self, tab, do_fullscreen):
        notebook = self.widget("vm-notebook")
        if do_fullscreen:
            notebook.set_show_tabs(False)
            # Hide the VM list sidebar during fullscreen
            if self._tab_paned:
                self.widget("scrolledwindow1").hide()
        else:
            notebook.set_show_tabs(True)
            if self._tab_paned:
                self.widget("scrolledwindow1").show()

    def _on_vm_notebook_switch_page(self, notebook, page, page_num):
        if not self._vm_tabs:
            return

        tab = self._get_tab_for_page(page)
        if tab:
            self.topwin.set_title(tab.get_title())

    def _on_vmlist_selection_changed_for_tabs(self):
        """Switch to existing VM tab when VM is selected in the list."""
        if not self._vm_tabs:
            return
        vm = self.current_vm()
        if not vm:
            return
        key = "%s+%s" % (vm.conn.get_uri(), vm.get_uuid())
        if key not in self._vm_tabs:
            return
        tab = self._vm_tabs[key]
        notebook = self.widget("vm-notebook")
        for i in range(notebook.get_n_pages()):
            if notebook.get_nth_page(i) is tab.tab_content:
                notebook.set_current_page(i)
                return

    def show_vm_in_tab(self, vm):
        """Public method for external callers (vmmenu, engine)."""
        self._show_vm_in_tab(vm)

    def get_vm_tab(self, vm):
        """Get the tab instance for a VM, if it exists."""
        key = "%s+%s" % (vm.conn.get_uri(), vm.get_uuid())
        return self._vm_tabs.get(key)

    def _new_folder_cb(self, _src):
        conn = self.current_conn()
        if conn is None or conn.is_disconnected():
            return
        row = self.current_row()
        parent = None
        if row and row[ROW_IS_CONN]:
            parent = None
        self._show_new_folder_dialog(conn, parent)

    def _new_subfolder_cb(self, _src):
        conn = self.current_conn()
        row = self.current_row()
        if conn is None or row is None or not row[ROW_IS_FOLDER]:
            return
        self._show_new_folder_dialog(conn, row)

    def _show_new_folder_dialog(self, conn, parent_row):
        dialog = Gtk.MessageDialog(
            transient_for=self.topwin,
            modal=True,
            message_type=Gtk.MessageType.QUESTION,
            buttons=Gtk.ButtonsType.OK_CANCEL,
            text=_("New folder name"))
        dialog.set_default_response(Gtk.ResponseType.OK)

        entry = Gtk.Entry()
        entry.set_text(_("New Folder"))
        entry.set_activates_default(True)
        entry.select_region(0, -1)
        dialog.get_content_area().pack_start(entry, True, True, 0)
        entry.show()

        response = dialog.run()
        name = entry.get_text().strip()
        dialog.destroy()

        if response != Gtk.ResponseType.OK or not name:
            return
        self._add_folder(conn, name, parent_row)

    def _rename_folder_cb(self, _src):
        row = self.current_row()
        if row is None or not row[ROW_IS_FOLDER]:
            return
        self._rename_folder(row)

    def _delete_folder_cb(self, _src):
        row = self.current_row()
        if row is None or not row[ROW_IS_FOLDER]:
            return
        self._delete_folder(row)

    def _folder_new_vm_cb(self, _src):
        row = self.current_row()
        conn = self.current_conn()
        if not row or not row[ROW_IS_FOLDER] or not conn:
            return

        # Remember which folder to place the new VM into
        self._pending_vm_folder = (conn.get_uri(), row[ROW_FOLDER_ID])
        self.new_vm(_src)

    def row_activated(self, _src, *args):
        ignore = args
        conn = self.current_conn()
        vm = self.current_vm()
        row = self.current_row()
        if conn is None:
            return  # pragma: no cover

        if vm:
            self.show_vm(_src)
        elif row and row[ROW_IS_FOLDER]:
            # Toggle folder expand/collapse on double-click
            vmlist = self.widget("vm-list")
            path = self.model.get_path(row.iter)
            if vmlist.row_expanded(path):
                vmlist.collapse_row(path)
            else:
                vmlist.expand_row(path, False)
        elif conn.is_disconnected():
            self.open_conn()
        else:
            self.show_host(_src)

    def do_delete(self, ignore=None):
        conn = self.current_conn()
        vm = self.current_vm()
        row = self.current_row()

        if vm is not None:
            vmmenu.VMActionUI.delete(self, vm)
        elif row and row[ROW_IS_FOLDER]:
            self._delete_folder(row)
        elif conn is not None:
            self._do_delete_conn(conn)

    def _do_delete_conn(self, conn):
        result = self.err.yes_no(
            _("This will remove the connection:\n\n%s\n\nAre you sure?") % conn.get_uri()
        )
        if not result:
            return

        vmmConnectionManager.get_instance().remove_conn(conn.get_uri())

    def set_pause_state(self, state):
        src = self.widget("vm-pause")
        try:
            src.handler_block_by_func(self.pause_vm_button)
            src.set_active(state)
        finally:
            src.handler_unblock_by_func(self.pause_vm_button)

    def pause_vm_button(self, src):
        do_pause = src.get_active()

        # Set button state back to original value: just let the status
        # update function fix things for us
        self.set_pause_state(not do_pause)

        if do_pause:
            vmmenu.VMActionUI.suspend(self, self.current_vm())
        else:
            vmmenu.VMActionUI.resume(self, self.current_vm())

    def start_vm(self, ignore):
        vmmenu.VMActionUI.run(self, self.current_vm())

    def poweroff_vm(self, _src):
        vmmenu.VMActionUI.shutdown(self, self.current_vm())

    def close_conn(self, ignore):
        conn = self.current_conn()
        if not conn.is_disconnected():
            conn.close()

    def open_conn(self, ignore=None):
        conn = self.current_conn()
        if conn.is_disconnected():
            conn.connect_once("open-completed", self._conn_open_completed_cb)
            conn.open()
            return True

    def _conn_open_completed_cb(self, _conn, ConnectError):
        if ConnectError:
            msg, details, title = ConnectError
            self.err.show_err(msg, details, title)

    ####################################
    # VM add/remove management methods #
    ####################################

    def vm_added(self, conn, vm):
        vm_row = self._build_row(None, vm)
        conn_row = self.get_row(conn)

        # Ensure folders are loaded before placing VMs
        self._load_folders(conn)

        # Check for pending folder assignment (from "New VM" in folder menu)
        folder_id = None
        if (self._pending_vm_folder and
                self._pending_vm_folder[0] == conn.get_uri()):
            folder_id = self._pending_vm_folder[1]
            self._pending_vm_folder = None

        # Otherwise check saved folder assignment
        if not folder_id:
            folder_data = self.config.get_conn_folder_data(conn.get_uri())
            folder_id = folder_data.get("vm_placements", {}).get(
                vm.get_uuid())

        parent_iter = conn_row.iter
        if folder_id:
            folder_row = self._get_folder_row(conn, folder_id)
            if folder_row:
                parent_iter = folder_row.iter

        self.model.append(parent_iter, vm_row)

        # Persist if we placed VM in a folder
        if folder_id and parent_iter != conn_row.iter:
            self._save_folders(conn)

        vm.connect("state-changed", self.vm_changed)
        vm.connect("resources-sampled", self.vm_row_updated)
        vm.connect("inspection-changed", self.vm_inspection_changed)

        # Expand parent so new VM is visible
        parent_path = self.model.get_path(parent_iter)
        self.widget("vm-list").expand_row(parent_path, False)

    def vm_removed(self, conn, vm):
        row = self.get_row(vm)
        if row is not None:
            self.model.remove(row.iter)

    def _build_conn_hint(self, conn):
        hint = conn.get_uri()
        if conn.is_disconnected():
            hint = _("%(uri)s (Double click to connect)") % {"uri": conn.get_uri()}
        return hint

    def _build_conn_markup(self, conn, name):
        name = xmlutil.xml_escape(name)
        text = name
        if conn.is_disconnected():
            text = _("%(connection)s - Not Connected") % {"connection": name}
        elif conn.is_connecting():
            text = _("%(connection)s - Connecting...") % {"connection": name}

        markup = "<span size='smaller'>%s</span>" % text
        return markup

    def _build_conn_color(self, conn):
        color = None
        if conn.is_disconnected():
            color = self.config.color_insensitive
        return color

    def _build_vm_markup(self, name, status):
        domtext = "<span size='smaller' weight='bold'>%s</span>" % xmlutil.xml_escape(name)
        statetext = "<span size='smaller'>%s</span>" % status
        return domtext + "\n" + statetext

    def _build_row(self, conn, vm):
        if conn:
            name = conn.get_pretty_desc()
            markup = self._build_conn_markup(conn, name)
            status = "<span size='smaller'>%s</span>" % conn.get_state_text()
            status_icon = None
            hint = self._build_conn_hint(conn)
            color = self._build_conn_color(conn)
            os_icon = None
        else:
            name = vm.get_name_or_title()
            status = vm.run_status()
            markup = self._build_vm_markup(name, status)
            status_icon = vm.run_status_icon_name()
            hint = vm.get_description()
            color = None
            os_icon = _get_inspection_icon_pixbuf(vm, 16, 16)

        row = []
        row.insert(ROW_HANDLE, conn or vm)
        row.insert(ROW_SORT_KEY, name)
        row.insert(ROW_MARKUP, markup)
        row.insert(ROW_STATUS_ICON, status_icon)
        row.insert(ROW_HINT, xmlutil.xml_escape(hint))
        row.insert(ROW_IS_CONN, bool(conn))
        row.insert(ROW_IS_CONN_CONNECTED, bool(conn) and not conn.is_disconnected())
        row.insert(ROW_IS_VM, bool(vm))
        row.insert(ROW_IS_VM_RUNNING, bool(vm) and vm.is_active())
        row.insert(ROW_COLOR, color)
        row.insert(ROW_INSPECTION_OS_ICON, os_icon)
        row.insert(ROW_IS_FOLDER, False)
        row.insert(ROW_FOLDER_ID, "")

        return row

    def _build_folder_row(self, folder):
        name = folder.name
        markup = "<span size='smaller' weight='bold'>%s</span>" % (
            xmlutil.xml_escape(name))

        row = []
        row.insert(ROW_HANDLE, folder)
        row.insert(ROW_SORT_KEY, name)
        row.insert(ROW_MARKUP, markup)
        row.insert(ROW_STATUS_ICON, None)
        row.insert(ROW_HINT, "")
        row.insert(ROW_IS_CONN, False)
        row.insert(ROW_IS_CONN_CONNECTED, False)
        row.insert(ROW_IS_VM, False)
        row.insert(ROW_IS_VM_RUNNING, False)
        row.insert(ROW_COLOR, None)
        row.insert(ROW_INSPECTION_OS_ICON, None)
        row.insert(ROW_IS_FOLDER, True)
        row.insert(ROW_FOLDER_ID, folder.folder_id)
        return row

    def _get_folder_row(self, conn, folder_id):
        conn_row = self.get_row(conn)
        if conn_row is None:
            return None

        def _walk(rowiter):
            while rowiter:
                row = self.model[rowiter]
                if row[ROW_IS_FOLDER] and row[ROW_FOLDER_ID] == folder_id:
                    return row
                if self.model.iter_has_child(rowiter):
                    ret = _walk(self.model.iter_nth_child(rowiter, 0))
                    if ret:
                        return ret
                rowiter = self.model.iter_next(rowiter)
            return None

        child = self.model.iter_children(conn_row.iter)
        if child:
            return _walk(child)
        return None

    def _get_conn_for_row(self, row):
        if row[ROW_IS_CONN]:
            return row[ROW_HANDLE]
        if row[ROW_IS_VM]:
            return row[ROW_HANDLE].conn
        # folder — walk up
        rowiter = self.model.iter_parent(row.iter)
        while rowiter:
            parent_row = self.model[rowiter]
            if parent_row[ROW_IS_CONN]:
                return parent_row[ROW_HANDLE]
            rowiter = self.model.iter_parent(rowiter)
        return None

    def _load_folders(self, conn):
        conn_row = self.get_row(conn)
        if conn_row is None:
            return

        # Skip if folders are already loaded under this connection
        child = self.model.iter_children(conn_row.iter)
        while child:
            if self.model[child][ROW_IS_FOLDER]:
                return
            child = self.model.iter_next(child)

        folder_data = self.config.get_conn_folder_data(conn.get_uri())
        folders = folder_data.get("folders", [])

        # Build folders in order: parents before children (topological)
        created = {}
        remaining = list(folders)
        max_iters = len(remaining) + 1
        while remaining and max_iters > 0:
            max_iters -= 1
            still_remaining = []
            for fdata in remaining:
                parent_id = fdata.get("parent")
                if parent_id is None:
                    parent_iter = conn_row.iter
                elif parent_id in created:
                    parent_iter = created[parent_id]
                else:
                    still_remaining.append(fdata)
                    continue

                folder = vmmFolder(
                    fdata["id"], fdata["name"],
                    conn.get_uri(), parent_id)
                folder_row = self._build_folder_row(folder)
                new_iter = self.model.append(parent_iter, folder_row)
                created[fdata["id"]] = new_iter
            remaining = still_remaining

    def _save_folders(self, conn):
        conn_row = self.get_row(conn)
        if conn_row is None:
            return

        folders = []
        vm_placements = {}

        def _walk(rowiter, parent_folder_id):
            while rowiter:
                row = self.model[rowiter]
                if row[ROW_IS_FOLDER]:
                    fid = row[ROW_FOLDER_ID]
                    folders.append({
                        "id": fid,
                        "name": row[ROW_HANDLE].name,
                        "parent": parent_folder_id,
                    })
                    child = self.model.iter_children(rowiter)
                    if child:
                        _walk(child, fid)
                elif row[ROW_IS_VM]:
                    if parent_folder_id is not None:
                        vm = row[ROW_HANDLE]
                        vm_placements[vm.get_uuid()] = parent_folder_id
                rowiter = self.model.iter_next(rowiter)

        child = self.model.iter_children(conn_row.iter)
        if child:
            _walk(child, None)

        data = {"folders": folders, "vm_placements": vm_placements}
        self.config.set_conn_folder_data(conn.get_uri(), data)

    def _add_folder(self, conn, name, parent_row=None):
        import uuid as _uuid
        folder = vmmFolder(str(_uuid.uuid4()), name, conn.get_uri())

        if parent_row is not None:
            if parent_row[ROW_IS_FOLDER]:
                folder.parent_folder_id = parent_row[ROW_FOLDER_ID]
            parent_iter = parent_row.iter
        else:
            conn_row = self.get_row(conn)
            parent_iter = conn_row.iter

        folder_row = self._build_folder_row(folder)
        self.model.append(parent_iter, folder_row)

        # Expand parent so new folder is visible
        parent_path = self.model.get_path(parent_iter)
        self.widget("vm-list").expand_row(parent_path, False)

        self._save_folders(conn)

    def _rename_folder(self, folder_row):
        folder = folder_row[ROW_HANDLE]
        conn = self._get_conn_for_row(folder_row)

        dialog = Gtk.MessageDialog(
            transient_for=self.topwin,
            modal=True,
            message_type=Gtk.MessageType.QUESTION,
            buttons=Gtk.ButtonsType.OK_CANCEL,
            text=_("Rename folder"))
        dialog.set_default_response(Gtk.ResponseType.OK)

        entry = Gtk.Entry()
        entry.set_text(folder.name)
        entry.set_activates_default(True)
        dialog.get_content_area().pack_start(entry, True, True, 0)
        entry.show()

        response = dialog.run()
        new_name = entry.get_text().strip()
        dialog.destroy()

        if response != Gtk.ResponseType.OK or not new_name:
            return

        folder.name = new_name
        folder_row[ROW_SORT_KEY] = new_name
        folder_row[ROW_MARKUP] = (
            "<span size='smaller' weight='bold'>%s</span>" %
            xmlutil.xml_escape(new_name))
        self._save_folders(conn)

    def _delete_folder(self, folder_row):
        conn = self._get_conn_for_row(folder_row)
        parent_iter = self.model.iter_parent(folder_row.iter)

        # Move all children up to the folder's parent
        child = self.model.iter_children(folder_row.iter)
        children_data = []
        while child:
            children_data.append([self.model[child][i]
                                  for i in range(self.model.get_n_columns())])
            child = self.model.iter_next(child)

        # Re-insert children under the parent before removing folder
        for cdata in children_data:
            new_iter = self.model.append(parent_iter, cdata)
            # If moved child is a folder, update its parent_folder_id
            row = self.model[new_iter]
            if row[ROW_IS_FOLDER]:
                parent_row = self.model[parent_iter]
                if parent_row[ROW_IS_FOLDER]:
                    row[ROW_HANDLE].parent_folder_id = parent_row[ROW_FOLDER_ID]
                else:
                    row[ROW_HANDLE].parent_folder_id = None

        self.model.remove(folder_row.iter)
        self._save_folders(conn)

    def _move_row_to_target(self, source_row, target_iter):
        """Move a VM or folder row to a new parent (folder or connection)."""
        source_data = [source_row[i]
                       for i in range(self.model.get_n_columns())]

        # For folders, we also need to move all descendants
        descendants = []
        if source_row[ROW_IS_FOLDER]:
            self._collect_descendants(source_row.iter, descendants)

        self.model.remove(source_row.iter)
        new_iter = self.model.append(target_iter, source_data)

        # Re-insert descendants under the moved folder
        if descendants:
            self._reinsert_descendants(new_iter, descendants)

        # Update parent_folder_id for folders
        new_row = self.model[new_iter]
        if new_row[ROW_IS_FOLDER]:
            target_row = self.model[target_iter]
            if target_row[ROW_IS_FOLDER]:
                new_row[ROW_HANDLE].parent_folder_id = target_row[ROW_FOLDER_ID]
            else:
                new_row[ROW_HANDLE].parent_folder_id = None

        # Expand target and select the moved row
        vmlist = self.widget("vm-list")
        target_path = self.model.get_path(target_iter)
        vmlist.expand_row(target_path, False)
        new_path = self.model.get_path(new_iter)
        vmlist.get_selection().select_path(new_path)
        vmlist.scroll_to_cell(new_path, None, False, 0, 0)

    def _collect_descendants(self, parent_iter, result):
        """Collect all descendant rows as (depth, row_data) tuples."""
        child = self.model.iter_children(parent_iter)
        while child:
            row_data = [self.model[child][i]
                        for i in range(self.model.get_n_columns())]
            sub_descendants = []
            if self.model.iter_has_child(child):
                self._collect_descendants(child, sub_descendants)
            result.append((row_data, sub_descendants))
            child = self.model.iter_next(child)

    def _reinsert_descendants(self, parent_iter, descendants):
        """Re-insert collected descendants under a new parent."""
        for row_data, sub_descendants in descendants:
            new_iter = self.model.append(parent_iter, row_data)
            if sub_descendants:
                self._reinsert_descendants(new_iter, sub_descendants)

    def _conn_added(self, _src, conn):
        # Make sure error page isn't showing
        self.widget("vm-notebook").set_current_page(0)
        if self.get_row(conn):
            return  # pragma: no cover

        conn_row = self._build_row(conn, None)
        self.model.append(None, conn_row)

        conn.connect("vm-added", self.vm_added)
        conn.connect("vm-removed", self.vm_removed)
        conn.connect("resources-sampled", self.conn_row_updated)
        conn.connect("state-changed", self.conn_state_changed)

        # Load folders if connection is already active, otherwise
        # conn_state_changed will load them when it becomes active
        if conn.is_active():
            self._load_folders(conn)

        for vm in conn.list_vms():
            self.vm_added(conn, vm)

    def _remove_child_rows(self, row):
        child = self.model.iter_children(row.iter)
        while child is not None:  # pragma: no cover
            # vm-removed signals should handle this, this is a fallback
            # in case something goes wrong
            self.model.remove(child)
            child = self.model.iter_children(row.iter)

    def _conn_removed(self, _src, uri):
        conn_row = None
        for row in self.model:
            if row[ROW_IS_CONN] and row[ROW_HANDLE].get_uri() == uri:
                conn_row = row
                break
        if conn_row is None:  # pragma: no cover
            return

        self._remove_child_rows(conn_row)
        self.model.remove(conn_row.iter)

    #############################
    # State/UI updating methods #
    #############################

    def vm_row_updated(self, vm):
        row = self.get_row(vm)
        if row is None:  # pragma: no cover
            return
        self.model.row_changed(row.path, row.iter)

    def vm_changed(self, vm):
        row = self.get_row(vm)
        if row is None:
            return  # pragma: no cover

        try:
            if vm == self.current_vm():
                self.update_current_selection()

            name = vm.get_name_or_title()
            status = vm.run_status()

            row[ROW_SORT_KEY] = name
            row[ROW_STATUS_ICON] = vm.run_status_icon_name()
            row[ROW_IS_VM_RUNNING] = vm.is_active()
            row[ROW_MARKUP] = self._build_vm_markup(name, status)

            desc = vm.get_description()
            row[ROW_HINT] = xmlutil.xml_escape(desc)
        except Exception as e:  # pragma: no cover
            if vm.conn.support.is_libvirt_error_no_domain(e):
                return
            raise

        self.vm_row_updated(vm)

    def vm_inspection_changed(self, vm):
        row = self.get_row(vm)
        if row is None:
            return  # pragma: no cover

        new_icon = _get_inspection_icon_pixbuf(vm, 16, 16)
        row[ROW_INSPECTION_OS_ICON] = new_icon

        self.vm_row_updated(vm)

    def set_initial_selection(self, uri):
        """
        Select the passed URI in the UI. Called from engine.py via
        cli --connect $URI
        """
        sel = self.widget("vm-list").get_selection()
        for row in self.model:
            if not row[ROW_IS_CONN]:
                continue  # pragma: no cover
            conn = row[ROW_HANDLE]

            if conn.get_uri() == uri:
                sel.select_iter(row.iter)
                return

    def conn_state_changed(self, conn):
        row = self.get_row(conn)
        row[ROW_SORT_KEY] = conn.get_pretty_desc()
        row[ROW_MARKUP] = self._build_conn_markup(conn, row[ROW_SORT_KEY])
        row[ROW_IS_CONN_CONNECTED] = not conn.is_disconnected()
        row[ROW_COLOR] = self._build_conn_color(conn)
        row[ROW_HINT] = self._build_conn_hint(conn)

        if not conn.is_active():
            self._remove_child_rows(row)
        else:
            # Reload folders when connection becomes active
            self._load_folders(conn)

        self.conn_row_updated(conn)
        self.update_current_selection()

    def conn_row_updated(self, conn):
        row = self.get_row(conn)

        self.max_disk_rate = max(self.max_disk_rate, conn.disk_io_max_rate())
        self.max_net_rate = max(self.max_net_rate, conn.network_traffic_max_rate())

        self.model.row_changed(row.path, row.iter)

    def change_run_text(self, can_restore):
        if can_restore:
            text = _("_Restore")
        else:
            text = _("_Run")
        strip_text = text.replace("_", "")

        self.vmmenu.change_run_text(text)
        self.widget("vm-run").set_label(strip_text)

    def update_current_selection(self, ignore=None):
        # In tab mode, switch to the VM's tab when selected in the list
        self._on_vmlist_selection_changed_for_tabs()

        vm = self.current_vm()
        conn = self.current_conn()

        show_open = bool(vm)
        show_details = bool(vm)
        host_details = bool(vm or conn)
        can_delete = bool(vm or conn)

        show_run = bool(vm and vm.is_runable())
        is_paused = bool(vm and vm.is_paused())
        if is_paused:
            show_pause = bool(vm and vm.is_unpauseable())
        else:
            show_pause = bool(vm and vm.is_pauseable())
        show_shutdown = bool(vm and vm.is_stoppable())

        if vm and vm.managedsave_supported:
            self.change_run_text(vm.has_managed_save())

        self.widget("vm-open").set_sensitive(show_open)
        self.widget("vm-run").set_sensitive(show_run)
        self.widget("vm-shutdown").set_sensitive(show_shutdown)
        self.widget("vm-shutdown").get_menu().update_widget_states(vm)

        self.set_pause_state(is_paused)
        self.widget("vm-pause").set_sensitive(show_pause)

        if is_paused:
            pauseTooltip = _("Resume the virtual machine")
        else:
            pauseTooltip = _("Pause the virtual machine")
        self.widget("vm-pause").set_tooltip_text(pauseTooltip)

        self.widget("menu_edit_delete").set_sensitive(can_delete)
        self.widget("menu_edit_details").set_sensitive(show_details)
        self.widget("menu_host_details").set_sensitive(host_details)

    #########################
    # Drag-and-drop methods #
    #########################

    def _dnd_is_valid_drop(self, model, source_iter, target_iter):
        """Check if dropping source onto target is valid."""
        if source_iter is None or target_iter is None:
            return False

        source_row = model[source_iter]
        target_row = model[target_iter]

        # Can't drag connections
        if source_row[ROW_IS_CONN]:
            return False

        # Can only drop onto folders or connections
        if target_row[ROW_IS_VM]:
            return False

        # Same connection only
        source_conn = self._get_conn_for_row(source_row)
        target_conn = self._get_conn_for_row(target_row)
        if source_conn != target_conn:
            return False

        # Don't drop on current parent (no-op)
        parent_iter = model.iter_parent(source_iter)
        if parent_iter and model.get_path(parent_iter) == model.get_path(target_iter):
            return False

        # Don't drop folder onto itself or its descendants
        if source_row[ROW_IS_FOLDER]:
            check = target_iter
            source_path = model.get_path(source_iter)
            while check:
                if model.get_path(check) == source_path:
                    return False
                check = model.iter_parent(check)

        return True

    def _dnd_data_get(self, treeview, context, selection, info, timestamp):
        model, source_iter = treeview.get_selection().get_selected()
        if source_iter is None:
            return
        if model[source_iter][ROW_IS_CONN]:
            return

        # Use a TreeRowReference so the path stays valid after model changes
        path = model.get_path(source_iter)
        self._dnd_source_ref = Gtk.TreeRowReference.new(model, path)
        selection.set(selection.get_target(), 8, b"vmlist-dnd")

    def _dnd_drag_motion(self, treeview, context, x, y, timestamp):
        target_info = treeview.get_dest_row_at_pos(x, y)
        if target_info is None:
            Gdk.drag_status(context, 0, timestamp)
            return True

        path, pos = target_info
        model = treeview.get_model()
        target_iter = model.get_iter(path)

        sel_model, source_iter = treeview.get_selection().get_selected()
        if not self._dnd_is_valid_drop(model, source_iter, target_iter):
            Gdk.drag_status(context, 0, timestamp)
            return True

        Gdk.drag_status(context, Gdk.DragAction.MOVE, timestamp)
        treeview.set_drag_dest_row(path, Gtk.TreeViewDropPosition.INTO_OR_AFTER)
        return True

    def _dnd_data_received(self, treeview, context, x, y,
                           selection, info, timestamp):
        model = treeview.get_model()

        # Get source from stored row reference
        if not hasattr(self, '_dnd_source_ref') or self._dnd_source_ref is None:
            context.finish(False, False, timestamp)
            return

        source_path = self._dnd_source_ref.get_path()
        self._dnd_source_ref = None
        if source_path is None:
            context.finish(False, False, timestamp)
            return

        source_iter = model.get_iter(source_path)

        target_info = treeview.get_dest_row_at_pos(x, y)
        if target_info is None:
            context.finish(False, False, timestamp)
            return

        target_path, pos = target_info
        target_iter = model.get_iter(target_path)

        if not self._dnd_is_valid_drop(model, source_iter, target_iter):
            context.finish(False, False, timestamp)
            return

        source_row = model[source_iter]
        conn = self._get_conn_for_row(source_row)

        self._move_row_to_target(source_row, target_iter)
        self._save_folders(conn)

        context.finish(True, False, timestamp)

    def popup_vm_menu_key(self, widget_ignore, event):
        if Gdk.keyval_name(event.keyval) != "Menu":
            return False  # pragma: no cover

        model, treeiter = self.widget("vm-list").get_selection().get_selected()
        self.popup_vm_menu(model, treeiter, event)
        return True

    def popup_vm_menu_button(self, vmlist, event):
        if event.button != 3:
            return False

        tup = vmlist.get_path_at_pos(int(event.x), int(event.y))
        if tup is None:
            return False  # pragma: no cover
        path = tup[0]

        self.popup_vm_menu(self.model, self.model.get_iter(path), event)
        return False

    def _build_move_to_folder_submenu(self, vm_row):
        """Build a dynamic submenu listing all folders (and connection root)
        the selected VM can be moved to."""
        menu = Gtk.Menu()
        conn = self._get_conn_for_row(vm_row)
        if conn is None:
            return menu

        conn_row = self.get_row(conn)
        if conn_row is None:
            return menu

        # Option to move to connection root
        current_parent = self.model.iter_parent(vm_row.iter)
        is_at_root = (current_parent is not None and
                      self.model[current_parent][ROW_IS_CONN])

        item = Gtk.MenuItem.new_with_label(
            "/ (%s)" % conn.get_pretty_desc())
        item.set_sensitive(not is_at_root)
        item.connect("activate",
                     lambda _src: self._move_vm_to_target_action(
                         vm_row, conn_row))
        menu.add(item)

        if self._count_folders(conn_row.iter) > 0:
            menu.add(Gtk.SeparatorMenuItem())

        # Recursively add folder entries
        self._add_folder_menu_items(menu, conn_row.iter, vm_row, "")

        menu.show_all()
        return menu

    def _count_folders(self, parent_iter):
        count = 0
        child = self.model.iter_children(parent_iter)
        while child:
            if self.model[child][ROW_IS_FOLDER]:
                count += 1
                count += self._count_folders(child)
            child = self.model.iter_next(child)
        return count

    def _add_folder_menu_items(self, menu, parent_iter, vm_row, prefix):
        child = self.model.iter_children(parent_iter)
        while child:
            if self.model[child][ROW_IS_FOLDER]:
                folder = self.model[child][ROW_HANDLE]
                label = prefix + folder.name

                # Check if VM is already in this folder
                vm_parent = self.model.iter_parent(vm_row.iter)
                is_current = (vm_parent is not None and
                              self.model.get_path(vm_parent) ==
                              self.model.get_path(child))

                item = Gtk.MenuItem.new_with_label(label)
                item.set_sensitive(not is_current)

                # Capture child iter via row reference for the callback
                child_path = self.model.get_path(child)
                child_ref = Gtk.TreeRowReference.new(self.model, child_path)
                item.connect("activate",
                             lambda _src, ref=child_ref: (
                                 self._move_vm_via_menu(vm_row, ref)))
                menu.add(item)

                # Recurse into subfolders
                self._add_folder_menu_items(
                    menu, child, vm_row, prefix + folder.name + " / ")
            child = self.model.iter_next(child)

    def _move_vm_to_target_action(self, vm_row, target_row):
        conn = self._get_conn_for_row(vm_row)
        self._move_row_to_target(vm_row, target_row.iter)
        self._save_folders(conn)

    def _move_vm_via_menu(self, vm_row, target_ref):
        target_path = target_ref.get_path()
        if target_path is None:
            return
        target_iter = self.model.get_iter(target_path)
        conn = self._get_conn_for_row(vm_row)
        self._move_row_to_target(vm_row, target_iter)
        self._save_folders(conn)

    def popup_vm_menu(self, model, _iter, event):
        row = model[_iter]
        if row[ROW_IS_VM]:
            # Popup the vm menu with "Move to Folder" submenu
            vm = row[ROW_HANDLE]
            self.vmmenu.update_widget_states(vm)

            # Remove old "Move to Folder" item if present
            for child in self.vmmenu.get_children():
                if getattr(child, '_is_move_to_folder', False):
                    self.vmmenu.remove(child)

            # Add dynamic "Move to Folder" submenu
            conn = self._get_conn_for_row(row)
            if conn and not conn.is_disconnected():
                sep = Gtk.SeparatorMenuItem()
                sep._is_move_to_folder = True
                self.vmmenu.add(sep)

                move_item = Gtk.MenuItem.new_with_mnemonic(
                    _("_Move to Folder"))
                move_item._is_move_to_folder = True
                move_item.set_submenu(
                    self._build_move_to_folder_submenu(row))
                self.vmmenu.add(move_item)
                self.vmmenu.show_all()

            self.vmmenu.popup_at_pointer(event)
        elif row[ROW_IS_FOLDER]:
            # Popup the folder menu
            self.foldermenu.popup_at_pointer(event)
        elif row[ROW_IS_CONN]:
            # Pop up connection menu
            conn = row[ROW_HANDLE]
            disconn = conn.is_disconnected()
            conning = conn.is_connecting()

            self.connmenu_items["create"].set_sensitive(not disconn)
            self.connmenu_items["disconnect"].set_sensitive(not (disconn or conning))
            self.connmenu_items["connect"].set_sensitive(disconn)
            self.connmenu_items["delete"].set_sensitive(disconn)

            self.connmenu.popup_at_pointer(event)

    #################
    # Stats methods #
    #################

    def _folder_aware_sort(self, model, iter1, iter2):
        """
        Folders sort before VMs at the same level,
        and among themselves alphabetically.
        Returns (handled, result) where handled=True means we returned
        a sort value, False means caller should use its own comparison.
        """
        is_folder1 = model[iter1][ROW_IS_FOLDER]
        is_folder2 = model[iter2][ROW_IS_FOLDER]
        if is_folder1 and not is_folder2:
            return True, -1
        if not is_folder1 and is_folder2:
            return True, 1
        if is_folder1 and is_folder2:
            key1 = str(model[iter1][ROW_SORT_KEY]).lower()
            key2 = str(model[iter2][ROW_SORT_KEY]).lower()
            return True, _cmp(key1, key2)
        return False, 0

    def vmlist_name_sorter(self, model, iter1, iter2, ignore):
        handled, result = self._folder_aware_sort(model, iter1, iter2)
        if handled:
            return result
        key1 = str(model[iter1][ROW_SORT_KEY]).lower()
        key2 = str(model[iter2][ROW_SORT_KEY]).lower()
        return _cmp(key1, key2)

    def vmlist_guest_cpu_usage_sorter(self, model, iter1, iter2, ignore):
        handled, result = self._folder_aware_sort(model, iter1, iter2)
        if handled:
            return result
        obj1 = model[iter1][ROW_HANDLE]
        obj2 = model[iter2][ROW_HANDLE]

        return _cmp(obj1.guest_cpu_time_percentage(), obj2.guest_cpu_time_percentage())

    def vmlist_host_cpu_usage_sorter(self, model, iter1, iter2, ignore):
        handled, result = self._folder_aware_sort(model, iter1, iter2)
        if handled:
            return result
        obj1 = model[iter1][ROW_HANDLE]
        obj2 = model[iter2][ROW_HANDLE]

        return _cmp(obj1.host_cpu_time_percentage(), obj2.host_cpu_time_percentage())

    def vmlist_memory_usage_sorter(self, model, iter1, iter2, ignore):
        handled, result = self._folder_aware_sort(model, iter1, iter2)
        if handled:
            return result
        obj1 = model[iter1][ROW_HANDLE]
        obj2 = model[iter2][ROW_HANDLE]

        return _cmp(obj1.stats_memory(), obj2.stats_memory())

    def vmlist_disk_io_sorter(self, model, iter1, iter2, ignore):
        handled, result = self._folder_aware_sort(model, iter1, iter2)
        if handled:
            return result
        obj1 = model[iter1][ROW_HANDLE]
        obj2 = model[iter2][ROW_HANDLE]

        return _cmp(obj1.disk_io_rate(), obj2.disk_io_rate())

    def vmlist_network_usage_sorter(self, model, iter1, iter2, ignore):
        handled, result = self._folder_aware_sort(model, iter1, iter2)
        if handled:
            return result
        obj1 = model[iter1][ROW_HANDLE]
        obj2 = model[iter2][ROW_HANDLE]

        return _cmp(obj1.network_traffic_rate(), obj2.network_traffic_rate())

    def _config_polling_change_cb(self, column):
        # pylint: disable=redefined-variable-type
        if column == COL_GUEST_CPU:
            widgn = ["menu_view_stats_guest_cpu", "menu_view_stats_host_cpu"]
            do_enable = self.config.get_stats_enable_cpu_poll()
        if column == COL_DISK:
            widgn = "menu_view_stats_disk"
            do_enable = self.config.get_stats_enable_disk_poll()
        elif column == COL_NETWORK:
            widgn = "menu_view_stats_network"
            do_enable = self.config.get_stats_enable_net_poll()
        elif column == COL_MEM:
            widgn = "menu_view_stats_memory"
            do_enable = self.config.get_stats_enable_memory_poll()

        for w in xmlutil.listify(widgn):
            widget = self.widget(w)
            tool_text = ""

            if do_enable:
                widget.set_sensitive(True)
            else:
                widget.set_active(False)
                widget.set_sensitive(False)
                tool_text = _("Disabled in preferences dialog.")
            widget.set_tooltip_text(tool_text)

    def _toggle_graph_helper(self, do_show, col, datafunc, menu):
        img = -1
        for child in col.get_cells():
            if isinstance(child, CellRendererSparkline):
                img = child
        datafunc = do_show and datafunc or None

        col.set_cell_data_func(img, datafunc, None)
        col.set_visible(do_show)
        self.widget(menu).set_active(do_show)

        any_visible = any(
            [
                c.get_visible()
                for c in [self.netcol, self.diskcol, self.memcol, self.guestcpucol, self.hostcpucol]
            ]
        )
        self.spacer_txt.set_property("visible", not any_visible)

    def toggle_network_traffic_visible_widget(self):
        self._toggle_graph_helper(
            self.config.is_vmlist_network_traffic_visible(),
            self.netcol,
            self.network_traffic_img,
            "menu_view_stats_network",
        )

    def toggle_disk_io_visible_widget(self):
        self._toggle_graph_helper(
            self.config.is_vmlist_disk_io_visible(),
            self.diskcol,
            self.disk_io_img,
            "menu_view_stats_disk",
        )

    def toggle_memory_usage_visible_widget(self):
        self._toggle_graph_helper(
            self.config.is_vmlist_memory_usage_visible(),
            self.memcol,
            self.memory_usage_img,
            "menu_view_stats_memory",
        )

    def toggle_guest_cpu_usage_visible_widget(self):
        self._toggle_graph_helper(
            self.config.is_vmlist_guest_cpu_usage_visible(),
            self.guestcpucol,
            self.guest_cpu_usage_img,
            "menu_view_stats_guest_cpu",
        )

    def toggle_host_cpu_usage_visible_widget(self):
        self._toggle_graph_helper(
            self.config.is_vmlist_host_cpu_usage_visible(),
            self.hostcpucol,
            self.host_cpu_usage_img,
            "menu_view_stats_host_cpu",
        )

    def toggle_stats_visible(self, src, stats_id):
        visible = src.get_active()
        set_stats = {
            COL_GUEST_CPU: self.config.set_vmlist_guest_cpu_usage_visible,
            COL_HOST_CPU: self.config.set_vmlist_host_cpu_usage_visible,
            COL_MEM: self.config.set_vmlist_memory_usage_visible,
            COL_DISK: self.config.set_vmlist_disk_io_visible,
            COL_NETWORK: self.config.set_vmlist_network_traffic_visible,
        }
        set_stats[stats_id](visible)

    def toggle_stats_visible_guest_cpu(self, src):
        self.toggle_stats_visible(src, COL_GUEST_CPU)

    def toggle_stats_visible_host_cpu(self, src):
        self.toggle_stats_visible(src, COL_HOST_CPU)

    def toggle_stats_visible_memory_usage(self, src):
        self.toggle_stats_visible(src, COL_MEM)

    def toggle_stats_visible_disk(self, src):
        self.toggle_stats_visible(src, COL_DISK)

    def toggle_stats_visible_network(self, src):
        self.toggle_stats_visible(src, COL_NETWORK)

    def guest_cpu_usage_img(self, column_ignore, cell, model, _iter, data):
        obj = model[_iter][ROW_HANDLE]
        if obj is None or not hasattr(obj, "conn"):
            return

        data = obj.guest_cpu_time_vector(GRAPH_LEN)
        cell.set_property("data_array", data)

    def host_cpu_usage_img(self, column_ignore, cell, model, _iter, data):
        obj = model[_iter][ROW_HANDLE]
        if obj is None or not hasattr(obj, "conn"):
            return

        data = obj.host_cpu_time_vector(GRAPH_LEN)
        cell.set_property("data_array", data)

    def memory_usage_img(self, column_ignore, cell, model, _iter, data):
        obj = model[_iter][ROW_HANDLE]
        if obj is None or not hasattr(obj, "conn"):
            return

        data = obj.stats_memory_vector(GRAPH_LEN)
        cell.set_property("data_array", data)

    def disk_io_img(self, column_ignore, cell, model, _iter, data):
        obj = model[_iter][ROW_HANDLE]
        if obj is None or not hasattr(obj, "conn"):
            return

        d1, d2 = obj.disk_io_vectors(GRAPH_LEN, self.max_disk_rate)
        data = [(x + y) / 2 for x, y in zip(d1, d2)]
        cell.set_property("data_array", data)

    def network_traffic_img(self, column_ignore, cell, model, _iter, data):
        obj = model[_iter][ROW_HANDLE]
        if obj is None or not hasattr(obj, "conn"):
            return

        d1, d2 = obj.network_traffic_vectors(GRAPH_LEN, self.max_net_rate)
        data = [(x + y) / 2 for x, y in zip(d1, d2)]
        cell.set_property("data_array", data)
