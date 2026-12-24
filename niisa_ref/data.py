# SPDX-License-Identifier: AGPL-3.0-only
"""Loading cube input data from Parquet or CSV.

Each cube's data is a table with one column per dimension (element names) and a 'value' column.
A model directory holds model.json and data/<Cube>.parquet (or .csv).
"""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path
from typing import Dict, Tuple

import pyarrow as pa
import pyarrow.csv as pacsv
import pyarrow.parquet as pq

from .errors import DataError, ModelError
from .evaluator import Evaluator
from .model import Coord, Cube, Model


def _read_table(path: Path, cube: Cube) -> pa.Table:
    if path.suffix == ".csv":
        types = {d.name: pa.string() for d in cube.dims}
        types["value"] = pa.string()
        return pacsv.read_csv(path, convert_options=pacsv.ConvertOptions(column_types=types))
    return pq.read_table(path)


def load_cube_data(model: Model, cube: Cube, path: "str | Path") -> Dict[Coord, Decimal]:
    path = Path(path)
    table = _read_table(path, cube)
    columns = {c.lower(): c for c in table.column_names}
    missing = [d.name for d in cube.dims if d.name.lower() not in columns]
    if missing or "value" not in columns:
        raise DataError(
            f"{path.name} is missing columns for cube '{cube.name}': {', '.join(missing + ([] if 'value' in columns else ['value']))}.",
            [d.name for d in cube.dims] + ["value"],
            "Provide one column per dimension, holding element names, plus a 'value' column.",
        )
    id_columns = []
    for pos, dim in enumerate(cube.dims):
        names = table.column(columns[dim.name.lower()]).to_pylist()
        lookup: Dict[str, int] = {}
        ids = []
        for row, name in enumerate(names):
            if name not in lookup:
                try:
                    lookup[name] = dim.resolve(str(name)).id
                except ModelError as exc:
                    raise DataError(f"Row {row + 1} of {path.name}: {exc.problem}", exc.valid_options, exc.suggestion) from None
            ids.append(lookup[name])
        id_columns.append(ids)
    values = table.column(columns["value"]).to_pylist()
    result: Dict[Coord, Decimal] = {}
    for row, raw in enumerate(values):
        coord: Coord = tuple(col[row] for col in id_columns)
        where = f"Row {row + 1} of {path.name} ({cube.names(coord)})"
        value = cube.check_input(coord, raw, where)
        if value is None:
            continue
        if coord in result:
            raise DataError(f"{where} appears more than once.", suggestion="Aggregate duplicate source rows before loading.")
        result[coord] = value
    return result


def load_attribute_file(model: Model, cube: Cube, path: Path, values: Dict[Coord, object]) -> None:
    """data/<Dimension>.attributes.csv: columns element, attribute, value (later rows win; an
    empty value clears). Checked like inputs, then aliases for clashes."""
    dim, adim = cube.dims
    table = _read_table(path, cube) if path.suffix != ".csv" else pacsv.read_csv(
        path, convert_options=pacsv.ConvertOptions(column_types={"element": pa.string(), "attribute": pa.string(), "value": pa.string()}))
    columns = {c.lower(): c for c in table.column_names}
    missing = [c for c in ("element", "attribute", "value") if c not in columns]
    if missing:
        raise DataError(f"{path.name} is missing columns: {', '.join(missing)}.", ["element", "attribute", "value"],
                        "Give one row per value: the element, the attribute name and the value.")
    rows = zip(*(table.column(columns[c]).to_pylist() for c in ("element", "attribute", "value")))
    for n, (element, attribute, raw) in enumerate(rows, start=1):
        try:
            coord = (dim.resolve(str(element)).id, adim.resolve(str(attribute)).id)
        except ModelError as exc:
            raise DataError(f"Row {n} of {path.name}: {exc.problem}", exc.valid_options, exc.suggestion) from None
        value = cube.check_input(coord, raw, f"Row {n} of {path.name} ({element}, {attribute})")
        if value is None:
            values.pop(coord, None)
        else:
            values[coord] = value
    problem = dim.alias_problem(values)
    if problem:
        raise DataError(f"{path.name}: {problem[0]}", suggestion=problem[1])


def load_model_dir(path: "str | Path") -> Tuple[Model, Dict[str, Dict[Coord, Decimal]]]:
    path = Path(path)
    model = Model.load(path)
    data: Dict[str, Dict[Coord, Decimal]] = {}
    for cube in model.cubes.values():
        if cube.kind != "attribute":
            continue
        file = path / "data" / f"{cube.of}.attributes.csv"
        if file.exists():
            values = dict(model.attribute_data.get(cube.name, {}))
            load_attribute_file(model, cube, file, values)
            data[cube.name] = values  # type: ignore[assignment]
            cube.dims[0].set_aliases(values)
    for cube in model.cubes.values():
        if cube.kind in ("attribute", "input"):  # an input companion's cells are in its cube's file (4b.2c)
            continue
        for suffix in (".parquet", ".csv"):
            file = path / "data" / f"{cube.name}{suffix}"
            if file.exists():
                data[cube.name] = load_cube_data(model, cube, file)
                break
    return model, data


def load_evaluator(path: "str | Path") -> Evaluator:
    model, data = load_model_dir(path)
    return Evaluator(model, data)
