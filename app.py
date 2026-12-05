"""Bear River Expedition desktop application."""

from __future__ import annotations

import csv
import json
import math
import os
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from tempfile import NamedTemporaryFile
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

from matplotlib import dates as mdates

from hydrograph import Hydrograph

try:
    from tkintermapview import TkinterMapView
except ImportError:  # A clear fallback is shown when the optional map package is absent.
    TkinterMapView = None


USGS_API_HOST = "api.waterdata.usgs.gov"
BASE = f"https://{USGS_API_HOST}/ogcapi/v0/collections"
STATS = f"https://{USGS_API_HOST}/statistics/v0"
BOUNDARY_URL = ("https://hydro.nationalmap.gov/arcgis/rest/services/wbd/MapServer/2/query?"
                "where=huc4%3D%271601%27&outFields=huc4%2Cname&returnGeometry=true&f=geojson&outSR=4326")
COLORS = {"below": "#6f4e78", "normal": "#3e7c5a", "above": "#995223", "unavailable": "#767b79"}
RUNOFF_DAYS = 91
RUNOFF_STEP_MS = 550
_usgs_rate_limit_lock = threading.Lock()
_usgs_retry_at = 0.0
STREAM_NAMES = sorted([
    "LITTLE BEAR RIVER", "BLACKSMITH FORK", "SMITHS FORK", "BEAR RIVER", "CUB RIVER",
    "LOGAN RIVER", "THOMAS FORK", "SULPHUR CREEK", "MILL CREEK", "MINK CREEK",
    "COTTONWOOD CREEK", "GEORGETOWN CREEK", "PRESTON-WHITNEY CANAL"
], key=len, reverse=True)


@dataclass
class Gage:
    id: str
    number: str
    name: str
    lat: float
    lon: float
    area: float | None
    props: dict

    @property
    def stream(self):
        name = self.name.upper()
        return next((stream for stream in STREAM_NAMES if stream in name), "")


# Locations and drainage areas from the USGS monitoring-location pages for these sites.
REFERENCE_GAGES = (
    Gage("USGS-10011500", "10011500", "BEAR RIVER NEAR UTAH-WYOMING STATE LINE", 40.965208, -110.853539, 172, {}),
    Gage("USGS-10092700", "10092700", "BEAR RIVER AT IDAHO-UTAH STATE LINE", 42.012981, -111.921340, 4884, {}),
    Gage("USGS-10102250", "10102250", "BEAR RIVER NEAR SMITHFIELD, UT", 41.840008, -111.881586, 5193, {}),
)


class UsgsRateLimited(OSError):
    def __init__(self, retry_at):
        self.retry_at = retry_at
        super().__init__("USGS request limit reached")

    def __str__(self):
        delay = self.retry_at - time.monotonic()
        if delay <= 0:
            return "USGS request limit reached. You can retry now"
        local_retry = datetime.now().astimezone() + timedelta(seconds=math.ceil(delay))
        return f"USGS request limit reached. Retry after {local_retry:%I:%M:%S %p %Z}"


def _usgs_rate_limit():
    with _usgs_rate_limit_lock:
        if _usgs_retry_at > time.monotonic():
            return UsgsRateLimited(_usgs_retry_at)
    return None


def _remember_usgs_rate_limit(retry_after):
    global _usgs_retry_at
    try:
        seconds = int(retry_after)
    except (TypeError, ValueError):
        try:
            seconds = (parsedate_to_datetime(retry_after) - datetime.now(timezone.utc)).total_seconds()
        except (TypeError, ValueError):
            seconds = 60
    with _usgs_rate_limit_lock:
        _usgs_retry_at = max(_usgs_retry_at, time.monotonic() + max(1, seconds))
        return UsgsRateLimited(_usgs_retry_at)


def request_json(url: str, timeout: int = 35) -> dict:
    parsed = urllib.parse.urlsplit(url)
    is_usgs_api = parsed.scheme == "https" and parsed.hostname == USGS_API_HOST and parsed.port in (None, 443)
    request = urllib.request.Request(url, headers={"Accept": "application/geo+json, application/json", "User-Agent": "BearRiverExpedition/1.0"})
    if is_usgs_api:
        if rate_limit := _usgs_rate_limit():
            raise rate_limit
        if api_key := os.environ.get("USGS_API_KEY", "").strip():
            request.add_unredirected_header("X-Api-Key", api_key)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as error:
        if is_usgs_api and error.code == 429:
            rate_limit = _remember_usgs_rate_limit(error.headers.get("Retry-After"))
            error.close()
            raise rate_limit from None
        raise


def features_paged(url: str) -> list[dict]:
    items, next_url = [], url
    visited = set()
    while next_url:
        if next_url in visited:
            raise ValueError("USGS returned a repeated page")
        visited.add(next_url)
        page = request_json(next_url)
        items.extend(page.get("features", []))
        next_url = next((link.get("href") for link in page.get("links", []) if link.get("rel") == "next"), None)
        if not next_url and page.get("next"):
            next_url = f"{url}&{urllib.parse.urlencode({'next_token': page['next']})}"
    return items


def day_values(features: list[dict], date_range: tuple[date, date]) -> dict[date, tuple[float, str]]:
    values = {}
    start, end = date_range
    for feature in features:
        p = feature.get("properties", {})
        try:
            when, value = date.fromisoformat(str(p.get("time", ""))[:10]), float(p.get("value"))
            if math.isfinite(value) and start <= when <= end:
                values[when] = (value, str(p.get("approval_status") or ""))
        except (ValueError, TypeError):
            continue
    return values


def daily_url(site_id: str, start: date, end: date) -> str:
    params = urllib.parse.urlencode({"f": "json", "limit": 10000, "monitoring_location_id": site_id,
        "parameter_code": "00060", "statistic_id": "00003", "datetime": f"{start.isoformat()}/{end.isoformat()}"})
    return f"{BASE}/daily/items?{params}"


def write_daily_csv(path, date_range, series):
    start, end = date_range
    temporary_path = None
    try:
        with NamedTemporaryFile(mode="w", encoding="utf-8-sig", newline="", dir=path.parent,
                                prefix=".bear-river-", suffix=".tmp", delete=False) as output:
            temporary_path = Path(output.name)
            writer = csv.writer(output)
            writer.writerow(("date", "gage_id", "discharge_cfs", "approval_status"))
            for offset in range((end - start).days + 1):
                day = start + timedelta(days=offset)
                for site_id, observations in series:
                    discharge, approval = observations.get(day, ("", ""))
                    writer.writerow((day.isoformat(), site_id, discharge, approval))
        temporary_path.replace(path)
    finally:
        if temporary_path is not None:
            temporary_path.unlink(missing_ok=True)


class BearRiverApp:
    def __init__(self, root: tk.Tk):
        self.root = root
        root.title("Bear River Expedition")
        width = min(1440, root.winfo_screenwidth() - 40)
        height = min(960, root.winfo_screenheight() - 90)
        root.geometry(f"{width}x{height}")
        root.minsize(min(1050, width), min(600, height))
        root.configure(bg="#eef3ef")
        self.gages: list[Gage] = []
        self.recent_ids: set[str] = set()
        self.statuses: dict[str, tuple[str, float | None, float | None]] = {}
        self.runoff_cache = {}
        self.runoff_loading = set()
        self.runoff_key = None
        self.runoff_statuses = None
        self.runoff_timer = None
        self.playing = False
        self.daily_cache = {}
        self.selected: Gage | None = None
        self.markers = {}
        self.has_live_gages = False
        self.map_refreshing = False
        self.filter_mode = tk.StringVar(value="Recent")
        self.range_mode = tk.StringVar(value="Past year")
        self.selected_year = tk.StringVar()
        self.runoff_year = tk.StringVar()
        self.runoff_index = tk.DoubleVar(value=0)
        self._build_ui()
        self._load_map_data()

    def _build_ui(self):
        header = tk.Frame(self.root, bg="#163f3b", height=82)
        header.pack(fill="x")
        header.pack_propagate(False)
        logo_file = Path(__file__).with_name("river-logo.png")
        self.logo_image = tk.PhotoImage(master=header, file=str(logo_file))
        logo = tk.Label(header, image=self.logo_image, bg="#163f3b", borderwidth=0, highlightthickness=0, padx=0, pady=0)
        logo.pack(side="left", padx=(24, 12), pady=15)
        tk.Label(header, text="Bear River Expedition\nUSGS STREAMFLOW EXPLORER", justify="left", bg="#163f3b", fg="#f8fbf9", font=("Segoe UI", 17, "bold")).pack(side="left")
        self.refresh_label = tk.Label(header, text="Loading USGS data…", bg="#163f3b", fg="#dce9e7", font=("Segoe UI", 10))
        self.refresh_label.pack(side="right", padx=24)
        ttk.Button(header, text="Refresh", command=self._load_map_data).pack(side="right", padx=12)
        tk.Label(self.root, text="Explore current gages, compare historical flow, and replay spring runoff.", anchor="w", bg="#fff7e8", fg="#664c24", padx=14, pady=9).pack(fill="x", padx=20, pady=(12, 8))

        body = tk.Frame(self.root, bg="#eef3ef")
        body.pack(fill="both", expand=True, padx=(20, 10), pady=(0, 12))
        self.content_view = tk.Canvas(body, bg="#eef3ef", highlightthickness=0, yscrollincrement=24)
        scrollbar = ttk.Scrollbar(body, orient="vertical", command=self.content_view.yview)
        self.content_view.configure(yscrollcommand=scrollbar.set)
        scrollbar.pack(side="right", fill="y")
        self.content_view.pack(side="left", fill="both", expand=True)

        main = tk.Frame(self.content_view, bg="#eef3ef")
        content = self.content_view.create_window(0, 0, window=main, anchor="nw")

        def resize_content(event):
            self.content_view.itemconfigure(content, width=event.width)
            main.rowconfigure(0, minsize=event.height)

        self.content_view.bind("<Configure>", resize_content)
        main.bind("<Configure>", lambda _event: self.content_view.configure(scrollregion=self.content_view.bbox(content)))
        main.columnconfigure(0, weight=0, minsize=220)
        main.columnconfigure(1, weight=1, minsize=420)
        main.columnconfigure(2, weight=0, minsize=300)
        self._build_controls(main)
        self._build_map(main)
        self._build_details(main)
        self._build_charts(main)
        for event in ("<MouseWheel>", "<Button-4>", "<Button-5>"):
            self.root.bind(event, self._scroll_content, add="+")

    def _scroll_content(self, event):
        widget = event.widget
        while widget is not None and widget is not self.content_view:
            if widget is self.map or isinstance(widget, ttk.Combobox):
                return
            widget = widget.master
        if widget is not self.content_view:
            return
        if event.num == 4 or event.delta > 0:
            self.content_view.yview_scroll(-3, "units")
        elif event.num == 5 or event.delta < 0:
            self.content_view.yview_scroll(3, "units")
        return "break"

    def _card(self, parent, col, row=0, colspan=1):
        frame = tk.Frame(parent, bg="white", highlightbackground="#d7e2dc", highlightthickness=1, padx=15, pady=14)
        frame.grid(row=row, column=col, columnspan=colspan, sticky="nsew", padx=6, pady=6)
        return frame

    def _heading(self, parent, text):
        tk.Label(parent, text=text, bg="white", fg="#173633", font=("Georgia", 14, "bold")).pack(anchor="w")

    def _build_controls(self, parent):
        card = self._card(parent, 0)
        self._heading(card, "Explore gages")
        tk.Label(card, text="Recently reporting gages are shown by default.", wraplength=190, bg="white", fg="#667b77", justify="left").pack(anchor="w", pady=(4, 10))
        ttk.Radiobutton(card, text="Recent gages", variable=self.filter_mode, value="Recent", command=self._render_markers).pack(anchor="w")
        ttk.Radiobutton(card, text="All basin sites", variable=self.filter_mode, value="All", command=self._render_markers).pack(anchor="w")
        ttk.Label(card, text="Select gage").pack(anchor="w", pady=(14, 3))
        self.gage_combo = ttk.Combobox(card, state="readonly", width=25)
        self.gage_combo.pack(fill="x")
        self.gage_combo.bind("<<ComboboxSelected>>", self._on_gage_combo)
        ttk.Separator(card).pack(fill="x", pady=14)
        tk.Label(card, text="FLOW STATUS", bg="white", fg="#2f7774", font=("Segoe UI", 9, "bold")).pack(anchor="w")
        for label, color in [("Well below normal", COLORS["below"]), ("Normal", COLORS["normal"]), ("Well above normal", COLORS["above"]), ("Unavailable", COLORS["unavailable"])]:
            row = tk.Frame(card, bg="white"); row.pack(fill="x", pady=4)
            tk.Label(row, text="●", fg=color, bg="white", font=("Segoe UI", 13)).pack(side="left")
            tk.Label(row, text=label, fg="#173633", bg="white", font=("Segoe UI", 11, "bold")).pack(side="left", padx=7)
        self.map_count = tk.Label(card, text="0 sites", bg="white", fg="#667b77", wraplength=180)
        self.map_count.pack(anchor="w", pady=(18, 0))

    def _build_map(self, parent):
        card = self._card(parent, 1)
        card.pack_propagate(False)
        if TkinterMapView:
            self.map = TkinterMapView(card, corner_radius=0)
            self.map.pack(fill="both", expand=True)
            self.map.set_position(42.15, -112.35)
            self.map.set_zoom(6)
        else:
            self.map = None
            tk.Label(card, text="Map component unavailable\n\nInstall dependencies from requirements.txt\nto view the interactive basin map.", justify="center", bg="#dfe8e2", fg="#173633", font=("Segoe UI", 12)).pack(fill="both", expand=True)
        self.map_error = tk.StringVar(value="Loading basin boundary and stream sites…")
        tk.Label(card, textvariable=self.map_error, bg="white", fg="#667b77", anchor="w", wraplength=400).pack(fill="x", pady=(6, 0))

    def _build_details(self, parent):
        card = self._card(parent, 2)
        self._heading(card, "Gage details")
        self.gage_name = tk.Label(card, text="Choose a gage", bg="white", fg="#173633", font=("Georgia", 15, "bold"), wraplength=255, justify="left")
        self.gage_name.pack(anchor="w", pady=(12, 2))
        self.gage_number = tk.Label(card, text="USGS site details", bg="white", fg="#667b77"); self.gage_number.pack(anchor="w")
        self.status_badge = tk.Label(card, text="Loading", bg="#eef0ef", fg="#5e6462", padx=8, pady=4); self.status_badge.pack(anchor="w", pady=12)
        self.flow_value = tk.Label(card, text="— CFS", bg="#e6f1ef", fg="#173633", font=("Georgia", 26, "bold"), padx=10, pady=10)
        self.flow_value.pack(fill="x")
        self.flow_time = tk.Label(card, text="Latest valid reading", bg="white", fg="#667b77", wraplength=260, justify="left"); self.flow_time.pack(anchor="w", pady=(6, 12))
        self.area_label = tk.Label(card, text="Drainage area: —", bg="white", fg="#4e6561"); self.area_label.pack(anchor="w", pady=3)
        self.approval_label = tk.Label(card, text="Approval: —", bg="white", fg="#4e6561"); self.approval_label.pack(anchor="w", pady=3)
        ttk.Label(card, text="Completed calendar year").pack(anchor="w", pady=(12, 3))
        self.year_combo = ttk.Combobox(card, state="readonly", textvariable=self.selected_year, width=12)
        self.year_combo.pack(anchor="w"); self.year_combo.bind("<<ComboboxSelected>>", self._show_annual)
        self.annual_label = tk.Label(card, text="Annual mean: loading…", bg="white", fg="#4e6561", wraplength=260, justify="left"); self.annual_label.pack(anchor="w", pady=7)
        self.usgs_link = tk.Label(card, text="Open USGS station page ↗", bg="white", fg="#195652", cursor="hand2", font=("Segoe UI", 9, "underline")); self.usgs_link.pack(anchor="w", side="bottom", pady=(10, 0))
        self.usgs_link.bind("<Button-1>", lambda _e: webbrowser.open(self.selected_url) if self.selected else None)
        self.selected_url = ""

    def _build_charts(self, parent):
        bottom = tk.Frame(parent, bg="#eef3ef")
        bottom.grid(row=1, column=0, columnspan=3, sticky="nsew")
        bottom.columnconfigure(0, weight=3); bottom.columnconfigure(1, weight=2); bottom.rowconfigure(0, weight=1)
        hydro = self._card(bottom, 0)
        tools = self._card(bottom, 1)
        self._heading(hydro, "Daily hydrograph")
        controls = tk.Frame(hydro, bg="white"); controls.pack(fill="x", pady=8)
        self.range_combo = ttk.Combobox(controls, textvariable=self.range_mode, values=["Past year", "Custom range"], state="readonly", width=15)
        self.range_combo.pack(side="left"); self.range_combo.bind("<<ComboboxSelected>>", self._range_changed)
        self.start_entry = ttk.Entry(controls, width=12); self.start_entry.pack(side="left", padx=(8, 3)); self.start_entry.insert(0, "YYYY-MM-DD")
        self.end_entry = ttk.Entry(controls, width=12); self.end_entry.pack(side="left", padx=3); self.end_entry.insert(0, "YYYY-MM-DD")
        ttk.Button(controls, text="Apply", command=self._apply_range).pack(side="left", padx=3)
        self.daily_csv_button = ttk.Button(controls, text="Export CSV", state="disabled",
                                           command=lambda: self._save_daily_csv(self.daily_csv_data))
        self.daily_csv_button.pack(side="right")
        self.chart_summary = "Select a gage to load daily flows."
        self.chart_info = tk.Label(hydro, text=self.chart_summary, bg="white", fg="#667b77", anchor="w")
        self.chart_info.pack(fill="x")
        self.chart = Hydrograph(hydro, height=3.0)
        self.chart.pack(fill="both", expand=True, pady=(6, 0))
        self.chart.show_message("Select a gage")
        self.chart.canvas.mpl_connect("motion_notify_event", self._chart_hover)
        self.chart.canvas.mpl_connect("figure_leave_event", lambda _event: self.chart_info.configure(text=self.chart_summary))
        self._heading(tools, "Spring runoff & comparison")
        row = tk.Frame(tools, bg="white"); row.pack(fill="x", pady=(8, 2))
        tk.Label(row, text="Season year", bg="white", fg="#4e6561").pack(side="left")
        self.runoff_combo = ttk.Combobox(row, textvariable=self.runoff_year, state="readonly", width=8); self.runoff_combo.pack(side="right")
        self.runoff_date = tk.Label(tools, text="April 1 · Day 1 of 91", bg="white", fg="#173633", font=("Georgia", 12, "bold")); self.runoff_date.pack(anchor="w", pady=(8, 0))
        self.runoff_slider = ttk.Scale(tools, from_=0, to=RUNOFF_DAYS - 1, variable=self.runoff_index, command=self._runoff_slide)
        self.runoff_slider.pack(fill="x")
        self.runoff_message = tk.Label(tools, text="Slide or play to recolor recent gages.", bg="white", fg="#667b77", anchor="w", wraplength=430); self.runoff_message.pack(fill="x", pady=3)
        buttons = tk.Frame(tools, bg="white"); buttons.pack(fill="x")
        self.play_button = ttk.Button(buttons, text="▶ Play season", command=self._toggle_play); self.play_button.pack(side="left")
        ttk.Button(buttons, text="Current map", command=self._restore_status).pack(side="left", padx=6)
        ttk.Separator(tools).pack(fill="x", pady=8)
        compare_row = tk.Frame(tools, bg="white"); compare_row.pack(fill="x")
        self.upstream_combo = ttk.Combobox(compare_row, state="readonly", width=22); self.upstream_combo.pack(side="left", expand=True, fill="x")
        self.downstream_combo = ttk.Combobox(compare_row, state="readonly", width=22); self.downstream_combo.pack(side="left", expand=True, fill="x", padx=(6, 0))
        self.upstream_combo.bind("<<ComboboxSelected>>", self._check_candidates)
        self.downstream_combo.bind("<<ComboboxSelected>>", lambda _e: self._mark_compare_stale())
        btnrow = tk.Frame(tools, bg="white"); btnrow.pack(fill="x", pady=5)
        ttk.Button(btnrow, text="Compare hydrographs", command=self._load_comparison).pack(side="left")
        ttk.Button(btnrow, text="Retry availability", command=self._check_candidates).pack(side="left", padx=6)
        self.comparison_csv_button = ttk.Button(btnrow, text="Export CSV", state="disabled",
                                                command=lambda: self._save_daily_csv(self.comparison_csv_data))
        self.comparison_csv_button.pack(side="right")
        self.compare_info = tk.Label(tools, text="Pairs are matched by stream name and drainage area.", bg="white", fg="#667b77", anchor="w", wraplength=430); self.compare_info.pack(fill="x")
        self.compare_chart = Hydrograph(tools, height=2.5)
        self.compare_chart.pack(fill="x", pady=(5, 0))
        self.compare_chart.show_message("Select two gages to compare")
        self.peak_label = tk.Label(tools, text="Peak timing: choose a pair.", bg="#f2f6f3", fg="#4e6561", anchor="w", justify="left", wraplength=430, padx=8, pady=6); self.peak_label.pack(fill="x")
        self.runoff_year.set(str(date.today().year - 1)); self.runoff_combo["values"] = [str(y) for y in range(date.today().year - 1, date.today().year - 10, -1)]
        self.runoff_combo.bind("<<ComboboxSelected>>", self._change_runoff_year)
        today=date.today()
        try: past=today.replace(year=today.year-1)
        except ValueError: past=today.replace(year=today.year-1,day=28)
        self.start_entry.delete(0,"end"); self.start_entry.insert(0,past.isoformat())
        self.end_entry.delete(0,"end"); self.end_entry.insert(0,today.isoformat())
        self._range_changed()
        self.active_range = self._range()
        self.daily: dict[date, tuple[float, str]] = {}
        self.daily_csv_data = None
        self.comparison_csv_data = None
        self.gage_data_request = None
        self.comparison_request = None
        self.availability_request = None
        self.compare_candidates = []

    def _save_daily_csv(self, data):
        if data is None:
            return
        date_range, series = data
        start, end = date_range
        site_numbers = "-".join(site_id.removeprefix("USGS-") for site_id, _ in series)
        filename = filedialog.asksaveasfilename(
            parent=self.root, title="Export daily flows", defaultextension=".csv",
            filetypes=[("CSV files", "*.csv")], initialfile=f"bear-river-{site_numbers}_{start}_{end}.csv",
        )
        if not filename:
            return
        path = Path(filename)
        self._background(
            lambda: write_daily_csv(path, date_range, series),
            lambda _result: messagebox.showinfo("CSV saved", f"Saved daily flows to:\n{path}", parent=self.root),
            lambda error: messagebox.showerror("Could not export CSV", str(error), parent=self.root),
        )

    def _background(self, work, done, error=None):
        def runner():
            try:
                result = work()
                self.root.after(0, lambda: done(result))
            except Exception as exc:
                self.root.after(0, lambda exc=exc: (error or self._show_error)(exc))
        threading.Thread(target=runner, daemon=True).start()

    def _show_error(self, error):
        if isinstance(error, UsgsRateLimited):
            self.map_error.set(f"{error}.")
        else:
            self.map_error.set(f"Data unavailable: {error}. Use Refresh to retry.")

    def _load_map_data(self):
        if self.map_refreshing:
            return
        if self.gages and (rate_limit := _usgs_rate_limit()):
            self.map_error.set(f"{rate_limit}. Keeping the gages already on the map.")
            return
        self.map_refreshing = True
        self.map_error.set("Loading basin boundary and stream sites…")

        def load_gages():
            params = urllib.parse.urlencode({"f": "json", "limit": 10000, "hydrologic_unit_code": "1601", "site_type_code": "ST"})
            sites = features_paged(f"{BASE}/monitoring-locations/items?{params}")
            gages = {}
            for feature in sites:
                p = feature.get("properties") or {}
                coords = (feature.get("geometry") or {}).get("coordinates") or []
                number = p.get("monitoring_location_number")
                if not number:
                    continue
                try:
                    lat, lon = float(coords[1]), float(coords[0])
                except (IndexError, ValueError, TypeError):
                    continue
                if not (-90 <= lat <= 90 and -180 <= lon <= 180):
                    continue
                try:
                    area = float(p.get("drainage_area"))
                except (TypeError, ValueError):
                    area = None
                site_id = str(p.get("id") or p.get("monitoring_location_id") or f"USGS-{number}")
                name = p.get("monitoring_location_name") or f"USGS {number}"
                gages[site_id] = Gage(site_id, str(number), name, lat, lon, area, p)
            if not gages:
                raise ValueError("No mappable basin gages returned")
            return sorted(gages.values(), key=lambda g: (g.name.casefold(), g.number))

        def load_recent():
            params = urllib.parse.urlencode({"f": "json", "limit": 10000, "hydrologic_unit_code": "1601", "parameter_code": "00060", "end": "P6M"})
            records = features_paged(f"{BASE}/time-series-metadata/items?{params}")
            return {str(site_id) for feature in records if (site_id := (feature.get("properties") or {}).get("monitoring_location_id"))}

        def load_boundary():
            boundary = request_json(BOUNDARY_URL)
            if not boundary.get("features"):
                raise ValueError("No basin boundary returned")
            return boundary

        def load():
            layers = {}
            with ThreadPoolExecutor(max_workers=3) as workers:
                requests = {key: workers.submit(fetch) for key, fetch in (
                    ("gages", load_gages), ("recent", load_recent), ("boundary", load_boundary),
                )}
                for key, request in requests.items():
                    try:
                        layers[key] = request.result()
                    except (OSError, ValueError):
                        continue
            return layers

        def ready(layers):
            self.map_refreshing = False
            messages = []
            if "gages" in layers:
                self.gages = layers["gages"]
                self.has_live_gages = True
                self.refresh_label.configure(text="Last refreshed " + datetime.now().astimezone().strftime("%I:%M %p %Z"))
            elif self.has_live_gages:
                messages.append("Live gage list unavailable. Showing previously loaded gages.")
            else:
                self.gages = list(REFERENCE_GAGES)
                self.refresh_label.configure(text="Live gage list unavailable")
                messages.append("Showing three reference gages because the live USGS list is unavailable.")

            if "recent" in layers:
                self.recent_ids = layers["recent"]
            self.recent_ids.intersection_update(gage.id for gage in self.gages)
            if self.runoff_key is not None and self.runoff_key[1] != self.recent_ids:
                self._restore_status()
            if "recent" not in layers and self.has_live_gages:
                messages.append("Recent reporting filter could not be refreshed.")

            if "boundary" in layers:
                self._draw_boundary(layers["boundary"])
            else:
                messages.append("Basin boundary could not be refreshed.")

            visible = self._visible_gages()
            previous_id = self.selected.id if self.selected else "USGS-10011500"
            preferred = next((g for g in visible if g.id == previous_id), visible[0])
            self._render_markers()
            self._init_comparison()
            if rate_limit := _usgs_rate_limit():
                messages.append(f"{rate_limit}.")
            elif messages:
                messages.append("Click Refresh to retry.")
            if messages:
                self.map_error.set(" ".join(messages))
            else:
                self.map_error.set(f"Loaded {len(self.gages)} Bear River stream sites.")
            self._select_gage(preferred)
            self._load_marker_statuses()

        def failed(error):
            self.map_refreshing = False
            self._show_error(error)

        self._background(load, ready, failed)

    def _draw_boundary(self, geojson):
        if not self.map: return
        self.map.delete_all_polygon()
        features = geojson.get("features", [])
        for feature in features:
            geometry = feature.get("geometry", {})
            polygons = geometry.get("coordinates", [])
            if geometry.get("type") == "Polygon": polygons = [polygons]
            for polygon in polygons:
                if polygon and polygon[0]:
                    coords = [(float(lat), float(lon)) for lon, lat, *_ in polygon[0]]
                    try: self.map.set_polygon(coords, outline_color="#195652", fill_color="#85b8b1", border_width=3)
                    except Exception: pass

    def _visible_gages(self):
        if self.filter_mode.get() == "Recent" and self.recent_ids:
            recent = [g for g in self.gages if g.id in self.recent_ids]
            return recent or self.gages
        return self.gages

    def _render_markers(self):
        if not self.gages: return
        if self.gage_combo:
            names = [f"{g.number} — {g.name}" for g in self._visible_gages()]
            self.gage_combo["values"] = names
            if self.selected and f"{self.selected.number} — {self.selected.name}" in names:
                self.gage_combo.set(f"{self.selected.number} — {self.selected.name}")
        visible = self._visible_gages()
        self.map_count.configure(text=f"{len(visible):,} sites shown")
        if not self.map: return
        self.map.delete_all_marker()
        self.markers.clear()
        selected_id = self.selected.id if self.selected else None
        for gage in visible:
            color = COLORS[self._shown_status(gage.id)]
            self.markers[gage.id] = self.map.set_marker(
                gage.lat, gage.lon, text=gage.number if gage.id == selected_id else None, marker_color_circle=color,
                marker_color_outside="#ffffff", command=lambda _m, g=gage: self._select_gage(g))

    def _on_gage_combo(self, _event=None):
        label = self.gage_combo.get()
        match = next((g for g in self._visible_gages() if label == f"{g.number} — {g.name}"), None)
        if match: self._select_gage(match)

    def _select_gage(self, gage: Gage):
        previous = self.selected
        self.selected = gage
        self.gage_name.configure(text=gage.name)
        self.gage_number.configure(text=f"USGS {gage.number}")
        self.area_label.configure(text=f"Drainage area: {gage.area:,.0f} sq mi" if gage.area is not None else "Drainage area: Not reported")
        self.selected_url = f"https://waterdata.usgs.gov/monitoring-location/{urllib.parse.quote(gage.id, safe='')}"
        if self.gage_combo: self.gage_combo.set(f"{gage.number} — {gage.name}")
        if self.map:
            if previous and previous.id != gage.id and previous.id in self.markers:
                self.markers[previous.id].set_text("")
            if gage.id in self.markers:
                self.markers[gage.id].set_text(gage.number)
            self.map.set_position(gage.lat, gage.lon)
        self._show_status(gage.id)
        self.flow_value.configure(text="Loading…")
        self.flow_time.configure(text="Requesting the most recent valid reading…")
        self.annual_label.configure(text="Loading annual statistics…")
        self._load_gage_data(gage)
        self._load_annual(gage)

    def _shown_status(self, site_id):
        if site_id not in self.recent_ids:
            return "unavailable"
        statuses = self.statuses if self.runoff_statuses is None else self.runoff_statuses
        return statuses.get(site_id, ("unavailable", None, None))[0]

    def _show_status(self, site_id):
        key = self._shown_status(site_id)
        labels = {"below": "Well below normal", "normal": "Normal", "above": "Well above normal", "unavailable": "Unavailable"}
        self.status_badge.configure(text=labels[key], bg=COLORS[key], fg="white")

    def _update_marker_colors(self):
        for site_id, marker in self.markers.items():
            color = COLORS[self._shown_status(site_id)]
            if marker.marker_color_circle != color:
                marker.marker_color_circle = color
                # The widget uses this color when a marker scrolls into view.
                if marker.big_circle is not None:
                    self.map.canvas.itemconfigure(marker.big_circle, fill=color)
        if self.selected:
            self._show_status(self.selected.id)

    def _range(self):
        today = date.today()
        if self.range_mode.get() == "Past year":
            try: start = today.replace(year=today.year - 1)
            except ValueError: start = today.replace(year=today.year - 1, day=28)
            return start, today
        start, end = date.fromisoformat(self.start_entry.get().strip()), date.fromisoformat(self.end_entry.get().strip())
        if start > end: raise ValueError("Start date must be on or before end date.")
        if end > today: raise ValueError("End date cannot be in the future.")
        return start, end

    def _range_changed(self, _event=None):
        is_custom = self.range_mode.get() == "Custom range"
        self.start_entry.configure(state="normal" if is_custom else "disabled")
        self.end_entry.configure(state="normal" if is_custom else "disabled")

    def _apply_range(self):
        try: self.active_range = self._range()
        except ValueError as exc:
            messagebox.showerror("Invalid date range", str(exc)); return
        if self.selected: self._load_gage_data(self.selected)
        self._check_candidates()

    def _load_gage_data(self, gage):
        date_range = self.active_range
        start, end = date_range
        request = self.gage_data_request = object()
        self.daily = {}
        self.daily_csv_data = None
        self.daily_csv_button.state(["disabled"])
        self.chart_summary = f"Loading {start:%b %d, %Y} – {end:%b %d, %Y} · CFS"
        self.chart_info.configure(text=self.chart_summary)
        self.chart.show_message("Loading daily flows…")

        def load():
            features = features_paged(daily_url(gage.id, start, end))
            latest_params = urllib.parse.urlencode({"f": "json", "limit": 100, "monitoring_location_id": gage.id, "parameter_code": "00060"})
            latest_features = features_paged(f"{BASE}/latest-continuous/items?{latest_params}")
            return day_values(features, date_range), latest_features

        def ready(result):
            if self.gage_data_request is not request:
                return
            self.daily, latest_features = result
            self.chart_summary = f"{len(self.daily):,} valid days · missing values remain gaps · CFS"
            self.chart_info.configure(text=self.chart_summary)
            if self.daily:
                self.chart.plot(f"USGS {gage.number} · Daily discharge", date_range, [(gage.number, "#2f7774", self.daily)])
                self.daily_csv_data = (date_range, ((gage.id, self.daily),))
                self.daily_csv_button.state(["!disabled"])
            else:
                self.chart.show_message("No daily flow in this period")
            valid = []
            for f in latest_features:
                p = f.get("properties", {})
                try:
                    value = float(p.get("value")); when = p.get("time") or p.get("date_time")
                    if math.isfinite(value) and when: valid.append((str(when), value, p.get("approval_status", "Status unavailable")))
                except (ValueError, TypeError): pass
            if valid:
                when, value, approval = max(valid, key=lambda x: x[0])
                self.flow_value.configure(text=f"{value:,.4g} CFS")
                try: observed = datetime.fromisoformat(when.replace("Z", "+00:00")).astimezone().strftime("%b %d, %Y %I:%M %p %Z")
                except ValueError: observed = when
                self.flow_time.configure(text=f"Observed {observed}")
                self.approval_label.configure(text=f"Approval: {approval}")
            else:
                self.flow_value.configure(text="No valid reading")
                self.flow_time.configure(text="USGS returned no valid latest flow; no stale value is shown.")
                self.approval_label.configure(text="Approval: —")

        def failed(error):
            if self.gage_data_request is not request:
                return
            self.flow_value.configure(text="Data unavailable")
            self.flow_time.configure(text=f"Could not load gage data: {error}")
            self.chart_summary = "Daily flow unavailable. Click Apply to retry."
            self.chart_info.configure(text=self.chart_summary)
            self.chart.show_message("Daily flow unavailable")

        self._background(load, ready, failed)

    def _chart_hover(self, event):
        text = self.chart_summary
        if self.daily and event.inaxes is self.chart.axes and event.xdata is not None:
            start, end = self.active_range
            day_number = round(event.xdata)
            if mdates.date2num(start) <= day_number <= mdates.date2num(end):
                day = mdates.num2date(day_number, tz=timezone.utc).date()
                observation = self.daily.get(day)
                value = f"{observation[0]:,.4g} CFS" if observation is not None else "No daily value"
                text = f"{day:%b %d, %Y}: {value}"
        self.chart_info.configure(text=text)

    def _load_annual(self, gage):
        params = urllib.parse.urlencode({"monitoring_location_id": gage.id, "parameter_code": "00060", "computation_type": "arithmetic_mean", "interval_type": "CY", "page_size": 10})
        def load(): return features_paged(f"{STATS}/observationIntervals?{params}")
        def ready(features):
            if self.selected != gage: return
            self.annual_stats = self._parse_annual(features)
            years = sorted(self.annual_stats, reverse=True)
            self.year_combo["values"] = years
            if not years:
                self.annual_label.configure(text="No completed-year statistics available."); return
            self.selected_year.set(str(years[0])); self._show_annual()
        self._background(load, ready, lambda exc: self.annual_label.configure(text=f"Annual statistics unavailable: {exc}"))

    @staticmethod
    def _parse_annual(features):
        result = {}
        for feature in features:
            p = feature.get("properties", {})
            for series in p.get("data", []):
                if series.get("parameter_code") != "00060" or series.get("parent_statistic_id") != "00003": continue
                for item in series.get("values", []):
                    try:
                        year = int(str(item.get("start_date"))[:4]); count = int(float(item.get("sample_count"))); value = float(item.get("value"))
                        if year < date.today().year and item.get("interval_type") == "calendar_year": result[year]=(value,count,item.get("approval_status", "Status unavailable"))
                    except (ValueError, TypeError): pass
        return result

    def _show_annual(self, _event=None):
        try: year = int(self.selected_year.get()); value, count, approval = self.annual_stats[year]
        except (ValueError, KeyError, AttributeError): return
        days = 366 if year % 4 == 0 and (year % 100 != 0 or year % 400 == 0) else 365
        if count < 300: text = f"{year}: Insufficient data · {count} of {days} valid days (300 required)."
        else: text = f"{year}: {value:,.3g} CFS · {count} of {days} days · {approval}."
        self.annual_label.configure(text=text)

    @staticmethod
    def _statistics_url(endpoint, ids, **options):
        params = [("monitoring_location_id", site_id) for site_id in ids]
        params += [("parameter_code", "00060"), ("computation_type", options.get("computation", "median"))]
        if endpoint == "observationNormals": params += [("normal_type", "DOY")]
        else: params += [("interval_type", "CY")]
        if options.get("start"): params.append(("start_date", options["start"]))
        if options.get("end"): params.append(("end_date", options["end"]))
        params.append(("page_size", "10"))
        return f"{STATS}/{endpoint}?{urllib.parse.urlencode(params)}"

    @staticmethod
    def _normal_values(features):
        out = {}
        for feature in features:
            p = feature.get("properties", {}); sid = str(p.get("monitoring_location_id", ""))
            for series in p.get("data", []):
                if series.get("parameter_code") != "00060" or series.get("parent_statistic_id") != "00003": continue
                for item in series.get("values", []):
                    try:
                        value, count = float(item.get("value")), int(float(item.get("sample_count")))
                        if item.get("computation") == "median" and item.get("time_of_year_type") == "day_of_year" and math.isfinite(value):
                            if sid not in out or count > out[sid][1]: out[sid] = (value, count)
                    except (ValueError, TypeError): pass
        return out

    @staticmethod
    def _status(latest, normal):
        if latest is None or normal is None or normal[1] < 5: return "unavailable"
        if normal[0] == 0: return "above" if latest > 0 else "normal"
        ratio = latest / normal[0]
        return "below" if ratio < .75 else "above" if ratio > 1.25 else "normal"

    def _load_marker_statuses(self):
        ids = list(self.recent_ids)
        if not ids: return
        def load():
            params = urllib.parse.urlencode({"f": "json", "limit": 1000, "hydrologic_unit_code": "1601", "parameter_code": "00060", "statistic_id": "00003"})
            latest_features = features_paged(f"{BASE}/latest-daily/items?{params}")
            latest = {}
            for f in latest_features:
                p=f.get("properties", {})
                try:
                    v=float(p.get("value")); d=date.fromisoformat(str(p.get("time"))[:10])
                    if math.isfinite(v): latest[str(p.get("monitoring_location_id"))]=(v,d)
                except (ValueError, TypeError): pass
            normals={}
            groups=[ids[i:i+10] for i in range(0,len(ids),10)]
            for (site_date_group) in groups:
                days=sorted({latest[sid][1].strftime("%m-%d") for sid in site_date_group if sid in latest})
                for day in days:
                    day_ids=[sid for sid in site_date_group if sid in latest and latest[sid][1].strftime("%m-%d")==day]
                    features=features_paged(self._statistics_url("observationNormals", day_ids, start=day,end=day))
                    normals.update(self._normal_values(features))
            return latest,normals
        def ready(result):
            latest,normals=result
            for sid in self.recent_ids:
                entry=latest.get(sid); normal=normals.get(sid)
                status=self._status(entry[0] if entry else None,normal)
                self.statuses[sid]=(status,entry[0] if entry else None,normal[0] if normal else None)
            self._update_marker_colors()
        def failed(error):
            if isinstance(error, UsgsRateLimited):
                self.map_error.set(f"Marker classifications unavailable. {error}.")
            else:
                self.map_error.set(f"Marker classifications unavailable: {error}")

        self._background(load, ready, failed)

    def _runoff_slide(self, value):
        self._stop_runoff_playback()
        index = round(float(value))
        self.runoff_index.set(index)
        self._show_runoff_day(index)

    def _change_runoff_year(self, _event):
        self._runoff_slide(0)

    def _show_runoff_day(self, index):
        year = int(self.runoff_year.get())
        target = date(year, 4, 1) + timedelta(days=index)
        self.runoff_date.configure(text=f"{target:%B} {target.day} · Day {index + 1} of {RUNOFF_DAYS}")
        ids = frozenset(self.recent_ids)
        if not ids:
            self._stop_runoff_playback()
            self.runoff_message.configure(text="Recent gage data unavailable. Click Refresh to retry.")
            return

        key = (year, ids)
        if self.runoff_key != key:
            self.runoff_key = key
            self.runoff_statuses = None
            self._update_marker_colors()
        if key in self.runoff_cache:
            self._apply_runoff_day(key, target)
            if index == RUNOFF_DAYS - 1:
                self._stop_runoff_playback()
            elif self.playing and self.runoff_timer is None:
                self.runoff_timer = self.root.after(RUNOFF_STEP_MS, self._play_tick)
            return
        self.runoff_message.configure(text=f"Loading the {year} runoff season. The map shows current conditions while it loads.")
        if key in self.runoff_loading:
            return
        self.runoff_loading.add(key)

        def ready(data):
            self.runoff_loading.discard(key)
            self.runoff_cache[key] = data
            if self.runoff_key == key:
                self._show_runoff_day(round(self.runoff_index.get()))

        def failed(error):
            self.runoff_loading.discard(key)
            if self.runoff_key == key:
                self._stop_runoff_playback()
                message = f"Runoff data unavailable. {error}."
                if not isinstance(error, UsgsRateLimited):
                    message += " Move the slider or press Play to retry."
                self.runoff_message.configure(text=message)

        self._background(lambda: self._load_runoff_season(year, ids), ready, failed)

    def _load_runoff_season(self, year, ids):
        start, end = date(year, 4, 1), date(year, 6, 30)
        params = urllib.parse.urlencode({"f": "json", "limit": 10000, "hydrologic_unit_code": "1601",
            "parameter_code": "00060", "statistic_id": "00003", "datetime": f"{start}/{end}"})
        observations = features_paged(f"{BASE}/daily/items?{params}")
        normals = {}
        ordered_ids = sorted(ids)
        for offset in range(0, len(ordered_ids), 10):
            url = self._statistics_url("observationNormals", ordered_ids[offset:offset + 10], start="04-01", end="06-30")
            normals.update(self._runoff_normals(features_paged(url)))

        readings = {}
        for feature in observations:
            properties = feature.get("properties") or {}
            site_id = properties.get("monitoring_location_id")
            if site_id not in ids:
                continue
            try:
                day = date.fromisoformat(str(properties.get("time"))[:10])
                value = float(properties.get("value"))
            except (TypeError, ValueError):
                continue
            if not math.isfinite(value) or not start <= day <= end:
                continue
            key = (site_id, day)
            modified = properties.get("last_modified") or ""
            if key not in readings or modified >= readings[key][1]:
                readings[key] = (value, modified)
        return {key: record[0] for key, record in readings.items()}, normals

    def _apply_runoff_day(self, key, target):
        _, ids = key
        daily, normals = self.runoff_cache[key]
        day_of_year = target.strftime("%m-%d")
        statuses = {}
        for site_id in ids:
            value = daily.get((site_id, target))
            normal = normals.get((site_id, day_of_year))
            statuses[site_id] = (self._status(value, normal), value, normal[0] if normal else None)
        self.runoff_statuses = statuses
        self._update_marker_colors()
        good = sum(status != "unavailable" for status, _, _ in statuses.values())
        self.runoff_message.configure(text=f"{good} of {len(ids)} recent gages have valid comparisons for {target:%b %d, %Y}.")

    @staticmethod
    def _runoff_normals(features):
        normals={}
        for feature in features:
            p=feature.get("properties",{}); sid=str(p.get("monitoring_location_id",""))
            for series in p.get("data",[]):
                if series.get("parameter_code")!="00060" or series.get("parent_statistic_id")!="00003": continue
                for item in series.get("values",[]):
                    try:
                        day=str(item.get("time_of_year","")); value=float(item.get("value")); count=int(float(item.get("sample_count")))
                        if item.get("computation")=="median" and item.get("time_of_year_type")=="day_of_year" and len(day)==5 and math.isfinite(value):
                            key=(sid,day); existing=normals.get(key)
                            if existing is None or count>existing[1]: normals[key]=(value,count)
                    except (ValueError,TypeError): pass
        return normals

    def _toggle_play(self):
        if self.playing:
            self._stop_runoff_playback()
            return
        index = round(self.runoff_index.get())
        if index == RUNOFF_DAYS - 1:
            index = 0
            self.runoff_index.set(index)
        self.playing = True
        self.play_button.configure(text="❚❚ Pause")
        self._show_runoff_day(index)

    def _stop_runoff_playback(self):
        self.playing = False
        if self.runoff_timer is not None:
            self.root.after_cancel(self.runoff_timer)
            self.runoff_timer = None
        self.play_button.configure(text="▶ Play season")

    def _play_tick(self):
        self.runoff_timer = None
        if not self.playing:
            return
        index = round(self.runoff_index.get()) + 1
        self.runoff_index.set(index)
        self._show_runoff_day(index)

    def _restore_status(self):
        self._stop_runoff_playback()
        self.runoff_key = None
        self.runoff_statuses = None
        self.runoff_index.set(0)
        self.runoff_date.configure(text=f"April 1 · Day 1 of {RUNOFF_DAYS}")
        self._update_marker_colors()
        self.runoff_message.configure(text="Current marker classifications restored.")

    def _init_comparison(self):
        candidates=[g for g in self.gages if g.stream and g.area is not None]
        self.compare_candidates=candidates
        self.upstream_combo["values"]=[f"{g.number} — {g.name}" for g in candidates]
        bear=[g for g in candidates if g.stream=="BEAR RIVER" and g.id in self.recent_ids]
        bear.sort(key=lambda g:g.area or 0)
        if len(bear)>1: self.upstream_combo.set(f"{bear[0].number} — {bear[0].name}"); self._check_candidates(preferred=bear[1])
        elif candidates: self.upstream_combo.current(0); self._check_candidates()
        else: self.compare_info.configure(text="No recognized same-river pair is available in the loaded sites.")

    def _selected_from_combo(self, combo, candidates):
        label=combo.get()
        return next((g for g in candidates if label==f"{g.number} — {g.name}"),None)

    def _check_candidates(self, _event=None, preferred=None):
        self._mark_compare_stale()
        request = self.availability_request = object()
        self.downstream_combo.set("")
        self.downstream_combo["values"] = ()
        upstream = self._selected_from_combo(self.upstream_combo, self.compare_candidates)
        if not upstream:
            return
        downstream = [g for g in self.gages if g.stream == upstream.stream and g.area is not None and g.area > upstream.area]
        downstream.sort(key=lambda g: g.area)
        date_range = self.active_range
        start, end = date_range
        self.compare_info.configure(text="Checking matching daily-flow dates…")

        def load():
            upper = day_values(features_paged(daily_url(upstream.id, start, end)), date_range)
            matches = []
            for g in downstream:
                values = day_values(features_paged(daily_url(g.id, start, end)), date_range)
                if upper.keys() & values.keys():
                    matches.append(g)
            return matches

        def ready(matches):
            if self.availability_request is not request:
                return
            self.downstream_combo["values"] = [f"{g.number} — {g.name}" for g in matches]
            if matches:
                desired = preferred if preferred in matches else matches[0]
                self.downstream_combo.set(f"{desired.number} — {desired.name}")
            self.compare_info.configure(text=(f"{len(matches)} downstream gage(s) share at least one valid date. Order estimated from drainage area." if matches else "No downstream gage shares a valid daily-flow date in this range."))

        def failed(error):
            if self.availability_request is request:
                self.compare_info.configure(text=f"Availability unavailable: {error}. Retry availability.")

        self._background(load, ready, failed)

    def _mark_compare_stale(self):
        self.comparison_request = None
        self.comparison_csv_data = None
        self.comparison_csv_button.state(["disabled"])
        self.compare_chart.show_message("Select two gages to compare")
        self.peak_label.configure(text="Peak timing: choose a pair and click Compare hydrographs.")

    def _load_comparison(self):
        upstream = self._selected_from_combo(self.upstream_combo, self.compare_candidates)
        downstream = self._selected_from_combo(self.downstream_combo, self.gages)
        if not upstream or not downstream:
            return
        self.comparison_csv_data = None
        self.comparison_csv_button.state(["disabled"])
        request = self.comparison_request = object()
        date_range = self.active_range
        start, end = date_range
        self.compare_chart.show_message("Loading comparison…")
        self.compare_info.configure(text="Loading aligned daily hydrographs…")
        self.peak_label.configure(text="Peak timing: loading…")

        def load():
            return tuple(day_values(features_paged(daily_url(gage.id, start, end)), date_range)
                         for gage in (upstream, downstream))

        def ready(data):
            if self.comparison_request is not request:
                return
            upper, lower = data
            if not upper.keys() & lower.keys():
                self.compare_chart.show_message("No shared daily-flow dates")
                self.compare_info.configure(text="Choose another pair or date range, or retry availability.")
                self.peak_label.configure(text="Insufficient overlapping peak data.")
                return
            self.compare_chart.plot("Upstream and downstream discharge", date_range, [
                (f"Upstream · {upstream.number}", "#2f7774", upper),
                (f"Downstream · {downstream.number}", "#995223", lower),
            ])
            self.comparison_csv_data = (date_range, ((upstream.id, upper), (downstream.id, lower)))
            self.comparison_csv_button.state(["!disabled"])
            upper_peak = max(upper, key=lambda day: upper[day][0])
            lower_peak = max(lower, key=lambda day: lower[day][0])
            elapsed = (lower_peak - upper_peak).days
            if elapsed >= 0:
                summary = f"Peak timing: {elapsed} whole day(s) downstream."
            else:
                summary = f"Downstream maximum came {-elapsed} day(s) before upstream. Narrow the range to one runoff event."
            self.peak_label.configure(text=f"{summary}\nUpstream peak: {upper_peak:%b %d, %Y} · Downstream peak: {lower_peak:%b %d, %Y}")
            self.compare_info.configure(text=f"{upstream.stream.title()} · {start} – {end} · shared CFS scale. Verify river order on the map.")

        def failed(error):
            if self.comparison_request is request:
                self.compare_chart.show_message("Comparison data unavailable")
                self.compare_info.configure(text=f"{error}. Click Compare hydrographs to retry.")
                self.peak_label.configure(text="Peak timing unavailable.")

        self._background(load, ready, failed)


def main():
    root=tk.Tk()
    app=BearRiverApp(root)
    root.mainloop()


if __name__ == "__main__":
    main()

