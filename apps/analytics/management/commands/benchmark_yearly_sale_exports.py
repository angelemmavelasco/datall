import csv
import io
import json
import os
import tempfile
from time import perf_counter
from typing import Any

import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq
from django.core.management.base import BaseCommand

from apps.analytics.services.yearly_sale_breakdown import (
    YearlySaleBreakdownExports,
    YearlySaleBreakdownService,
)
from apps.sales.models import SaleTransaction


def _build_synthetic_dataset(row_count: int) -> tuple[list[str], list[list[Any]], list[str]]:
    """
    receives a positive integer row count for generating an in-memory multi-year breakdown dataset.
    returns headers, flat data rows, and column type markers matching yearly sale breakdown exports.
    raises valueerror if row count is less than one.
    """
    if row_count < 1:
        raise ValueError('row_count must be at least 1')

    years = [2023, 2024, 2025]
    headers = [
        'ID Cliente',
        'Cliente',
        'ID Ruta Asignada',
        'Ruta Asignada',
        'Gerencia de Ruta',
        'ID Clase de Producto',
        'Clase de Producto',
        'ID Producto',
        'Producto',
    ]
    column_types = ['string'] * len(headers)
    for year in years:
        headers.extend([
            f'Venta Neta {year}',
            f'Crecimiento % {year}',
            f'Margen % {year}',
            f'Clasificación Margen {year}',
        ])
        column_types.extend(['float', 'float', 'float', 'string'])

    margin_labels = ['Excelente', 'Óptimo', 'Regular', 'Malo', 'Muy malo']
    rows: list[list[Any]] = []
    for idx in range(row_count):
        cust_num = (idx % 250) + 1
        route_num = (idx % 18) + 1
        bu_num = (idx % 5) + 1
        class_num = (idx % 12) + 1
        prod_num = (idx % 120) + 1
        base_net = float(round(1250.5 + (idx % 97) * 42.25, 2))
        row: list[Any] = [
            f'C-{cust_num:04d}',
            f'Veterinaria Cliente {cust_num:04d}',
            f'R-{route_num:03d}',
            f'Ruta Comercial {route_num:03d}',
            f'Gerencia Regional {bu_num}',
            f'CL-{class_num:02d}',
            f'Linea Terapeutica {class_num:02d}',
            f'P-{prod_num:04d}',
            f'Producto Veterinario {prod_num:04d}',
        ]
        prev_net = None
        for y_idx, _ in enumerate(years):
            net = round(base_net * (1.0 + 0.08 * y_idx), 2)
            growth = round(((net - prev_net) / prev_net * 100.0), 2) if prev_net else 0.0
            margin = round(34.0 + ((idx + y_idx) % 14), 2)
            label = margin_labels[(idx + y_idx) % len(margin_labels)]
            row.extend([net, growth, margin, label])
            prev_net = net
        rows.append(row)

    return headers, rows, column_types


def _serialize_csv(headers: list[str], rows: list[list[Any]]) -> bytes:
    """
    receives column headers and flat data rows for csv serialization.
    returns utf-8 with bom encoded csv bytes representing the full table.
    raises unicodeencodeerror if row values cannot be encoded as utf-8.
    """
    buffer = io.BytesIO()
    buffer.write(b'\xef\xbb\xbf')
    text_wrapper = io.TextIOWrapper(buffer, encoding='utf-8', newline='')
    writer = csv.writer(text_wrapper)
    writer.writerow(headers)
    writer.writerows(rows)
    text_wrapper.flush()
    text_wrapper.detach()
    return buffer.getvalue()


def _serialize_json(headers: list[str], rows: list[list[Any]]) -> bytes:
    """
    receives column headers and flat data rows for json record serialization.
    returns utf-8 encoded json array bytes with flat key value record objects.
    raises typeerror if any row value is not json serializable.
    """
    records = [dict(zip(headers, row)) for row in rows]
    return json.dumps(records, ensure_ascii=False).encode('utf-8')


def _serialize_parquet(headers: list[str], rows: list[list[Any]], column_types: list[str]) -> bytes:
    """
    receives column headers, flat data rows, and column type markers for parquet serialization.
    returns snappy compressed apache parquet bytes built with explicit arrow column types.
    raises arrowinvalid or valueerror if values cannot be cast to the target arrow schema.
    """
    arrays = []
    for col_idx, col_type in enumerate(column_types):
        col_values = [row[col_idx] for row in rows]
        arrow_type = pa.float64() if col_type == 'float' else pa.string()
        arrays.append(pa.array(col_values, type=arrow_type))
    table = pa.Table.from_arrays(arrays, names=headers)
    buffer = io.BytesIO()
    pq.write_table(table, buffer, compression='snappy')
    return buffer.getvalue()


def run_export_benchmark(
    dimension: str = 'customer_productclass_product',
    csv_partitions: int = 4,
    repeat: int = 5,
    synthetic_rows: int = 0,
) -> dict[str, Any]:
    """
    receives a breakdown dimension, csv partition count, repeat count, and optional synthetic row count.
    returns a dictionary of storage sizes, serialization timings, read timings, and parity totals across formats.
    raises valueerror if repeat or csv partition counts are less than one or no rows exist to benchmark.
    """
    if csv_partitions < 1 or repeat < 1:
        raise ValueError('csv_partitions and repeat must be at least 1')

    if synthetic_rows > 0:
        headers, rows, column_types = _build_synthetic_dataset(synthetic_rows)
        t0 = perf_counter()
        csv_bytes = _serialize_csv(headers, rows)
        csv_export_ms = (perf_counter() - t0) * 1000.0

        t0 = perf_counter()
        json_bytes = _serialize_json(headers, rows)
        json_export_ms = (perf_counter() - t0) * 1000.0

        t0 = perf_counter()
        parquet_bytes = _serialize_parquet(headers, rows, column_types)
        parquet_export_ms = (perf_counter() - t0) * 1000.0
    else:
        service = YearlySaleBreakdownService(
            queryset=SaleTransaction.objects.all(),
            dimension=dimension,
            user=None,
            cleaned_data={},
        )
        exporter = YearlySaleBreakdownExports(breakdown_service=service)
        headers, rows, column_types = exporter._build_export_dataset(is_seller=False)
        if not rows:
            raise ValueError('no yearly sale breakdown rows available for benchmarking')

        t0 = perf_counter()
        csv_bytes = exporter.export_yearly_sale_breakdown_csv(is_seller=False).getvalue()
        csv_export_ms = (perf_counter() - t0) * 1000.0

        t0 = perf_counter()
        json_bytes = exporter.export_yearly_sale_breakdown_json(is_seller=False).getvalue()
        json_export_ms = (perf_counter() - t0) * 1000.0

        t0 = perf_counter()
        parquet_bytes = exporter.export_yearly_sale_breakdown_parquet(is_seller=False).getvalue()
        parquet_export_ms = (perf_counter() - t0) * 1000.0

    net_cols = [h for h in headers if h.startswith('Venta Neta ')]
    target_metric_col = net_cols[-1]
    selected_cols = [headers[0], target_metric_col]

    with tempfile.TemporaryDirectory() as tmp_dir:
        csv_path = os.path.join(tmp_dir, 'breakdown.csv')
        json_path = os.path.join(tmp_dir, 'breakdown.json')
        parquet_path = os.path.join(tmp_dir, 'breakdown.parquet')

        with open(csv_path, 'wb') as f:
            f.write(csv_bytes)
        with open(json_path, 'wb') as f:
            f.write(json_bytes)
        with open(parquet_path, 'wb') as f:
            f.write(parquet_bytes)

        part_count = min(csv_partitions, max(1, len(rows)))
        chunk_size = max(1, (len(rows) + part_count - 1) // part_count)
        csv_part_paths: list[str] = []
        multi_csv_total_bytes = 0
        for part_idx in range(0, len(rows), chunk_size):
            part_rows = rows[part_idx:part_idx + chunk_size]
            part_bytes = _serialize_csv(headers, part_rows)
            part_path = os.path.join(tmp_dir, f'breakdown_part_{len(csv_part_paths)}.csv')
            with open(part_path, 'wb') as f:
                f.write(part_bytes)
            csv_part_paths.append(part_path)
            multi_csv_total_bytes += len(part_bytes)

        t0 = perf_counter()
        for _ in range(repeat):
            df_pq_full = pd.read_parquet(parquet_path)
        parquet_full_ms = ((perf_counter() - t0) / repeat) * 1000.0

        t0 = perf_counter()
        for _ in range(repeat):
            df_csv_full = pd.read_csv(csv_path)
        csv_full_ms = ((perf_counter() - t0) / repeat) * 1000.0

        t0 = perf_counter()
        for _ in range(repeat):
            df_mcsv_full = pd.concat([pd.read_csv(p) for p in csv_part_paths], ignore_index=True)
        multi_csv_full_ms = ((perf_counter() - t0) / repeat) * 1000.0

        t0 = perf_counter()
        for _ in range(repeat):
            df_json_full = pd.read_json(json_path)
        json_full_ms = ((perf_counter() - t0) / repeat) * 1000.0

        t0 = perf_counter()
        for _ in range(repeat):
            tbl_pq_proj = pq.read_table(parquet_path, columns=selected_cols)
            pq_sum = float(tbl_pq_proj[target_metric_col].to_pandas().sum())
        parquet_proj_ms = ((perf_counter() - t0) / repeat) * 1000.0

        t0 = perf_counter()
        for _ in range(repeat):
            df_csv_proj = pd.read_csv(csv_path, usecols=selected_cols)
            csv_sum = float(df_csv_proj[target_metric_col].sum())
        csv_proj_ms = ((perf_counter() - t0) / repeat) * 1000.0

        t0 = perf_counter()
        for _ in range(repeat):
            df_mcsv_proj = pd.concat(
                [pd.read_csv(p, usecols=selected_cols) for p in csv_part_paths],
                ignore_index=True,
            )
            mcsv_sum = float(df_mcsv_proj[target_metric_col].sum())
        multi_csv_proj_ms = ((perf_counter() - t0) / repeat) * 1000.0

        t0 = perf_counter()
        for _ in range(repeat):
            df_json_proj = pd.read_json(json_path)[selected_cols]
            json_sum = float(df_json_proj[target_metric_col].sum())
        json_proj_ms = ((perf_counter() - t0) / repeat) * 1000.0

    csv_size = len(csv_bytes)
    json_size = len(json_bytes)
    parquet_size = len(parquet_bytes)

    return {
        'dimension': dimension,
        'row_count': len(rows),
        'column_count': len(headers),
        'csv_partitions': len(csv_part_paths),
        'target_metric_col': target_metric_col,
        'csv_bytes': csv_size,
        'multi_csv_bytes': multi_csv_total_bytes,
        'json_bytes': json_size,
        'parquet_bytes': parquet_size,
        'savings_vs_csv_pct': round((1.0 - parquet_size / csv_size) * 100.0, 2) if csv_size else 0.0,
        'savings_vs_json_pct': round((1.0 - parquet_size / json_size) * 100.0, 2) if json_size else 0.0,
        'csv_export_ms': round(csv_export_ms, 2),
        'json_export_ms': round(json_export_ms, 2),
        'parquet_export_ms': round(parquet_export_ms, 2),
        'parquet_full_ms': round(parquet_full_ms, 2),
        'csv_full_ms': round(csv_full_ms, 2),
        'multi_csv_full_ms': round(multi_csv_full_ms, 2),
        'json_full_ms': round(json_full_ms, 2),
        'parquet_proj_ms': round(parquet_proj_ms, 2),
        'csv_proj_ms': round(csv_proj_ms, 2),
        'multi_csv_proj_ms': round(multi_csv_proj_ms, 2),
        'json_proj_ms': round(json_proj_ms, 2),
        'speedup_vs_multi_csv': round(multi_csv_proj_ms / parquet_proj_ms, 2) if parquet_proj_ms > 0 else 0.0,
        'speedup_vs_json': round(json_proj_ms / parquet_proj_ms, 2) if parquet_proj_ms > 0 else 0.0,
        'totals_parity': {
            'parquet': round(pq_sum, 2),
            'csv': round(csv_sum, 2),
            'multi_csv': round(mcsv_sum, 2),
            'json': round(json_sum, 2),
        },
        'rows_loaded': {
            'parquet': len(df_pq_full),
            'csv': len(df_csv_full),
            'multi_csv': len(df_mcsv_full),
            'json': len(df_json_full),
        },
    }


class Command(BaseCommand):
    help = 'benchmarks csv, multi-csv, json, and apache parquet exports for yearly sale breakdown.'

    def add_arguments(self, parser):
        """
        receives an argparse parser instance to register benchmark cli options.
        returns none after defining dimension, partition, repeat, and synthetic row flags.
        raises argumenterror if conflicting command line option names are registered.
        """
        parser.add_argument(
            '--dimension',
            type=str,
            default='customer_productclass_product',
            help='yearly sale breakdown dimension key.',
        )
        parser.add_argument(
            '--csv-partitions',
            type=int,
            default=4,
            help='number of csv partition files for multi-csv read benchmarking.',
        )
        parser.add_argument(
            '--repeat',
            type=int,
            default=5,
            help='number of read iterations averaged per format.',
        )
        parser.add_argument(
            '--synthetic-rows',
            type=int,
            default=0,
            help='optional in-memory synthetic row count when database has no records.',
        )

    def handle(self, *args, **options):
        """
        receives parsed command options and executes the read-only export format benchmark.
        returns none after printing formatted storage, export, and columnar read comparison tables.
        raises valueerror if benchmark inputs are invalid or no records are available.
        """
        results = run_export_benchmark(
            dimension=options['dimension'],
            csv_partitions=options['csv_partitions'],
            repeat=options['repeat'],
            synthetic_rows=options['synthetic_rows'],
        )

        self.stdout.write(
            f"Benchmark YearlySaleBreakdown | dimension={results['dimension']} | "
            f"rows={results['row_count']} | cols={results['column_count']} | "
            f"csv_partitions={results['csv_partitions']}"
        )
        self.stdout.write('-' * 92)
        self.stdout.write(
            f"{'Format':<18} {'Size (KB)':>12} {'Export (ms)':>14} {'Full Read (ms)':>16} {'Proj Read (ms)':>16}"
        )
        self.stdout.write('-' * 92)
        self.stdout.write(
            f"{'Apache Parquet':<18} {results['parquet_bytes'] / 1024:>12.2f} "
            f"{results['parquet_export_ms']:>14.2f} {results['parquet_full_ms']:>16.2f} "
            f"{results['parquet_proj_ms']:>16.2f}"
        )
        self.stdout.write(
            f"{'Single CSV':<18} {results['csv_bytes'] / 1024:>12.2f} "
            f"{results['csv_export_ms']:>14.2f} {results['csv_full_ms']:>16.2f} "
            f"{results['csv_proj_ms']:>16.2f}"
        )
        self.stdout.write(
            f"{'Multi-CSV':<18} {results['multi_csv_bytes'] / 1024:>12.2f} "
            f"{results['csv_export_ms']:>14.2f} {results['multi_csv_full_ms']:>16.2f} "
            f"{results['multi_csv_proj_ms']:>16.2f}"
        )
        self.stdout.write(
            f"{'JSON':<18} {results['json_bytes'] / 1024:>12.2f} "
            f"{results['json_export_ms']:>14.2f} {results['json_full_ms']:>16.2f} "
            f"{results['json_proj_ms']:>16.2f}"
        )
        self.stdout.write('-' * 92)
        self.stdout.write(
            f"Storage savings vs CSV: {results['savings_vs_csv_pct']}% | "
            f"vs JSON: {results['savings_vs_json_pct']}%"
        )
        self.stdout.write(
            f"Projected query speedup vs Multi-CSV: {results['speedup_vs_multi_csv']}x | "
            f"vs JSON: {results['speedup_vs_json']}x"
        )
        self.stdout.write(
            f"Metric parity ({results['target_metric_col']}): {results['totals_parity']}"
        )
