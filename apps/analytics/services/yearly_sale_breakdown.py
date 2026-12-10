import csv
import io
import json
from dataclasses import dataclass, field
from typing import Any
from collections import defaultdict
import pyarrow as pa
import pyarrow.parquet as pq
from django.db.models import Max, Min, QuerySet, Sum, Q
from django.utils import timezone

from apps.customers.models import Customer, CustomerAssignment, CustomerType
from apps.human_resources.models import BusinessUnit
from apps.products.models import Product, ProductClass
from apps.sales.models import Route


@dataclass
class YearlySaleBreakdownService:
    queryset: QuerySet
    dimension: str = 'customer_productclass_product'
    user: Any | None = None
    cleaned_data: dict[str, Any] | None = None
    expanded_years: list[int] = field(default_factory=list)

    dimension_config: dict[str, Any] = field(init=False)
    sorted_years: list[int] = field(default_factory=list, init=False)
    expanded_months_by_year: dict[int, list[int]] = field(default_factory=dict, init=False)

    MONTH_NAMES = {
        1: 'Enero',
        2: 'Febrero',
        3: 'Marzo',
        4: 'Abril',
        5: 'Mayo',
        6: 'Junio',
        7: 'Julio',
        8: 'Agosto',
        9: 'Septiembre',
        10: 'Octubre',
        11: 'Noviembre',
        12: 'Diciembre',
    }

    DIMENSION_CONFIG = {
        'customer_productclass_product': {
            'label': 'Cliente → Clase de producto → Producto',
            'perspective': 'customers',
            'depth': 3,
            'l1_id': 'customer_id',
            'l1_model': Customer,
            'l1_label': 'Cliente',
            'l2_id': 'product_class_id',
            'l2_model': ProductClass,
            'l2_label': 'Clase de Producto',
            'l3_id': 'product_id',
            'l3_model': Product,
            'l3_label': 'Producto',
        },
        'productclass_customer_product': {
            'label': 'Clase de producto → Cliente → Producto',
            'perspective': 'customers',
            'depth': 3,
            'l1_id': 'product_class_id',
            'l1_model': ProductClass,
            'l1_label': 'Clase de Producto',
            'l2_id': 'customer_id',
            'l2_model': Customer,
            'l2_label': 'Cliente',
            'l3_id': 'product_id',
            'l3_model': Product,
            'l3_label': 'Producto',
        },
        'productclass_customertype_customer_product': {
            'label': 'Clase de producto → Tipo de cliente → Cliente → Producto',
            'perspective': 'customers',
            'depth': 4,
            'l1_id': 'product_class_id',
            'l1_model': ProductClass,
            'l1_label': 'Clase de Producto',
            'l2_id': 'customer__customer_type_id',
            'l2_model': CustomerType,
            'l2_label': 'Tipo de Cliente',
            'l3_id': 'customer_id',
            'l3_model': Customer,
            'l3_label': 'Cliente',
            'l4_id': 'product_id',
            'l4_model': Product,
            'l4_label': 'Producto',
        },
        'productclass_product': {
            'label': 'Clase de producto → Producto',
            'perspective': 'routes',
            'depth': 2,
            'l1_id': 'product_class_id',
            'l1_model': ProductClass,
            'l1_label': 'Clase de Producto',
            'l2_id': 'product_id',
            'l2_model': Product,
            'l2_label': 'Producto',
        },
        'management_productclass_product': {
            'label': 'Gerencia → Clase de producto → Producto',
            'perspective': 'routes',
            'depth': 3,
            'l1_id': 'route__business_unit_id',
            'l1_model': BusinessUnit,
            'l1_label': 'Gerencia',
            'l2_id': 'product_class_id',
            'l2_model': ProductClass,
            'l2_label': 'Clase de Producto',
            'l3_id': 'product_id',
            'l3_model': Product,
            'l3_label': 'Producto',
        },
        'management_route_productclass_product': {
            'label': 'Gerencia → Ruta → Clase de producto → Producto',
            'perspective': 'routes',
            'depth': 4,
            'l1_id': 'route__business_unit_id',
            'l1_model': BusinessUnit,
            'l1_label': 'Gerencia',
            'l2_id': 'route_id',
            'l2_model': Route,
            'l2_label': 'Ruta',
            'l3_id': 'product_class_id',
            'l3_model': ProductClass,
            'l3_label': 'Clase de Producto',
            'l4_id': 'product_id',
            'l4_model': Product,
            'l4_label': 'Producto',
        },
        'route_productclass_product': {
            'label': 'Ruta → Clase de producto → Producto',
            'perspective': 'routes',
            'depth': 3,
            'l1_id': 'route_id',
            'l1_model': Route,
            'l1_label': 'Ruta',
            'l2_id': 'product_class_id',
            'l2_model': ProductClass,
            'l2_label': 'Clase de Producto',
            'l3_id': 'product_id',
            'l3_model': Product,
            'l3_label': 'Producto',
        },
        'product_customer': {
            'label': 'Producto → Cliente',
            'perspective': 'customers',
            'depth': 2,
            'l1_id': 'product_id',
            'l1_model': Product,
            'l1_label': 'Producto',
            'l2_id': 'customer_id',
            'l2_model': Customer,
            'l2_label': 'Cliente',
        },
        'product_management': {
            'label': 'Producto → Gerencia',
            'perspective': 'routes',
            'depth': 2,
            'l1_id': 'product_id',
            'l1_model': Product,
            'l1_label': 'Producto',
            'l2_id': 'route__business_unit_id',
            'l2_model': BusinessUnit,
            'l2_label': 'Gerencia',
        },
        'product_route': {
            'label': 'Producto → Ruta',
            'perspective': 'routes',
            'depth': 2,
            'l1_id': 'product_id',
            'l1_model': Product,
            'l1_label': 'Producto',
            'l2_id': 'route_id',
            'l2_model': Route,
            'l2_label': 'Ruta',
        },
        'customertype_management_route': {
            'label': 'Tipo de cliente → Gerencia → Ruta',
            'perspective': 'routes',
            'depth': 3,
            'l1_id': 'customer__customer_type_id',
            'l1_model': CustomerType,
            'l1_label': 'Tipo de Cliente',
            'l2_id': 'route__business_unit_id',
            'l2_model': BusinessUnit,
            'l2_label': 'Gerencia',
            'l3_id': 'route_id',
            'l3_model': Route,
            'l3_label': 'Ruta',
        },
        'management_route_customertype': {
            'label': 'Gerencia → Ruta → Tipo de cliente',
            'perspective': 'routes',
            'depth': 3,
            'l1_id': 'route__business_unit_id',
            'l1_model': BusinessUnit,
            'l1_label': 'Gerencia',
            'l2_id': 'route_id',
            'l2_model': Route,
            'l2_label': 'Ruta',
            'l3_id': 'customer__customer_type_id',
            'l3_model': CustomerType,
            'l3_label': 'Tipo de Cliente',
        },
        'customertype_productclass_product': {
            'label': 'Tipo de cliente → Clase de producto → Producto',
            'perspective': 'customers',
            'depth': 3,
            'l1_id': 'customer__customer_type_id',
            'l1_model': CustomerType,
            'l1_label': 'Tipo de Cliente',
            'l2_id': 'product_class_id',
            'l2_model': ProductClass,
            'l2_label': 'Clase de Producto',
            'l3_id': 'product_id',
            'l3_model': Product,
            'l3_label': 'Producto',
        },
        'customertype_customer_productclass_product': {
            'label': 'Tipo de cliente → Cliente → Clase de producto → Producto',
            'perspective': 'customers',
            'depth': 4,
            'l1_id': 'customer__customer_type_id',
            'l1_model': CustomerType,
            'l1_label': 'Tipo de Cliente',
            'l2_id': 'customer_id',
            'l2_model': Customer,
            'l2_label': 'Cliente',
            'l3_id': 'product_class_id',
            'l3_model': ProductClass,
            'l3_label': 'Clase de Producto',
            'l4_id': 'product_id',
            'l4_model': Product,
            'l4_label': 'Producto',
        },
        'management_route_productclass_customertype_customer': {
            'label': 'Gerencia → Ruta → Clase de producto → Tipo de cliente → Cliente',
            'perspective': 'routes',
            'depth': 5,
            'l1_id': 'route__business_unit_id',
            'l1_model': BusinessUnit,
            'l1_label': 'Gerencia',
            'l2_id': 'route_id',
            'l2_model': Route,
            'l2_label': 'Ruta',
            'l3_id': 'product_class_id',
            'l3_model': ProductClass,
            'l3_label': 'Clase de Producto',
            'l4_id': 'customer__customer_type_id',
            'l4_model': CustomerType,
            'l4_label': 'Tipo de Cliente',
            'l5_id': 'customer_id',
            'l5_model': Customer,
            'l5_label': 'Cliente',
        },
    }

    CUSTOMER_ASSIGNMENT_DIMENSIONS = (
        'customer_productclass_product',
        'productclass_customer_product',
        'productclass_customertype_customer_product',
        'product_customer',
        'customertype_productclass_product',
        'customertype_customer_productclass_product',
    )

    def __post_init__(self):
        self.queryset = self.queryset.order_by()
        if self.dimension not in self.DIMENSION_CONFIG:
            self.dimension = 'customer_productclass_product'
        self.dimension_config = self.DIMENSION_CONFIG[self.dimension]
        self._apply_dimension_filters()
        self.sorted_years = self._extract_sorted_years()
        self.expanded_years = self._normalize_expanded_years()
        self.expanded_months_by_year = self._extract_expanded_months()

    def _apply_dimension_filters(self) -> None:
        if (
            self.dimension in self.CUSTOMER_ASSIGNMENT_DIMENSIONS
            and self.cleaned_data
        ):
            today = timezone.localdate()
            if self.cleaned_data.get('route'):
                routes = self.cleaned_data['route']
                customer_ids = CustomerAssignment.objects.filter(
                    route__in=routes
                ).filter(
                    Q(end_date__isnull=True) | Q(end_date__gte=today)
                ).values('customer_id')
                self.queryset = self.queryset.filter(customer_id__in=customer_ids)
            elif self.cleaned_data.get('business_unit'):
                bu_list = self.cleaned_data['business_unit']
                bu_ids = [bu.pk if hasattr(bu, 'pk') else bu for bu in bu_list]
                customer_ids = CustomerAssignment.objects.filter(
                    route__business_unit_id__in=bu_ids
                ).filter(
                    Q(end_date__isnull=True) | Q(end_date__gte=today)
                ).values('customer_id')
                self.queryset = self.queryset.filter(customer_id__in=customer_ids)
            elif self.cleaned_data.get('region'):
                region_objs = self.cleaned_data['region']
                region_ids = set(r.pk if hasattr(r, 'pk') else r for r in region_objs)
                all_bu_ids = set(region_ids)
                current_parents = set(region_ids)
                while current_parents:
                    child_ids = set(
                        BusinessUnit.objects.filter(parent_id__in=current_parents).values_list('id', flat=True)
                    )
                    new_ids = child_ids - all_bu_ids
                    if not new_ids:
                        break
                    all_bu_ids.update(new_ids)
                    current_parents = new_ids
                customer_ids = CustomerAssignment.objects.filter(
                    route__business_unit_id__in=all_bu_ids
                ).filter(
                    Q(end_date__isnull=True) | Q(end_date__gte=today)
                ).values('customer_id')
                self.queryset = self.queryset.filter(customer_id__in=customer_ids)

    @classmethod
    def get_perspective(cls, dimension: str) -> str:
        config = cls.DIMENSION_CONFIG.get(
            dimension, cls.DIMENSION_CONFIG['customer_productclass_product']
        )
        return config.get('perspective', 'customers')

    @property
    def l1_id_field(self) -> str:
        return self.dimension_config['l1_id']

    def _extract_sorted_years(self) -> list[int]:
        dates = self.queryset.aggregate(
            min_date=Min('sale_date'),
            max_date=Max('sale_date'),
        )
        min_date, max_date = dates.get('min_date'), dates.get('max_date')
        if not min_date or not max_date:
            return []
        return list(range(min_date.year, max_date.year + 1))

    def _normalize_expanded_years(self) -> list[int]:
        """
        receives no parameters and filters requested expanded years against available sorted years.
        returns an ascending list of unique valid integer years eligible for monthly expansion.
        raises no errors and ignores invalid or unavailable year values.
        """
        if not self.expanded_years or not self.sorted_years:
            return []
        valid_years = set(self.sorted_years)
        normalized = set()
        for raw_year in self.expanded_years:
            try:
                year_int = int(raw_year)
            except (TypeError, ValueError):
                continue
            if year_int in valid_years:
                normalized.add(year_int)
        return sorted(normalized)

    def _extract_expanded_months(self) -> dict[int, list[int]]:
        """
        receives no parameters and determines active month numbers for each expanded year.
        returns a dictionary mapping each expanded year to an ascending list of month integers.
        raises databaseerror if querying maximum transaction dates per expanded year fails.
        """
        if not self.expanded_years:
            return {}

        selected_months = self.cleaned_data.get('months') if self.cleaned_data else None
        if selected_months:
            month_ints = sorted({
                int(m) for m in selected_months
                if str(m).isdigit() and 1 <= int(m) <= 12
            })
            if month_ints:
                return {y: list(month_ints) for y in self.expanded_years}

        max_dates_qs = (
            self.queryset
            .filter(sale_date__year__in=self.expanded_years)
            .values('sale_date__year')
            .annotate(max_date=Max('sale_date'))
            .order_by()
        )
        max_month_map = {
            row['sale_date__year']: row['max_date'].month
            for row in max_dates_qs
            if row.get('max_date') is not None
        }
        return {
            y: list(range(1, max_month_map[y] + 1)) if y in max_month_map else []
            for y in self.expanded_years
        }

    def _get_prev_december_years(self) -> list[int]:
        """
        receives no parameters and identifies previous years available for january continuity growth.
        returns an ascending list of prior integer years present in sorted_years for expanded years.
        raises no errors during execution.
        """
        available = set(self.sorted_years)
        return sorted({y - 1 for y in self.expanded_years if (y - 1) in available})

    def _build_monthly_period_q(self) -> Q:
        """
        receives no parameters and builds a django q filter for expanded years and prior december lookups.
        returns a q object matching expanded year transactions plus prior year december transactions when available.
        raises no errors during execution.
        """
        period_q = Q(sale_date__year__in=self.expanded_years)
        prev_dec_years = self._get_prev_december_years()
        if prev_dec_years:
            period_q |= Q(sale_date__year__in=prev_dec_years, sale_date__month=12)
        return period_q

    def _init_annual_totals(self) -> dict[int, dict[str, float]]:
        return {y: {'net': 0.0, 'profit': 0.0} for y in self.sorted_years}

    def _add_annual_totals(
        self, target: dict[int, dict[str, float]], source: dict[int, dict[str, float]]
    ) -> None:
        for y in self.sorted_years:
            target[y]['net'] += source[y]['net']
            target[y]['profit'] += source[y]['profit']

    def _build_period_metrics(
        self, net: float, profit: float, prev_net: float | None
    ) -> dict[str, Any]:
        """
        receives net sales, profit amount, and optional previous period net sales.
        returns a dictionary containing rounded metrics, margin classification, and badge css classes.
        raises typeerror if non numeric values are provided for net or profit calculations.
        """
        margin = (profit / net * 100.0) if net > 0 else 0.0
        if prev_net is not None and prev_net > 0:
            growth = (net - prev_net) / prev_net * 100.0
        else:
            growth = 0.0

        if margin >= 43:
            margin_label = 'Excelente'
            margin_class = 'text-emerald-600'
        elif margin >= 40:
            margin_label = 'Óptimo'
            margin_class = 'text-emerald-500'
        elif margin >= 37:
            margin_label = 'Regular'
            margin_class = 'text-yellow-500'
        elif margin >= 35:
            margin_label = 'Malo'
            margin_class = 'text-red-500'
        else:
            margin_label = 'Muy malo'
            margin_class = 'text-red-500'

        if growth > 0:
            growth_badge_class = 'border border-emerald-500 text-emerald-500 bg-emerald-500/10'
        elif growth < 0:
            growth_badge_class = 'border border-red-500 text-red-500 bg-red-500/10'
        else:
            growth_badge_class = 'border border-border text-muted bg-page'

        return {
            'net': round(net, 2),
            'profit': round(profit, 2),
            'margin': round(margin, 2),
            'growth': round(growth, 2),
            'margin_label': margin_label,
            'margin_class': margin_class,
            'growth_badge_class': growth_badge_class,
        }

    def _init_monthly_totals(self) -> dict[tuple[int, int], dict[str, float]]:
        """
        receives no parameters and creates zeroed net and profit buckets for expanded months and prior decembers.
        returns a dictionary keyed by year and month tuples initialized to zero floats.
        raises no errors during execution.
        """
        totals: dict[tuple[int, int], dict[str, float]] = {}
        for y, months in self.expanded_months_by_year.items():
            for m in months:
                totals[(y, m)] = {'net': 0.0, 'profit': 0.0}
        for prev_y in self._get_prev_december_years():
            totals.setdefault((prev_y, 12), {'net': 0.0, 'profit': 0.0})
        return totals

    def _add_monthly_totals(
        self,
        target: dict[tuple[int, int], dict[str, float]],
        source: dict[tuple[int, int], dict[str, float]],
    ) -> None:
        """
        receives target and source dictionaries keyed by year and month tuples.
        returns none after adding source net and profit values into matching target buckets.
        raises keyerror if a target period key is missing from the source dictionary.
        """
        for key in target:
            target[key]['net'] += source[key]['net']
            target[key]['profit'] += source[key]['profit']

    def _flatten_monthly_totals(
        self,
        year: int,
        monthly_totals_dict: dict[tuple[int, int], dict[str, float]] | None,
    ) -> list[dict[str, Any]]:
        """
        receives an expanded year integer and optional monthly net and profit aggregates.
        returns an ordered list of monthly metric dictionaries with month over month growth.
        raises typeerror if non numeric values are present in the monthly aggregates.
        """
        months = self.expanded_months_by_year.get(year, [])
        if not months or monthly_totals_dict is None:
            return []

        result = []
        prev_net: float | None = None
        if months[0] == 1 and (year - 1) in self.sorted_years:
            prev_net = monthly_totals_dict.get((year - 1, 12), {}).get('net', 0.0)

        for m in months:
            entry = monthly_totals_dict.get((year, m), {'net': 0.0, 'profit': 0.0})
            net = entry['net']
            profit = entry['profit']
            metrics = self._build_period_metrics(net=net, profit=profit, prev_net=prev_net)
            metrics['year'] = year
            metrics['month'] = m
            metrics['month_label'] = self.MONTH_NAMES.get(m, str(m))
            result.append(metrics)
            prev_net = net

        return result

    def _flatten_annual_totals(
        self,
        totals_dict: dict[int, dict[str, float]],
        monthly_totals_dict: dict[tuple[int, int], dict[str, float]] | None = None,
    ) -> list[dict[str, Any]]:
        """
        receives annual totals and optional monthly aggregates keyed by year and month tuples.
        returns an ordered list of annual metric dictionaries with attached expanded monthly breakdowns.
        raises keyerror if a sorted year is absent from the provided annual totals dictionary.
        """
        result = []
        prev_net = None

        for y in self.sorted_years:
            net = totals_dict[y]['net']
            profit = totals_dict[y]['profit']
            metrics = self._build_period_metrics(net=net, profit=profit, prev_net=prev_net)
            is_expanded = y in self.expanded_years
            metrics['year'] = y
            metrics['is_expanded'] = is_expanded
            metrics['months'] = (
                self._flatten_monthly_totals(y, monthly_totals_dict)
                if is_expanded
                else []
            )
            result.append(metrics)
            prev_net = net

        return result

    def get_level_1_queryset(self) -> QuerySet:
        """
        receives no parameters and aggregates net sales for level 1 entities in the configured dimension.
        returns a django queryset of distinct level 1 identifiers ordered by total net sales descending.
        raises fielderror or databaseerror if the dimension field lookup or database aggregation fails.
        """
        l1_id = self.l1_id_field

        return (
            self.queryset.values(l1_id)
            .annotate(total_overall=Sum('net_amount'))
            .filter(total_overall__gt=0)
            .order_by('-total_overall')
        )

    def get_level_1_items(self, top_l1_ids: list[Any]) -> list[dict[str, Any]]:
        """
        receives a list of level 1 entity identifiers for the current page.
        returns a list of dictionaries with entity metadata and flattened annual sales totals.
        raises databaseerror or keyerror if entity lookup or dimension configuration fails.
        """
        if not top_l1_ids:
            return []

        l1_id = self.l1_id_field
        l1_model = self.dimension_config['l1_model']
        depth = self.dimension_config['depth']

        data_list = (
            self.queryset
            .filter(**{f'{l1_id}__in': top_l1_ids})
            .values(l1_id, 'sale_date__year')
            .annotate(
                total_net=Sum('net_amount'),
                total_profit=Sum('profit'),
            )
            .order_by()
        )

        l1_names = dict(
            l1_model.objects.filter(id__in=top_l1_ids).values_list('id', 'name')
        )

        totals_map: dict[Any, dict[int, dict[str, float]]] = {
            cid: self._init_annual_totals() for cid in top_l1_ids
        }

        for row in data_list:
            k1_id = row.get(l1_id)
            y = row.get('sale_date__year')
            net = float(row.get('total_net') or 0.0)
            profit = float(row.get('total_profit') or 0.0)

            if y in self.sorted_years and k1_id in totals_map:
                totals_map[k1_id][y]['net'] += net
                totals_map[k1_id][y]['profit'] += profit

        monthly_totals_map: dict[Any, dict[tuple[int, int], dict[str, float]]] | None = None
        if self.expanded_years:
            monthly_totals_map = {
                cid: self._init_monthly_totals() for cid in top_l1_ids
            }
            monthly_data = (
                self.queryset
                .filter(**{f'{l1_id}__in': top_l1_ids})
                .filter(self._build_monthly_period_q())
                .values(l1_id, 'sale_date__year', 'sale_date__month')
                .annotate(
                    total_net=Sum('net_amount'),
                    total_profit=Sum('profit'),
                )
                .order_by()
            )
            for row in monthly_data:
                k1_id = row.get(l1_id)
                period_key = (row.get('sale_date__year'), row.get('sale_date__month'))
                if k1_id in monthly_totals_map and period_key in monthly_totals_map[k1_id]:
                    monthly_totals_map[k1_id][period_key]['net'] += float(row.get('total_net') or 0.0)
                    monthly_totals_map[k1_id][period_key]['profit'] += float(row.get('total_profit') or 0.0)

        result = []
        is_route = 'route' in l1_id and l1_model == Route
        is_customer = 'customer' in l1_id and l1_model == Customer
        is_product = 'product' in l1_id and l1_model == Product
        is_class = l1_model == ProductClass
        is_management = l1_model == BusinessUnit
        is_customer_type = l1_model == CustomerType

        for k1_id in top_l1_ids:
            name = l1_names.get(k1_id) or 'Sin registro'
            node_id = f"n1_{k1_id}"
            result.append({
                'id': k1_id,
                'name': name,
                'is_route': is_route,
                'is_customer': is_customer,
                'is_product': is_product,
                'is_class': is_class,
                'is_management': is_management,
                'is_customer_type': is_customer_type,
                'level': 1,
                'next_level': 2,
                'depth': depth,
                'has_children': depth > 1,
                'node_id': node_id,
                'l1_id': k1_id,
                'totals': self._flatten_annual_totals(
                    totals_map[k1_id],
                    monthly_totals_map[k1_id] if monthly_totals_map else None,
                ),
            })

        return result

    def get_level_children(self, target_level: int, parent_filters: dict[str, Any]) -> list[dict[str, Any]]:
        """
        receives a target hierarchy level integer and a parent filters dictionary.
        returns a list of child node dictionaries with annual totals and an optional aggregated other row.
        raises keyerror or databaseerror if the target level configuration or transaction query fails.
        """
        depth = self.dimension_config['depth']
        if target_level > depth:
            return []

        target_id_field = self.dimension_config[f'l{target_level}_id']
        target_model = self.dimension_config[f'l{target_level}_model']

        tx_filters = {}
        for lvl in range(1, target_level):
            parent_val = parent_filters.get(f'l{lvl}_id')
            if parent_val is not None and str(parent_val).strip() != '' and str(parent_val) != 'otros':
                field_name = self.dimension_config[f'l{lvl}_id']
                tx_filters[field_name] = parent_val

        data_list = (
            self.queryset
            .filter(**tx_filters)
            .values(target_id_field, 'sale_date__year')
            .annotate(
                total_net=Sum('net_amount'),
                total_profit=Sum('profit'),
            )
            .order_by()
        )

        child_totals: dict[Any, dict[int, dict[str, float]]] = defaultdict(self._init_annual_totals)
        child_net_sum: dict[Any, float] = defaultdict(float)

        for row in data_list:
            c_id = row.get(target_id_field)
            if c_id is None:
                continue
            y = row.get('sale_date__year')
            net = float(row.get('total_net') or 0.0)
            profit = float(row.get('total_profit') or 0.0)

            if y in self.sorted_years:
                child_totals[c_id][y]['net'] += net
                child_totals[c_id][y]['profit'] += profit
                child_net_sum[c_id] += net

        child_monthly_totals: dict[Any, dict[tuple[int, int], dict[str, float]]] | None = None
        if self.expanded_years:
            child_monthly_totals = defaultdict(self._init_monthly_totals)
            monthly_data = (
                self.queryset
                .filter(**tx_filters)
                .filter(self._build_monthly_period_q())
                .values(target_id_field, 'sale_date__year', 'sale_date__month')
                .annotate(
                    total_net=Sum('net_amount'),
                    total_profit=Sum('profit'),
                )
                .order_by()
            )
            for row in monthly_data:
                c_id = row.get(target_id_field)
                if c_id is None:
                    continue
                period_key = (row.get('sale_date__year'), row.get('sale_date__month'))
                if period_key in child_monthly_totals[c_id]:
                    child_monthly_totals[c_id][period_key]['net'] += float(row.get('total_net') or 0.0)
                    child_monthly_totals[c_id][period_key]['profit'] += float(row.get('total_profit') or 0.0)

        sorted_children = sorted(child_net_sum.items(), key=lambda x: x[1], reverse=True)

        if target_level == 2:
            limit = 100 if depth >= 3 else 50
        elif target_level == 3:
            limit = 50
        elif target_level == 4:
            limit = 50 if depth >= 5 else 25
        else:
            limit = 25

        top_pairs = sorted_children[:limit]
        other_pairs = sorted_children[limit:]

        top_ids = [c_id for c_id, _ in top_pairs]
        target_names = dict(
            target_model.objects.filter(id__in=top_ids).values_list('id', 'name')
        )

        is_route = 'route' in target_id_field and target_model == Route
        is_customer = 'customer' in target_id_field and target_model == Customer
        is_product = 'product' in target_id_field and target_model == Product
        is_class = target_model == ProductClass
        is_management = target_model == BusinessUnit
        is_customer_type = target_model == CustomerType

        parent_node_id = parent_filters.get('parent_node_id', '')

        def _build_ancestor_classes(p_node_id: str) -> str:
            if not p_node_id:
                return ''
            parts = p_node_id.split('_')
            classes = []
            for i in range(2, len(parts) + 1):
                prefix = '_'.join(parts[:i])
                classes.append(f'child-{prefix}')
            return ' '.join(classes)

        ancestor_classes = _build_ancestor_classes(parent_node_id)
        result = []

        for c_id, _ in top_pairs:
            name = target_names.get(c_id) or 'Sin registro'
            node_id = f"{parent_node_id}_{c_id}" if parent_node_id else f"n{target_level}_{c_id}"

            item_data = {
                'id': c_id,
                'name': name,
                'is_route': is_route,
                'is_customer': is_customer,
                'is_product': is_product,
                'is_class': is_class,
                'is_management': is_management,
                'is_customer_type': is_customer_type,
                'level': target_level,
                'next_level': target_level + 1,
                'depth': depth,
                'has_children': target_level < depth,
                'node_id': node_id,
                'parent_node_id': parent_node_id,
                'ancestor_classes': ancestor_classes,
                'l1_id': parent_filters.get('l1_id'),
                'totals': self._flatten_annual_totals(
                    child_totals[c_id],
                    child_monthly_totals[c_id] if child_monthly_totals is not None else None,
                ),
            }
            if target_level >= 2:
                item_data['l2_id'] = c_id if target_level == 2 else parent_filters.get('l2_id')
            if target_level >= 3:
                item_data['l3_id'] = c_id if target_level == 3 else parent_filters.get('l3_id')
            if target_level >= 4:
                item_data['l4_id'] = c_id if target_level == 4 else parent_filters.get('l4_id')

            result.append(item_data)

        if other_pairs:
            other_totals = self._init_annual_totals()
            other_monthly_totals = (
                self._init_monthly_totals() if child_monthly_totals is not None else None
            )
            for o_id, _ in other_pairs:
                self._add_annual_totals(other_totals, child_totals[o_id])
                if other_monthly_totals is not None:
                    self._add_monthly_totals(other_monthly_totals, child_monthly_totals[o_id])

            label_otros = (
                'OTROS PRODUCTOS'
                if 'product' in target_id_field
                else 'OTROS REGISTROS'
            )
            node_id = f"{parent_node_id}_otros" if parent_node_id else f"n{target_level}_otros"
            result.append({
                'id': 'otros',
                'name': label_otros,
                'is_route': False,
                'is_customer': False,
                'is_product': is_product,
                'is_class': is_class,
                'is_management': is_management,
                'is_customer_type': is_customer_type,
                'level': target_level,
                'next_level': target_level + 1,
                'depth': depth,
                'has_children': False,
                'node_id': node_id,
                'parent_node_id': parent_node_id,
                'ancestor_classes': ancestor_classes,
                'totals': self._flatten_annual_totals(other_totals, other_monthly_totals),
            })

        return result

    def get_pivot_data(self, top_l1_ids: list[Any]) -> dict[str, Any]:
        if not top_l1_ids:
            return {}

        depth = self.dimension_config.get('depth', 3)
        l1_id = self.dimension_config['l1_id']
        l2_id = self.dimension_config['l2_id']

        if depth == 4:
            l3_id = self.dimension_config['l3_id']
            l4_id = self.dimension_config['l4_id']
            group_fields = [l1_id, l2_id, l3_id, l4_id, 'sale_date__year']
        elif depth == 3:
            l3_id = self.dimension_config['l3_id']
            l4_id = None
            group_fields = [l1_id, l2_id, l3_id, 'sale_date__year']
        else:
            l3_id = None
            l4_id = None
            group_fields = [l1_id, l2_id, 'sale_date__year']

        data_list = list(
            self.queryset.filter(**{f'{l1_id}__in': top_l1_ids})
            .values(*group_fields)
            .annotate(
                total_net=Sum('net_amount'),
                total_profit=Sum('profit'),
            )
            .order_by()
        )

        l1_model = self.dimension_config['l1_model']
        l2_model = self.dimension_config['l2_model']

        l1_names = dict(
            l1_model.objects.filter(id__in=top_l1_ids).values_list('id', 'name')
        )

        l2_ids = list(set(r[l2_id] for r in data_list if r[l2_id] is not None))
        l2_names = dict(
            l2_model.objects.filter(id__in=l2_ids).values_list('id', 'name')
        )

        if depth >= 3 and l3_id:
            l3_model = self.dimension_config['l3_model']
            l3_ids = list(set(r[l3_id] for r in data_list if r[l3_id] is not None))
            l3_names = dict(
                l3_model.objects.filter(id__in=l3_ids).values_list('id', 'name')
            )
        else:
            l3_names = {}

        if depth >= 4 and l4_id:
            l4_model = self.dimension_config['l4_model']
            l4_ids = list(set(r[l4_id] for r in data_list if r[l4_id] is not None))
            l4_names = dict(
                l4_model.objects.filter(id__in=l4_ids).values_list('id', 'name')
            )
        else:
            l4_names = {}

        raw_pivot: dict[Any, Any] = {}

        if depth == 4:
            for row in data_list:
                k1_id = row.get(l1_id)
                k2_id = row.get(l2_id)
                k3_id = row.get(l3_id)
                k4_id = row.get(l4_id)

                y = row.get('sale_date__year')
                net = float(row.get('total_net') or 0.0)
                profit = float(row.get('total_profit') or 0.0)

                if y not in self.sorted_years:
                    continue

                if k1_id not in raw_pivot:
                    raw_pivot[k1_id] = {
                        'id': k1_id,
                        'name': l1_names.get(k1_id) or 'Sin registro',
                        't_o': 0.0,
                        'totals': self._init_annual_totals(),
                        'children': {},
                    }
                raw_pivot[k1_id]['t_o'] += net
                raw_pivot[k1_id]['totals'][y]['net'] += net
                raw_pivot[k1_id]['totals'][y]['profit'] += profit

                l1_children = raw_pivot[k1_id]['children']
                if k2_id not in l1_children:
                    l1_children[k2_id] = {
                        'id': k2_id,
                        'name': l2_names.get(k2_id) or 'Sin registro',
                        't_o': 0.0,
                        'totals': self._init_annual_totals(),
                        'children': {},
                    }
                l1_children[k2_id]['t_o'] += net
                l1_children[k2_id]['totals'][y]['net'] += net
                l1_children[k2_id]['totals'][y]['profit'] += profit

                l2_children = l1_children[k2_id]['children']
                if k3_id not in l2_children:
                    l2_children[k3_id] = {
                        'id': k3_id,
                        'name': l3_names.get(k3_id) or 'Sin registro',
                        't_o': 0.0,
                        'totals': self._init_annual_totals(),
                        'children': {},
                    }
                l2_children[k3_id]['t_o'] += net
                l2_children[k3_id]['totals'][y]['net'] += net
                l2_children[k3_id]['totals'][y]['profit'] += profit

                l3_children = l2_children[k3_id]['children']
                if k4_id not in l3_children:
                    l3_children[k4_id] = {
                        'id': k4_id,
                        'name': l4_names.get(k4_id) or 'Sin registro',
                        't_o': 0.0,
                        'totals': self._init_annual_totals(),
                    }
                l3_children[k4_id]['t_o'] += net
                l3_children[k4_id]['totals'][y]['net'] += net
                l3_children[k4_id]['totals'][y]['profit'] += profit

            final_pivot: dict[str, Any] = {}
            TOP_L2 = 100
            TOP_L3 = 50
            TOP_L4 = 25

            sorted_l1 = sorted(
                raw_pivot.items(), key=lambda x: x[1]['t_o'], reverse=True
            )
            for k1_id, l1_data in sorted_l1:
                l1_entry = {
                    'id': l1_data['id'],
                    'name': l1_data['name'],
                    'totals': self._flatten_annual_totals(l1_data['totals']),
                    'children': {},
                }

                sorted_l2 = sorted(
                    l1_data['children'].items(),
                    key=lambda x: x[1]['t_o'],
                    reverse=True,
                )
                for k2_id, l2_data in sorted_l2[:TOP_L2]:
                    l2_entry = {
                        'id': l2_data['id'],
                        'name': l2_data['name'],
                        'totals': self._flatten_annual_totals(l2_data['totals']),
                        'children': {},
                    }

                    sorted_l3 = sorted(
                        l2_data['children'].items(),
                        key=lambda x: x[1]['t_o'],
                        reverse=True,
                    )
                    for k3_id, l3_data in sorted_l3[:TOP_L3]:
                        l3_entry = {
                            'id': l3_data['id'],
                            'name': l3_data['name'],
                            'totals': self._flatten_annual_totals(l3_data['totals']),
                            'children': {},
                        }

                        sorted_l4 = sorted(
                            l3_data['children'].items(),
                            key=lambda x: x[1]['t_o'],
                            reverse=True,
                        )
                        for k4_id, l4_data in sorted_l4[:TOP_L4]:
                            l3_entry['children'][f'{k4_id}'] = {
                                'id': l4_data['id'],
                                'name': l4_data['name'],
                                'totals': self._flatten_annual_totals(l4_data['totals']),
                            }

                        otros_l4 = sorted_l4[TOP_L4:]
                        if otros_l4:
                            o_totals = self._init_annual_totals()
                            for _, ol4_data in otros_l4:
                                self._add_annual_totals(o_totals, ol4_data['totals'])
                            l4_label_otros = (
                                'OTROS PRODUCTOS'
                                if 'product' in self.dimension_config['l4_id']
                                else 'OTROS REGISTROS'
                            )
                            l3_entry['children']['otros_l4'] = {
                                'id': 'otros',
                                'name': l4_label_otros,
                                'totals': self._flatten_annual_totals(o_totals),
                            }

                        l2_entry['children'][f'{k3_id}'] = l3_entry

                    l1_entry['children'][f'{k2_id}'] = l2_entry

                final_pivot[f'{k1_id}'] = l1_entry

            return final_pivot

        elif depth == 3:
            for row in data_list:
                k1_id = row.get(l1_id)
                k2_id = row.get(l2_id)
                k3_id = row.get(l3_id)

                y = row.get('sale_date__year')
                net = float(row.get('total_net') or 0.0)
                profit = float(row.get('total_profit') or 0.0)

                if y not in self.sorted_years:
                    continue

                if k1_id not in raw_pivot:
                    raw_pivot[k1_id] = {
                        'id': k1_id,
                        'name': l1_names.get(k1_id) or 'Sin registro',
                        't_o': 0.0,
                        'totals': self._init_annual_totals(),
                        'children': {},
                    }
                raw_pivot[k1_id]['t_o'] += net
                raw_pivot[k1_id]['totals'][y]['net'] += net
                raw_pivot[k1_id]['totals'][y]['profit'] += profit

                l1_children = raw_pivot[k1_id]['children']
                if k2_id not in l1_children:
                    l1_children[k2_id] = {
                        'id': k2_id,
                        'name': l2_names.get(k2_id) or 'Sin registro',
                        't_o': 0.0,
                        'totals': self._init_annual_totals(),
                        'children': {},
                    }
                l1_children[k2_id]['t_o'] += net
                l1_children[k2_id]['totals'][y]['net'] += net
                l1_children[k2_id]['totals'][y]['profit'] += profit

                l2_children = l1_children[k2_id]['children']
                if k3_id not in l2_children:
                    l2_children[k3_id] = {
                        'id': k3_id,
                        'name': l3_names.get(k3_id) or 'Sin registro',
                        't_o': 0.0,
                        'totals': self._init_annual_totals(),
                    }
                l2_children[k3_id]['t_o'] += net
                l2_children[k3_id]['totals'][y]['net'] += net
                l2_children[k3_id]['totals'][y]['profit'] += profit

            final_pivot: dict[str, Any] = {}
            TOP_L2 = 100
            TOP_L3 = 50

            sorted_l1 = sorted(
                raw_pivot.items(), key=lambda x: x[1]['t_o'], reverse=True
            )
            for k1_id, l1_data in sorted_l1:
                l1_entry = {
                    'id': l1_data['id'],
                    'name': l1_data['name'],
                    'totals': self._flatten_annual_totals(l1_data['totals']),
                    'children': {},
                }

                sorted_l2 = sorted(
                    l1_data['children'].items(),
                    key=lambda x: x[1]['t_o'],
                    reverse=True,
                )
                for k2_id, l2_data in sorted_l2[:TOP_L2]:
                    l2_entry = {
                        'id': l2_data['id'],
                        'name': l2_data['name'],
                        'totals': self._flatten_annual_totals(l2_data['totals']),
                        'children': {},
                    }

                    sorted_l3 = sorted(
                        l2_data['children'].items(),
                        key=lambda x: x[1]['t_o'],
                        reverse=True,
                    )
                    for k3_id, l3_data in sorted_l3[:TOP_L3]:
                        l2_entry['children'][f'{k3_id}'] = {
                            'id': l3_data['id'],
                            'name': l3_data['name'],
                            'totals': self._flatten_annual_totals(l3_data['totals']),
                        }

                    otros_l3 = sorted_l3[TOP_L3:]
                    if otros_l3:
                        o_totals = self._init_annual_totals()
                        for _, ol3_data in otros_l3:
                            self._add_annual_totals(o_totals, ol3_data['totals'])
                        l3_label_otros = (
                            'OTROS PRODUCTOS'
                            if 'product' in self.dimension_config['l3_id']
                            else 'OTROS REGISTROS'
                        )
                        l2_entry['children']['otros_l3'] = {
                            'id': 'otros',
                            'name': l3_label_otros,
                            'totals': self._flatten_annual_totals(o_totals),
                        }

                    l1_entry['children'][f'{k2_id}'] = l2_entry

                final_pivot[f'{k1_id}'] = l1_entry

            return final_pivot

        else:
            for row in data_list:
                k1_id = row.get(l1_id)
                k2_id = row.get(l2_id)

                y = row.get('sale_date__year')
                net = float(row.get('total_net') or 0.0)
                profit = float(row.get('total_profit') or 0.0)

                if y not in self.sorted_years:
                    continue

                if k1_id not in raw_pivot:
                    raw_pivot[k1_id] = {
                        'id': k1_id,
                        'name': l1_names.get(k1_id) or 'Sin registro',
                        't_o': 0.0,
                        'totals': self._init_annual_totals(),
                        'children': {},
                    }
                raw_pivot[k1_id]['t_o'] += net
                raw_pivot[k1_id]['totals'][y]['net'] += net
                raw_pivot[k1_id]['totals'][y]['profit'] += profit

                l1_children = raw_pivot[k1_id]['children']
                if k2_id not in l1_children:
                    l1_children[k2_id] = {
                        'id': k2_id,
                        'name': l2_names.get(k2_id) or 'Sin registro',
                        't_o': 0.0,
                        'totals': self._init_annual_totals(),
                    }
                l1_children[k2_id]['t_o'] += net
                l1_children[k2_id]['totals'][y]['net'] += net
                l1_children[k2_id]['totals'][y]['profit'] += profit

            final_pivot = {}
            TOP_L2 = 50

            sorted_l1 = sorted(
                raw_pivot.items(), key=lambda x: x[1]['t_o'], reverse=True
            )
            for k1_id, l1_data in sorted_l1:
                l1_entry = {
                    'id': l1_data['id'],
                    'name': l1_data['name'],
                    'totals': self._flatten_annual_totals(l1_data['totals']),
                    'children': {},
                }

                sorted_l2 = sorted(
                    l1_data['children'].items(),
                    key=lambda x: x[1]['t_o'],
                    reverse=True,
                )
                for k2_id, l2_data in sorted_l2[:TOP_L2]:
                    l1_entry['children'][f'{k2_id}'] = {
                        'id': l2_data['id'],
                        'name': l2_data['name'],
                        'totals': self._flatten_annual_totals(l2_data['totals']),
                    }

                otros_l2 = sorted_l2[TOP_L2:]
                if otros_l2:
                    o_totals = self._init_annual_totals()
                    for _, ol2_data in otros_l2:
                        self._add_annual_totals(o_totals, ol2_data['totals'])

                    l2_label_otros = (
                        'OTROS PRODUCTOS'
                        if 'product' in self.dimension_config['l2_id']
                        else 'OTROS REGISTROS'
                    )
                    l1_entry['children']['otros_l2'] = {
                        'id': 'otros',
                        'name': l2_label_otros,
                        'totals': self._flatten_annual_totals(o_totals),
                    }

                final_pivot[f'{k1_id}'] = l1_entry

            return final_pivot


@dataclass
class YearlySaleBreakdownExports:
    breakdown_service: YearlySaleBreakdownService

    def _resolve_export_months_by_year(
        self, years: list[int], max_month_by_year: dict[int, int]
    ) -> dict[int, list[int]]:
        """
        receives sorted year integers and a mapping of maximum transaction month per year.
        returns a dictionary mapping each year to its ordered list of export month integers.
        raises no errors and honors selected month filters when present in cleaned_data.
        """
        cleaned_data = self.breakdown_service.cleaned_data
        selected_months = cleaned_data.get('months') if cleaned_data else None
        if selected_months:
            month_ints = sorted({
                int(m) for m in selected_months
                if str(m).isdigit() and 1 <= int(m) <= 12
            })
            if month_ints:
                return {y: list(month_ints) for y in years}

        return {
            y: list(range(1, max_month_by_year[y] + 1)) if y in max_month_by_year else []
            for y in years
        }

    def _append_period_export_values(
        self,
        row_data: list[Any],
        net: float,
        profit: float,
        prev_net: float | None,
        is_seller: bool,
    ) -> None:
        """
        receives an output row list, period net and profit amounts, optional prior net, and seller flag.
        returns none after appending rounded net, optional profit for non sellers, growth, and margin fields.
        raises typeerror if non numeric values are provided for net or profit calculations.
        """
        metrics = self.breakdown_service._build_period_metrics(
            net=net,
            profit=profit,
            prev_net=prev_net,
        )
        if is_seller:
            row_data.extend([metrics['net'], metrics['growth'], metrics['margin_label']])
        else:
            row_data.extend([
                metrics['net'],
                metrics['profit'],
                metrics['growth'],
                metrics['margin'],
                metrics['margin_label'],
            ])

    def _build_export_dataset(
        self, is_seller: bool = False
    ) -> tuple[list[str], list[list[Any]], list[str]]:
        """
        receives a boolean indicating whether seller margin rules apply to the export columns.
        returns a tuple with annual and monthly headers, ordered flat rows, and column type markers.
        raises databaseerror or keyerror if queryset aggregation or dimension lookup fails.
        """
        config = self.breakdown_service.dimension_config
        depth = config['depth']
        years = self.breakdown_service.sorted_years
        years_set = set(years)

        level_keys = [config[f'l{i}_id'] for i in range(1, depth + 1)]
        group_fields = [*level_keys, 'sale_date__year', 'sale_date__month']

        data_list = (
            self.breakdown_service.queryset
            .values(*group_fields)
            .annotate(
                total_net=Sum('net_amount'),
                total_profit=Sum('profit'),
            )
            .order_by(*level_keys)
        )

        combos: dict[tuple, dict[int, dict[str, float]]] = defaultdict(
            lambda: {y: {'net': 0.0, 'profit': 0.0} for y in years}
        )
        monthly_combos: dict[tuple, dict[tuple[int, int], dict[str, float]]] = defaultdict(dict)
        combo_total_net: dict[tuple, float] = defaultdict(float)
        level_ids = {i: set() for i in range(1, depth + 1)}
        max_month_by_year: dict[int, int] = {}

        for row in data_list:
            combo_key = tuple(row[k] for k in level_keys)
            y = row['sale_date__year']
            m = row['sale_date__month']
            if y in years_set and m is not None:
                net = float(row['total_net'] or 0.0)
                profit = float(row['total_profit'] or 0.0)
                combos[combo_key][y]['net'] += net
                combos[combo_key][y]['profit'] += profit
                combo_total_net[combo_key] += net

                month_bucket = monthly_combos[combo_key].setdefault(
                    (y, m), {'net': 0.0, 'profit': 0.0}
                )
                month_bucket['net'] += net
                month_bucket['profit'] += profit

                if m > max_month_by_year.get(y, 0):
                    max_month_by_year[y] = m

                for i, k in enumerate(level_keys, start=1):
                    val = row[k]
                    if val is not None:
                        level_ids[i].add(val)

        months_by_year = self._resolve_export_months_by_year(years, max_month_by_year)

        names_map: dict[int, dict[Any, str]] = {}
        customer_assignment_map: dict[str, dict[str, str]] = {}

        for i in range(1, depth + 1):
            model = config[f'l{i}_model']
            ids = level_ids[i]
            if ids:
                names_map[i] = dict(model.objects.filter(id__in=ids).values_list('id', 'name'))
                if model == Customer:
                    today = timezone.localdate()
                    active_assignments = (
                        CustomerAssignment.objects
                        .filter(customer_id__in=ids)
                        .filter(Q(end_date__isnull=True) | Q(end_date__gte=today))
                        .values('customer_id', 'route_id', 'route__name', 'route__business_unit__name')
                    )
                    for assign in active_assignments:
                        cid = assign['customer_id']
                        r_id = assign.get('route_id') or ''
                        r_name = assign.get('route__name') or ''
                        bu_name = assign.get('route__business_unit__name') or ''
                        customer_assignment_map[cid] = {
                            'route_id': str(r_id),
                            'route_name': r_name.strip(),
                            'business_unit': bu_name.strip(),
                        }
            else:
                names_map[i] = {}

        headers: list[str] = []
        column_types: list[str] = []
        for i in range(1, depth + 1):
            model = config[f'l{i}_model']
            label = config[f'l{i}_label']
            if model == Customer:
                headers.extend([
                    'ID Cliente',
                    'Cliente',
                    'ID Ruta Asignada',
                    'Ruta Asignada',
                    'Gerencia de Ruta',
                ])
                column_types.extend(['string', 'string', 'string', 'string', 'string'])
            elif model == BusinessUnit:
                headers.append(label)
                column_types.append('string')
            else:
                headers.extend([f'ID {label}', label])
                column_types.extend(['string', 'string'])

        for y in years:
            headers.append(f'Venta Neta {y}')
            if is_seller:
                headers.extend([f'Crecimiento % {y}', f'Margen {y}'])
                column_types.extend(['float', 'float', 'string'])
            else:
                headers.extend([
                    f'Utilidad {y}',
                    f'Crecimiento % {y}',
                    f'Margen % {y}',
                    f'Clasificación Margen {y}',
                ])
                column_types.extend(['float', 'float', 'float', 'float', 'string'])

            for m in months_by_year.get(y, []):
                month_name = YearlySaleBreakdownService.MONTH_NAMES.get(m, str(m))
                headers.append(f'Venta Neta {month_name} {y}')
                if is_seller:
                    headers.extend([f'Crecimiento % {month_name} {y}', f'Margen {month_name} {y}'])
                    column_types.extend(['float', 'float', 'string'])
                else:
                    headers.extend([
                        f'Utilidad {month_name} {y}',
                        f'Crecimiento % {month_name} {y}',
                        f'Margen % {month_name} {y}',
                        f'Clasificación Margen {month_name} {y}',
                    ])
                    column_types.extend(['float', 'float', 'float', 'float', 'string'])

        sorted_combos = sorted(combos.items(), key=lambda x: combo_total_net[x[0]], reverse=True)
        rows: list[list[Any]] = []

        for combo_key, totals in sorted_combos:
            row_data: list[Any] = []
            for i, val in enumerate(combo_key, start=1):
                model = config[f'l{i}_model']
                val_str = str(val) if val is not None else ''
                name_str = names_map[i].get(val) or ('Sin registro' if val is not None else '')

                if model == Customer:
                    assign = customer_assignment_map.get(val_str, {})
                    r_id = assign.get('route_id', '')
                    r_name = assign.get('route_name', '')
                    bu_name = assign.get('business_unit', '')
                    row_data.extend([
                        val_str,
                        name_str.title() if name_str else '',
                        r_id,
                        r_name.title() if r_name else 'Sin asignación',
                        bu_name.title() if bu_name else 'Sin gerencia',
                    ])
                elif model == BusinessUnit:
                    row_data.append(name_str.title() if name_str else '')
                else:
                    row_data.extend([
                        val_str,
                        name_str.title() if name_str else '',
                    ])

            combo_months = monthly_combos[combo_key]
            prev_net = None
            for y in years:
                net = totals[y]['net']
                profit = totals[y]['profit']
                self._append_period_export_values(
                    row_data=row_data,
                    net=net,
                    profit=profit,
                    prev_net=prev_net,
                    is_seller=is_seller,
                )
                prev_net = net

                year_months = months_by_year.get(y, [])
                prev_month_net: float | None = None
                if year_months and year_months[0] == 1 and (y - 1) in years_set:
                    prev_month_net = combo_months.get((y - 1, 12), {}).get('net', 0.0)

                for m in year_months:
                    m_bucket = combo_months.get((y, m), {'net': 0.0, 'profit': 0.0})
                    m_net = m_bucket['net']
                    m_profit = m_bucket['profit']
                    self._append_period_export_values(
                        row_data=row_data,
                        net=m_net,
                        profit=m_profit,
                        prev_net=prev_month_net,
                        is_seller=is_seller,
                    )
                    prev_month_net = m_net

            rows.append(row_data)

        return headers, rows, column_types

    def export_yearly_sale_breakdown_csv(self, is_seller: bool = False) -> io.BytesIO:
        """
        receives a boolean indicating whether seller margin labels replace numeric margin percentages.
        returns a rewound bytesio buffer containing the utf-8-sig csv export for the active breakdown.
        raises databaseerror or unicodeencodeerror if queryset evaluation or csv encoding fails.
        """
        headers, rows, _ = self._build_export_dataset(is_seller=is_seller)

        buffer = io.BytesIO()
        buffer.write(b'\xef\xbb\xbf')
        text_wrapper = io.TextIOWrapper(buffer, encoding='utf-8', newline='')
        writer = csv.writer(text_wrapper)
        writer.writerow(headers)
        writer.writerows(rows)

        text_wrapper.flush()
        text_wrapper.detach()
        buffer.seek(0)
        return buffer

    def export_yearly_sale_breakdown_json(self, is_seller: bool = False) -> io.BytesIO:
        """
        receives a boolean indicating whether seller margin labels replace numeric margin percentages.
        returns a rewound bytesio buffer containing utf-8 json record objects for the active breakdown.
        raises databaseerror or typeerror if queryset evaluation or json serialization fails.
        """
        headers, rows, _ = self._build_export_dataset(is_seller=is_seller)
        records = [dict(zip(headers, row)) for row in rows]
        payload = json.dumps(records, ensure_ascii=False).encode('utf-8')
        buffer = io.BytesIO(payload)
        buffer.seek(0)
        return buffer

    def export_yearly_sale_breakdown_parquet(self, is_seller: bool = False) -> io.BytesIO:
        """
        receives a boolean indicating whether seller margin labels replace numeric margin percentages.
        returns a rewound bytesio buffer containing a snappy compressed apache parquet columnar table.
        raises databaseerror, valueerror, or arrowinvalid if querying or parquet serialization fails.
        """
        headers, rows, column_types = self._build_export_dataset(is_seller=is_seller)
        arrays = []
        for col_idx, col_type in enumerate(column_types):
            col_values = [row[col_idx] for row in rows]
            arrow_type = pa.float64() if col_type == 'float' else pa.string()
            arrays.append(pa.array(col_values, type=arrow_type))

        table = pa.Table.from_arrays(arrays, names=headers)
        buffer = io.BytesIO()
        pq.write_table(table, buffer, compression='snappy')
        buffer.seek(0)
        return buffer

