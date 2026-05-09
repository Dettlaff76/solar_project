from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel
import json
import math
from collections import defaultdict

app = FastAPI()

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

# ── Constants ────────────────────────────────────────────────────────────────

PANEL_POWER = 720
LOSSES      = 0.3
VOLTAGE     = 230
PANEL_W     = 1.303
PANEL_H     = 2.384

LAYOUTS = {
    "Single Vertical":   {"pw": PANEL_W, "ph": PANEL_H, "stack": 1, "gap": 1.190},
    "Single Horizontal": {"pw": PANEL_H, "ph": PANEL_W, "stack": 1, "gap": 0.650},
    "Double Vertical":   {"pw": PANEL_W, "ph": PANEL_H, "stack": 2, "gap": 2.384},
    "Double Horizontal": {"pw": PANEL_H, "ph": PANEL_W, "stack": 2, "gap": 1.303},
}

with open("pvgis_iraq.json", "r") as f:
    PVGIS_CACHE = json.load(f)

# ── Core logic (unchanged from your original) ────────────────────────────────

def compute_layout(roof_w, roof_l, cfg):
    pw, ph, stack, gap = cfg["pw"], cfg["ph"], cfg["stack"], cfg["gap"]
    pitch = stack * ph + gap
    cols  = int(roof_w // pw)
    rows  = int((roof_l + gap) / pitch)

    if 0.05 <= (cols + 1) * pw - roof_w <= 0.15:
        cols += 1
    if 0.05 <= (rows + 1) * pitch - gap - roof_l <= 0.15:
        rows += 1

    rows = max(rows, 0)
    cols = max(cols, 0)
    return rows, cols, rows * cols * stack

def process_monthly_profiles(hourly_data, num_panels):
    monthly_data = defaultdict(lambda: defaultdict(list))
    for entry in hourly_data:
        t     = entry["time"]
        G     = entry["G(i)"]
        month = int(t[4:6])
        hour  = int(t[9:11])
        power = num_panels * PANEL_POWER * (G / 1000) * (1 - LOSSES)
        monthly_data[month][hour].append(power / VOLTAGE)

    return {
        month: [
            round(sum(monthly_data[month][h]) / len(monthly_data[month][h])
                  if monthly_data[month][h] else 0, 2)
            for h in range(24)
        ]
        for month in range(1, 13)
    }

def get_annual_avg(monthly_profiles):
    return [
        round(sum(monthly_profiles[m][h] for m in range(1, 13)) / 12, 2)
        for h in range(24)
    ]

def find_min_panels(hourly_data, day_load, max_panels):
    profiles_1   = process_monthly_profiles(hourly_data, 1)
    annual_avg_1 = get_annual_avg(profiles_1)
    peak_per_panel = max(annual_avg_1)
    min_panels = math.ceil(day_load / peak_per_panel)
    if min_panels > max_panels:
        return None, round(peak_per_panel * max_panels, 2)
    return min_panels, None

def compute_battery_and_inverter(night_load_a, outage_hrs, num_panels):
    battery_kwh = (VOLTAGE * night_load_a * outage_hrs) / 0.80 / 1000
    inverter_kw = num_panels * PANEL_POWER * 1.2 / 1000
    return round(battery_kwh, 2), round(inverter_kw, 2)

def compute_generator_cost(day_load, night_load, cost_per_amp):
    if day_load == night_load:
        monthly = cost_per_amp * day_load
    else:
        monthly = ((cost_per_amp * day_load) + (cost_per_amp * night_load)) / 2
    yearly      = monthly * 12
    eight_years = yearly * 8
    return round(monthly), round(yearly), round(eight_years)

# ── API input model ───────────────────────────────────────────────────────────

class SolarInput(BaseModel):
    city:       str
    roof_w:     float
    roof_l:     float
    day_load:   float
    night_load: float
    outage_hrs: float
    gen_cost:   float

@app.post("/calculate")
def calculate(data: SolarInput):
    results   = {name: compute_layout(data.roof_w, data.roof_l, cfg)
                 for name, cfg in LAYOUTS.items()}
    best_name = max(results, key=lambda n: results[n][2])
    _, _, best_total = results[best_name]

    if best_total == 0:
        return {"error": "Roof too small for any panel."}

    hourly_data = PVGIS_CACHE.get(data.city)
    if not hourly_data:
        return {"error": f"City '{data.city}' not found in data."}

    min_panels, max_achievable = find_min_panels(hourly_data, data.day_load, best_total)
    active_panels = min_panels if min_panels else best_total

    battery_kwh, inverter_kw = compute_battery_and_inverter(
        data.night_load, data.outage_hrs, active_panels)
    monthly_cost, yearly_cost, eight_year_cost = compute_generator_cost(
        data.day_load, data.night_load, data.gen_cost)

    # ── graph data ────────────────────────────────────────────────────────────
    profiles    = process_monthly_profiles(hourly_data, active_panels)
    annual_avg  = get_annual_avg(profiles)
    monthly_profiles_list = [profiles[m] for m in range(1, 13)]

    # layout grid — which panels are active
    cfg           = LAYOUTS[best_name]
    rows, cols, _ = results[best_name]
    layout_info   = {
        "rows":          rows,
        "cols":          cols,
        "stack":         cfg["stack"],
        "active_panels": active_panels,
        "total_panels":  best_total,
        "roof_w":        data.roof_w,
        "roof_l":        data.roof_l,
        "pw":            cfg["pw"],
        "ph":            cfg["ph"],
        "gap":           cfg["gap"],
    }

    base = {
        "best_layout":     best_name,
        "battery_kwh":     battery_kwh,
        "inverter_kw":     inverter_kw,
        "gen_monthly_iqd": monthly_cost,
        "gen_yearly_iqd":  yearly_cost,
        "gen_8yr_iqd":     eight_year_cost,
        "annual_avg":      annual_avg,
        "monthly_profiles": monthly_profiles_list,
        "day_load":        data.day_load,
        "layout_info":     layout_info,
    }

    if min_panels is None:
        return {**base,
            "status":           "roof_too_small",
            "message":          "Roof cannot meet the required load.",
            "panels_fit":       best_total,
            "max_achievable_a": max_achievable,
        }
    else:
        return {**base,
            "status":         "ok",
            "message":        "Roof meets the required load.",
            "panels_needed":  min_panels,
            "panels_fit":     best_total,
            "peak_current_a": round(max(annual_avg), 2),
            "system_kwp":     round(min_panels * PANEL_POWER / 1000, 2),
        }