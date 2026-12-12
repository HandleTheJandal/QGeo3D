# -*- coding: utf-8 -*-
"""Length units of a project in feet (US projects: State Plane ft, US survey ft) or metres.

QGeo 3D works in the project's own units: coordinates, RLs, lengths, areas and volumes of what is drawn are in the
CRS's unit. Tonnes are always metric: volume in m³ × SG (t/m³), so a volume in ft³ is converted first.
"""


def m_per_unit(crs=None):
    """Metres in one unit of the CRS (0.3048 for international feet, 0.3048006 for US survey feet, 1 for metres);
    1 for degrees or anything unknown. crs: a QgsCoordinateReferenceSystem (default: the project's)."""
    try:
        from qgis.core import Qgis, QgsProject, QgsUnitTypes
        c = crs if crs is not None else QgsProject.instance().crs()
        if not c.isValid():
            return 1.0
        u = c.mapUnits()
        try:
            metres = Qgis.DistanceUnit.Meters
            degrees = Qgis.DistanceUnit.Degrees
        except AttributeError:                       # older QGIS 3
            metres, degrees = QgsUnitTypes.DistanceMeters, QgsUnitTypes.DistanceDegrees
        if u == degrees:
            return 1.0
        f = float(QgsUnitTypes.fromUnitToUnitFactor(u, metres))
        return f if f > 0 else 1.0
    except Exception:
        return 1.0


def unit(crs=None):
    """'ft' or 'm' for labels."""
    return "ft" if m_per_unit(crs) < 0.5 else "m"


def to_m3(volume, f=None):
    """A volume in the project's units, in m³."""
    f = m_per_unit() if f is None else f
    return float(volume) * f ** 3


def to_m2(area, f=None):
    f = m_per_unit() if f is None else f
    return float(area) * f ** 2


def vol_text(volume, f=None, dec=1):
    """'1,234.5 m³', or in a feet project '43,595.7 ft³ (1,234.5 m³)'."""
    f = m_per_unit() if f is None else f
    if abs(f - 1.0) < 1e-9:
        return f"{volume:,.{dec}f} m³"
    return f"{volume:,.{dec}f} ft³ ({to_m3(volume, f):,.{dec}f} m³)"


def area_text(area, f=None, dec=1):
    f = m_per_unit() if f is None else f
    if abs(f - 1.0) < 1e-9:
        return f"{area:,.{dec}f} m²"
    return f"{area:,.{dec}f} ft² ({to_m2(area, f):,.{dec}f} m²)"


def tonnes(volume, sg, f=None):
    """Metric tonnes of a volume in the project's units at SG (t/m³)."""
    return to_m3(volume, f) * float(sg)


def set_suffixes(pairs):
    """[(spin box, template with {u})] -> suffixes in the project's unit (' m' / ' ft', ' mRL' / ' ftRL')."""
    u = unit()
    for w, tpl in pairs:
        try:
            w.setSuffix(tpl.format(u=u))
        except RuntimeError:                       # (widget gone)
            pass


# ------------------------------------------------------------------ tonnage (metric tonnes or US short tons)
SHORT_TON_T = 0.90718474                  # metric tonnes in one short ton (2,000 lb)
FT3_M3 = 0.3048 ** 3                       # m³ in one cubic foot
TONNAGE_KEY = ("QGeo3D", "tonnage")
MODES = (("t", "SG → tonnes (t)"), ("st", "SG → short tons (st)"), ("tf", "Tonnage factor → short tons (st)"))


def tonnage(prj=None):
    """The project's tonnage setting {mode: 't' | 'st' | 'tf', sg, tf}. Default: short tons in a feet project,
    metric tonnes otherwise; SG 2.7; tonnage factor 11.9 ft³/ton (SG 2.7)."""
    import json
    s = {"mode": "st" if unit() == "ft" else "t", "sg": 2.7, "tf": round(sg_to_tf(2.7), 1)}
    try:
        from qgis.core import QgsProject
        raw, _ok = (prj or QgsProject.instance()).readEntry(*TONNAGE_KEY, "")
        if raw:
            d = json.loads(raw)
            s.update({k: d[k] for k in ("mode", "sg", "tf") if k in d})
    except Exception:
        pass
    if s["mode"] not in ("t", "st", "tf"):
        s["mode"] = "t"
    return s


def save_tonnage(mode, sg=None, tf=None):
    import json
    from qgis.core import QgsProject
    s = tonnage()
    s["mode"] = mode
    if sg is not None:
        s["sg"] = float(sg)
    if tf is not None:
        s["tf"] = float(tf)
    QgsProject.instance().writeEntry(*TONNAGE_KEY, json.dumps(s))
    return s


def sg_to_tf(sg):
    """Tonnage factor (ft³ per short ton) of a specific gravity."""
    return SHORT_TON_T / (float(sg) * FT3_M3)


def tf_to_sg(tf):
    return SHORT_TON_T / (float(tf) * FT3_M3)


def metric_sg(s=None):
    """The SG behind the setting (a tonnage factor turned into its SG): for metric tonnes kept in records."""
    s = s or tonnage()
    return tf_to_sg(s["tf"]) if s["mode"] == "tf" else float(s["sg"])


def mass(volume, s=None, f=None):
    """(amount, 't' or 'st') of a volume in the project's units, by the tonnage setting."""
    s = s or tonnage()
    m3 = to_m3(volume, f)
    if s["mode"] == "tf":
        return m3 / FT3_M3 / float(s["tf"]), "st"
    if s["mode"] == "st":
        return m3 * float(s["sg"]) / SHORT_TON_T, "st"
    return m3 * float(s["sg"]), "t"


def tonnes_shown(t, s=None):
    """Metric tonnes (a block model's) as the setting shows them: (amount, 't' or 'st')."""
    s = s or tonnage()
    return (float(t) / SHORT_TON_T, "st") if s["mode"] in ("st", "tf") else (float(t), "t")


def fmt_mass(v, u):
    """850 t / 12.3 kt / 2.57 Mt, or in short tons 850 st / 12.3 kst / 2.84 Mst."""
    v = float(v)
    if abs(v) >= 1e6:
        return f"{v / 1e6:,.2f} M{u}"
    if abs(v) >= 1e3:
        return f"{v / 1e3:,.1f} k{u}"
    return f"{v:,.0f} {u}"


def factor_text(s=None):
    s = s or tonnage()
    return f"÷ TF {round(float(s['tf']), 2):g} ft³/ton" if s["mode"] == "tf" else f"× SG {round(float(s['sg']), 3):g}"


def mass_text(volume, s=None, f=None):
    """'× SG 2.7 = 2.57 Mt' / '× SG 2.7 = 2.84 Mst' / '÷ TF 11.9 ft³/ton = 2.83 Mst'."""
    s = s or tonnage()
    v, u = mass(volume, s, f)
    return f"{factor_text(s)} = {fmt_mass(v, u)}"


def mass_word(s=None):
    """Column / label word: 'Tonnes' or (US) 'Tons'."""
    s = s or tonnage()
    return "Tons" if s["mode"] in ("st", "tf") else "Tonnes"
