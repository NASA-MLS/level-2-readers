"""Read NASA MLS Level-2 swath data from HDF5-EOS (.he5) files.

Returns an xarray.Dataset with labeled coordinates and all available
data/geolocation fields as data variables.

Dependencies:
    h5py >= 3.0
    numpy >= 1.21
    xarray >= 0.20

Typical usage::

    import readl2gp
    ds = readl2gp.read_l2gp("MLS-Aura_L2GP-O3_v06-00-c01_2005d243.he5", swath="O3")
    print(ds["L2gpValue"])

Authors:
    Ported from IDL readl2gp.pro (Nathaniel Livesey / Robert Fuller, JPL)
    and MATLAB readL2GP.m (Michael J. Schwartz, JPL).
"""

from __future__ import annotations

import re
import warnings
from pathlib import Path
from typing import Any

import h5py
import numpy as np
import xarray as xr

# ── HDF5-EOS path constants ──────────────────────────────────────────────────

_SWATHS_ROOT = "HDFEOS/SWATHS"
_GEO_GROUP = "Geolocation Fields"
_DATA_GROUP = "Data Fields"

# Ordered list of recognised vertical coordinate field names.
# The first one found in the file is used.
_VERTICAL_COORD_NAMES: tuple[str, ...] = (
    "Pressure",
    "Theta",
    "Frequency",
    "DYNTpVals",
)

# dim name used in xarray for each vertical coordinate field
_VERT_DIM_MAP: dict[str, str] = {
    "Pressure": "pressure",
    "Theta": "theta",
    "Frequency": "frequency",
    "DYNTpVals": "dyntpv",
}

# Legacy production artefact: if every Status value equals this sentinel,
# reset the entire array to zero.
_LEGACY_STATUS_SENTINEL = 71

_WMOTPP_PREFIX = "WMOTPPressure"
_WMOTPP_STDPROD = "WMOTPPressure-StdProd"

# Regex to extract version, cycle, and date from standard MLS filenames.
# Example: MLS-Aura_L2GP-O3_v06-00-c01_2005d243.he5
_FILENAME_RE = re.compile(
    r"[^_]+_[^_]+_(?P<ver>v\d+-\d+)-(?P<cycle>c\d+)_(?P<date>\d{4}d\d{3})\.he5$",
    re.IGNORECASE,
)


# ── Private helpers ──────────────────────────────────────────────────────────


def _parse_filename_meta(name: str) -> dict[str, str]:
    """Extract version, cycle, and date from an MLS L2GP filename.

    Returns a dict with keys ``version``, ``cycle``, ``date``.
    Any token that cannot be parsed yields an empty string.
    """
    m = _FILENAME_RE.search(name)
    if m:
        return {"version": m["ver"], "cycle": m["cycle"], "date": m["date"]}
    return {"version": "", "cycle": "", "date": ""}


def _select_file(directory: Path, swath: str | None) -> Path:
    """Return the best-matching .he5 file in *directory*.

    Mirrors the auto-select heuristic in MATLAB readL2GP.m (lines 88–130):

    1. Prefer files whose name contains the swath name.
       (WMOTPPressure* variants search for "Temperature" instead.)
    2. Fall back to files containing "DGG", then "DMP".
    3. Among multiple matches take the last alphabetically (highest cycle).

    Note: the MATLAB code skips files where filename[-9] == 't' unless the
    directory path itself ends in 't'. That heuristic is omitted here as it
    is undocumented and JPL-internal.
    """
    candidates = sorted(p for p in directory.iterdir() if p.suffix.lower() == ".he5")
    if not candidates:
        raise FileNotFoundError(f"No .he5 files found in {directory!r}")
    if len(candidates) == 1:
        return candidates[0]

    # Normalise swath name for file-search purposes
    if swath and swath.startswith(_WMOTPP_PREFIX) and swath != _WMOTPP_STDPROD:
        search_key = "Temperature"
    else:
        search_key = swath

    def _filter(keyword: str) -> list[Path]:
        return [p for p in candidates if keyword and keyword in p.name]

    for keyword in (search_key, "DGG", "DMP"):
        matches = _filter(keyword)
        if matches:
            return matches[-1]

    raise FileNotFoundError(
        f"No .he5 file matching swath {swath!r} (or DGG/DMP) found in {directory!r}"
    )


def _read_attrs(dataset: h5py.Dataset) -> dict[str, Any]:
    """Read HDF5 dataset attributes into a plain Python dict."""
    attrs: dict[str, Any] = {}
    for key, val in dataset.attrs.items():
        if isinstance(val, bytes):
            val = val.decode("utf-8", errors="replace")
        elif isinstance(val, np.ndarray):
            if val.dtype.kind == "S":
                # Fixed-length byte strings → str
                val = np.char.decode(val, "utf-8")
            elif val.dtype.kind == "O":
                # Variable-length strings or ragged arrays — flatten to list
                try:
                    val = val.astype(str)
                except (ValueError, TypeError):
                    val = val.tolist()
        attrs[key] = val
    return attrs


def _read_group_fields(
    group: h5py.Group,
    fields: list[str] | None,
) -> dict[str, tuple[np.ndarray, dict[str, Any]]]:
    """Read datasets from an h5py Group.

    Parameters
    ----------
    group:
        Open h5py Group to read from.
    fields:
        Names to read. ``None`` reads every dataset in the group.

    Returns
    -------
    dict mapping field_name -> (numpy_array, attrs_dict)
    """
    names = fields if fields is not None else list(group.keys())
    result: dict[str, tuple[np.ndarray, dict[str, Any]]] = {}
    for name in names:
        if name not in group:
            warnings.warn(f"Field {name!r} not found in group {group.name!r}; skipping.")
            continue
        item = group[name]
        if not isinstance(item, h5py.Dataset):
            continue
        result[name] = (item[()], _read_attrs(item))
    return result


def _collect_vertical_coords(
    geo_fields: dict[str, tuple[np.ndarray, dict[str, Any]]],
) -> list[tuple[str, str, np.ndarray, dict[str, Any]]]:
    """Return all vertical coordinates present in geo_fields, in canonical order.

    Returns a list of ``(field_name, dim_name, array, attrs)`` tuples.
    Some swaths (e.g. DGG diagnostics) carry both ``Pressure`` and
    ``Frequency``, producing multi-dimensional data arrays.
    """
    result = []
    for field_name in _VERTICAL_COORD_NAMES:
        if field_name in geo_fields:
            arr, attrs = geo_fields[field_name]
            result.append((field_name, _VERT_DIM_MAP[field_name], arr, attrs))
    return result


def _fix_status_sentinel(status: np.ndarray) -> np.ndarray:
    """Reset Status arrays that consist entirely of the legacy sentinel value."""
    unique = np.unique(status)
    if unique.size == 1 and unique[0] == _LEGACY_STATUS_SENTINEL:
        return np.zeros_like(status)
    return status


def _transpose_if_wmotpp(
    swath: str,
    fields: dict[str, tuple[np.ndarray, dict[str, Any]]],
) -> dict[str, tuple[np.ndarray, dict[str, Any]]]:
    """Transpose L2gpValue/Precision for WMOTPPressure-* swaths (not StdProd)."""
    if swath.startswith(_WMOTPP_PREFIX) and swath != _WMOTPP_STDPROD:
        for key in ("L2gpValue", "L2gpPrecision"):
            if key in fields:
                arr, attrs = fields[key]
                fields[key] = (arr.T, attrs)
    return fields


def _infer_dims(
    arr: np.ndarray,
    n_times: int,
    vert_coords: list[tuple[str, int]],
) -> tuple[str, ...]:
    """Map an array's shape to a tuple of xarray dimension names.

    Parameters
    ----------
    arr:
        The array whose dims to infer.
    n_times:
        Length of the along-track (time) dimension.
    vert_coords:
        Ordered list of ``(dim_name, size)`` for each vertical coordinate
        present in the file (e.g. ``[("pressure", 37)]`` or
        ``[("pressure", 1), ("frequency", 1)]`` for DGG swaths).
    """
    shape = arr.shape

    # Build a quick lookup: size -> dim_name (first match wins for ties)
    vert_by_size: dict[int, str] = {}
    for dim_name, size in vert_coords:
        if size not in vert_by_size:
            vert_by_size[size] = dim_name

    if arr.ndim == 1:
        if shape[0] == n_times:
            return ("time",)
        for dim_name, size in vert_coords:
            if shape[0] == size:
                return (dim_name,)

    elif arr.ndim == 2:
        if shape[0] == n_times:
            # Match trailing dim against vertical coords in canonical order
            for dim_name, size in vert_coords:
                if shape[1] == size:
                    return ("time", dim_name)

    elif arr.ndim >= 3:
        # Multi-vertical-coord case (e.g. DGG: shape = (nTimes, nPressure, nFreq))
        if shape[0] == n_times and len(vert_coords) >= arr.ndim - 1:
            candidate = ("time",) + tuple(d for d, _ in vert_coords[: arr.ndim - 1])
            if len(candidate) == arr.ndim:
                return candidate

    # Fallback: generic dimension names
    warnings.warn(
        f"Cannot infer dimension names for array of shape {shape}; "
        f"using generic names dim_0, dim_1, ...",
        stacklevel=4,
    )
    return tuple(f"dim_{i}" for i in range(arr.ndim))


# ── Public API ───────────────────────────────────────────────────────────────


def list_swaths(filepath: str | Path) -> list[str]:
    """Return the names of all HDF-EOS swaths in an .he5 file.

    Parameters
    ----------
    filepath:
        Path to an MLS L2GP .he5 file.

    Returns
    -------
    list[str]
        Swath names in file order, e.g. ``['O3']``.

    Raises
    ------
    FileNotFoundError
        If *filepath* does not exist.
    KeyError
        If the file has no ``/HDFEOS/SWATHS`` group.
    """
    filepath = Path(filepath)
    if not filepath.exists():
        raise FileNotFoundError(filepath)
    if not h5py.is_hdf5(filepath):
        raise ValueError(f"{filepath!r} is not a valid HDF5 file")
    with h5py.File(filepath, "r") as fh:
        return list(fh[_SWATHS_ROOT].keys())


def read_l2gp(
    path: str | Path,
    swath: str | None = None,
    fields: list[str] | None = None,
) -> xr.Dataset:
    """Read one MLS Level-2 swath from an HDF-EOS5 (.he5) file.

    Parameters
    ----------
    path:
        Path to a ``.he5`` file **or** a directory. When a directory is
        given the file is auto-selected (see Notes).
    swath:
        Name of the swath to read (e.g. ``'O3'``, ``'Temperature'``).
        If *None* and the file has exactly one swath that swath is used.
        If *None* and the file has multiple swaths, the available names are
        printed and a ``ValueError`` is raised.
    fields:
        Explicit list of field names to load from both the Geolocation
        Fields and Data Fields groups. ``None`` (default) loads every field.

    Returns
    -------
    xarray.Dataset
        Dimensions: ``time`` (along-track) plus any vertical dimensions
        present (``pressure``, ``theta``, ``frequency``, ``dyntpv``).
        Most standard products have one vertical dim; DGG diagnostic swaths
        may have two (e.g. ``pressure`` and ``frequency``).

        Coordinates: ``time``, ``latitude``, ``longitude``, and all vertical
        coordinates found in the file.

        Data variables: all remaining fields with HDF5 attrs preserved.

        Dataset attributes: ``swath``, ``version``, ``cycle``, ``date``,
        ``source`` (absolute file path).

    Raises
    ------
    FileNotFoundError
        Path does not exist or no matching .he5 file found in a directory.
    ValueError
        Swath name not found or is ambiguous.
    OSError
        File cannot be opened by h5py.

    Notes
    -----
    **Auto-select (directory input)**

    Prefers files whose name contains the swath name, falls back to files
    containing "DGG" then "DMP". Among ties the last alphabetically is used
    (highest cycle number).

    **WMOTPPressure transpose**

    Swaths named ``WMOTPPressure-*`` (except ``WMOTPPressure-StdProd``) are
    stored transposed in the file; this is corrected automatically.

    **Status sentinel**

    If every element of ``Status`` equals 71, the array is reset to zeros
    (legacy production artefact).
    """
    path = Path(path)
    if not path.exists():
        raise FileNotFoundError(path)

    filepath: Path
    if path.is_dir():
        filepath = _select_file(path, swath)
    else:
        filepath = path

    if not h5py.is_hdf5(filepath):
        raise ValueError(f"{filepath!r} is not a valid HDF5 file")

    meta = _parse_filename_meta(filepath.name)

    with h5py.File(filepath, "r") as fh:
        swaths_group = fh[_SWATHS_ROOT]
        available = list(swaths_group.keys())

        if swath is None:
            if len(available) == 1:
                swath = available[0]
            else:
                print("Available swaths:")
                for i, s in enumerate(available, 1):
                    print(f"  {i:2d}. {s}")
                raise ValueError(
                    f"Multiple swaths found; supply swath= (one of {available!r})"
                )

        if swath not in swaths_group:
            raise ValueError(
                f"Swath {swath!r} not found in {filepath!r}. "
                f"Available: {available!r}"
            )

        swath_group = swaths_group[swath]

        # ── Read geolocation fields ──────────────────────────────────────────
        geo_group = swath_group[_GEO_GROUP]
        geo_fields = _read_group_fields(geo_group, fields)

        # ── Read data fields ─────────────────────────────────────────────────
        data_group = swath_group[_DATA_GROUP]
        data_fields = _read_group_fields(data_group, fields)

    # ── Post-read corrections ────────────────────────────────────────────────
    data_fields = _transpose_if_wmotpp(swath, data_fields)

    if "Status" in data_fields:
        arr, attrs = data_fields["Status"]
        data_fields["Status"] = (_fix_status_sentinel(arr), attrs)

    # ── Determine dimension sizes ────────────────────────────────────────────
    time_arr, time_attrs = geo_fields.pop("Time")
    n_times = time_arr.size

    lat_arr, lat_attrs = geo_fields.pop("Latitude")
    lon_arr, lon_attrs = geo_fields.pop("Longitude")

    # Collect all vertical coordinates from geolocation fields.
    all_vert = _collect_vertical_coords(geo_fields)

    if all_vert:
        for field_name, _, _, _ in all_vert:
            geo_fields.pop(field_name)
    else:
        # IDL revision 1.22 fallback: Pressure may be in Data Fields.
        if "Pressure" in data_fields:
            p_arr, p_attrs = data_fields.pop("Pressure")
            all_vert = [("Pressure", "pressure", p_arr, p_attrs)]

    # vert_coords is the (dim_name, size) list passed to _infer_dims
    vert_coords: list[tuple[str, int]] = [(dim, arr.size) for _, dim, arr, _ in all_vert]

    # ── Build xarray coords dict ─────────────────────────────────────────────
    coords: dict[str, Any] = {
        "time": xr.Variable("time", time_arr, attrs=time_attrs),
        "latitude": xr.Variable("time", lat_arr, attrs=lat_attrs),
        "longitude": xr.Variable("time", lon_arr, attrs=lon_attrs),
    }
    for _, dim_name, vert_arr, vert_attrs in all_vert:
        coords[dim_name] = xr.Variable(dim_name, vert_arr, attrs=vert_attrs)

    # ── Build xarray data_vars dict ──────────────────────────────────────────
    data_vars: dict[str, xr.Variable] = {}

    def _make_variable(_name: str, arr: np.ndarray, attrs: dict) -> xr.Variable:
        dims = _infer_dims(arr, n_times, vert_coords)
        return xr.Variable(dims, arr, attrs=attrs)

    for field_name, (arr, attrs) in geo_fields.items():
        data_vars[field_name] = _make_variable(field_name, arr, attrs)

    for field_name, (arr, attrs) in data_fields.items():
        data_vars[field_name] = _make_variable(field_name, arr, attrs)

    # ── Assemble Dataset ─────────────────────────────────────────────────────
    ds = xr.Dataset(data_vars, coords=coords)
    ds.attrs = {
        "swath": swath,
        "version": meta["version"],
        "cycle": meta["cycle"],
        "date": meta["date"],
        "source": str(filepath.resolve()),
    }
    return ds


# ── CLI ──────────────────────────────────────────────────────────────────────

if __name__ == "__main__":
    import sys

    argv = sys.argv[1:]
    if not argv:
        print("Usage: python readl2gp.py <file_or_dir> [swath]")
        sys.exit(1)

    _path = argv[0]
    _swath = argv[1] if len(argv) > 1 else None

    if _swath is None and Path(_path).is_file():
        _swaths = list_swaths(_path)
        if len(_swaths) == 1:
            _swath = _swaths[0]
        else:
            print("Available swaths:")
            for _i, _s in enumerate(_swaths, 1):
                print(f"  {_i:2d}. {_s}")
            sys.exit(0)

    _ds = read_l2gp(_path, swath=_swath)
    print(_ds)
