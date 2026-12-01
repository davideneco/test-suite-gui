"""
cpu_page.py — Interface de configuration CPU (AMD/Intel) pour BenchSuite
- Affichage du pilote actif (intel_pstate, amd-pstate-epp, acpi-cpufreq).
- Modification du gouverneur CPU (performance, powersave, schedutil, etc.).
- Modification de la fréquence maximale et minimale.
- Activation/Désactivation du Turbo Boost.
- Utilisation de Polkit/Sudo pour l'élévation de privilèges.
"""

import threading
import gi
gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Gtk, GLib

from core.cpu_tuning import (
    apply_cpu_settings,
    get_cpu_topology_details,
    governor_locks_epp,
)
from core.system_info import get_cpu_info


class CpuPage(Gtk.Box):
    def __init__(self, win):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=16)
        self.win = win
        self.set_margin_top(24)
        self.set_margin_start(28)
        self.set_margin_end(28)
        self.set_margin_bottom(24)

        self.cpu_info = get_cpu_info()
        self.topology = get_cpu_topology_details()
        self.is_applying = False
        self._updating_ui = False
        self._last_non_perf_epp = (
            self.topology.get("cur_epp", "")
            if self.topology.get("cur_epp", "") not in ("", "performance")
            else ("balance_performance" if "balance_performance" in self.topology.get("epp_available", []) else "")
        )

        self._build_ui()
        self._refresh_stats()

    def _build_ui(self):
        # 1. En-tête
        hdr_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        self.hdr = Gtk.Label()
        self.hdr.set_markup(f'<span weight="bold" size="xx-large">🧠 Configuration {GLib.markup_escape_text(str(self.cpu_info["modele"]))}</span>')
        self.hdr.set_halign(Gtk.Align.START)
        hdr_box.append(self.hdr)
        
        desc = Gtk.Label(label="Pilotez le comportement de gestion d'énergie (gouverneurs) et les fréquences d'horloge de votre processeur (Intel/AMD).")
        desc.add_css_class("bench-subtitle")
        desc.set_halign(Gtk.Align.START)
        desc.set_wrap(True)
        hdr_box.append(desc)
        self.append(hdr_box)

        self.main_content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=16)

        # 2. Informations globales (Pilote, CPU)
        info_panel = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        info_panel.add_css_class("score-box")
        
        t_lbl = Gtk.Label(label="INFORMATIONS MATÉRIELLES")
        t_lbl.add_css_class("params-title")
        t_lbl.set_halign(Gtk.Align.START)
        info_panel.append(t_lbl)

        grid_info = Gtk.Grid()
        grid_info.set_row_spacing(8); grid_info.set_column_spacing(24)
        
        grid_info.attach(Gtk.Label(label="Architecture :", halign=Gtk.Align.START), 0, 0, 1, 1)
        lbl_arch = Gtk.Label(label=f"{self.cpu_info['coeurs_phys']} Cœurs Physiques / {self.cpu_info['threads']} Threads", halign=Gtk.Align.START)
        lbl_arch.add_css_class("metric-value")
        grid_info.attach(lbl_arch, 1, 0, 1, 1)
        
        grid_info.attach(Gtk.Label(label="Pilote actif :", halign=Gtk.Align.START), 2, 0, 1, 1)
        lbl_driver = Gtk.Label(label=self.topology["driver"], halign=Gtk.Align.START)
        lbl_driver.set_markup(f'<span foreground="#89b4fa" weight="bold">{GLib.markup_escape_text(str(self.topology["driver"]))}</span>')
        grid_info.attach(lbl_driver, 3, 0, 1, 1)
        
        grid_info.attach(Gtk.Label(label="Fréquence Max Stock :", halign=Gtk.Align.START), 0, 1, 1, 1)
        lbl_fstock = Gtk.Label(label=f"{self.topology['hardware_max_mhz']} MHz", halign=Gtk.Align.START)
        lbl_fstock.add_css_class("metric-value")
        grid_info.attach(lbl_fstock, 1, 1, 1, 1)
        
        info_panel.append(grid_info)
        self.main_content.append(info_panel)

        # 3. Paramètres de réglage
        settings_panel = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        settings_panel.add_css_class("params-panel")
        
        st_lbl = Gtk.Label(label="PARAMÈTRES GLOBAUX (Tous les cœurs)")
        st_lbl.add_css_class("params-title")
        st_lbl.set_halign(Gtk.Align.START)
        settings_panel.append(st_lbl)
        
        grid_set = Gtk.Grid()
        grid_set.set_row_spacing(10); grid_set.set_column_spacing(16)

        # Gouverneur
        gov_lbl = Gtk.Label(label="Gouverneur CPU :")
        gov_lbl.add_css_class("param-label"); gov_lbl.set_halign(Gtk.Align.END); gov_lbl.set_size_request(180, -1)
        grid_set.attach(gov_lbl, 0, 0, 1, 1)
        
        gov_list = Gtk.StringList.new(self.topology["governors"])
        self.gov_selector = Gtk.DropDown(model=gov_list)
        if self.topology["cur_governor"] in self.topology["governors"]:
            self.gov_selector.set_selected(self.topology["governors"].index(self.topology["cur_governor"]))
        self.gov_selector.connect("notify::selected", self._on_governor_changed)
        grid_set.attach(self.gov_selector, 1, 0, 1, 1)

        row_idx = 1

        # EPP (Energy Performance Preference) - si dispo
        self.epp_selector = None
        self.epp_hint_lbl = None
        if self.topology["epp_available"]:
            epp_lbl = Gtk.Label(label="Profil d'énergie (EPP) :")
            epp_lbl.add_css_class("param-label"); epp_lbl.set_halign(Gtk.Align.END)
            grid_set.attach(epp_lbl, 0, row_idx, 1, 1)

            epp_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
            epp_list = Gtk.StringList.new(self.topology["epp_available"])
            self.epp_selector = Gtk.DropDown(model=epp_list)
            if self.topology["cur_epp"] in self.topology["epp_available"]:
                self.epp_selector.set_selected(self.topology["epp_available"].index(self.topology["cur_epp"]))
            self.epp_selector.connect("notify::selected", self._on_epp_changed)
            epp_box.append(self.epp_selector)

            self.epp_hint_lbl = Gtk.Label(label="")
            self.epp_hint_lbl.add_css_class("bench-subtitle")
            self.epp_hint_lbl.set_halign(Gtk.Align.START)
            self.epp_hint_lbl.set_visible(False)
            epp_box.append(self.epp_hint_lbl)

            grid_set.attach(epp_box, 1, row_idx, 1, 1)
            row_idx += 1

        # Fréquences limit
        min_f_lbl = Gtk.Label(label="Fréquence minimale :")
        min_f_lbl.add_css_class("param-label"); min_f_lbl.set_halign(Gtk.Align.END)
        grid_set.attach(min_f_lbl, 0, row_idx, 1, 1)
        
        h_min = self.topology["hardware_min_mhz"]
        h_max = self.topology["hardware_max_mhz"]
        if h_max <= h_min or h_max == 0:
            h_min = 800
            h_max = 6000
            
        adj_min = Gtk.Adjustment(value=self.topology["min_freq_mhz"] or h_min, lower=h_min, upper=h_max, step_increment=100)
        self.freq_min_spin = Gtk.SpinButton()
        self.freq_min_spin.set_adjustment(adj_min)
        grid_set.attach(self.freq_min_spin, 1, row_idx, 1, 1)
        row_idx += 1

        max_f_lbl = Gtk.Label(label="Fréquence maximale :")
        max_f_lbl.add_css_class("param-label"); max_f_lbl.set_halign(Gtk.Align.END)
        grid_set.attach(max_f_lbl, 0, row_idx, 1, 1)
        
        adj_max = Gtk.Adjustment(value=self.topology["max_freq_mhz"] or h_max, lower=h_min, upper=h_max, step_increment=100)
        self.freq_max_spin = Gtk.SpinButton()
        self.freq_max_spin.set_adjustment(adj_max)
        grid_set.attach(self.freq_max_spin, 1, row_idx, 1, 1)
        row_idx += 1

        # Turbo Boost
        self.turbo_switch = None
        if self.topology["turbo_supported"]:
            t_lbl = Gtk.Label(label="Activer le Turbo Boost :")
            t_lbl.add_css_class("param-label"); t_lbl.set_halign(Gtk.Align.END)
            grid_set.attach(t_lbl, 0, row_idx, 1, 1)
            
            self.turbo_switch = Gtk.Switch()
            self.turbo_switch.set_active(self.topology["turbo_enabled"])
            self.turbo_switch.set_halign(Gtk.Align.START)
            self.turbo_switch.set_valign(Gtk.Align.CENTER)
            grid_set.attach(self.turbo_switch, 1, row_idx, 1, 1)

        settings_panel.append(grid_set)
        self.main_content.append(settings_panel)

        # Synchroniser l'état initial EPP selon le gouverneur courant
        self._sync_epp_with_governor()

        # 4. Actions
        self.status_label = Gtk.Label(label="Prêt à appliquer.")
        self.status_label.set_halign(Gtk.Align.START)
        self.status_label.add_css_class("bench-subtitle")
        self.main_content.append(self.status_label)

        btn_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        
        self.apply_spinner = Gtk.Spinner()
        self.apply_spinner.set_visible(False)
        btn_box.append(self.apply_spinner)

        self.btn_apply = Gtk.Button(label="💾 Appliquer la configuration CPU")
        self.btn_apply.add_css_class("btn-run")
        self.btn_apply.set_hexpand(True)
        self.btn_apply.connect("clicked", self._on_apply_clicked)
        btn_box.append(self.btn_apply)
        
        self.main_content.append(btn_box)

        # ScrolledWindow pour adaptation
        scroll = Gtk.ScrolledWindow()
        scroll.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.AUTOMATIC)
        scroll.set_child(self.main_content)
        scroll.set_vexpand(True)
        
        self.append(scroll)

    def _selected_governor(self) -> str:
        item = self.gov_selector.get_selected_item() if hasattr(self, "gov_selector") else None
        return item.get_string() if item else self.topology.get("cur_governor", "")

    def _on_epp_changed(self, _dropdown, _pspec):
        if self._updating_ui or not self.epp_selector:
            return
        if not governor_locks_epp(self._selected_governor()):
            item = self.epp_selector.get_selected_item()
            val = item.get_string() if item else ""
            if val and val != "performance":
                self._last_non_perf_epp = val

    def _on_governor_changed(self, _dropdown, _pspec):
        if self._updating_ui:
            return
        self._sync_epp_with_governor()

    def _sync_epp_with_governor(self):
        """Désactive et aligne EPP sur « performance » lorsque le gouverneur « performance » est choisi."""
        if not self.epp_selector:
            return
        avail = self.topology.get("epp_available", [])
        gov = self._selected_governor()
        locked = governor_locks_epp(gov)
        self._updating_ui = True
        try:
            if locked:
                if "performance" in avail:
                    self.epp_selector.set_selected(avail.index("performance"))
                self.epp_selector.set_sensitive(False)
                self.epp_selector.set_tooltip_text(
                    "Le gouverneur « performance » impose automatiquement le profil EPP « performance »."
                )
                if self.epp_hint_lbl:
                    self.epp_hint_lbl.set_text("(imposé à « performance » par le gouverneur)")
                    self.epp_hint_lbl.set_visible(True)
            else:
                self.epp_selector.set_sensitive(True)
                self.epp_selector.set_tooltip_text(
                    "Profil d'énergie matériel (EPP) utilisé avec le gouverneur sélectionné."
                )
                if self._last_non_perf_epp and self._last_non_perf_epp in avail:
                    cur_item = self.epp_selector.get_selected_item()
                    if cur_item and cur_item.get_string() == "performance":
                        self.epp_selector.set_selected(avail.index(self._last_non_perf_epp))
                if self.epp_hint_lbl:
                    self.epp_hint_lbl.set_visible(False)
        finally:
            self._updating_ui = False

    def _sync_ui_from_topology(self):
        """Met à jour les contrôles à partir de l'état réel relu dans sysfs."""
        self._updating_ui = True
        try:
            govs = self.topology.get("governors", [])
            cur_gov = self.topology.get("cur_governor", "")
            if cur_gov in govs:
                self.gov_selector.set_selected(govs.index(cur_gov))

            if self.epp_selector:
                avail = self.topology.get("epp_available", [])
                cur_epp = self.topology.get("cur_epp", "")
                if cur_epp in avail:
                    self.epp_selector.set_selected(avail.index(cur_epp))
                if cur_epp and cur_epp != "performance":
                    self._last_non_perf_epp = cur_epp

            if self.topology.get("min_freq_mhz"):
                self.freq_min_spin.set_value(self.topology["min_freq_mhz"])
            if self.topology.get("max_freq_mhz"):
                self.freq_max_spin.set_value(self.topology["max_freq_mhz"])
            if self.turbo_switch is not None and self.topology.get("turbo_supported"):
                self.turbo_switch.set_active(bool(self.topology.get("turbo_enabled")))
        finally:
            self._updating_ui = False
        self._sync_epp_with_governor()

    def _refresh_stats(self):
        # Peut-être mis à jour par un timer si on ajoute la fréquence live, 
        # mais la topologie change peu souvent.
        pass

    def _on_apply_clicked(self, _):
        if self.is_applying:
            return
        from core.safety import system_changes_allowed, MSG_PRESERVATION
        if not system_changes_allowed():
            self.status_label.set_markup('<span foreground="#f9e2af">' + GLib.markup_escape_text(MSG_PRESERVATION) + '</span>')
            return
            
        # Validation des fréquences
        f_min = int(self.freq_min_spin.get_value())
        f_max = int(self.freq_max_spin.get_value())
        if f_min > f_max:
            self.status_label.set_markup('<span foreground="#f38ba8"><b>Erreur :</b> La fréquence minimale ne peut excéder la maximale.</span>')
            return

        self.is_applying = True
        self.btn_apply.set_sensitive(False)
        self.apply_spinner.set_visible(True)
        self.apply_spinner.start()
        self.status_label.set_markup('<span foreground="#fab387">Application des paramètres en cours... (Validez l\'invite Polkit)</span>')

        # Récupération valeurs
        gov_item = self.gov_selector.get_selected_item()
        gov_val = gov_item.get_string() if gov_item else self.topology["cur_governor"]
        
        epp_val = ""
        if self.epp_selector:
            if governor_locks_epp(gov_val):
                epp_val = "performance" if "performance" in self.topology.get("epp_available", []) else ""
            else:
                epp_item = self.epp_selector.get_selected_item()
                epp_val = epp_item.get_string() if epp_item else ""
            
        turbo_val = self.turbo_switch.get_active() if self.turbo_switch else False

        def done_cb(success, msg):
            self.is_applying = False
            self.btn_apply.set_sensitive(True)
            self.apply_spinner.stop()
            self.apply_spinner.set_visible(False)

            # Toujours resynchroniser l'interface avec sysfs (utile aussi après erreur partielle)
            self.topology = get_cpu_topology_details()
            self._sync_ui_from_topology()

            if success:
                self.status_label.set_markup(f'<span foreground="#a6e3a1"><b>{GLib.markup_escape_text(str(msg))}</b></span>')
            else:
                self.status_label.set_markup(f'<span foreground="#f38ba8"><b>{GLib.markup_escape_text(str(msg))}</b></span>')

        def run_thread():
            success, msg = apply_cpu_settings(
                gov_val, epp_val, f_min, f_max, turbo_val, self.topology.get("turbo_path", "")
            )
            GLib.idle_add(done_cb, success, msg)

        threading.Thread(target=run_thread, daemon=True).start()
