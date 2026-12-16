# -*- coding: utf-8 -*-
"""live_sensors_page.py — Onglet GTK4 « Capteurs temps réel » actif UNIQUEMENT à l'affichage.

- Zéro thread / zéro polling au démarrage ou quand l'utilisateur est sur un autre onglet.
- ``activate()`` démarre la collecte ; ``deactivate()`` l'interrompt immédiatement.
- Cartes compactes instantanées avec Min / Max de session (mises à jour sur place sans scintillement),
  filtres rapides par composant, courbe temps réel Cairo (gardée par ``_HAS_CAIRO``),
  case optionnelle BMC / IPMI / Redfish (décochée par défaut) et export JSON/CSV.
"""

from __future__ import annotations

import os
from typing import Dict, List, Optional

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Gtk, GLib, Pango

try:
    import cairo as _cairo  # noqa: F401
    _HAS_CAIRO = True
except Exception:
    _HAS_CAIRO = False

from core.live_sensors import (
    CAT_LABELS,
    GROUP_LABELS,
    GROUP_ORDER,
    LiveSensorCollector,
    LiveSensorReading,
    _fmt_value,
)

# Palette lisible en thème sombre et clair (cohérente avec BenchSuite)
_SERIES_COLORS = [
    (1.00, 0.40, 0.00),  # orange BenchSuite
    (0.22, 0.74, 0.97),  # cyan
    (0.65, 0.89, 0.63),  # vert
    (0.95, 0.55, 0.66),  # rose/rouge
    (0.98, 0.89, 0.69),  # jaune
    (0.80, 0.65, 0.97),  # violet
    (0.18, 0.83, 0.75),  # turquoise
    (0.98, 0.69, 0.53),  # pêche
]

CSS_EXTRA = """
.sensor-live-badge-on  { color:#a6e3a1; font-weight:700; font-size:12px; }
.sensor-live-badge-off { color:#94a3b8; font-weight:600; font-size:12px; }
.sensor-live-badge-pause { color:#f9e2af; font-weight:700; font-size:12px; }
.sensor-card {
    background-color:#141414;
    border:1px solid #2a2a2a;
    border-radius:10px;
    padding:9px 12px;
    min-width:210px;
}
.sensor-card-warn {
    background-color:#261f0f;
    border:1px solid #d97706;
    border-radius:10px;
    padding:9px 12px;
    min-width:210px;
}
.sensor-card-crit {
    background-color:#2b1218;
    border:1px solid #f38ba8;
    border-radius:10px;
    padding:9px 12px;
    min-width:210px;
}
.sensor-name  { font-size:12px; font-weight:600; color:#cbd5e1; }
.sensor-val   { font-size:18px; font-weight:800; color:#ff6600; }
.sensor-val-warn { font-size:18px; font-weight:800; color:#f9e2af; }
.sensor-val-crit { font-size:18px; font-weight:800; color:#f38ba8; }
.sensor-sub   { font-size:11px; color:#94a3b8; }
.sensor-sec-title { font-size:13px; font-weight:700; color:#ff8c33; margin-top:4px; }
.sensor-filter-btn { padding:4px 10px; border-radius:8px; font-size:12px; }
.sensor-filter-btn.active { background-color:#ff6600; color:#ffffff; }
"""


class _LiveSensorChart(Gtk.DrawingArea):
    """Courbe temps réel légère Cairo (gardée par _HAS_CAIRO) filtrée par grandeur (°C, W, RPM, %, V)."""

    def __init__(self):
        super().__init__()
        self._history: dict = {"t": [], "series": {}, "meta": {}}
        self._category = "temperature"
        self.set_size_request(-1, 185)
        self.set_hexpand(True)
        if _HAS_CAIRO:
            self.set_draw_func(self._draw)

    def set_category(self, category: str) -> None:
        self._category = category
        self.queue_draw()

    def update_history(self, history: dict) -> None:
        self._history = history or {"t": [], "series": {}, "meta": {}}
        self.queue_draw()

    def _draw(self, _area, cr, w, h):
        if not _HAS_CAIRO:
            return
        # Fond sombre discret (adapté automatiquement si thème clair actif)
        light = False
        try:
            from gi.repository import Adw
            light = not Adw.StyleManager.get_default().get_dark()
        except Exception:
            light = False

        if light:
            cr.set_source_rgb(0.97, 0.98, 0.99)
            txt_rgb = (0.12, 0.16, 0.23)
            grid_rgba = (0.10, 0.15, 0.25, 0.12)
        else:
            cr.set_source_rgb(0.08, 0.08, 0.09)
            txt_rgb = (0.85, 0.88, 0.93)
            grid_rgba = (1.0, 1.0, 1.0, 0.09)
        cr.paint()

        t_vals = self._history.get("t") or []
        series_map = self._history.get("series") or {}
        meta_map = self._history.get("meta") or {}

        cat_label, cat_unit = CAT_LABELS.get(self._category, ("Capteurs", ""))
        keys = [
            k for k, m in meta_map.items()
            if m[1] == self._category and any(v is not None for v in (series_map.get(k) or []))
        ][:8]

        cr.select_font_face("Sans", 0, 0)
        cr.set_source_rgb(*txt_rgb)
        cr.set_font_size(11.5)
        cr.move_to(10, 16)
        cr.show_text(f"Courbe temps réel — {cat_label} ({cat_unit})" if cat_unit else f"Courbe temps réel — {cat_label}")

        if len(t_vals) < 2 or not keys:
            cr.set_source_rgba(*txt_rgb, 0.55)
            cr.set_font_size(11)
            msg = "En attente d'échantillons…" if not keys else "Collecte du 2e point en cours…"
            cr.move_to(max(12, w / 2 - 80), h / 2 + 4)
            cr.show_text(msg)
            return

        ml, mr, mt, mb = 52, 14, 24, 34
        pw, ph = max(1, w - ml - mr), max(1, h - mt - mb)

        all_v = [
            float(v) for k in keys for v in (series_map.get(k) or [])
            if v is not None
        ]
        if not all_v:
            return
        vmin = min(all_v)
        vmax = max(all_v)
        if self._category == "load":
            vmin, vmax = 0.0, 100.0
        elif self._category in ("temperature", "power", "fan"):
            vmin = max(0.0, vmin - 5.0)
            vmax = max(vmin + 10.0, vmax + 5.0)
        elif vmax == vmin:
            vmin, vmax = vmin - 1.0, vmax + 1.0
        else:
            pad = (vmax - vmin) * 0.15
            vmin, vmax = vmin - pad, vmax + pad

        # Cadre & 4 lignes horizontales
        cr.set_source_rgba(*grid_rgba)
        cr.set_line_width(1.0)
        cr.rectangle(ml, mt, pw, ph)
        cr.stroke()
        cr.set_font_size(10)
        for step in range(5):
            y = mt + ph * step / 4.0
            val_y = vmax - (vmax - vmin) * step / 4.0
            cr.set_source_rgba(*grid_rgba)
            cr.move_to(ml, y)
            cr.line_to(ml + pw, y)
            cr.stroke()
            cr.set_source_rgba(*txt_rgb, 0.7)
            cr.move_to(4, y + 3)
            cr.show_text(f"{val_y:.0f}" if cat_unit != "V" else f"{val_y:.2f}")

        t0, t1 = t_vals[0], max(t_vals[-1], t_vals[0] + 1.0)

        # Tracé des séries
        for idx, k in enumerate(keys):
            col = _SERIES_COLORS[idx % len(_SERIES_COLORS)]
            cr.set_source_rgb(*col)
            cr.set_line_width(1.9)
            vals = series_map.get(k) or []
            started = False
            for ti, vi in zip(t_vals, vals):
                if vi is None:
                    started = False
                    continue
                x = ml + (ti - t0) / (t1 - t0) * pw
                y = mt + ph - (float(vi) - vmin) / (vmax - vmin) * ph
                if not started:
                    cr.move_to(x, y)
                    started = True
                else:
                    cr.line_to(x, y)
            cr.stroke()

        # Légende compacte en bas
        lx = ml
        ly = h - 10
        cr.set_font_size(10)
        for idx, k in enumerate(keys):
            if lx > w - 85:
                break
            col = _SERIES_COLORS[idx % len(_SERIES_COLORS)]
            lbl = meta_map[k][0]
            if len(lbl) > 22:
                lbl = lbl[:20] + "…"
            cr.set_source_rgb(*col)
            cr.rectangle(lx, ly - 7, 10, 4)
            cr.fill()
            cr.set_source_rgba(*txt_rgb, 0.9)
            cr.move_to(lx + 14, ly)
            cr.show_text(lbl)
            lx += 14 + len(lbl) * 6.0 + 12


class LiveSensorsPage(Gtk.Box):
    """Page GTK4 « Capteurs temps réel » — inactive hors affichage, zéro charge en arrière-plan."""

    def __init__(self, main_win=None):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        self.main_win = main_win
        self.set_margin_top(14)
        self.set_margin_bottom(14)
        self.set_margin_start(16)
        self.set_margin_end(16)

        self._visible_page = False
        self._user_paused = False
        self._group_filter = "all"
        self._search_text = ""
        self._latest_readings: List[LiveSensorReading] = []

        # Cache de widgets mis à jour sur place (clé capteur -> dict de labels/box)
        self._section_boxes: Dict[str, Gtk.Box] = {}
        self._section_flows: Dict[str, Gtk.FlowBox] = {}
        self._cards: Dict[str, dict] = {}

        # Collecteur STRICTEMENT inactif à l'instanciation (start() uniquement dans activate())
        self._collector = LiveSensorCollector(
            on_update=self._on_collector_update,
            interval_s=2.0,
            include_bmc=False,
        )

        self._build_ui()
        # Filet de sécurité GTK : si le widget est démapé (changement de vue/fermeture), couper le polling
        self.connect("unmap", lambda *_: self.deactivate())

    # ── Cycle de vie strict ─────────────────────────────────────────────────
    def activate(self) -> None:
        """Appelé par main.py uniquement lorsque l'utilisateur clique sur cet onglet."""
        self._visible_page = True
        if not self._user_paused:
            self._collector.start()
            self._update_status_badge()

    def deactivate(self) -> None:
        """Appelé immédiatement lorsque l'utilisateur quitte l'onglet ou ferme la fenêtre."""
        self._visible_page = False
        self._collector.stop()
        self._update_status_badge()

    @property
    def is_polling(self) -> bool:
        """Indique si la collecte temps réel tourne actuellement (utile pour les tests)."""
        return self._collector.is_active

    # ── Construction UI ─────────────────────────────────────────────────────
    def _build_ui(self) -> None:
        # 1. En-tête fixe épinglé
        hdr = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)

        tbox = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        lbl_title = Gtk.Label(label="🌡 Capteurs temps réel")
        lbl_title.add_css_class("title-1")
        lbl_title.set_halign(Gtk.Align.START)
        self._lbl_status = Gtk.Label(label="⚫ Inactif (s'active uniquement lorsque cet onglet est ouvert)")
        self._lbl_status.add_css_class("sensor-live-badge-off")
        self._lbl_status.set_halign(Gtk.Align.START)
        tbox.append(lbl_title)
        tbox.append(self._lbl_status)
        hdr.append(tbox)
        hdr.append(Gtk.Box(hexpand=True))

        # Bouton Pause / Reprendre
        self._btn_pause = Gtk.Button(label="⏸ Pause")
        self._btn_pause.add_css_class("btn-soft")
        self._btn_pause.connect("clicked", self._on_toggle_pause)
        hdr.append(self._btn_pause)

        # Cadence cliquable
        self._combo_interval = Gtk.ComboBoxText()
        self._combo_interval.append("1", "1 s")
        self._combo_interval.append("2", "2 s")
        self._combo_interval.append("5", "5 s")
        self._combo_interval.set_active_id("2")
        self._combo_interval.set_tooltip_text("Cadence de rafraîchissement (quand l'onglet est actif)")
        self._combo_interval.connect("changed", self._on_interval_changed)
        hdr.append(self._combo_interval)

        # Réinitialiser Min/Max
        btn_reset = Gtk.Button(label="↺ Min/Max")
        btn_reset.add_css_class("btn-soft")
        btn_reset.set_tooltip_text("Réinitialiser les valeurs Min / Max et la courbe")
        btn_reset.connect("clicked", self._on_reset_clicked)
        hdr.append(btn_reset)

        # Exporter instantané
        btn_exp = Gtk.Button(label="💾 Exporter")
        btn_exp.add_css_class("btn-run")
        btn_exp.set_tooltip_text("Exporter un instantané JSON + CSV des capteurs relevés")
        btn_exp.connect("clicked", self._on_export_clicked)
        hdr.append(btn_exp)

        self.append(hdr)

        # 2. Barre d'options : filtres composants + case optionnelle IPMI/BMC + recherche
        bar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        self._filter_btns: Dict[str, Gtk.Button] = {}
        for gid, glbl in (
            ("all", "Tous"),
            ("cpu", "CPU"),
            ("gpu", "GPU"),
            ("storage", "Stockage"),
            ("ram", "RAM"),
            ("board", "Carte mère / Fans"),
        ):
            b = Gtk.Button(label=glbl)
            b.add_css_class("sensor-filter-btn")
            if gid == "all":
                b.add_css_class("active")
            b.connect("clicked", self._on_group_filter, gid)
            bar.append(b)
            self._filter_btns[gid] = b

        bar.append(Gtk.Box(hexpand=True))

        self._chk_bmc = Gtk.CheckButton(label="🔌 IPMI / BMC / Redfish")
        self._chk_bmc.set_active(False)
        self._chk_bmc.set_tooltip_text(
            "Interroge aussi le BMC (IPMI/DCMI/Redfish) à cadence douce (≥ 5 s) pour ménager le contrôleur"
        )
        self._chk_bmc.connect("toggled", self._on_bmc_toggled)
        bar.append(self._chk_bmc)

        self._entry_search = Gtk.Entry()
        self._entry_search.set_placeholder_text("Filtrer capteur…")
        self._entry_search.set_size_request(160, -1)
        self._entry_search.connect("changed", self._on_search_changed)
        bar.append(self._entry_search)

        self.append(bar)

        # 3. Zone courbe temps réel (masquée proprement si cairo absent)
        self._chart_frame = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        self._chart_frame.add_css_class("install-card")
        chart_bar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        lbl_c = Gtk.Label(label="<b>Courbe :</b>", use_markup=True)
        chart_bar.append(lbl_c)
        self._chart_cat_btns: Dict[str, Gtk.Button] = {}
        for cid, clbl in (
            ("temperature", "🌡 Températures °C"),
            ("power", "⚡ Puissances W"),
            ("fan", "🌀 Ventilateurs RPM"),
            ("load", "📈 Charge %"),
            ("voltage", "🔋 Tensions V"),
        ):
            b = Gtk.Button(label=clbl)
            b.add_css_class("sensor-filter-btn")
            if cid == "temperature":
                b.add_css_class("active")
            b.connect("clicked", self._on_chart_cat, cid)
            chart_bar.append(b)
            self._chart_cat_btns[cid] = b
        self._chart_frame.append(chart_bar)

        self._chart = _LiveSensorChart()
        self._chart_frame.append(self._chart)
        if not _HAS_CAIRO:
            self._chart_frame.set_visible(False)
        self.append(self._chart_frame)

        # 4. Zone scrollable des cartes instantanées (regroupées par composant)
        scroll = Gtk.ScrolledWindow()
        scroll.set_vexpand(True)
        scroll.set_hexpand(True)
        scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)

        self._sections_root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        self._lbl_empty = Gtk.Label(label="Cliquez sur cet onglet pour démarrer la lecture des capteurs…")
        self._lbl_empty.add_css_class("dim-label")
        self._lbl_empty.set_halign(Gtk.Align.START)
        self._sections_root.append(self._lbl_empty)

        for gid in GROUP_ORDER:
            sbox = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
            sbox.set_visible(False)
            slbl = Gtk.Label(label=GROUP_LABELS[gid])
            slbl.add_css_class("sensor-sec-title")
            slbl.set_halign(Gtk.Align.START)
            flow = Gtk.FlowBox()
            flow.set_selection_mode(Gtk.SelectionMode.NONE)
            flow.set_column_spacing(8)
            flow.set_row_spacing(8)
            flow.set_homogeneous(False)
            flow.set_min_children_per_line(2)
            flow.set_max_children_per_line(5)
            sbox.append(slbl)
            sbox.append(flow)
            self._sections_root.append(sbox)
            self._section_boxes[gid] = sbox
            self._section_flows[gid] = flow

        scroll.set_child(self._sections_root)
        self.append(scroll)

    # ── Callbacks contrôles ─────────────────────────────────────────────────
    def _update_status_badge(self) -> None:
        for cls in ("sensor-live-badge-on", "sensor-live-badge-off", "sensor-live-badge-pause"):
            self._lbl_status.remove_css_class(cls)
        iv = self._combo_interval.get_active_id() or "2"
        bmc_txt = " + BMC" if self._chk_bmc.get_active() else ""
        if not self._visible_page:
            self._lbl_status.set_text("⚫ Inactif (onglet fermé — aucune sonde en arrière-plan)")
            self._lbl_status.add_css_class("sensor-live-badge-off")
        elif self._user_paused:
            self._lbl_status.set_text("⏸ En pause")
            self._lbl_status.add_css_class("sensor-live-badge-pause")
        else:
            n = len(self._latest_readings)
            self._lbl_status.set_text(f"🟢 Actif ({iv} s{bmc_txt}) · {n} capteur(s) détecté(s)")
            self._lbl_status.add_css_class("sensor-live-badge-on")

    def _on_toggle_pause(self, _btn) -> None:
        self._user_paused = not self._user_paused
        if self._user_paused:
            self._collector.stop()
            self._btn_pause.set_label("▶ Reprendre")
        else:
            self._btn_pause.set_label("⏸ Pause")
            if self._visible_page:
                self._collector.start()
        self._update_status_badge()

    def _on_interval_changed(self, combo) -> None:
        try:
            iv = float(combo.get_active_id() or "2")
        except ValueError:
            iv = 2.0
        self._collector.set_interval(iv)
        self._update_status_badge()

    def _on_bmc_toggled(self, chk) -> None:
        self._collector.set_include_bmc(chk.get_active())
        self._update_status_badge()

    def _on_reset_clicked(self, _btn) -> None:
        self._collector.reset_stats()
        self._chart.update_history({"t": [], "series": {}, "meta": {}})

    def _on_group_filter(self, _btn, gid: str) -> None:
        self._group_filter = gid
        for k, b in self._filter_btns.items():
            if k == gid:
                b.add_css_class("active")
            else:
                b.remove_css_class("active")
        self._apply_visibility()

    def _on_search_changed(self, entry) -> None:
        self._search_text = (entry.get_text() or "").strip().lower()
        self._apply_visibility()

    def _on_chart_cat(self, _btn, cid: str) -> None:
        for k, b in self._chart_cat_btns.items():
            if k == cid:
                b.add_css_class("active")
            else:
                b.remove_css_class("active")
        self._chart.set_category(cid)

    def _on_export_clicked(self, _btn) -> None:
        out_dir = os.path.expanduser("~/BenchmarkResults")
        try:
            jp, cp = self._collector.export_snapshot(out_dir)
            if self.main_win and hasattr(self.main_win, "_set_status"):
                self.main_win._set_status(f"Capteurs exportés : {os.path.basename(jp)} & {os.path.basename(cp)}")
        except Exception as e:
            if self.main_win and hasattr(self.main_win, "_set_status"):
                self.main_win._set_status(f"Erreur export capteurs : {e}")

    # ── Mise à jour UI depuis thread secondaire (GLib.idle_add) ─────────────
    def _on_collector_update(self, readings: List[LiveSensorReading], history: dict) -> None:
        GLib.idle_add(self._apply_update_ui, readings, history)

    def _apply_update_ui(self, readings: List[LiveSensorReading], history: dict) -> bool:
        if not self._visible_page:
            return False
        self._latest_readings = readings
        self._update_status_badge()
        self._chart.update_history(history)

        if not readings:
            self._lbl_empty.set_text("Aucun capteur lisible détecté sur cette machine.")
            self._lbl_empty.set_visible(True)
            return False

        self._lbl_empty.set_visible(False)

        for r in readings:
            entry = self._cards.get(r.key)
            if entry is None:
                entry = self._create_card(r)
                self._cards[r.key] = entry
                flow = self._section_flows.get(r.group) or self._section_flows["board"]
                flow.append(entry["box"])

            entry["reading"] = r
            entry["lbl_name"].set_text(r.label)
            entry["lbl_val"].set_text(_fmt_value(r.value, r.unit))

            minmax = f"Min {_fmt_value(r.min_val, r.unit)} · Max {_fmt_value(r.max_val, r.unit)} · {r.source}"
            if r.detail:
                minmax = f"{r.detail} · {minmax}"
            entry["lbl_sub"].set_text(minmax)

            box = entry["box"]
            v_lbl = entry["lbl_val"]
            for cls in ("sensor-card", "sensor-card-warn", "sensor-card-crit"):
                box.remove_css_class(cls)
            for cls in ("sensor-val", "sensor-val-warn", "sensor-val-crit"):
                v_lbl.remove_css_class(cls)
            if r.alert == "crit":
                box.add_css_class("sensor-card-crit")
                v_lbl.add_css_class("sensor-val-crit")
            elif r.alert == "warn":
                box.add_css_class("sensor-card-warn")
                v_lbl.add_css_class("sensor-val-warn")
            else:
                box.add_css_class("sensor-card")
                v_lbl.add_css_class("sensor-val")

        self._apply_visibility()
        return False

    def _create_card(self, r: LiveSensorReading) -> dict:
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=3)
        box.add_css_class("sensor-card")

        lbl_name = Gtk.Label(label=r.label)
        lbl_name.add_css_class("sensor-name")
        lbl_name.set_halign(Gtk.Align.START)
        lbl_name.set_ellipsize(Pango.EllipsizeMode.END)
        lbl_name.set_tooltip_text(r.label)

        lbl_val = Gtk.Label(label=_fmt_value(r.value, r.unit))
        lbl_val.add_css_class("sensor-val")
        lbl_val.set_halign(Gtk.Align.START)

        lbl_sub = Gtk.Label(label="")
        lbl_sub.add_css_class("sensor-sub")
        lbl_sub.set_halign(Gtk.Align.START)
        lbl_sub.set_ellipsize(Pango.EllipsizeMode.END)

        box.append(lbl_name)
        box.append(lbl_val)
        box.append(lbl_sub)
        return {
            "box": box,
            "lbl_name": lbl_name,
            "lbl_val": lbl_val,
            "lbl_sub": lbl_sub,
            "group": r.group,
            "reading": r,
        }

    def _apply_visibility(self) -> None:
        q = self._search_text
        grp = self._group_filter
        group_counts: Dict[str, int] = {g: 0 for g in GROUP_ORDER}

        for entry in self._cards.values():
            r: LiveSensorReading = entry["reading"]
            ok_g = (grp == "all") or (r.group == grp)
            ok_q = (not q) or (q in r.label.lower()) or (q in r.source.lower()) or (q in r.category.lower())
            vis = ok_g and ok_q
            child = entry["box"].get_parent()
            if child is not None:
                child.set_visible(vis)
            else:
                entry["box"].set_visible(vis)
            if vis:
                group_counts[r.group] = group_counts.get(r.group, 0) + 1

        for gid, sbox in self._section_boxes.items():
            sbox.set_visible(group_counts.get(gid, 0) > 0)
