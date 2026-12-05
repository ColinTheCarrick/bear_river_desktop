"""Embeddable Matplotlib chart for daily discharge observations."""

from datetime import timedelta
import tkinter as tk

from matplotlib import dates as mdates
from matplotlib.backends.backend_tkagg import FigureCanvasTkAgg, NavigationToolbar2Tk
from matplotlib.figure import Figure


class Hydrograph(tk.Frame):
    def __init__(self, parent, height):
        super().__init__(parent, bg="white")
        self.figure = Figure(figsize=(4, height), dpi=100, facecolor="white", layout="constrained")
        self.axes = self.figure.add_subplot()
        self.canvas = FigureCanvasTkAgg(self.figure, master=self)
        self.toolbar = NavigationToolbar2Tk(self.canvas, self, pack_toolbar=False)
        self.toolbar.pack(side="bottom", fill="x")
        self.canvas.get_tk_widget().pack(side="top", fill="both", expand=True)

    def show_message(self, message):
        self.axes.clear()
        self.axes.set_axis_off()
        self.axes.text(0.5, 0.5, message, transform=self.axes.transAxes, ha="center", va="center", color="#4e6561")
        self.toolbar.update()
        self.canvas.draw_idle()

    def plot(self, title, date_range, series):
        start, end = date_range
        axes = self.axes
        axes.clear()
        axes.set_axis_on()
        for index, (label, color, observations) in enumerate(series):
            days, values, isolated = [], [], []
            for day, (value, _) in sorted(observations.items()):
                previous_day, next_day = day - timedelta(days=1), day + timedelta(days=1)
                if days and days[-1] != previous_day:
                    days.append(previous_day)
                    values.append(float("nan"))
                if previous_day not in observations and next_day not in observations:
                    isolated.append(len(days))
                days.append(day)
                values.append(value)
            axes.plot(days, values, label=label, color=color, linewidth=1.6, linestyle="--" if index else "-",
                      marker="o", markersize=3.5, markevery=isolated)

        axes.set_title(title, color="#173633", fontsize=11)
        axes.set_ylabel("Daily mean flow (CFS)", color="#173633", fontsize=9)
        axes.xaxis_date()
        locator = mdates.AutoDateLocator(minticks=3, maxticks=6)
        axes.xaxis.set_major_locator(locator)
        axes.xaxis.set_major_formatter(mdates.ConciseDateFormatter(locator))
        axes.set_xlim(mdates.date2num(start) - 0.5, mdates.date2num(end) + 0.5)
        if all(value >= 0 for _, _, observations in series for value, _ in observations.values()):
            axes.set_ylim(bottom=0)
        axes.grid(axis="y", color="#dce5e0")
        axes.tick_params(labelcolor="#4e6561", labelsize=9)
        for spine in ("top", "right"):
            axes.spines[spine].set_visible(False)
        if len(series) > 1:
            axes.legend(loc="best", frameon=False, fontsize=8)
        self.toolbar.update()
        self.toolbar.push_current()
        self.canvas.draw_idle()
