"""
Land Cover Change by Zone
=========================

ArcGIS Pro script tool that summarises how much of each land cover class is
found inside each zone polygon for several years of land cover rasters, and
how that area changed between years.

Built for the Napa County Garbage_Zone polygons and the NLCD_LandCover
multi-year mosaic dataset in WasteManagement.gdb (Annual NLCD 2010-2024,
added to maps with "NLCD_LandCover (multiyear).lyrx"), but works with any
polygon zones and any mosaic dataset of categorical rasters that share the
same class codes.

How it works
------------
1. The zone features are copied to memory and given an integer ZONE_ID, one
   per distinct value of the chosen zone field (so multipart / repeated zones
   are summed together, and Double or Text zone fields are both supported).
2. The land cover input is a mosaic dataset (or a mosaic layer / .lyrx of
   one) with one raster per year. Each raster's year comes from its StdTime
   date field; the source raster of each item is then used directly. All
   years are used unless some are chosen. Years run oldest to newest.
3. Tabulate Area (Spatial Analyst) measures the area of every class value
   in every zone, snapped to each raster's own cells so no resampling occurs.
4. Class names are read from the raster attribute table (e.g. the
   NLCD_Land_Cover_Class field); codes without a name become "Class <code>".
5. All tables are normalised (long): one row per observation rather than one
   column per year, so they can be filtered, charted or appended by year.

Output table: one row per zone + class + year
    ZONE                zone value, same type as the input zone field
    CLASS_VALUE         raster class code (e.g. 41)
    LAND_COVER_CLASS    class name (e.g. Deciduous Forest)
    YEAR                year of the land cover
    AREA                area of the class in the zone that year
    AREA_CHANGE         AREA minus the previous year's AREA (null first year)
    PCT_INCREASE        AREA_CHANGE as a percent of the previous year's AREA
                        (null for the first year or when that area was 0)
    PCT_OF_ZONE         AREA as a percent of the zone (sums to 100 per year)
    MEASUREMENT_TYPE    "Recorded"

Optional forecast table (Prophet): the output table's fields and rows,
followed by the chosen number of forecast observations per zone + class,
each one recorded interval apart (one year for annual NLCD).
    MEASUREMENT_TYPE    "Recorded" or "Forecast"
    PCT_OF_ZONE         forecast rows use the last recorded zone area; the
                        classes are forecast separately, so forecast rows
                        need not sum to exactly 100
    AREA_LOWER/UPPER    80% forecast interval (null for recorded rows)
    A separate Prophet model with a linear trend and no seasonality is
    fitted to every zone + class series; forecasts are kept at or above 0.
    With only a few recorded years the forecast is essentially a fitted
    trend line, so read it alongside the AREA_LOWER/AREA_UPPER interval.

Optional transition table (first year -> last year): what each class
became, e.g. how much 2021 Grassland/Herbaceous was Shrub/Scrub by 2024.
One row per zone + from class + to class, including unchanged area:
    ZONE                zone value
    FROM_YEAR, TO_YEAR  the first and last years
    FROM_VALUE/CLASS    class in FROM_YEAR
    TO_VALUE/CLASS      class in TO_YEAR
    CHANGED             1 if the class changed, 0 if it stayed the same
    AREA                area that went from FROM_CLASS to TO_CLASS
    PCT_OF_FROM         AREA as a percent of the zone's FROM_YEAR area of
                        FROM_CLASS (each from class sums to 100)
    PCT_OF_ZONE         AREA as a percent of the zone

Script tool parameters (index: label | data type | direction)
    0: Zone Features            | Feature Layer (Polygon)  | Input
    1: Zone Field               | Field (depends on 0)     | Input
    2: Land Cover Mosaic        | Mosaic Layer             | Input
    3: Years                    | Long (multiple, optional)| Input
    4: Area Units               | String (value list)      | Input
    5: Output Table             | Table                    | Output
    6: Output Transition Table  | Table (optional)         | Output
    7: Output Forecast Table    | Table (optional)         | Output
    8: Forecast Observations    | Long (optional, def. 1)  | Input

Requires the Spatial Analyst extension. The forecast table also needs the
'prophet' package (conda-forge) in the active ArcGIS Pro Python environment.

Can also be run from the command line for testing (layer files accepted;
use # to skip an optional parameter, and # for Years to use every year):
    python landcover_change_by_zone.py <zones> <zone_field> <mosaic or .lyrx> "2021;2022;..." Acres <out_table> [<out_transitions>|#] [<out_forecast> [<observations>]]
"""

import glob
import logging
import os
import re
import sys
from collections import Counter, defaultdict
from contextlib import contextmanager

import arcpy

# Field in the raster attribute table holding the class name. The first one
# found is used; codes are labelled "Class <code>" if none exists.
CLASS_NAME_FIELDS = ("NLCD_Land_Cover_Class", "Class_Name", "ClassName", "Class_Names", "Class")

# Square metres per output area unit.
AREA_UNITS = {
    "Acres": 4046.8564224,
    "Hectares": 10000.0,
    "Square Miles": 2589988.110336,
    "Square Kilometers": 1000000.0,
    "Square Feet": 0.09290304,
    "Square Meters": 1.0,
}

# Date field of the mosaic dataset that gives each raster's year (lower case).
TIME_FIELDS = {"stdtime"}

# Input zone field type -> AddField type for the output copy of that field.
FIELD_TYPES = {
    "SmallInteger": "SHORT", "Integer": "LONG", "BigInteger": "BIGINTEGER",
    "Single": "FLOAT", "Double": "DOUBLE", "String": "TEXT", "OID": "LONG",
}

MEM_ZONES = "memory/lcz_zones"
MEM_OUT = "memory/lcz_summary"
MEM_TRANS = "memory/lcz_transitions"
MEM_FCST = "memory/lcz_forecast"

# Prophet forecast interval width, reported as AREA_LOWER / AREA_UPPER.
FORECAST_INTERVAL = 0.8

# Multiplier used to encode a from/to class pair as one raster value. Class
# codes must be below this (NLCD codes are 11-95).
TRANSITION_FACTOR = 100


def resolve_layer(item):
    """Return something arcpy can use for a tool parameter value.

    In Pro the values are already layers or paths. From the command line a
    .lyrx path is turned into its first layer, so the layer files in
    WasteManagementLayers can be passed directly.
    """
    item = item.strip().strip("'\"")
    if item.lower().endswith(".lyrx"):
        return arcpy.mp.LayerFile(item).listLayers()[0]
    return item


def mosaic_path(value):
    """Return the mosaic dataset behind a mosaic layer, .lyrx or path."""
    source = resolve_layer(value) if isinstance(value, str) else value
    desc = arcpy.Describe(source)
    path = getattr(desc, "catalogPath", None) or str(source)
    if arcpy.Describe(path).dataType != "MosaicDataset":
        raise ValueError(f"{value} is not a mosaic dataset or mosaic layer.")
    return path


def time_field(mosaic):
    """Name of the mosaic dataset's date field holding each item's year."""
    for field in arcpy.ListFields(mosaic):
        if field.name.lower() in TIME_FIELDS and field.type == "Date":
            return field.name
    raise ValueError(f"The mosaic dataset has no {' or '.join(sorted(TIME_FIELDS))} date "
                     "field, so the year of each raster isn't known.")


def mosaic_rasters(mosaic):
    """Return {year: raster path} for the items of a mosaic dataset.

    The year comes from each item's time field (StdTime), and the path is
    the source raster the item was added from. Those rasters are used
    directly so their cells are measured as-is, with their class names.
    """
    field = time_field(mosaic)
    years = {oid: when.year for oid, when in arcpy.da.SearchCursor(mosaic, ["OID@", field])
             if when is not None}
    paths_table = "memory/lcz_paths"
    arcpy.management.ExportMosaicDatasetPaths(mosaic, paths_table, "", "ALL", "RASTER")
    by_year = defaultdict(list)
    with arcpy.da.SearchCursor(paths_table, ["SourceOID", "Path"]) as cursor:
        for oid, path in cursor:
            if oid in years:
                by_year[years[oid]].append(path)
    arcpy.management.Delete(paths_table)

    stacked = {year: paths for year, paths in by_year.items() if len(paths) > 1}
    if stacked:
        detail = "; ".join(f"{y}: {len(p)} rasters" for y, p in sorted(stacked.items()))
        raise ValueError("Each year must be a single raster in the mosaic dataset; found more "
                         f"than one for {detail}.")
    if not by_year:
        raise ValueError("No rasters with a year were found in the mosaic dataset.")
    return {year: paths[0] for year, paths in by_year.items()}


def select_years(available, wanted):
    """Return [(raster, year), ...] for the wanted years (all if none),
    oldest first."""
    wanted = sorted(set(wanted)) if wanted else sorted(available)
    missing = [y for y in wanted if y not in available]
    if missing:
        raise ValueError(f"No raster for {', '.join(map(str, missing))} in the mosaic dataset; "
                         f"it has {', '.join(map(str, sorted(available)))}.")
    return [(available[y], y) for y in wanted]


def parse_years(text):
    """'2021;2022' (or with commas/spaces) -> [2021, 2022]."""
    return [int(float(part)) for part in re.split(r"[;,\s]+", text or "")
            if part.strip("'\"#")]


def class_names(raster):
    """Map raster class codes to names from the raster attribute table."""
    try:
        fields = {f.name.lower(): f.name for f in arcpy.ListFields(raster)}
    except Exception:
        return {}
    name_field = next((fields[n.lower()] for n in CLASS_NAME_FIELDS if n.lower() in fields), None)
    if "value" not in fields or name_field is None:
        return {}
    with arcpy.da.SearchCursor(raster, [fields["value"], name_field]) as cursor:
        return {int(value): str(name).strip() for value, name in cursor if name}


def analysis_metres_per_unit(rasters, zones):
    """Pick a projected coordinate system for the analysis.

    Tabulate Area reports area in square units of the analysis coordinate
    system, so it must be projected. The first raster's system is preferred
    so its cells are not resampled; otherwise the zones' system is used.
    """
    for source in (rasters[0], zones):
        try:
            sr = arcpy.Describe(source).spatialReference
        except (AttributeError, RuntimeError):
            # Describe on a bare image service URL has no spatialReference,
            # but opening it as a Raster does.
            sr = arcpy.Raster(raster_source(source)).spatialReference
        if sr and sr.type == "Projected":
            arcpy.env.outputCoordinateSystem = sr
            return sr.metersPerUnit, sr.name
    raise ValueError("Neither the rasters nor the zones use a projected coordinate system, "
                     "so areas can't be measured. Set the Output Coordinate System environment "
                     "to a projected system and run again.")


def prepare_zones(zone_features, zone_field):
    """Copy zones to memory with an integer ZONE_ID per distinct zone value.

    Tabulate Area only accepts Short, Long or Text zone fields, and the
    Garbage_Zone 'zone' field is a Double, so every zone value is mapped to
    an integer id here and mapped back when the output is written.
    """
    desc = arcpy.Describe(zone_features)
    if desc.shapeType != "Polygon":
        raise ValueError(f"Zone features must be polygons (got {desc.shapeType}).")

    field = next((f for f in arcpy.ListFields(zone_features) if f.name.lower() == zone_field.lower()), None)
    if field is None:
        raise ValueError(f"Zone field '{zone_field}' was not found in the zone features.")

    arcpy.management.CopyFeatures(zone_features, MEM_ZONES)
    arcpy.management.AddField(MEM_ZONES, "ZONE_ID", "LONG")

    ids = {}
    with arcpy.da.UpdateCursor(MEM_ZONES, [field.name, "ZONE_ID"]) as cursor:
        for value, _ in cursor:
            if value is None:
                cursor.deleteRow()  # a zone with no value can't be reported
                continue
            ids.setdefault(value, len(ids) + 1)
            cursor.updateRow([value, ids[value]])
    if not ids:
        raise ValueError("The zone features have no zones with a value in the zone field.")

    zone_values = {zone_id: value for value, zone_id in ids.items()}
    return field, zone_values


def raster_source(raster):
    """Return a raster's name or path; environments and map algebra need
    this rather than a layer object (as loaded from a .lyrx)."""
    return raster.dataSource if hasattr(raster, "dataSource") else raster


def tabulate(raster, label, grid=None):
    """Return {(zone_id, class_value): area in analysis units} for one raster.

    'grid' is the raster whose cells to snap to; it defaults to 'raster'
    itself and is only different for the computed transition raster.
    """
    out_table = f"memory/lcz_ta_{label}"
    # Snapping to the raster and using its cell size means the zones are
    # rasterised onto the land cover grid, so every land cover cell is
    # counted as-is rather than resampled.
    source = raster_source(grid if grid is not None else raster)
    arcpy.env.snapRaster = source
    arcpy.env.cellSize = source
    arcpy.sa.TabulateArea(MEM_ZONES, "ZONE_ID", raster, "Value", out_table,
                          classes_as_rows="CLASSES_AS_ROWS")

    fields = {f.name.upper(): f.name for f in arcpy.ListFields(out_table)}
    zone_f = fields.get("ZONE_ID")
    class_f = fields.get("VALUE")
    area_f = fields.get("AREA")
    if not (zone_f and class_f and area_f):
        raise RuntimeError(f"Unexpected Tabulate Area output fields: {sorted(fields.values())}")

    areas = {}
    with arcpy.da.SearchCursor(out_table, [zone_f, class_f, area_f]) as cursor:
        for zone_id, class_value, area in cursor:
            areas[(int(zone_id), int(class_value))] = area or 0.0
    arcpy.management.Delete(out_table)
    return areas


def create_table(mem_table, zone_field, new_fields):
    """Create an in-memory output table: ZONE (a copy of the input zone
    field's type) followed by 'new_fields' [(name, type, alias, length)].
    Returns the field names in insert order."""
    arcpy.management.CreateTable("memory", os.path.basename(mem_table))
    arcpy.management.AddField(mem_table, "ZONE", FIELD_TYPES.get(zone_field.type, "TEXT"),
                              field_length=zone_field.length if zone_field.type == "String" else None,
                              field_alias="Zone")
    for name, ftype, alias, length in new_fields:
        arcpy.management.AddField(mem_table, name, ftype, field_length=length, field_alias=alias)
    return ["ZONE"] + [f[0] for f in new_fields]


def series_fields(units):
    """Fields shared by the output and forecast tables, after ZONE."""
    unit_tag = units.lower()
    return [
        ("CLASS_VALUE", "LONG", "Class Value", None),
        ("LAND_COVER_CLASS", "TEXT", "Land Cover Class", 100),
        ("YEAR", "LONG", "Year", None),
        ("AREA", "DOUBLE", f"Area ({unit_tag})", None),
        ("AREA_CHANGE", "DOUBLE", f"Change in Area from Previous Year ({unit_tag})", None),
        ("PCT_INCREASE", "DOUBLE", "Percent Increase in Area from Previous Year", None),
        ("PCT_OF_ZONE", "DOUBLE", "Percent of Zone", None),
        ("MEASUREMENT_TYPE", "TEXT", "Measurement Type", 10),
    ]


def series_rows(zone, class_value, name, points):
    """Yield one row per point of a zone + class series, oldest first.

    'points' is [(year, area, measurement_type, zone_area, *extra), ...];
    the change fields compare each point with the one before it.
    """
    previous = None
    for year, area, kind, zone_area, *extra in points:
        change = area - previous if previous is not None else None
        pct = change / previous * 100 if previous else None
        share = area / zone_area * 100 if zone_area else None
        yield [zone, class_value, name, year, area, change, pct, share, kind, *extra]
        previous = area


def zone_areas(areas):
    """{(zone_id, label): total area of all classes}, the percent-of-zone
    denominator, so a zone's PCT_OF_ZONE adds up to 100 within a year."""
    totals = defaultdict(float)
    for (zone_id, _, label), area in areas.items():
        totals[(zone_id, label)] += area
    return totals


def series_keys(areas, zone_values):
    """Every (zone_id, class_value) in 'areas', sorted by zone then class."""
    return sorted({(z, c) for z, c, _ in areas}, key=lambda k: (zone_values[k[0]], k[1]))


def build_output(out_table, zone_field, zone_values, labels, names, areas, units):
    """Write the summary table, one row per zone, class and year.

    A class missing from a zone in some year counts as 0 there, so every
    series has a row for every year. Returns rows for report().
    """
    fields = create_table(MEM_OUT, zone_field, series_fields(units))
    totals = zone_areas(areas)
    rows = []
    with arcpy.da.InsertCursor(MEM_OUT, fields) as cursor:
        for zone_id, class_value in series_keys(areas, zone_values):
            zone = zone_values[zone_id]
            name = names.get(class_value, f"Class {class_value}")
            yearly = [areas.get((zone_id, class_value, label), 0.0) for label in labels]
            points = [(int(label), area, "Recorded", totals[(zone_id, label)])
                      for label, area in zip(labels, yearly)]
            for row in series_rows(zone, class_value, name, points):
                cursor.insertRow(row)
            net = yearly[-1] - yearly[0]
            rows.append((zone, name, net, net / yearly[0] * 100 if yearly[0] else None))

    arcpy.conversion.ExportTable(MEM_OUT, out_table)
    return rows


def report(rows, units, first, last, top=3):
    """Print each zone's biggest gains and losses to the tool messages."""
    by_zone = defaultdict(list)
    for zone, name, net, pct in rows:
        by_zone[zone].append((name, net, pct))
    for zone, items in by_zone.items():
        arcpy.AddMessage(f"Zone {zone:g}" if isinstance(zone, float) else f"Zone {zone}")
        gains = sorted((i for i in items if i[1] > 0), key=lambda i: -i[1])[:top]
        losses = sorted((i for i in items if i[1] < 0), key=lambda i: i[1])[:top]
        for heading, group in (("gains", gains), ("losses", losses)):
            if not group:
                arcpy.AddMessage(f"  Largest {heading} {first}-{last}: none")
                continue
            arcpy.AddMessage(f"  Largest {heading} {first}-{last}:")
            for name, net, pct in group:
                pct_text = f" ({pct:+.1f}%)" if pct is not None else " (new)"
                arcpy.AddMessage(f"    {name}: {net:+,.1f} {units}{pct_text}")


def tabulate_transitions(first_raster, last_raster, label):
    """Return {(zone_id, from_value, to_value): area} between two rasters.

    Both years are encoded into one raster as from * TRANSITION_FACTOR + to
    (e.g. Grassland 71 -> Shrub 52 becomes 7152), so a single Tabulate Area
    gives the area of every from/to pair in every zone. A cell that is
    NoData in either year is NoData in the result and is not counted.
    """
    first = arcpy.sa.Raster(raster_source(first_raster))
    last = arcpy.sa.Raster(raster_source(last_raster))
    # Extent limited to the zones so only the cells needed are fetched from
    # the image services; Int() keeps the result an integer raster.
    arcpy.env.extent = arcpy.Describe(MEM_ZONES).extent
    try:
        encoded = arcpy.sa.Int(first * TRANSITION_FACTOR + last)
        pairs = tabulate(encoded, label, grid=first_raster)
    finally:
        arcpy.env.extent = None
    transitions = {}
    for (zone_id, code), area in pairs.items():
        from_value, to_value = divmod(code, TRANSITION_FACTOR)
        transitions[(zone_id, from_value, to_value)] = area
    return transitions


def build_transitions(out_table, zone_field, zone_values, names, transitions, units, first, last):
    """Write the from/to table, one row per zone, from class and to class."""
    fields = create_table(MEM_TRANS, zone_field, [
        ("FROM_YEAR", "LONG", "From Year", None),
        ("TO_YEAR", "LONG", "To Year", None),
        ("FROM_VALUE", "LONG", "From Class Value", None),
        ("FROM_CLASS", "TEXT", "From Land Cover Class", 100),
        ("TO_VALUE", "LONG", "To Class Value", None),
        ("TO_CLASS", "TEXT", "To Land Cover Class", 100),
        ("CHANGED", "SHORT", "Changed (1 = yes)", None),
        ("AREA", "DOUBLE", f"Area ({units.lower()})", None),
        ("PCT_OF_FROM", "DOUBLE", "Percent of From Class Area", None),
        ("PCT_OF_ZONE", "DOUBLE", "Percent of Zone", None),
    ])

    # Each from-class total is its first-year area in cells that also have
    # a value in the last year, so a class's PCT_OF_FROM rows sum to 100.
    from_totals = defaultdict(float)
    zone_totals = defaultdict(float)
    for (zone_id, from_value, _), area in transitions.items():
        from_totals[(zone_id, from_value)] += area
        zone_totals[zone_id] += area

    def label_for(code):
        return names.get(code, f"Class {code}")

    keys = sorted(transitions, key=lambda k: (zone_values[k[0]], k[1], k[2]))
    changed_rows = []
    with arcpy.da.InsertCursor(MEM_TRANS, fields) as cursor:
        for zone_id, from_value, to_value in keys:
            area = transitions[(zone_id, from_value, to_value)]
            pct_from = area / from_totals[(zone_id, from_value)] * 100 if from_totals[(zone_id, from_value)] else None
            pct_zone = area / zone_totals[zone_id] * 100 if zone_totals[zone_id] else None
            changed = int(from_value != to_value)
            cursor.insertRow([zone_values[zone_id], int(first), int(last), from_value,
                              label_for(from_value), to_value, label_for(to_value), changed,
                              area, pct_from, pct_zone])
            if changed:
                changed_rows.append((zone_values[zone_id], label_for(from_value),
                                     label_for(to_value), area, pct_from))

    arcpy.conversion.ExportTable(MEM_TRANS, out_table)
    return changed_rows


def report_transitions(changed_rows, units, first, last, top=5):
    """Print each zone's largest class-to-class conversions to the messages."""
    by_zone = defaultdict(list)
    for zone, from_name, to_name, area, pct in changed_rows:
        by_zone[zone].append((from_name, to_name, area, pct))
    arcpy.AddMessage(f"Largest land cover conversions {first}-{last}:")
    for zone, items in by_zone.items():
        arcpy.AddMessage(f"Zone {zone:g}" if isinstance(zone, float) else f"Zone {zone}")
        for from_name, to_name, area, pct in sorted(items, key=lambda i: -i[2])[:top]:
            pct_text = f" ({pct:.1f}% of {from_name})" if pct is not None else ""
            arcpy.AddMessage(f"    {from_name} -> {to_name}: {area:,.1f} {units}{pct_text}")


def load_prophet():
    """Import and return the Prophet class, with a clear error if missing.

    Called before any tabulating so a missing package fails straight away
    rather than after the (slow) image service requests.
    """
    # prophet logs an error at import when plotly is absent (only its
    # interactive plots need it) and cmdstanpy logs every model fit; keep
    # both out of the tool messages.
    logging.getLogger("prophet.plot").disabled = True
    try:
        from prophet import Prophet
    except ImportError:
        raise RuntimeError(
            "The forecast table needs the 'prophet' Python package, which isn't installed in "
            "the active ArcGIS Pro environment. In ArcGIS Pro open Settings > Package Manager, "
            "clone the default environment, make the clone active, restart Pro, then install "
            "prophet into it (from the clone's Python Command Prompt: "
            "conda install -c conda-forge prophet).")
    # cmdstanpy resets its own logger to INFO on first use, so a level set
    # here wouldn't stick. Fit failures still raise with the Stan command.
    logging.getLogger("cmdstanpy").disabled = True
    logging.getLogger("prophet").setLevel(logging.WARNING)
    return Prophet


@contextmanager
def stan_dlls_first():
    """Put Stan's own Intel TBB DLL folder first on PATH while forecasting.

    Prophet fits each model by running a compiled Stan program that loads
    tbb.dll. ArcGIS Pro ships a different tbb.dll in Pro\\bin, which is on
    PATH ahead of Python's folders, so without this the Stan program loads
    Pro's copy and fails with error 3221225785 (0xC0000139, entry point not
    found). PATH is put back afterwards.
    """
    if os.name != "nt":
        yield
        return
    import prophet

    candidates = glob.glob(os.path.join(os.path.dirname(prophet.__file__), "stan_model",
                                        "cmdstan-*", "stan", "lib", "stan_math", "lib", "tbb"))
    try:
        import cmdstanpy
        candidates.append(os.path.join(cmdstanpy.cmdstan_path(), "stan", "lib", "stan_math",
                                       "lib", "tbb"))
    except Exception:
        pass  # no CmdStan install outside prophet's own copy
    # A conda-forge install links Stan against the environment's own TBB.
    candidates.append(os.path.join(sys.prefix, "Library", "bin"))
    tbb_dir = next((d for d in candidates if os.path.isfile(os.path.join(d, "tbb.dll"))), None)

    old_path = os.environ.get("PATH", "")
    if tbb_dir:
        os.environ["PATH"] = tbb_dir + os.pathsep + old_path
    try:
        yield
    finally:
        os.environ["PATH"] = old_path


def forecast_step(years):
    """Years between forecast observations: the most common gap between the
    recorded years (1 for annual NLCD), ties going to the smaller gap."""
    gaps = Counter(b - a for a, b in zip(years, years[1:]))
    return min(gaps, key=lambda gap: (-gaps[gap], gap))


def forecast_series(prophet_cls, years, values, future_years):
    """Fit Prophet to one zone + class series.

    Returns [(yhat, lower, upper), ...] for each of 'future_years', with
    every value kept at or above 0 since an area can't be negative.
    """
    if not any(values):
        # A class never present in the zone stays absent; fitting a model to
        # all zeros would only add time.
        return [(0.0, 0.0, 0.0) for _ in future_years]

    import numpy as np
    import pandas as pd

    def dates(year_list):
        return pd.to_datetime([f"{year}-01-01" for year in year_list])

    model = prophet_cls(growth="linear", yearly_seasonality=False, weekly_seasonality=False,
                        daily_seasonality=False, interval_width=FORECAST_INTERVAL)
    model.fit(pd.DataFrame({"ds": dates(years), "y": values}))
    # The interval is simulated; a fixed seed makes reruns give the same table.
    np.random.seed(0)
    predicted = model.predict(pd.DataFrame({"ds": dates(future_years)}))
    return [(max(row.yhat, 0.0), max(row.yhat_lower, 0.0), max(row.yhat_upper, 0.0))
            for row in predicted.itertuples()]


def build_forecast(out_table, zone_field, zone_values, years, names, areas, units,
                   observations, prophet_cls):
    """Write the recorded + forecast table; return report rows.

    Same fields and recorded rows as the output table, then the forecast
    rows, plus the forecast interval. 'areas' is keyed
    (zone_id, class_value, str(year)) as in the output table.
    """
    step = forecast_step(years)
    future_years = [years[-1] + step * i for i in range(1, observations + 1)]
    unit_tag = units.lower()
    arcpy.AddMessage(f"Forecasting {observations} observation(s) with Prophet: "
                     f"{', '.join(map(str, future_years))}...")

    fields = create_table(MEM_FCST, zone_field, series_fields(units) + [
        ("AREA_LOWER", "DOUBLE", f"Forecast Lower {FORECAST_INTERVAL:.0%} ({unit_tag})", None),
        ("AREA_UPPER", "DOUBLE", f"Forecast Upper {FORECAST_INTERVAL:.0%} ({unit_tag})", None),
    ])
    totals = zone_areas(areas)
    keys = series_keys(areas, zone_values)
    report_rows = []
    with stan_dlls_first(), arcpy.da.InsertCursor(MEM_FCST, fields) as cursor:
        for n, (zone_id, class_value) in enumerate(keys, 1):
            if n % 25 == 0:
                arcpy.AddMessage(f"  {n} of {len(keys)} zone/class series forecast...")
            zone = zone_values[zone_id]
            name = names.get(class_value, f"Class {class_value}")
            recorded = [areas.get((zone_id, class_value, str(y)), 0.0) for y in years]
            forecast = forecast_series(prophet_cls, years, recorded, future_years)

            # A zone's area doesn't change, so forecast rows are shown as a
            # share of its most recent recorded area.
            last_total = totals[(zone_id, str(years[-1]))]
            points = ([(y, a, "Recorded", totals[(zone_id, str(y))], None, None)
                       for y, a in zip(years, recorded)]
                      + [(y, a, "Forecast", last_total, lo, hi)
                         for y, (a, lo, hi) in zip(future_years, forecast)])
            for row in series_rows(zone, class_value, name, points):
                cursor.insertRow(row)

            change = forecast[-1][0] - recorded[-1]
            report_rows.append((zone, name, change,
                                change / recorded[-1] * 100 if recorded[-1] else None))

    arcpy.conversion.ExportTable(MEM_FCST, out_table)
    return report_rows, future_years[-1]


def landcover_change_by_zone(zone_features, zone_field_name, land_cover, years, units, out_table,
                             out_transitions=None, out_forecast=None, observations=1):
    """Run the analysis and return the output table path.

    'land_cover' is a mosaic dataset, mosaic layer or .lyrx of one, with
    one raster per year; 'years' picks which (empty or None = all).
    'observations' is how many periods past the last year to forecast.
    """
    if units not in AREA_UNITS:
        raise ValueError(f"Area units must be one of: {', '.join(AREA_UNITS)}.")
    mosaic = mosaic_path(land_cover)
    raster_years = select_years(mosaic_rasters(mosaic), years)
    if len(raster_years) < 2:
        raise ValueError("Choose at least two years so there is something to compare.")
    prophet_cls = None
    if out_forecast:
        if observations < 1:
            raise ValueError("Forecast Observations must be 1 or more.")
        prophet_cls = load_prophet()
    if arcpy.CheckExtension("Spatial") != "Available":
        raise RuntimeError("This tool needs the Spatial Analyst extension, which isn't available.")
    arcpy.CheckOutExtension("Spatial")

    # Oldest -> newest, so every change runs forward in time.
    labelled = [(year, str(year), raster) for raster, year in raster_years]
    labels = [label for _, label, _ in labelled]
    arcpy.AddMessage(f"Land cover from {mosaic}:")
    for year, _, raster in labelled:
        arcpy.AddMessage(f"  {year}: {os.path.basename(raster)}")

    metres_per_unit, sr_name = analysis_metres_per_unit([r for _, _, r in labelled], zone_features)
    to_units = metres_per_unit ** 2 / AREA_UNITS[units]
    arcpy.AddMessage(f"Measuring area in {sr_name}, reporting in {units}.")

    zone_field, zone_values = prepare_zones(zone_features, zone_field_name)
    arcpy.AddMessage(f"{len(zone_values)} zone(s) found in '{zone_field.name}'.")

    areas = {}
    names = {}
    for _, label, raster in labelled:
        arcpy.AddMessage(f"Tabulating land cover for {label}...")
        for (zone_id, class_value), area in tabulate(raster, label).items():
            areas[(zone_id, class_value, label)] = area * to_units
        # Earlier years win if class names ever differ between rasters.
        for code, name in class_names(raster).items():
            names.setdefault(code, name)

    rows = build_output(out_table, zone_field, zone_values, labels, names, areas, units)
    report(rows, units, labels[0], labels[-1])
    arcpy.AddMessage(f"Output written to {out_table}")

    if out_transitions:
        first, last = labels[0], labels[-1]
        if max(c for _, c, _ in areas) >= TRANSITION_FACTOR:
            raise ValueError(f"Class codes must be below {TRANSITION_FACTOR} to build the "
                             "transition table.")
        arcpy.AddMessage(f"Tabulating land cover transitions {first}-{last}...")
        transitions = {key: area * to_units for key, area in
                       tabulate_transitions(labelled[0][2], labelled[-1][2], "transitions").items()}
        changed = build_transitions(out_transitions, zone_field, zone_values, names,
                                    transitions, units, first, last)
        report_transitions(changed, units, first, last)
        arcpy.AddMessage(f"Transition table written to {out_transitions}")

    if out_forecast:
        forecast_rows, final_year = build_forecast(
            out_forecast, zone_field, zone_values, [year for year, _, _ in labelled], names,
            areas, units, observations, prophet_cls)
        arcpy.AddMessage(f"Forecast change {labels[-1]}-{final_year} (Prophet):")
        report(forecast_rows, units, labels[-1], final_year)
        arcpy.AddMessage(f"Forecast table written to {out_forecast}")
    return out_table


def main():
    arcpy.env.overwriteOutput = True

    zone_features = resolve_layer(arcpy.GetParameterAsText(0))
    zone_field = arcpy.GetParameterAsText(1)
    land_cover = arcpy.GetParameterAsText(2)
    count = arcpy.GetArgumentCount()

    def optional_text(index):
        text = arcpy.GetParameterAsText(index) if count > index else ""
        return "" if text == "#" else text

    years_text = optional_text(3)
    units = arcpy.GetParameterAsText(4) or "Acres"
    out_table = arcpy.GetParameterAsText(5)
    out_transitions = optional_text(6)
    out_forecast = optional_text(7)
    observations_text = optional_text(8)

    try:
        observations = int(float(observations_text)) if observations_text else 1
        landcover_change_by_zone(zone_features, zone_field, land_cover, parse_years(years_text),
                                 units, out_table, out_transitions or None, out_forecast or None,
                                 observations)
    except arcpy.ExecuteError:
        # Geoprocessing failures (service timeouts, locks, etc.) carry their
        # own messages, so pass them straight through to the tool dialog.
        arcpy.AddError(arcpy.GetMessages(2))
        sys.exit(1)
    except Exception as e:
        arcpy.AddError(str(e))
        sys.exit(1)
    finally:
        for item in (MEM_ZONES, MEM_OUT, MEM_TRANS, MEM_FCST, "memory/lcz_paths"):
            if arcpy.Exists(item):
                arcpy.management.Delete(item)


if __name__ == "__main__":
    main()
