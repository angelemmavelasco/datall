import csv
import io
import json
import os
import tempfile
from datetime import date, timedelta
from decimal import Decimal
from unittest.mock import patch
import openpyxl
import pyarrow as pa
import pyarrow.parquet as pq
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core.files.storage import FileSystemStorage
from django.core.management import call_command
from django.db.models import Q, Sum
from django.http import QueryDict
from django.template.loader import render_to_string
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from apps.analytics.filters import (
    CustomerKpisFilter,
    StockBreakdownFilter,
    YearlySaleBreakdownFilter,
)
from apps.analytics.services.yearly_sale_breakdown import (
    YearlySaleBreakdownExports,
    YearlySaleBreakdownService,
)
from apps.analytics.services.stock_breakdown import (
    StockBreakdownService,
    StockBreakdownExports,
)
from apps.analytics.services.customer_kpis import (
    CustomerKpisService,
    CustomerProfileService,
    CustomerKpisExports,
)
from apps.analytics.management.commands.benchmark_yearly_sale_exports import run_export_benchmark
from apps.analytics.tasks import generate_yearly_sale_breakdown_report_task
from apps.analytics.views import _build_year_columns_context, _parse_expanded_years
from apps.core.models import GeneratedReport
from apps.customers.models import Customer, CustomerAssignment, CustomerType, CustomerAgreement, CommercialBenefit, AccountsReceivable
from apps.human_resources.models import BusinessUnit
from apps.products.models import Product, ProductClass, ProductCategory, Stock
from apps.sales.models import Route, RouteType, SaleChannel, SaleTransaction, UserRouteAccess, Warehouse
from apps.sales.services.sale_transactions import SaleTransactionsService

User = get_user_model()


class YearlySaleBreakdownAggregatesTestCase(TestCase):
    """
    validates yearly sale breakdown service, filters, and export methods against direct database aggregates.
    receives test fixtures configured in setuptestdata and verifies expected totals and export outputs.
    raises assertionerror if service or export outputs diverge from database sums.
    """

    @classmethod
    def setUpTestData(cls):
        
        cls.user = User.objects.create_user(
            username='analytics_admin',
            email='admin@datall.local',
            is_superuser=True,
            is_staff=True,
        )

        
        cls.region_north = BusinessUnit.objects.create(
            id='reg_norte',
            name='Región Norte',
            business_unit_type=BusinessUnit.BusinessUnitTypeChoices.REGION,
        )
        cls.region_south = BusinessUnit.objects.create(
            id='reg_sur',
            name='Región Sur',
            business_unit_type=BusinessUnit.BusinessUnitTypeChoices.REGION,
        )

        cls.bu_1 = BusinessUnit.objects.create(
            id='bu_monterrey',
            name='Gerencia Monterrey',
            business_unit_type=BusinessUnit.BusinessUnitTypeChoices.UNIT,
            parent=cls.region_north,
        )
        cls.bu_2 = BusinessUnit.objects.create(
            id='bu_guadalajara',
            name='Gerencia Guadalajara',
            business_unit_type=BusinessUnit.BusinessUnitTypeChoices.UNIT,
            parent=cls.region_south,
        )

        
        cls.route_type = RouteType.objects.create(id='rt_std', name='Preventa')
        cls.sale_channel = SaleChannel.objects.create(id='sc_trad', name='Tradicional')
        cls.warehouse = Warehouse.objects.create(id='wh_main', name='Almacén Central')

        cls.route_a = Route.objects.create(
            id='R-101',
            name='Ruta 101',
            business_unit=cls.bu_1,
            route_type=cls.route_type,
            sale_channel=cls.sale_channel,
            is_active=True,
        )
        cls.route_b = Route.objects.create(
            id='R-102',
            name='Ruta 102',
            business_unit=cls.bu_2,
            route_type=cls.route_type,
            sale_channel=cls.sale_channel,
            is_active=True,
        )

        
        cls.category = ProductCategory.objects.create(id='cat_farma', name='Farmacéuticos')
        cls.class_analgesic = ProductClass.objects.create(
            id='pc_analg', name='Analgésicos', product_category=cls.category
        )
        cls.class_antibiotic = ProductClass.objects.create(
            id='pc_antib', name='Antibióticos', product_category=cls.category
        )

        cls.prod_paracetamol = Product.objects.create(
            id='P-001', name='Paracetamol 500mg', product_class=cls.class_analgesic
        )
        cls.prod_ibuprofen = Product.objects.create(
            id='P-002', name='Ibuprofeno 400mg', product_class=cls.class_analgesic
        )
        cls.prod_amoxicillin = Product.objects.create(
            id='P-003', name='Amoxicilina 500mg', product_class=cls.class_antibiotic
        )

        
        cls.customer_type = CustomerType.objects.create(id='ct_ind', name='Independiente')

        cls.customer_1 = Customer.objects.create(
            id='C-001',
            name='Farmacia San José',
            registration_date=date(2023, 1, 1),
            customer_type=cls.customer_type,
        )
        cls.customer_2 = Customer.objects.create(
            id='C-002',
            name='Farmacia El Ahorro',
            registration_date=date(2023, 1, 1),
            customer_type=cls.customer_type,
        )
        cls.customer_3 = Customer.objects.create(
            id='C-003',
            name='Farmacia Moderna',
            registration_date=date(2023, 1, 1),
            customer_type=cls.customer_type,
        )

        
        CustomerAssignment.objects.create(
            customer=cls.customer_1,
            route=cls.route_b,
            start_date=date(2024, 1, 1),
            end_date=date(2024, 12, 31),
        )
        CustomerAssignment.objects.create(
            customer=cls.customer_1,
            route=cls.route_a,
            start_date=date(2025, 1, 1),
            end_date=None,  
        )

        
        CustomerAssignment.objects.create(
            customer=cls.customer_2,
            route=cls.route_a,
            start_date=date(2024, 1, 1),
            end_date=date(2024, 12, 31),
        )

        
        CustomerAssignment.objects.create(
            customer=cls.customer_3,
            route=cls.route_b,
            start_date=date(2024, 1, 1),
            end_date=None,  
        )

        
        
        cls.tx1 = SaleTransaction.objects.create(
            doc_id='FAC-1001',
            sale_date=date(2024, 3, 15),
            customer=cls.customer_1,
            route=cls.route_b,
            warehouse=cls.warehouse,
            product_class=cls.class_analgesic,
            product=cls.prod_paracetamol,
            net_amount=Decimal('10000.00'),
            profit=Decimal('2000.00'),
            cost=Decimal('8000.00'),
            gross_amount=Decimal('11600.00'),
            quantity=Decimal('100.00'),
        )
        cls.tx2 = SaleTransaction.objects.create(
            doc_id='FAC-1002',
            sale_date=date(2024, 8, 20),
            customer=cls.customer_1,
            route=cls.route_b,
            warehouse=cls.warehouse,
            product_class=cls.class_antibiotic,
            product=cls.prod_amoxicillin,
            net_amount=Decimal('6000.00'),
            profit=Decimal('1500.00'),
            cost=Decimal('4500.00'),
            gross_amount=Decimal('6960.00'),
            quantity=Decimal('50.00'),
        )

        
        cls.tx3 = SaleTransaction.objects.create(
            doc_id='FAC-1003',
            sale_date=date(2025, 2, 10),
            customer=cls.customer_1,
            route=cls.route_a,
            warehouse=cls.warehouse,
            product_class=cls.class_analgesic,
            product=cls.prod_ibuprofen,
            net_amount=Decimal('15000.00'),
            profit=Decimal('3500.00'),
            cost=Decimal('11500.00'),
            gross_amount=Decimal('17400.00'),
            quantity=Decimal('120.00'),
        )

        
        cls.tx4 = SaleTransaction.objects.create(
            doc_id='FAC-2001',
            sale_date=date(2024, 5, 12),
            customer=cls.customer_2,
            route=cls.route_a,
            warehouse=cls.warehouse,
            product_class=cls.class_analgesic,
            product=cls.prod_paracetamol,
            net_amount=Decimal('5000.00'),
            profit=Decimal('1000.00'),
            cost=Decimal('4000.00'),
            gross_amount=Decimal('5800.00'),
            quantity=Decimal('50.00'),
        )

        
        cls.tx5 = SaleTransaction.objects.create(
            doc_id='FAC-3001',
            sale_date=date(2025, 4, 18),
            customer=cls.customer_3,
            route=cls.route_b,
            warehouse=cls.warehouse,
            product_class=cls.class_antibiotic,
            product=cls.prod_amoxicillin,
            net_amount=Decimal('8000.00'),
            profit=Decimal('1600.00'),
            cost=Decimal('6400.00'),
            gross_amount=Decimal('9280.00'),
            quantity=Decimal('80.00'),
        )

    def test_customer_dimension_aggregates_vs_db_raw(self):
        """
        receives no parameters and verifies customer dimension aggregation under an active route filter.
        returns none after asserting level 1 totals match direct database sums for active customers only.
        raises assertionerror if inactive customers leak in or totals differ from database aggregates.
        """
        today = timezone.localdate()
        tx_service = SaleTransactionsService(user=self.user)
        base_tx_qs = tx_service.read_transactions_by_allowed_customers()

        filter_set = YearlySaleBreakdownFilter(
            data={'dimension': 'customer_productclass_product', 'route': [self.route_a.id]},
            queryset=base_tx_qs,
        )
        self.assertTrue(filter_set.is_valid(), filter_set.errors)
        filtered_qs = filter_set.qs

        service = YearlySaleBreakdownService(
            queryset=filtered_qs,
            dimension='customer_productclass_product',
            user=self.user,
            cleaned_data=filter_set.form.cleaned_data,
        )

        
        active_customer_ids = list(
            CustomerAssignment.objects.filter(route=self.route_a)
            .filter(Q(end_date__isnull=True) | Q(end_date__gte=today))
            .values_list('customer_id', flat=True)
        )
        self.assertEqual(active_customer_ids, [self.customer_1.id])

        db_aggregates = SaleTransaction.objects.filter(
            customer_id__in=active_customer_ids
        ).aggregate(
            net_total=Sum('net_amount'),
            profit_total=Sum('profit'),
        )

        
        l1_qs = service.get_level_1_queryset()
        l1_ids = [item['customer_id'] for item in l1_qs]
        self.assertEqual(l1_ids, [self.customer_1.id])

        items = service.get_level_1_items(l1_ids)
        self.assertEqual(len(items), 1)

        c1_item = items[0]
        self.assertEqual(c1_item['id'], self.customer_1.id)

        totals_by_year = {t['year']: t for t in c1_item['totals']}

        
        for year in [2024, 2025]:
            db_year = SaleTransaction.objects.filter(
                customer=self.customer_1, sale_date__year=year
            ).aggregate(net=Sum('net_amount'), profit=Sum('profit'))
            expected_net = float(db_year['net'] or 0.0)
            expected_profit = float(db_year['profit'] or 0.0)

            actual_net = totals_by_year[year]['net']
            actual_profit = totals_by_year[year]['profit']

            self.assertAlmostEqual(actual_net, expected_net, places=2)
            self.assertAlmostEqual(actual_profit, expected_profit, places=2)

        
        total_service_net = sum(t['net'] for t in c1_item['totals'])
        total_service_profit = sum(t['profit'] for t in c1_item['totals'])
        self.assertAlmostEqual(total_service_net, float(db_aggregates['net_total']), places=2)
        self.assertAlmostEqual(total_service_profit, float(db_aggregates['profit_total']), places=2)

    def test_level_children_aggregates_vs_db_raw(self):
        """
        receives no parameters and validates level 2 product class and level 3 product child breakdowns.
        returns none after asserting child annual totals match direct database aggregates.
        raises assertionerror if child counts or aggregated values do not match database sums.
        """
        tx_service = SaleTransactionsService(user=self.user)
        base_tx_qs = tx_service.read_transactions_by_allowed_customers()

        filter_set = YearlySaleBreakdownFilter(
            data={'dimension': 'customer_productclass_product', 'route': [self.route_a.id]},
            queryset=base_tx_qs,
        )
        self.assertTrue(filter_set.is_valid(), filter_set.errors)

        service = YearlySaleBreakdownService(
            queryset=filter_set.qs,
            dimension='customer_productclass_product',
            user=self.user,
            cleaned_data=filter_set.form.cleaned_data,
        )

        
        l2_children = service.get_level_children(
            target_level=2,
            parent_filters={'l1_id': self.customer_1.id, 'parent_node_id': f'n1_{self.customer_1.id}'},
        )
        self.assertEqual(len(l2_children), 2)  

        for child in l2_children:
            pc_id = child['id']
            totals_by_year = {t['year']: t for t in child['totals']}

            for year in [2024, 2025]:
                db_pc_year = SaleTransaction.objects.filter(
                    customer=self.customer_1,
                    product_class_id=pc_id,
                    sale_date__year=year,
                ).aggregate(net=Sum('net_amount'), profit=Sum('profit'))

                expected_net = float(db_pc_year['net'] or 0.0)
                expected_profit = float(db_pc_year['profit'] or 0.0)

                self.assertAlmostEqual(totals_by_year[year]['net'], expected_net, places=2)
                self.assertAlmostEqual(totals_by_year[year]['profit'], expected_profit, places=2)

        
        l3_children = service.get_level_children(
            target_level=3,
            parent_filters={
                'l1_id': self.customer_1.id,
                'l2_id': self.class_analgesic.id,
                'parent_node_id': f'n1_{self.customer_1.id}_{self.class_analgesic.id}',
            },
        )
        self.assertEqual(len(l3_children), 2)  

        for prod_child in l3_children:
            prod_id = prod_child['id']
            prod_totals = {t['year']: t for t in prod_child['totals']}

            for year in [2024, 2025]:
                db_prod_year = SaleTransaction.objects.filter(
                    customer=self.customer_1,
                    product_id=prod_id,
                    sale_date__year=year,
                ).aggregate(net=Sum('net_amount'), profit=Sum('profit'))

                expected_net = float(db_prod_year['net'] or 0.0)
                expected_profit = float(db_prod_year['profit'] or 0.0)

                self.assertAlmostEqual(prod_totals[year]['net'], expected_net, places=2)
                self.assertAlmostEqual(prod_totals[year]['profit'], expected_profit, places=2)

    def test_emitting_route_dimension_unaffected(self):
        """
        receives no parameters and validates route dimension filtering uses emitting transaction routes.
        returns none after asserting route annual totals match direct route database aggregates.
        raises assertionerror if customer assignments alter emitting route transaction totals.
        """
        tx_service = SaleTransactionsService(user=self.user)
        base_tx_qs = tx_service.read_transactions_by_allowed_routes()

        filter_set = YearlySaleBreakdownFilter(
            data={'dimension': 'route_productclass_product', 'route': [self.route_a.id]},
            queryset=base_tx_qs,
        )
        self.assertTrue(filter_set.is_valid(), filter_set.errors)

        service = YearlySaleBreakdownService(
            queryset=filter_set.qs,
            dimension='route_productclass_product',
            user=self.user,
            cleaned_data=filter_set.form.cleaned_data,
        )

        l1_qs = service.get_level_1_queryset()
        l1_ids = [item['route_id'] for item in l1_qs]
        self.assertEqual(l1_ids, [self.route_a.id])

        items = service.get_level_1_items(l1_ids)
        self.assertEqual(len(items), 1)

        route_a_item = items[0]
        totals_by_year = {t['year']: t for t in route_a_item['totals']}

        
        for year in [2024, 2025]:
            db_route_year = SaleTransaction.objects.filter(
                route=self.route_a, sale_date__year=year
            ).aggregate(net=Sum('net_amount'), profit=Sum('profit'))

            expected_net = float(db_route_year['net'] or 0.0)
            expected_profit = float(db_route_year['profit'] or 0.0)

            self.assertAlmostEqual(totals_by_year[year]['net'], expected_net, places=2)
            self.assertAlmostEqual(totals_by_year[year]['profit'], expected_profit, places=2)

        
        self.assertAlmostEqual(totals_by_year[2024]['net'], 5000.0, places=2)
        
        self.assertAlmostEqual(totals_by_year[2025]['net'], 15000.0, places=2)

    def test_business_unit_and_region_filters_vs_db_raw(self):
        """
        receives no parameters and validates business unit and region filters on customer dimension queries.
        returns none after asserting service totals match active assigned customer database aggregates.
        raises assertionerror if filtered customer sets or net totals diverge from database sums.
        """
        today = timezone.localdate()
        tx_service = SaleTransactionsService(user=self.user)
        base_tx_qs = tx_service.read_transactions_by_allowed_customers()

        
        filter_bu = YearlySaleBreakdownFilter(
            data={'dimension': 'customer_productclass_product', 'business_unit': [self.bu_1.id]},
            queryset=base_tx_qs,
        )
        self.assertTrue(filter_bu.is_valid(), filter_bu.errors)

        service_bu = YearlySaleBreakdownService(
            queryset=filter_bu.qs,
            dimension='customer_productclass_product',
            user=self.user,
            cleaned_data=filter_bu.form.cleaned_data,
        )

        expected_bu1_customers = list(
            CustomerAssignment.objects.filter(route__business_unit=self.bu_1)
            .filter(Q(end_date__isnull=True) | Q(end_date__gte=today))
            .values_list('customer_id', flat=True)
        )
        db_bu1_total = SaleTransaction.objects.filter(
            customer_id__in=expected_bu1_customers
        ).aggregate(net=Sum('net_amount'))

        l1_bu1_ids = [item['customer_id'] for item in service_bu.get_level_1_queryset()]
        self.assertEqual(l1_bu1_ids, expected_bu1_customers)

        items_bu1 = service_bu.get_level_1_items(l1_bu1_ids)
        service_bu1_net = sum(sum(t['net'] for t in item['totals']) for item in items_bu1)
        self.assertAlmostEqual(service_bu1_net, float(db_bu1_total['net']), places=2)

        
        filter_reg = YearlySaleBreakdownFilter(
            data={'dimension': 'customer_productclass_product', 'region': [self.region_north.id]},
            queryset=base_tx_qs,
        )
        self.assertTrue(filter_reg.is_valid(), filter_reg.errors)

        service_reg = YearlySaleBreakdownService(
            queryset=filter_reg.qs,
            dimension='customer_productclass_product',
            user=self.user,
            cleaned_data=filter_reg.form.cleaned_data,
        )

        l1_reg_ids = [item['customer_id'] for item in service_reg.get_level_1_queryset()]
        self.assertEqual(l1_reg_ids, [self.customer_1.id])

        items_reg = service_reg.get_level_1_items(l1_reg_ids)
        service_reg_net = sum(sum(t['net'] for t in item['totals']) for item in items_reg)
        self.assertAlmostEqual(service_reg_net, float(db_bu1_total['net']), places=2)

    def test_csv_export_aggregates_and_route_assignment(self):
        """
        receives no parameters and validates csv export headers, active route columns, and customer rows.
        returns none after asserting exported route assignment fields reflect active customer assignments.
        raises assertionerror if expected headers are missing or assignment values do not match.
        """
        tx_service = SaleTransactionsService(user=self.user)
        base_tx_qs = tx_service.read_transactions_by_allowed_customers()

        filter_set = YearlySaleBreakdownFilter(
            data={'dimension': 'customer_productclass_product', 'route': [self.route_a.id]},
            queryset=base_tx_qs,
        )
        self.assertTrue(filter_set.is_valid(), filter_set.errors)

        service = YearlySaleBreakdownService(
            queryset=filter_set.qs,
            dimension='customer_productclass_product',
            user=self.user,
            cleaned_data=filter_set.form.cleaned_data,
        )

        exporter = YearlySaleBreakdownExports(breakdown_service=service)
        csv_buffer = exporter.export_yearly_sale_breakdown_csv(is_seller=False)

        csv_content = csv_buffer.getvalue().decode('utf-8-sig')
        reader = list(csv.reader(io.StringIO(csv_content)))

        headers = reader[0]
        self.assertIn('ID Cliente', headers)
        self.assertIn('Cliente', headers)
        self.assertIn('ID Ruta Asignada', headers)
        self.assertIn('Ruta Asignada', headers)
        self.assertIn('Gerencia de Ruta', headers)

        
        idx_cid = headers.index('ID Cliente')
        idx_rid = headers.index('ID Ruta Asignada')
        idx_rname = headers.index('Ruta Asignada')
        idx_bu = headers.index('Gerencia de Ruta')

        data_rows = reader[1:]
        self.assertTrue(len(data_rows) > 0)

        
        for row in data_rows:
            self.assertEqual(row[idx_cid], self.customer_1.id)
            self.assertEqual(row[idx_rid], self.route_a.id)
            self.assertEqual(row[idx_rname].lower(), self.route_a.name.lower())
            self.assertEqual(row[idx_bu].lower(), self.bu_1.name.lower())

    def test_month_filter_aggregates_vs_db_raw(self):
        """
        receives no parameters and validates month filtering restricts annual breakdown totals to selected months.
        returns none after asserting march totals match database sums and unmatched years are excluded.
        raises assertionerror if filtered totals or included years differ from database results.
        """
        tx_service = SaleTransactionsService(user=self.user)
        base_tx_qs = tx_service.read_transactions_by_allowed_customers()

        
        filter_set = YearlySaleBreakdownFilter(
            data={
                'dimension': 'customer_productclass_product',
                'route': [self.route_a.id],
                'months': ['3'],
            },
            queryset=base_tx_qs,
        )
        self.assertTrue(filter_set.is_valid(), filter_set.errors)

        service = YearlySaleBreakdownService(
            queryset=filter_set.qs,
            dimension='customer_productclass_product',
            user=self.user,
            cleaned_data=filter_set.form.cleaned_data,
        )

        db_march_total = SaleTransaction.objects.filter(
            customer=self.customer_1,
            sale_date__month=3,
        ).aggregate(net=Sum('net_amount'), profit=Sum('profit'))

        l1_ids = [item['customer_id'] for item in service.get_level_1_queryset()]
        items = service.get_level_1_items(l1_ids)
        self.assertEqual(len(items), 1)

        c1_item = items[0]
        totals_by_year = {t['year']: t for t in c1_item['totals']}

        self.assertIn(2024, totals_by_year)
        self.assertAlmostEqual(totals_by_year[2024]['net'], float(db_march_total['net']), places=2)
        self.assertAlmostEqual(totals_by_year[2024]['profit'], float(db_march_total['profit']), places=2)
        
        self.assertNotIn(2025, totals_by_year)

    def test_seller_export_aggregates_vs_db_raw(self):
        """
        receives no parameters and validates seller mode csv export replaces numeric margin columns with qualitative labels.
        returns none after asserting seller headers, net sums, and qualitative margin classifications.
        raises assertionerror if numeric margin columns appear or exported net totals fail to match database sums.
        """
        tx_service = SaleTransactionsService(user=self.user)
        base_tx_qs = tx_service.read_transactions_by_allowed_customers()

        filter_set = YearlySaleBreakdownFilter(
            data={'dimension': 'customer_productclass_product', 'route': [self.route_a.id]},
            queryset=base_tx_qs,
        )
        self.assertTrue(filter_set.is_valid(), filter_set.errors)

        service = YearlySaleBreakdownService(
            queryset=filter_set.qs,
            dimension='customer_productclass_product',
            user=self.user,
            cleaned_data=filter_set.form.cleaned_data,
        )

        exporter = YearlySaleBreakdownExports(breakdown_service=service)
        csv_buffer = exporter.export_yearly_sale_breakdown_csv(is_seller=True)

        csv_content = csv_buffer.getvalue().decode('utf-8-sig')
        reader = list(csv.reader(io.StringIO(csv_content)))
        headers = reader[0]

        
        for y in service.sorted_years:
            self.assertIn(f'Margen {y}', headers)
            self.assertNotIn(f'Margen % {y}', headers)
            self.assertNotIn(f'Clasificación Margen {y}', headers)

        
        idx_net_2024 = headers.index('Venta Neta 2024')
        idx_margin_label_2024 = headers.index('Margen 2024')

        data_rows = reader[1:]
        total_csv_net_2024 = sum(float(r[idx_net_2024]) for r in data_rows)

        db_aggregates_2024 = SaleTransaction.objects.filter(
            customer=self.customer_1,
            sale_date__year=2024,
        ).aggregate(net=Sum('net_amount'), profit=Sum('profit'))

        self.assertAlmostEqual(total_csv_net_2024, float(db_aggregates_2024['net']), places=2)

        
        for r in data_rows:
            self.assertIn(r[idx_margin_label_2024], ['Excelente', 'Óptimo', 'Regular', 'Malo', 'Muy malo'])

    def test_productclass_customer_product_dimension_aggregates_vs_db_raw(self):
        """
        receives no parameters and validates product class customer product hierarchy under active route filtering.
        returns none after asserting level 1, level 2, and level 3 totals exclude inactive assignments.
        raises assertionerror if excluded customers appear or totals diverge from database aggregates.
        """
        today = timezone.localdate()
        tx_service = SaleTransactionsService(user=self.user)
        base_tx_qs = tx_service.read_transactions_by_allowed_customers()

        filter_set = YearlySaleBreakdownFilter(
            data={'dimension': 'productclass_customer_product', 'route': [self.route_a.id]},
            queryset=base_tx_qs,
        )
        self.assertTrue(filter_set.is_valid(), filter_set.errors)

        service = YearlySaleBreakdownService(
            queryset=filter_set.qs,
            dimension='productclass_customer_product',
            user=self.user,
            cleaned_data=filter_set.form.cleaned_data,
        )

        active_customer_ids = list(
            CustomerAssignment.objects.filter(route=self.route_a)
            .filter(Q(end_date__isnull=True) | Q(end_date__gte=today))
            .values_list('customer_id', flat=True)
        )
        self.assertEqual(active_customer_ids, [self.customer_1.id])

        
        l1_qs = service.get_level_1_queryset()
        l1_ids = [item['product_class_id'] for item in l1_qs]
        self.assertIn(self.class_analgesic.id, l1_ids)
        self.assertIn(self.class_antibiotic.id, l1_ids)

        items = service.get_level_1_items(l1_ids)
        items_map = {item['id']: item for item in items}

        
        
        analg_item = items_map[self.class_analgesic.id]
        analg_totals = {t['year']: t for t in analg_item['totals']}

        db_analg_2024 = SaleTransaction.objects.filter(
            customer_id__in=active_customer_ids,
            product_class=self.class_analgesic,
            sale_date__year=2024,
        ).aggregate(net=Sum('net_amount'), profit=Sum('profit'))

        db_analg_2025 = SaleTransaction.objects.filter(
            customer_id__in=active_customer_ids,
            product_class=self.class_analgesic,
            sale_date__year=2025,
        ).aggregate(net=Sum('net_amount'), profit=Sum('profit'))

        self.assertAlmostEqual(analg_totals[2024]['net'], float(db_analg_2024['net']), places=2)
        self.assertAlmostEqual(analg_totals[2024]['net'], 10000.0, places=2)  
        self.assertAlmostEqual(analg_totals[2025]['net'], float(db_analg_2025['net']), places=2)
        self.assertAlmostEqual(analg_totals[2025]['net'], 15000.0, places=2)

        
        l2_children = service.get_level_children(
            target_level=2,
            parent_filters={'l1_id': self.class_analgesic.id, 'parent_node_id': f'n1_{self.class_analgesic.id}'},
        )
        l2_customer_ids = [c['id'] for c in l2_children]
        self.assertEqual(l2_customer_ids, [self.customer_1.id])
        self.assertNotIn(self.customer_2.id, l2_customer_ids)

        c1_l2 = l2_children[0]
        c1_l2_totals = {t['year']: t for t in c1_l2['totals']}
        self.assertAlmostEqual(c1_l2_totals[2024]['net'], 10000.0, places=2)
        self.assertAlmostEqual(c1_l2_totals[2025]['net'], 15000.0, places=2)

        
        l3_children = service.get_level_children(
            target_level=3,
            parent_filters={
                'l1_id': self.class_analgesic.id,
                'l2_id': self.customer_1.id,
                'parent_node_id': f'n1_{self.class_analgesic.id}_{self.customer_1.id}',
            },
        )
        l3_product_ids = [p['id'] for p in l3_children]
        self.assertIn(self.prod_paracetamol.id, l3_product_ids)
        self.assertIn(self.prod_ibuprofen.id, l3_product_ids)

    def test_productclass_customer_product_csv_export(self):
        """
        receives no parameters and validates csv export output for the product class customer product dimension.
        returns none after asserting active assignment headers and customer filtering in exported rows.
        raises assertionerror if headers are missing or inactive customer rows are exported.
        """
        tx_service = SaleTransactionsService(user=self.user)
        base_tx_qs = tx_service.read_transactions_by_allowed_customers()

        filter_set = YearlySaleBreakdownFilter(
            data={'dimension': 'productclass_customer_product', 'route': [self.route_a.id]},
            queryset=base_tx_qs,
        )
        self.assertTrue(filter_set.is_valid(), filter_set.errors)

        service = YearlySaleBreakdownService(
            queryset=filter_set.qs,
            dimension='productclass_customer_product',
            user=self.user,
            cleaned_data=filter_set.form.cleaned_data,
        )

        exporter = YearlySaleBreakdownExports(breakdown_service=service)
        csv_buffer = exporter.export_yearly_sale_breakdown_csv(is_seller=False)

        csv_content = csv_buffer.getvalue().decode('utf-8-sig')
        reader = list(csv.reader(io.StringIO(csv_content)))
        headers = reader[0]

        self.assertIn('ID Clase de Producto', headers)
        self.assertIn('Clase de Producto', headers)
        self.assertIn('ID Cliente', headers)
        self.assertIn('Cliente', headers)
        self.assertIn('ID Ruta Asignada', headers)
        self.assertIn('Ruta Asignada', headers)
        self.assertIn('ID Producto', headers)

        idx_cid = headers.index('ID Cliente')
        idx_rid = headers.index('ID Ruta Asignada')

        data_rows = reader[1:]
        self.assertTrue(len(data_rows) > 0)

        for row in data_rows:
            self.assertEqual(row[idx_cid], self.customer_1.id)
            self.assertEqual(row[idx_rid], self.route_a.id)

    def test_product_customer_dimension_aggregates_vs_db_raw(self):
        """
        receives no parameters and validates product customer breakdown hierarchy and csv export under route filtering.
        returns none after asserting active customer filtering across service items, children, and csv rows.
        raises assertionerror if totals or exported active route columns differ from database records.
        """
        today = timezone.localdate()
        tx_service = SaleTransactionsService(user=self.user)
        base_tx_qs = tx_service.read_transactions_by_allowed_customers()

        filter_set = YearlySaleBreakdownFilter(
            data={'dimension': 'product_customer', 'route': [self.route_a.id]},
            queryset=base_tx_qs,
        )
        self.assertTrue(filter_set.is_valid(), filter_set.errors)

        service = YearlySaleBreakdownService(
            queryset=filter_set.qs,
            dimension='product_customer',
            user=self.user,
            cleaned_data=filter_set.form.cleaned_data,
        )

        active_customer_ids = list(
            CustomerAssignment.objects.filter(route=self.route_a)
            .filter(Q(end_date__isnull=True) | Q(end_date__gte=today))
            .values_list('customer_id', flat=True)
        )
        self.assertEqual(active_customer_ids, [self.customer_1.id])

        
        l1_qs = service.get_level_1_queryset()
        l1_ids = [item['product_id'] for item in l1_qs]
        self.assertIn(self.prod_paracetamol.id, l1_ids)
        self.assertIn(self.prod_ibuprofen.id, l1_ids)
        self.assertIn(self.prod_amoxicillin.id, l1_ids)

        items = service.get_level_1_items(l1_ids)
        items_map = {item['id']: item for item in items}

        
        
        paracetamol_item = items_map[self.prod_paracetamol.id]
        paracetamol_totals = {t['year']: t for t in paracetamol_item['totals']}

        db_paracetamol_2024 = SaleTransaction.objects.filter(
            customer_id__in=active_customer_ids,
            product=self.prod_paracetamol,
            sale_date__year=2024,
        ).aggregate(net=Sum('net_amount'), profit=Sum('profit'))

        self.assertAlmostEqual(paracetamol_totals[2024]['net'], float(db_paracetamol_2024['net']), places=2)
        self.assertAlmostEqual(paracetamol_totals[2024]['net'], 10000.0, places=2)

        
        l2_children = service.get_level_children(
            target_level=2,
            parent_filters={'l1_id': self.prod_paracetamol.id, 'parent_node_id': f'n1_{self.prod_paracetamol.id}'},
        )
        l2_customer_ids = [c['id'] for c in l2_children]
        self.assertEqual(l2_customer_ids, [self.customer_1.id])
        self.assertNotIn(self.customer_2.id, l2_customer_ids)

        
        exporter = YearlySaleBreakdownExports(breakdown_service=service)
        csv_buffer = exporter.export_yearly_sale_breakdown_csv(is_seller=False)
        reader = list(csv.reader(io.StringIO(csv_buffer.getvalue().decode('utf-8-sig'))))
        headers = reader[0]

        self.assertIn('ID Producto', headers)
        self.assertIn('Producto', headers)
        self.assertIn('ID Cliente', headers)
        self.assertIn('Cliente', headers)
        self.assertIn('ID Ruta Asignada', headers)
        self.assertIn('Ruta Asignada', headers)

        idx_cid = headers.index('ID Cliente')
        idx_rid = headers.index('ID Ruta Asignada')

        for row in reader[1:]:
            self.assertEqual(row[idx_cid], self.customer_1.id)
            self.assertEqual(row[idx_rid], self.route_a.id)

    def test_build_export_dataset_types_and_empty_csv(self):
        """
        receives no parameters and verifies shared export dataset column types and empty csv behavior.
        returns none after asserting schema alignment and header only output on empty querysets.
        raises assertionerror if column type markers mismatch headers or empty exports fail.
        """
        tx_service = SaleTransactionsService(user=self.user)
        base_tx_qs = tx_service.read_transactions_by_allowed_customers()
        service = YearlySaleBreakdownService(
            queryset=base_tx_qs,
            dimension='customer_productclass_product',
            user=self.user,
            cleaned_data={},
        )
        exporter = YearlySaleBreakdownExports(breakdown_service=service)
        headers, rows, column_types = exporter._build_export_dataset(is_seller=False)
        self.assertEqual(len(headers), len(column_types))
        self.assertTrue(len(rows) > 0)
        for row in rows:
            self.assertEqual(len(row), len(headers))
            for val, col_type in zip(row, column_types):
                if col_type == 'float':
                    self.assertIsInstance(val, float)
                else:
                    self.assertIsInstance(val, str)

        empty_service = YearlySaleBreakdownService(
            queryset=SaleTransaction.objects.none(),
            dimension='customer_productclass_product',
            user=self.user,
            cleaned_data={},
        )
        empty_exporter = YearlySaleBreakdownExports(breakdown_service=empty_service)
        empty_headers, empty_rows, empty_types = empty_exporter._build_export_dataset(is_seller=False)
        self.assertEqual(len(empty_headers), len(empty_types))
        self.assertEqual(empty_rows, [])
        empty_csv = empty_exporter.export_yearly_sale_breakdown_csv(is_seller=False)
        parsed = list(csv.reader(io.StringIO(empty_csv.getvalue().decode('utf-8-sig'))))
        self.assertEqual(len(parsed), 1)
        self.assertEqual(parsed[0], empty_headers)

    def test_json_export_aggregates_seller_and_empty(self):
        """
        receives no parameters and validates json export records against database sums and seller visibility rules.
        returns none after asserting valid json parsing, active route assignment values, and empty queryset output.
        raises assertionerror if exported json totals or column keys diverge from expected values.
        """
        tx_service = SaleTransactionsService(user=self.user)
        base_tx_qs = tx_service.read_transactions_by_allowed_customers()
        filter_set = YearlySaleBreakdownFilter(
            data={'dimension': 'customer_productclass_product', 'route': [self.route_a.id]},
            queryset=base_tx_qs,
        )
        self.assertTrue(filter_set.is_valid(), filter_set.errors)
        service = YearlySaleBreakdownService(
            queryset=filter_set.qs,
            dimension='customer_productclass_product',
            user=self.user,
            cleaned_data=filter_set.form.cleaned_data,
        )
        exporter = YearlySaleBreakdownExports(breakdown_service=service)

        json_buffer = exporter.export_yearly_sale_breakdown_json(is_seller=False)
        records = json.loads(json_buffer.getvalue().decode('utf-8'))
        self.assertTrue(len(records) > 0)
        db_2024 = SaleTransaction.objects.filter(
            customer=self.customer_1,
            sale_date__year=2024,
        ).aggregate(net=Sum('net_amount'))
        self.assertAlmostEqual(
            sum(r['Venta Neta 2024'] for r in records),
            float(db_2024['net']),
            places=2,
        )
        for rec in records:
            self.assertEqual(rec['ID Cliente'], self.customer_1.id)
            self.assertEqual(rec['ID Ruta Asignada'], self.route_a.id)
            self.assertIn('Margen % 2024', rec)

        seller_buffer = exporter.export_yearly_sale_breakdown_json(is_seller=True)
        seller_records = json.loads(seller_buffer.getvalue().decode('utf-8'))
        for rec in seller_records:
            self.assertIn('Margen 2024', rec)
            self.assertNotIn('Margen % 2024', rec)

        empty_service = YearlySaleBreakdownService(
            queryset=SaleTransaction.objects.none(),
            dimension='customer_productclass_product',
            user=self.user,
            cleaned_data={},
        )
        empty_exporter = YearlySaleBreakdownExports(breakdown_service=empty_service)
        empty_records = json.loads(
            empty_exporter.export_yearly_sale_breakdown_json(is_seller=False).getvalue().decode('utf-8')
        )
        self.assertEqual(empty_records, [])

    def test_parquet_export_schema_aggregates_seller_and_empty(self):
        """
        receives no parameters and validates apache parquet export schema, columnar projection, and aggregates.
        returns none after asserting arrow column types, database sum parity, seller mode, and empty tables.
        raises assertionerror if parquet bytes fail parsing or exported sums diverge from database values.
        """
        tx_service = SaleTransactionsService(user=self.user)
        base_tx_qs = tx_service.read_transactions_by_allowed_customers()
        filter_set = YearlySaleBreakdownFilter(
            data={'dimension': 'customer_productclass_product', 'route': [self.route_a.id]},
            queryset=base_tx_qs,
        )
        self.assertTrue(filter_set.is_valid(), filter_set.errors)
        service = YearlySaleBreakdownService(
            queryset=filter_set.qs,
            dimension='customer_productclass_product',
            user=self.user,
            cleaned_data=filter_set.form.cleaned_data,
        )
        exporter = YearlySaleBreakdownExports(breakdown_service=service)

        parquet_buffer = exporter.export_yearly_sale_breakdown_parquet(is_seller=False)
        table = pq.read_table(parquet_buffer)
        self.assertTrue(table.num_rows > 0)
        self.assertEqual(table.schema.field('ID Cliente').type, pa.string())
        self.assertEqual(table.schema.field('Venta Neta 2024').type, pa.float64())
        self.assertEqual(table.schema.field('Margen % 2024').type, pa.float64())

        parquet_buffer.seek(0)
        projected = pq.read_table(parquet_buffer, columns=['ID Cliente', 'ID Ruta Asignada', 'Venta Neta 2024'])
        db_2024 = SaleTransaction.objects.filter(
            customer=self.customer_1,
            sale_date__year=2024,
        ).aggregate(net=Sum('net_amount'))
        self.assertAlmostEqual(
            sum(projected['Venta Neta 2024'].to_pylist()),
            float(db_2024['net']),
            places=2,
        )
        self.assertTrue(all(cid == self.customer_1.id for cid in projected['ID Cliente'].to_pylist()))
        self.assertTrue(all(rid == self.route_a.id for rid in projected['ID Ruta Asignada'].to_pylist()))

        seller_buffer = exporter.export_yearly_sale_breakdown_parquet(is_seller=True)
        seller_table = pq.read_table(seller_buffer)
        self.assertIn('Margen 2024', seller_table.column_names)
        self.assertNotIn('Margen % 2024', seller_table.column_names)
        self.assertEqual(seller_table.schema.field('Margen 2024').type, pa.string())

        empty_service = YearlySaleBreakdownService(
            queryset=SaleTransaction.objects.none(),
            dimension='customer_productclass_product',
            user=self.user,
            cleaned_data={},
        )
        empty_exporter = YearlySaleBreakdownExports(breakdown_service=empty_service)
        empty_table = pq.read_table(empty_exporter.export_yearly_sale_breakdown_parquet(is_seller=False))
        self.assertEqual(empty_table.num_rows, 0)
        self.assertIn('ID Cliente', empty_table.column_names)

    @patch('apps.analytics.exports.async_task')
    def test_yearly_sale_breakdown_export_view_formats(self, mock_async_task):
        """
        receives a mocked async_task callable and tests csv, json, parquet, and invalid fallback responses on the export view.
        returns none after verifying content types, filenames, parsed payloads, and queued generated report metadata.
        raises assertionerror if any format response headers, payloads, or background persistence arguments fail.
        """
        self.client.force_login(self.user)
        export_url = reverse('analytics:yearly_sale_breakdown_export_view')

        cases = [
            ('csv', 'text/csv; charset=utf-8', '.csv', 'CSV'),
            ('json', 'application/json; charset=utf-8', '.json', 'JSON'),
            ('parquet', 'application/vnd.apache.parquet', '.parquet', 'PARQUET'),
            ('invalid_fmt', 'text/csv; charset=utf-8', '.csv', 'CSV'),
        ]

        for fmt_param, expected_ct, expected_ext, expected_label in cases:
            mock_async_task.reset_mock()
            response = self.client.get(export_url, {
                'dimension': 'customer_productclass_product',
                'route': [self.route_a.id],
                'export_format': fmt_param,
            })
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response['Content-Type'], expected_ct)
            self.assertIn(expected_ext, response['Content-Disposition'])

            if expected_ext == '.csv':
                rows = list(csv.reader(io.StringIO(response.content.decode('utf-8-sig'))))
                self.assertGreater(len(rows), 1)
            elif expected_ext == '.json':
                records = json.loads(response.content.decode('utf-8'))
                self.assertGreater(len(records), 0)
                self.assertTrue(all(r['ID Cliente'] == self.customer_1.id for r in records))
            elif expected_ext == '.parquet':
                table = pq.read_table(io.BytesIO(response.content))
                self.assertGreater(table.num_rows, 0)
                self.assertIn('Venta Neta 2024', table.column_names)

            self.assertTrue(mock_async_task.called)
            task_name, report_id, temp_path, filename = mock_async_task.call_args[0]
            self.assertEqual(task_name, 'apps.core.tasks.save_generated_report_file_task')
            self.assertTrue(filename.endswith(expected_ext))
            report = GeneratedReport.objects.get(id=report_id)
            self.assertIn(f'({expected_label})', report.title)
            self.assertEqual(report.filters.get('export_format'), expected_ext.lstrip('.'))
            if os.path.exists(temp_path):
                os.remove(temp_path)

    def test_yearly_sale_breakdown_view_strips_export_format_from_query_string(self):
        """
        receives no parameters and verifies yearly sale breakdown view strips export_format from query_string.
        returns none after asserting filter parameters remain while export_format and page are removed.
        raises assertionerror if export_format leaks into context query_string.
        """
        self.client.force_login(self.user)
        url = reverse('analytics:yearly_sale_breakdown_view')
        response = self.client.get(url, {
            'dimension': 'customer_productclass_product',
            'route': [self.route_a.id],
            'page': '2',
            'export_format': 'parquet',
        })
        self.assertEqual(response.status_code, 200)
        query_string = response.context['query_string']
        self.assertIn(f'route={self.route_a.id}', query_string)
        self.assertNotIn('export_format', query_string)
        self.assertNotIn('page=', query_string)

    def test_generate_yearly_sale_breakdown_report_task_formats(self):
        """
        receives no parameters and verifies background report generation task persists csv, json, and parquet files.
        returns none after asserting completed report statuses, matching extensions, and valid file contents.
        raises assertionerror if saved report extensions, sizes, or parsed contents fail expectations.
        """
        with tempfile.TemporaryDirectory() as tmp_dir:
            local_storage = FileSystemStorage(location=tmp_dir)
            with patch.object(GeneratedReport._meta.get_field('file'), 'storage', local_storage):
                for fmt in ('csv', 'json', 'parquet'):
                    report = GeneratedReport.objects.create(
                        user=self.user,
                        title=f'Test {fmt}',
                        module_name='yearly_sale_breakdown',
                    )
                    ok = generate_yearly_sale_breakdown_report_task(
                        user_id=self.user.id,
                        req_data={'dimension': 'customer_productclass_product'},
                        cleaned_data={},
                        report_id=report.id,
                        export_format=fmt,
                    )
                    self.assertTrue(ok)
                    report.refresh_from_db()
                    self.assertEqual(report.status, GeneratedReport.Status.COMPLETED)
                    self.assertTrue(report.file.name.endswith(f'.{fmt}'))
                    self.assertGreater(report.file_size, 0)
                    with report.file.open('rb') as saved_file:
                        data = saved_file.read()
                    if fmt == 'csv':
                        self.assertGreater(len(list(csv.reader(io.StringIO(data.decode('utf-8-sig'))))), 1)
                    elif fmt == 'json':
                        self.assertGreater(len(json.loads(data.decode('utf-8'))), 0)
                    elif fmt == 'parquet':
                        self.assertGreater(pq.read_table(io.BytesIO(data)).num_rows, 0)

    def test_yearly_sale_breakdown_template_renders_format_export_links(self):
        """
        receives no parameters and verifies yearly sale breakdown template renders parquet, json, and csv links.
        returns none after asserting all three export links preserve active query filter parameters.
        raises assertionerror if any format export link is missing or omits active filter parameters.
        """
        self.client.force_login(self.user)
        url = reverse('analytics:yearly_sale_breakdown_view')
        response = self.client.get(url, {
            'dimension': 'customer_productclass_product',
            'route': [self.route_a.id],
        })
        self.assertEqual(response.status_code, 200)
        html = response.content.decode('utf-8')
        export_path = reverse('analytics:yearly_sale_breakdown_export_view')
        for fmt in ('parquet', 'json', 'csv'):
            self.assertIn(f'{export_path}?export_format={fmt}&', html)
            self.assertIn(f'route={self.route_a.id}', html)

    def test_benchmark_yearly_sale_exports_command_and_metrics(self):
        """
        receives no parameters and verifies the export benchmark helper and management command across formats.
        returns none after asserting cross-format numeric parity, smaller parquet storage, and faster columnar reads.
        raises assertionerror if totals differ across formats or parquet fails storage and projection benchmarks.
        """
        db_results = run_export_benchmark(
            dimension='customer_productclass_product',
            csv_partitions=2,
            repeat=2,
            synthetic_rows=0,
        )
        self.assertGreater(db_results['row_count'], 0)
        db_parity = db_results['totals_parity']
        self.assertAlmostEqual(db_parity['parquet'], db_parity['csv'], places=2)
        self.assertAlmostEqual(db_parity['parquet'], db_parity['multi_csv'], places=2)
        self.assertAlmostEqual(db_parity['parquet'], db_parity['json'], places=2)

        vol_results = run_export_benchmark(
            dimension='customer_productclass_product',
            csv_partitions=4,
            repeat=3,
            synthetic_rows=2000,
        )
        self.assertEqual(vol_results['row_count'], 2000)
        self.assertLess(vol_results['parquet_bytes'], vol_results['csv_bytes'])
        self.assertLess(vol_results['parquet_bytes'], vol_results['json_bytes'])
        self.assertLess(vol_results['parquet_proj_ms'], vol_results['multi_csv_proj_ms'])
        self.assertLess(vol_results['parquet_proj_ms'], vol_results['json_proj_ms'])

        vol_parity = vol_results['totals_parity']
        self.assertAlmostEqual(vol_parity['parquet'], vol_parity['csv'], places=2)
        self.assertAlmostEqual(vol_parity['parquet'], vol_parity['multi_csv'], places=2)
        self.assertAlmostEqual(vol_parity['parquet'], vol_parity['json'], places=2)

        out = io.StringIO()
        call_command(
            'benchmark_yearly_sale_exports',
            synthetic_rows=500,
            csv_partitions=4,
            repeat=2,
            stdout=out,
        )
        output_text = out.getvalue()
        self.assertIn('Apache Parquet', output_text)
        self.assertIn('Multi-CSV', output_text)
        self.assertIn('Storage savings vs CSV', output_text)

    def test_customer_type_dimensions_config_and_perspectives(self):
        """
        receives no parameters and verifies configuration and perspectives for the five customer type dimensions.
        returns none after asserting depths, models, and customer assignment perspective rules.
        raises assertionerror if any dimension configuration key, depth, or perspective is missing.
        """
        expected = {
            'customertype_management_route': ('routes', 3),
            'management_route_customertype': ('routes', 3),
            'customertype_productclass_product': ('customers', 3),
            'customertype_customer_productclass_product': ('customers', 4),
            'productclass_customertype_customer_product': ('customers', 4),
            'management_route_productclass_customertype_customer': ('routes', 5),
        }
        for dim_key, (perspective, depth) in expected.items():
            self.assertIn(dim_key, YearlySaleBreakdownService.DIMENSION_CONFIG)
            cfg = YearlySaleBreakdownService.DIMENSION_CONFIG[dim_key]
            self.assertEqual(cfg['depth'], depth)
            self.assertEqual(YearlySaleBreakdownService.get_perspective(dim_key), perspective)
            if perspective == 'customers':
                self.assertIn(dim_key, YearlySaleBreakdownService.CUSTOMER_ASSIGNMENT_DIMENSIONS)
            else:
                self.assertNotIn(dim_key, YearlySaleBreakdownService.CUSTOMER_ASSIGNMENT_DIMENSIONS)

    def test_filter_accepts_customer_type_dimensions_and_perspectives(self):
        """
        receives no parameters and verifies filter validation and route perspective behavior for new dimensions.
        returns none after asserting customer assignment versus emitting route filtering for each new dimension.
        raises assertionerror if any dimension fails form validation or filters the wrong transactions.
        """
        tx_service = SaleTransactionsService(user=self.user)
        customer_tx = tx_service.read_transactions_by_allowed_customers()
        route_tx = tx_service.read_transactions_by_allowed_routes()

        for dim_key in (
            'customertype_productclass_product',
            'customertype_customer_productclass_product',
            'productclass_customertype_customer_product',
        ):
            fs = YearlySaleBreakdownFilter(
                data={'dimension': dim_key, 'route': [self.route_a.id]},
                queryset=customer_tx,
            )
            self.assertTrue(fs.is_valid(), fs.errors)
            customer_ids = set(fs.qs.values_list('customer_id', flat=True))
            self.assertEqual(customer_ids, {self.customer_1.id})

        for dim_key in (
            'customertype_management_route',
            'management_route_customertype',
            'management_route_productclass_customertype_customer',
        ):
            fs = YearlySaleBreakdownFilter(
                data={'dimension': dim_key, 'route': [self.route_a.id]},
                queryset=route_tx,
            )
            self.assertTrue(fs.is_valid(), fs.errors)
            route_ids = set(fs.qs.values_list('route_id', flat=True))
            self.assertEqual(route_ids, {self.route_a.id})
            self.assertEqual(set(fs.qs.values_list('customer_id', flat=True)), {self.customer_1.id, self.customer_2.id})

    def test_level_1_customer_type_items_flag_and_aggregates(self):
        """
        receives no parameters and verifies level 1 customer type items set is_customer_type and match database sums.
        returns none after asserting aggregates for multiple customer types across customer and route dimensions.
        raises assertionerror if item flags or annual totals diverge from direct database aggregates.
        """
        ct_chain = CustomerType.objects.create(id='ct_cad', name='Cadena')
        cust_chain = Customer.objects.create(
            id='C-004',
            name='Farmacia Cadena',
            registration_date=date(2023, 1, 1),
            customer_type=ct_chain,
        )
        CustomerAssignment.objects.create(
            customer=cust_chain,
            route=self.route_a,
            start_date=date(2024, 1, 1),
            end_date=None,
        )
        SaleTransaction.objects.create(
            doc_id='FAC-4001',
            sale_date=date(2025, 5, 10),
            customer=cust_chain,
            route=self.route_a,
            warehouse=self.warehouse,
            product_class=self.class_analgesic,
            product=self.prod_paracetamol,
            net_amount=Decimal('12000.00'),
            profit=Decimal('3000.00'),
            cost=Decimal('9000.00'),
            gross_amount=Decimal('13920.00'),
            quantity=Decimal('100.00'),
        )

        tx_service = SaleTransactionsService(user=self.user)
        service = YearlySaleBreakdownService(
            queryset=tx_service.read_transactions_by_allowed_customers(),
            dimension='customertype_productclass_product',
            user=self.user,
            cleaned_data={},
        )
        l1_ids = [row['customer__customer_type_id'] for row in service.get_level_1_queryset()]
        self.assertEqual(set(l1_ids), {self.customer_type.id, ct_chain.id})

        items = service.get_level_1_items(l1_ids)
        items_map = {item['id']: item for item in items}
        self.assertTrue(items_map[self.customer_type.id]['is_customer_type'])
        self.assertTrue(items_map[ct_chain.id]['is_customer_type'])

        chain_totals = {t['year']: t for t in items_map[ct_chain.id]['totals']}
        self.assertAlmostEqual(chain_totals[2025]['net'], 12000.0, places=2)
        self.assertAlmostEqual(chain_totals[2025]['profit'], 3000.0, places=2)

    def test_five_level_and_customer_type_children_aggregates(self):
        """
        receives no parameters and verifies child hierarchy traversal up to level 5 for the new dimensions.
        returns none after asserting level flags, parent filter propagation, and database aggregate parity.
        raises assertionerror if any level fails to resolve or totals diverge from direct database sums.
        """
        tx_service = SaleTransactionsService(user=self.user)
        route_service = YearlySaleBreakdownService(
            queryset=tx_service.read_transactions_by_allowed_routes(),
            dimension='management_route_productclass_customertype_customer',
            user=self.user,
            cleaned_data={},
        )

        l1_ids = [row['route__business_unit_id'] for row in route_service.get_level_1_queryset()]
        self.assertIn(self.bu_1.id, l1_ids)
        self.assertIn(self.bu_2.id, l1_ids)

        l2_routes = route_service.get_level_children(
            target_level=2,
            parent_filters={'l1_id': self.bu_1.id, 'parent_node_id': f'n1_{self.bu_1.id}'},
        )
        self.assertEqual([r['id'] for r in l2_routes], [self.route_a.id])

        l3_classes = route_service.get_level_children(
            target_level=3,
            parent_filters={
                'l1_id': self.bu_1.id,
                'l2_id': self.route_a.id,
                'parent_node_id': f'n1_{self.bu_1.id}_{self.route_a.id}',
            },
        )
        self.assertEqual([c['id'] for c in l3_classes], [self.class_analgesic.id])

        l4_types = route_service.get_level_children(
            target_level=4,
            parent_filters={
                'l1_id': self.bu_1.id,
                'l2_id': self.route_a.id,
                'l3_id': self.class_analgesic.id,
                'parent_node_id': f'n1_{self.bu_1.id}_{self.route_a.id}_{self.class_analgesic.id}',
            },
        )
        self.assertEqual(len(l4_types), 1)
        self.assertEqual(l4_types[0]['id'], self.customer_type.id)
        self.assertTrue(l4_types[0]['is_customer_type'])
        self.assertTrue(l4_types[0]['has_children'])
        self.assertEqual(l4_types[0]['l4_id'], self.customer_type.id)

        l5_customers = route_service.get_level_children(
            target_level=5,
            parent_filters={
                'l1_id': self.bu_1.id,
                'l2_id': self.route_a.id,
                'l3_id': self.class_analgesic.id,
                'l4_id': self.customer_type.id,
                'parent_node_id': l4_types[0]['node_id'],
            },
        )
        l5_map = {c['id']: c for c in l5_customers}
        self.assertEqual(set(l5_map.keys()), {self.customer_1.id, self.customer_2.id})
        self.assertFalse(l5_map[self.customer_1.id]['has_children'])
        c1_totals = {t['year']: t for t in l5_map[self.customer_1.id]['totals']}
        self.assertAlmostEqual(c1_totals[2025]['net'], 15000.0, places=2)
        c2_totals = {t['year']: t for t in l5_map[self.customer_2.id]['totals']}
        self.assertAlmostEqual(c2_totals[2024]['net'], 5000.0, places=2)

        ct_mgmt_service = YearlySaleBreakdownService(
            queryset=tx_service.read_transactions_by_allowed_routes(),
            dimension='customertype_management_route',
            user=self.user,
            cleaned_data={},
        )
        l2_mgmt = ct_mgmt_service.get_level_children(
            target_level=2,
            parent_filters={'l1_id': self.customer_type.id, 'parent_node_id': f'n1_{self.customer_type.id}'},
        )
        self.assertEqual({m['id'] for m in l2_mgmt}, {self.bu_1.id, self.bu_2.id})
        l3_routes = ct_mgmt_service.get_level_children(
            target_level=3,
            parent_filters={
                'l1_id': self.customer_type.id,
                'l2_id': self.bu_2.id,
                'parent_node_id': f'n1_{self.customer_type.id}_{self.bu_2.id}',
            },
        )
        self.assertEqual([r['id'] for r in l3_routes], [self.route_b.id])

        ct_cust_filter = YearlySaleBreakdownFilter(
            data={'dimension': 'customertype_customer_productclass_product', 'route': [self.route_a.id]},
            queryset=tx_service.read_transactions_by_allowed_customers(),
        )
        self.assertTrue(ct_cust_filter.is_valid(), ct_cust_filter.errors)
        ct_cust_service = YearlySaleBreakdownService(
            queryset=ct_cust_filter.qs,
            dimension='customertype_customer_productclass_product',
            user=self.user,
            cleaned_data=ct_cust_filter.form.cleaned_data,
        )
        l2_custs = ct_cust_service.get_level_children(
            target_level=2,
            parent_filters={'l1_id': self.customer_type.id, 'parent_node_id': f'n1_{self.customer_type.id}'},
        )
        self.assertEqual([c['id'] for c in l2_custs], [self.customer_1.id])
        l4_prods = ct_cust_service.get_level_children(
            target_level=4,
            parent_filters={
                'l1_id': self.customer_type.id,
                'l2_id': self.customer_1.id,
                'l3_id': self.class_analgesic.id,
                'parent_node_id': f'n1_{self.customer_type.id}_{self.customer_1.id}_{self.class_analgesic.id}',
            },
        )
        self.assertEqual({p['id'] for p in l4_prods}, {self.prod_paracetamol.id, self.prod_ibuprofen.id})

    def test_build_period_metrics_thresholds_and_growth(self):
        """
        receives no parameters and verifies margin thresholds, growth percentages, and badge classes.
        returns none after asserting all five margin tiers and positive, negative, and zero growth cases.
        raises assertionerror if calculated metrics or css classification classes diverge from expectations.
        """
        service = YearlySaleBreakdownService(
            queryset=SaleTransaction.objects.none(),
            dimension='customer_productclass_product',
            user=self.user,
            cleaned_data={},
        )
        excellent = service._build_period_metrics(net=1000.0, profit=450.0, prev_net=800.0)
        self.assertEqual(excellent['margin_label'], 'Excelente')
        self.assertAlmostEqual(excellent['growth'], 25.0, places=2)
        self.assertIn('emerald', excellent['growth_badge_class'])

        optimal = service._build_period_metrics(net=1000.0, profit=400.0, prev_net=2000.0)
        self.assertEqual(optimal['margin_label'], 'Óptimo')
        self.assertAlmostEqual(optimal['growth'], -50.0, places=2)
        self.assertIn('red', optimal['growth_badge_class'])

        regular = service._build_period_metrics(net=1000.0, profit=370.0, prev_net=None)
        self.assertEqual(regular['margin_label'], 'Regular')
        self.assertAlmostEqual(regular['growth'], 0.0, places=2)

        bad = service._build_period_metrics(net=1000.0, profit=350.0, prev_net=0.0)
        self.assertEqual(bad['margin_label'], 'Malo')
        self.assertAlmostEqual(bad['growth'], 0.0, places=2)

        very_bad = service._build_period_metrics(net=0.0, profit=0.0, prev_net=500.0)
        self.assertEqual(very_bad['margin_label'], 'Muy malo')
        self.assertAlmostEqual(very_bad['growth'], -100.0, places=2)

    def test_expanded_years_normalization_and_active_months(self):
        """
        receives no parameters and validates expanded year filtering, active month ranges, and prior december detection.
        returns none after asserting invalid years are ignored and month filters override default month ranges.
        raises assertionerror if expanded years, active months, or prior continuity years differ from expectations.
        """
        tx_service = SaleTransactionsService(user=self.user)
        base_tx_qs = tx_service.read_transactions_by_allowed_customers()

        service = YearlySaleBreakdownService(
            queryset=base_tx_qs,
            dimension='customer_productclass_product',
            user=self.user,
            cleaned_data={},
            expanded_years=[2025, '2024', 2025, 2099, 'bad'],
        )
        self.assertEqual(service.expanded_years, [2024, 2025])
        self.assertEqual(service.expanded_months_by_year[2024], list(range(1, 9)))
        self.assertEqual(service.expanded_months_by_year[2025], list(range(1, 5)))
        self.assertEqual(service._get_prev_december_years(), [2024])

        filtered_service = YearlySaleBreakdownService(
            queryset=base_tx_qs.filter(sale_date__month__in=[2, 4]),
            dimension='customer_productclass_product',
            user=self.user,
            cleaned_data={'months': ['4', '2']},
            expanded_years=[2025],
        )
        self.assertEqual(filtered_service.expanded_years, [2025])
        self.assertEqual(filtered_service.expanded_months_by_year[2025], [2, 4])
        self.assertEqual(filtered_service._get_prev_december_years(), [])

    def test_flatten_monthly_totals_mom_and_cross_year_january_growth(self):
        """
        receives no parameters and verifies monthly flattening with month over month and december to january growth.
        returns none after asserting cross-year january continuity only runs when the prior year exists.
        raises assertionerror if monthly growth percentages or expansion flags diverge from expected values.
        """
        tx_service = SaleTransactionsService(user=self.user)
        base_tx_qs = tx_service.read_transactions_by_allowed_customers()

        service = YearlySaleBreakdownService(
            queryset=base_tx_qs,
            dimension='customer_productclass_product',
            user=self.user,
            cleaned_data={},
            expanded_years=[2024, 2025],
        )
        monthly = service._init_monthly_totals()
        monthly[(2024, 1)] = {'net': 500.0, 'profit': 200.0}
        monthly[(2024, 2)] = {'net': 1000.0, 'profit': 400.0}
        monthly[(2024, 12)] = {'net': 1000.0, 'profit': 400.0}
        monthly[(2025, 1)] = {'net': 1500.0, 'profit': 600.0}
        monthly[(2025, 2)] = {'net': 1200.0, 'profit': 480.0}
        monthly[(2025, 3)] = {'net': 0.0, 'profit': 0.0}
        monthly[(2025, 4)] = {'net': 600.0, 'profit': 240.0}

        m2024 = {m['month']: m for m in service._flatten_monthly_totals(2024, monthly)}
        self.assertAlmostEqual(m2024[1]['growth'], 0.0, places=2)
        self.assertAlmostEqual(m2024[2]['growth'], 100.0, places=2)

        m2025 = {m['month']: m for m in service._flatten_monthly_totals(2025, monthly)}
        self.assertAlmostEqual(m2025[1]['growth'], 50.0, places=2)
        self.assertAlmostEqual(m2025[2]['growth'], -20.0, places=2)
        self.assertAlmostEqual(m2025[3]['growth'], -100.0, places=2)
        self.assertAlmostEqual(m2025[4]['growth'], 0.0, places=2)
        self.assertEqual(m2025[1]['month_label'], 'Enero')

        annual = service._init_annual_totals()
        annual[2024]['net'] = 2500.0
        annual[2025]['net'] = 3300.0
        flattened = {t['year']: t for t in service._flatten_annual_totals(annual, monthly)}
        self.assertTrue(flattened[2025]['is_expanded'])
        self.assertEqual(len(flattened[2025]['months']), 4)

        only_2025_service = YearlySaleBreakdownService(
            queryset=base_tx_qs.filter(sale_date__year=2025),
            dimension='customer_productclass_product',
            user=self.user,
            cleaned_data={},
            expanded_years=[2025],
        )
        only_monthly = only_2025_service._init_monthly_totals()
        only_monthly[(2025, 1)] = {'net': 1500.0, 'profit': 600.0}
        only_monthly[(2025, 2)] = {'net': 1800.0, 'profit': 720.0}
        only_m2025 = {m['month']: m for m in only_2025_service._flatten_monthly_totals(2025, only_monthly)}
        self.assertAlmostEqual(only_m2025[1]['growth'], 0.0, places=2)
        self.assertAlmostEqual(only_m2025[2]['growth'], 20.0, places=2)

    def test_level_1_items_monthly_breakdown_and_continuity(self):
        """
        receives no parameters and verifies level 1 monthly breakdown queries, sum parity, and january continuity.
        returns none after asserting december to january growth only applies when the prior year is present.
        raises assertionerror if monthly sums or month over month growth diverge from database transactions.
        """
        SaleTransaction.objects.create(
            doc_id='FAC-1004',
            sale_date=date(2024, 12, 15),
            customer=self.customer_1,
            route=self.route_a,
            warehouse=self.warehouse,
            product_class=self.class_analgesic,
            product=self.prod_paracetamol,
            net_amount=Decimal('10000.00'),
            profit=Decimal('4500.00'),
            cost=Decimal('5500.00'),
            gross_amount=Decimal('11600.00'),
            quantity=Decimal('100.00'),
        )
        SaleTransaction.objects.create(
            doc_id='FAC-1005',
            sale_date=date(2025, 1, 12),
            customer=self.customer_1,
            route=self.route_a,
            warehouse=self.warehouse,
            product_class=self.class_analgesic,
            product=self.prod_paracetamol,
            net_amount=Decimal('12000.00'),
            profit=Decimal('4800.00'),
            cost=Decimal('7200.00'),
            gross_amount=Decimal('13920.00'),
            quantity=Decimal('100.00'),
        )

        tx_service = SaleTransactionsService(user=self.user)
        base_qs = tx_service.read_transactions_by_allowed_customers()

        service = YearlySaleBreakdownService(
            queryset=base_qs,
            dimension='customer_productclass_product',
            user=self.user,
            cleaned_data={},
            expanded_years=[2025],
        )
        items = service.get_level_1_items([self.customer_1.id])
        totals_by_year = {t['year']: t for t in items[0]['totals']}

        self.assertFalse(totals_by_year[2024]['is_expanded'])
        self.assertEqual(totals_by_year[2024]['months'], [])
        self.assertTrue(totals_by_year[2025]['is_expanded'])

        months_2025 = {m['month']: m for m in totals_by_year[2025]['months']}
        self.assertAlmostEqual(
            sum(m['net'] for m in totals_by_year[2025]['months']),
            totals_by_year[2025]['net'],
            places=2,
        )
        self.assertAlmostEqual(months_2025[1]['net'], 12000.0, places=2)
        self.assertAlmostEqual(months_2025[1]['growth'], 20.0, places=2)
        self.assertAlmostEqual(months_2025[2]['net'], 15000.0, places=2)
        self.assertAlmostEqual(months_2025[2]['growth'], 25.0, places=2)

        only_2025 = YearlySaleBreakdownService(
            queryset=base_qs.filter(sale_date__year=2025),
            dimension='customer_productclass_product',
            user=self.user,
            cleaned_data={},
            expanded_years=[2025],
        )
        only_items = only_2025.get_level_1_items([self.customer_1.id])
        only_months = {m['month']: m for m in only_items[0]['totals'][0]['months']}
        self.assertAlmostEqual(only_months[1]['growth'], 0.0, places=2)
        self.assertAlmostEqual(only_months[2]['growth'], 25.0, places=2)

    def test_level_children_monthly_breakdown_and_continuity(self):
        """
        receives no parameters and verifies lazy loaded child items include monthly metrics and december continuity.
        returns none after asserting child monthly sums match annual sums and month over month growth rates.
        raises assertionerror if child monthly aggregates or growth rates differ from database transactions.
        """
        SaleTransaction.objects.create(
            doc_id='FAC-1006',
            sale_date=date(2024, 12, 20),
            customer=self.customer_1,
            route=self.route_a,
            warehouse=self.warehouse,
            product_class=self.class_analgesic,
            product=self.prod_ibuprofen,
            net_amount=Decimal('5000.00'),
            profit=Decimal('2000.00'),
            cost=Decimal('3000.00'),
            gross_amount=Decimal('5800.00'),
            quantity=Decimal('50.00'),
        )
        SaleTransaction.objects.create(
            doc_id='FAC-1007',
            sale_date=date(2025, 1, 15),
            customer=self.customer_1,
            route=self.route_a,
            warehouse=self.warehouse,
            product_class=self.class_analgesic,
            product=self.prod_ibuprofen,
            net_amount=Decimal('10000.00'),
            profit=Decimal('4000.00'),
            cost=Decimal('6000.00'),
            gross_amount=Decimal('11600.00'),
            quantity=Decimal('80.00'),
        )

        tx_service = SaleTransactionsService(user=self.user)
        service = YearlySaleBreakdownService(
            queryset=tx_service.read_transactions_by_allowed_customers(),
            dimension='customer_productclass_product',
            user=self.user,
            cleaned_data={},
            expanded_years=[2025],
        )

        l2_children = service.get_level_children(
            target_level=2,
            parent_filters={'l1_id': self.customer_1.id, 'parent_node_id': f'n1_{self.customer_1.id}'},
        )
        analg = next(c for c in l2_children if c['id'] == self.class_analgesic.id)
        analg_2025 = next(t for t in analg['totals'] if t['year'] == 2025)
        self.assertTrue(analg_2025['is_expanded'])

        months_map = {m['month']: m for m in analg_2025['months']}
        self.assertAlmostEqual(
            sum(m['net'] for m in analg_2025['months']),
            analg_2025['net'],
            places=2,
        )
        self.assertAlmostEqual(months_map[1]['net'], 10000.0, places=2)
        self.assertAlmostEqual(months_map[1]['growth'], 100.0, places=2)
        self.assertAlmostEqual(months_map[2]['net'], 15000.0, places=2)
        self.assertAlmostEqual(months_map[2]['growth'], 50.0, places=2)

    def test_parse_expanded_years_and_build_year_columns_context(self):
        """
        receives no parameters and verifies expanded year query parsing and toggle column descriptor generation.
        returns none after asserting deduplicated integer parsing, toggle query strings, and dynamic column counts.
        raises assertionerror if parsed years, toggle urls, or total column counts diverge from expectations.
        """
        qd = QueryDict('dimension=customer_productclass_product&expanded_years=2025,2024&expanded_years=bad&expanded_years=2025&page=3&export_format=csv')
        self.assertEqual(_parse_expanded_years(qd), [2025, 2024])

        tx_service = SaleTransactionsService(user=self.user)
        service = YearlySaleBreakdownService(
            queryset=tx_service.read_transactions_by_allowed_customers(),
            dimension='customer_productclass_product',
            user=self.user,
            cleaned_data={},
            expanded_years=[2025],
        )
        year_columns, total_columns = _build_year_columns_context(service, qd)
        cols_map = {c['year']: c for c in year_columns}

        self.assertFalse(cols_map[2024]['is_expanded'])
        self.assertEqual(cols_map[2024]['months'], [])
        self.assertIn('expanded_years=2024', cols_map[2024]['toggle_query_string'])
        self.assertIn('expanded_years=2025', cols_map[2024]['toggle_query_string'])
        self.assertNotIn('page=', cols_map[2024]['toggle_query_string'])
        self.assertNotIn('export_format=', cols_map[2024]['toggle_query_string'])

        self.assertTrue(cols_map[2025]['is_expanded'])
        self.assertEqual(len(cols_map[2025]['months']), 4)
        self.assertEqual(cols_map[2025]['months'][0]['label'], 'Enero 2025')
        self.assertNotIn('expanded_years=', cols_map[2025]['toggle_query_string'])
        self.assertEqual(total_columns, 1 + 2 + 4)

    def test_yearly_sale_breakdown_children_view_level_5_and_expanded_years(self):
        """
        receives no parameters and verifies the children view resolves level 5 nodes and propagates expanded years.
        returns none after asserting level 5 customer items, monthly totals, and preserved expanded_years query string.
        raises assertionerror if level 4 parent filtering fails or monthly totals are omitted from child items.
        """
        self.client.force_login(self.user)
        url = reverse('analytics:yearly_sale_breakdown_children_view')
        response = self.client.get(url, {
            'dimension': 'management_route_productclass_customertype_customer',
            'level': '5',
            'l1_id': self.bu_1.id,
            'l2_id': self.route_a.id,
            'l3_id': self.class_analgesic.id,
            'l4_id': self.customer_type.id,
            'parent_node_id': f'n1_{self.bu_1.id}_{self.route_a.id}_{self.class_analgesic.id}_{self.customer_type.id}',
            'expanded_years': '2025',
        })
        self.assertEqual(response.status_code, 200)
        items = response.context['items']
        self.assertEqual({i['id'] for i in items}, {self.customer_1.id, self.customer_2.id})
        self.assertEqual(response.context['expanded_years'], [2025])
        self.assertIn('expanded_years=2025', response.context['query_string'])
        self.assertNotIn('l4_id=', response.context['query_string'])

        c1 = next(i for i in items if i['id'] == self.customer_1.id)
        t2025 = next(t for t in c1['totals'] if t['year'] == 2025)
        self.assertTrue(t2025['is_expanded'])
        self.assertEqual(len(t2025['months']), 4)

    def test_yearly_sale_breakdown_view_expanded_years_and_htmx_table_swap(self):
        """
        receives no parameters and verifies expanded_years context and htmx partial routing in yearly_sale_breakdown_view.
        returns none after asserting full page context, table wrapper htmx swap, and rows only pagination swap.
        raises assertionerror if expanded headers, query strings, or htmx template routing fail expectations.
        """
        self.client.force_login(self.user)
        url = reverse('analytics:yearly_sale_breakdown_view')

        response = self.client.get(url, {
            'dimension': 'customer_productclass_product',
            'expanded_years': '2025',
        })
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context['expanded_years'], [2025])
        self.assertEqual(response.context['total_columns'], 7)
        self.assertIn('expanded_years=2025', response.context['query_string'])
        self.assertNotIn('expanded_years=', response.context['export_query_string'])

        htmx_table_resp = self.client.get(
            url,
            {'dimension': 'customer_productclass_product', 'expanded_years': '2025'},
            HTTP_HX_REQUEST='true',
            HTTP_HX_TARGET='yearly-sale-breakdown-table-wrapper',
        )
        self.assertEqual(htmx_table_resp.status_code, 200)
        table_html = htmx_table_resp.content.decode('utf-8')
        self.assertIn('<table', table_html)
        self.assertIn('Enero 2025', table_html)
        self.assertIn('Febrero 2025', table_html)
        self.assertIn('hx-target="#yearly-sale-breakdown-table-wrapper"', table_html)
        self.assertNotIn('<!DOCTYPE html>', table_html)

        htmx_rows_resp = self.client.get(
            url,
            {'dimension': 'customer_productclass_product', 'expanded_years': '2025'},
            HTTP_HX_REQUEST='true',
            HTTP_HX_TARGET='load-more-row-1',
        )
        self.assertEqual(htmx_rows_resp.status_code, 200)
        rows_html = htmx_rows_resp.content.decode('utf-8')
        self.assertNotIn('<thead', rows_html)
        self.assertIn('<tr id="row-', rows_html)

        history_restore_resp = self.client.get(
            url,
            {'dimension': 'customer_productclass_product', 'expanded_years': '2025'},
            HTTP_HX_REQUEST='true',
            HTTP_HX_HISTORY_RESTORE_REQUEST='true',
        )
        self.assertEqual(history_restore_resp.status_code, 200)
        history_html = history_restore_resp.content.decode('utf-8')
        self.assertIn('id="params_filters"', history_html)
        self.assertIn('id="yearly-sale-breakdown-table-wrapper"', history_html)
        self.assertIn('__yearlyBreakdownFiltersBound', history_html)
        self.assertIn('hx-replace-url="true"', table_html)

    def test_yearly_sale_breakdown_page_renders_expandable_year_headers(self):
        """
        receives no parameters and verifies the main breakdown template embeds the htmx expandable table wrapper.
        returns none after asserting clickable year headers, month headers when expanded, and clean export links.
        raises assertionerror if wrapper id, htmx toggle attributes, or expanded month columns are missing.
        """
        self.client.force_login(self.user)
        url = reverse('analytics:yearly_sale_breakdown_view')
        response = self.client.get(url, {
            'dimension': 'customer_productclass_product',
            'expanded_years': '2025',
            'route': [self.route_a.id],
        })
        self.assertEqual(response.status_code, 200)
        html = response.content.decode('utf-8')
        self.assertIn('id="yearly-sale-breakdown-table-wrapper"', html)
        self.assertIn('hx-target="#yearly-sale-breakdown-table-wrapper"', html)
        self.assertIn('Año 2024', html)
        self.assertIn('Año 2025', html)
        self.assertIn('Enero 2025', html)
        self.assertIn('Febrero 2025', html)
        self.assertNotIn('export_format=parquet&amp;dimension=customer_productclass_product&amp;expanded_years=', html)

    def test_level_1_rows_template_renders_monthly_cells_and_customer_type_label(self):
        """
        receives no parameters and verifies level 1 rows render aligned monthly cells and clean customer type labels.
        returns none after asserting exact cell counts per row and omission of id prefix for customer type nodes.
        raises assertionerror if monthly cells are missing or customer type prefix formatting is incorrect.
        """
        self.client.force_login(self.user)
        url = reverse('analytics:yearly_sale_breakdown_view')
        response = self.client.get(
            url,
            {'dimension': 'customertype_productclass_product', 'expanded_years': '2025'},
            HTTP_HX_REQUEST='true',
            HTTP_HX_TARGET='load-more-row-1',
        )
        self.assertEqual(response.status_code, 200)
        html = response.content.decode('utf-8')
        self.assertIn('Independiente', html)
        self.assertNotIn('CT_IND', html)
        self.assertEqual(html.count('<td '), 7)

    def test_child_rows_template_renders_level_5_and_monthly_cells(self):
        """
        receives no parameters and verifies child rows render l4_id links, level 5 indentation, and monthly cells.
        returns none after asserting level 4 customer type formatting and level 5 customer cell alignment.
        raises assertionerror if l4_id links, pl-32 class, or monthly cells are missing from rendered rows.
        """
        self.client.force_login(self.user)
        url = reverse('analytics:yearly_sale_breakdown_children_view')

        l4_resp = self.client.get(url, {
            'dimension': 'management_route_productclass_customertype_customer',
            'level': '4',
            'l1_id': self.bu_1.id,
            'l2_id': self.route_a.id,
            'l3_id': self.class_analgesic.id,
            'parent_node_id': f'n1_{self.bu_1.id}_{self.route_a.id}_{self.class_analgesic.id}',
            'expanded_years': '2025',
        })
        self.assertEqual(l4_resp.status_code, 200)
        l4_html = l4_resp.content.decode('utf-8')
        self.assertIn(f'l4_id={self.customer_type.id}', l4_html)
        self.assertIn('Independiente', l4_html)
        self.assertNotIn('CT_IND', l4_html)
        self.assertEqual(l4_html.count('<td '), 7)

        l5_resp = self.client.get(url, {
            'dimension': 'management_route_productclass_customertype_customer',
            'level': '5',
            'l1_id': self.bu_1.id,
            'l2_id': self.route_a.id,
            'l3_id': self.class_analgesic.id,
            'l4_id': self.customer_type.id,
            'parent_node_id': f'n1_{self.bu_1.id}_{self.route_a.id}_{self.class_analgesic.id}_{self.customer_type.id}',
            'expanded_years': '2025',
        })
        self.assertEqual(l5_resp.status_code, 200)
        l5_html = l5_resp.content.decode('utf-8')
        self.assertIn('pl-32', l5_html)
        self.assertEqual(l5_html.count('<td '), 14)

    def test_export_months_resolver_and_period_values_helper(self):
        """
        receives no parameters and verifies export month resolution and seller versus admin metric formatting.
        returns none after asserting default max month ranges, filtered month overrides, and appended row values.
        raises assertionerror if resolved month lists or appended export metrics differ from expectations.
        """
        service = YearlySaleBreakdownService(
            queryset=SaleTransaction.objects.none(),
            dimension='customer_productclass_product',
            user=self.user,
            cleaned_data={},
        )
        exporter = YearlySaleBreakdownExports(breakdown_service=service)
        self.assertEqual(
            exporter._resolve_export_months_by_year([2024, 2025], {2024: 12, 2025: 3}),
            {2024: list(range(1, 13)), 2025: [1, 2, 3]},
        )

        admin_row = []
        exporter._append_period_export_values(admin_row, net=1200.0, profit=540.0, prev_net=1000.0, is_seller=False)
        self.assertEqual(admin_row, [1200.0, 540.0, 20.0, 45.0, 'Excelente'])

        seller_row = []
        exporter._append_period_export_values(seller_row, net=1200.0, profit=540.0, prev_net=1000.0, is_seller=True)
        self.assertEqual(seller_row, [1200.0, 20.0, 'Excelente'])

        filtered_service = YearlySaleBreakdownService(
            queryset=SaleTransaction.objects.none(),
            dimension='customer_productclass_product',
            user=self.user,
            cleaned_data={'months': ['5', '1']},
        )
        filtered_exporter = YearlySaleBreakdownExports(breakdown_service=filtered_service)
        self.assertEqual(
            filtered_exporter._resolve_export_months_by_year([2025], {2025: 12}),
            {2025: [1, 5]},
        )

    def test_exports_always_include_monthly_columns_and_five_level_dimension(self):
        """
        receives no parameters and verifies csv, json, and parquet exports always include monthly breakdowns.
        returns none after asserting monthly headers, december to january continuity, seller mode, and level 5 columns.
        raises assertionerror if monthly columns, arrow schema types, or growth metrics fail expectations.
        """
        SaleTransaction.objects.create(
            doc_id='FAC-5001',
            sale_date=date(2024, 12, 18),
            customer=self.customer_1,
            route=self.route_a,
            warehouse=self.warehouse,
            product_class=self.class_analgesic,
            product=self.prod_ibuprofen,
            net_amount=Decimal('10000.00'),
            profit=Decimal('4200.00'),
            cost=Decimal('5800.00'),
            gross_amount=Decimal('11600.00'),
            quantity=Decimal('100.00'),
        )
        SaleTransaction.objects.create(
            doc_id='FAC-5002',
            sale_date=date(2025, 1, 14),
            customer=self.customer_1,
            route=self.route_a,
            warehouse=self.warehouse,
            product_class=self.class_analgesic,
            product=self.prod_ibuprofen,
            net_amount=Decimal('12000.00'),
            profit=Decimal('5400.00'),
            cost=Decimal('6600.00'),
            gross_amount=Decimal('13920.00'),
            quantity=Decimal('100.00'),
        )

        tx_service = SaleTransactionsService(user=self.user)
        service = YearlySaleBreakdownService(
            queryset=tx_service.read_transactions_by_allowed_routes(),
            dimension='management_route_productclass_customertype_customer',
            user=self.user,
            cleaned_data={},
            expanded_years=[],
        )
        exporter = YearlySaleBreakdownExports(breakdown_service=service)

        csv_rows = list(csv.reader(io.StringIO(exporter.export_yearly_sale_breakdown_csv(is_seller=False).getvalue().decode('utf-8-sig'))))
        headers = csv_rows[0]
        for expected_col in (
            'Gerencia',
            'ID Ruta',
            'Ruta',
            'ID Clase de Producto',
            'Clase de Producto',
            'ID Tipo de Cliente',
            'Tipo de Cliente',
            'ID Cliente',
            'Cliente',
            'Venta Neta 2024',
            'Utilidad 2024',
            'Venta Neta Diciembre 2024',
            'Utilidad Diciembre 2024',
            'Venta Neta 2025',
            'Utilidad 2025',
            'Venta Neta Enero 2025',
            'Utilidad Enero 2025',
            'Crecimiento % Enero 2025',
            'Venta Neta Febrero 2025',
            'Utilidad Febrero 2025',
            'Crecimiento % Febrero 2025',
            'Margen % Febrero 2025',
            'Clasificación Margen Febrero 2025',
        ):
            self.assertIn(expected_col, headers)

        records = json.loads(exporter.export_yearly_sale_breakdown_json(is_seller=False).getvalue().decode('utf-8'))
        c1_record = next(
            r for r in records
            if r['ID Cliente'] == self.customer_1.id and r['ID Ruta'] == self.route_a.id
        )
        self.assertAlmostEqual(c1_record['Venta Neta Diciembre 2024'], 10000.0, places=2)
        self.assertAlmostEqual(c1_record['Utilidad Diciembre 2024'], 4200.0, places=2)
        self.assertAlmostEqual(c1_record['Venta Neta Enero 2025'], 12000.0, places=2)
        self.assertAlmostEqual(c1_record['Utilidad Enero 2025'], 5400.0, places=2)
        self.assertAlmostEqual(c1_record['Crecimiento % Enero 2025'], 20.0, places=2)
        self.assertAlmostEqual(c1_record['Venta Neta Febrero 2025'], 15000.0, places=2)
        self.assertAlmostEqual(c1_record['Utilidad Febrero 2025'], 3500.0, places=2)
        self.assertAlmostEqual(c1_record['Crecimiento % Febrero 2025'], 25.0, places=2)

        parquet_table = pq.read_table(exporter.export_yearly_sale_breakdown_parquet(is_seller=False))
        self.assertEqual(parquet_table.schema.field('Venta Neta Enero 2025').type, pa.float64())
        self.assertEqual(parquet_table.schema.field('Utilidad Enero 2025').type, pa.float64())
        self.assertEqual(parquet_table.schema.field('Utilidad 2025').type, pa.float64())
        self.assertEqual(parquet_table.schema.field('Crecimiento % Enero 2025').type, pa.float64())
        self.assertEqual(parquet_table.schema.field('Clasificación Margen Enero 2025').type, pa.string())

        seller_records = json.loads(exporter.export_yearly_sale_breakdown_json(is_seller=True).getvalue().decode('utf-8'))
        self.assertIn('Margen Enero 2025', seller_records[0])
        self.assertNotIn('Margen % Enero 2025', seller_records[0])
        self.assertNotIn('Utilidad 2025', seller_records[0])
        self.assertNotIn('Utilidad Enero 2025', seller_records[0])

    @patch('apps.analytics.exports.async_task')
    def test_profit_export_columns_all_dimensions_and_seller_permissions(self, mock_async_task):
        """
        receives a mocked async_task callable and verifies profit export columns across dimensions, views, and tasks.
        returns none after asserting non sellers receive exact profit columns and sellers never receive profit data.
        raises assertionerror if profit columns are missing for non sellers or exposed to seller group users.
        """
        tx_service = SaleTransactionsService(user=self.user)
        for dim_key in YearlySaleBreakdownService.DIMENSION_CONFIG:
            perspective = YearlySaleBreakdownService.get_perspective(dim_key)
            tx_qs = (
                tx_service.read_transactions_by_allowed_customers()
                if perspective == 'customers'
                else tx_service.read_transactions_by_allowed_routes()
            )
            service = YearlySaleBreakdownService(
                queryset=tx_qs,
                dimension=dim_key,
                user=self.user,
                cleaned_data={},
            )
            exporter = YearlySaleBreakdownExports(breakdown_service=service)
            admin_headers, admin_rows, admin_types = exporter._build_export_dataset(is_seller=False)
            self.assertEqual(len(admin_headers), len(admin_types))
            self.assertIn('Utilidad 2024', admin_headers)
            self.assertIn('Utilidad 2025', admin_headers)
            self.assertTrue(any(h.startswith('Utilidad ') and '2025' in h and h != 'Utilidad 2025' for h in admin_headers))
            idx_profit_2025 = admin_headers.index('Utilidad 2025')
            db_profit_2025 = SaleTransaction.objects.filter(sale_date__year=2025).aggregate(p=Sum('profit'))['p']
            self.assertAlmostEqual(sum(r[idx_profit_2025] for r in admin_rows), float(db_profit_2025), places=2)

            seller_headers, _, seller_types = exporter._build_export_dataset(is_seller=True)
            self.assertEqual(len(seller_headers), len(seller_types))
            self.assertFalse(any(h.startswith('Utilidad ') for h in seller_headers))

        seller_group, _ = Group.objects.get_or_create(name='vendedor')
        seller_user = User.objects.create_user(
            username='analytics_seller',
            email='seller@datall.local',
            is_staff=False,
            is_superuser=False,
        )
        seller_user.groups.add(seller_group)
        UserRouteAccess.objects.create(user=seller_user, route=self.route_a, can_view=True)

        export_url = reverse('analytics:yearly_sale_breakdown_export_view')
        self.client.force_login(self.user)
        for fmt in ('csv', 'json', 'parquet'):
            resp = self.client.get(export_url, {
                'dimension': 'customer_productclass_product',
                'export_format': fmt,
            })
            self.assertEqual(resp.status_code, 200)
            if fmt == 'csv':
                cols = list(csv.reader(io.StringIO(resp.content.decode('utf-8-sig'))))[0]
            elif fmt == 'json':
                cols = list(json.loads(resp.content.decode('utf-8'))[0].keys())
            else:
                cols = pq.read_table(io.BytesIO(resp.content)).column_names
            self.assertIn('Utilidad 2024', cols)
            self.assertIn('Utilidad 2025', cols)
            _, _, temp_path, _ = mock_async_task.call_args[0]
            if os.path.exists(temp_path):
                os.remove(temp_path)

        self.client.force_login(seller_user)
        for fmt in ('csv', 'json', 'parquet'):
            resp = self.client.get(export_url, {
                'dimension': 'customer_productclass_product',
                'export_format': fmt,
            })
            self.assertEqual(resp.status_code, 200)
            if fmt == 'csv':
                cols = list(csv.reader(io.StringIO(resp.content.decode('utf-8-sig'))))[0]
            elif fmt == 'json':
                cols = list(json.loads(resp.content.decode('utf-8'))[0].keys())
            else:
                cols = pq.read_table(io.BytesIO(resp.content)).column_names
            self.assertFalse(any(c.startswith('Utilidad ') for c in cols))
            self.assertFalse(any(c.startswith('Margen % ') for c in cols))
            _, _, temp_path, _ = mock_async_task.call_args[0]
            if os.path.exists(temp_path):
                os.remove(temp_path)

        with tempfile.TemporaryDirectory() as tmp_dir:
            local_storage = FileSystemStorage(location=tmp_dir)
            with patch.object(GeneratedReport._meta.get_field('file'), 'storage', local_storage):
                for target_user, expect_profit in ((self.user, True), (seller_user, False)):
                    for fmt in ('csv', 'json', 'parquet'):
                        report = GeneratedReport.objects.create(
                            user=target_user,
                            title=f'Profit {target_user.username} {fmt}',
                            module_name='yearly_sale_breakdown',
                        )
                        ok = generate_yearly_sale_breakdown_report_task(
                            user_id=target_user.id,
                            req_data={'dimension': 'customer_productclass_product'},
                            cleaned_data={},
                            report_id=report.id,
                            export_format=fmt,
                        )
                        self.assertTrue(ok)
                        report.refresh_from_db()
                        with report.file.open('rb') as saved_file:
                            data = saved_file.read()
                        if fmt == 'csv':
                            cols = list(csv.reader(io.StringIO(data.decode('utf-8-sig'))))[0]
                        elif fmt == 'json':
                            cols = list(json.loads(data.decode('utf-8'))[0].keys())
                        else:
                            cols = pq.read_table(io.BytesIO(data)).column_names
                        has_profit = any(c.startswith('Utilidad ') for c in cols)
                        self.assertEqual(has_profit, expect_profit)

    def test_productclass_customertype_customer_product_hierarchy_views_and_exports(self):
        """
        receives no parameters and verifies the four level productclass to customer type dimension across services, views, and exports.
        returns none after asserting customer assignment filtering, lazy child rendering, and multi format export columns.
        raises assertionerror if aggregates, template indentation, or export datasets diverge from expected values.
        """
        dim_key = 'productclass_customertype_customer_product'
        tx_service = SaleTransactionsService(user=self.user)
        base_qs = tx_service.read_transactions_by_allowed_customers()

        filter_set = YearlySaleBreakdownFilter(
            data={'dimension': dim_key, 'route': [self.route_a.id]},
            queryset=base_qs,
        )
        self.assertTrue(filter_set.is_valid(), filter_set.errors)

        service = YearlySaleBreakdownService(
            queryset=filter_set.qs,
            dimension=dim_key,
            user=self.user,
            cleaned_data=filter_set.form.cleaned_data,
            expanded_years=[2025],
        )

        l1_ids = [row['product_class_id'] for row in service.get_level_1_queryset()]
        self.assertEqual(l1_ids, [self.class_analgesic.id, self.class_antibiotic.id])

        l1_items = service.get_level_1_items(l1_ids)
        self.assertEqual(len(l1_items), 2)
        self.assertTrue(l1_items[0]['is_class'])
        self.assertTrue(l1_items[0]['has_children'])

        l2_types = service.get_level_children(
            target_level=2,
            parent_filters={'l1_id': self.class_analgesic.id, 'parent_node_id': f'n1_{self.class_analgesic.id}'},
        )
        self.assertEqual([t['id'] for t in l2_types], [self.customer_type.id])
        self.assertTrue(l2_types[0]['is_customer_type'])
        self.assertTrue(l2_types[0]['has_children'])

        l3_customers = service.get_level_children(
            target_level=3,
            parent_filters={
                'l1_id': self.class_analgesic.id,
                'l2_id': self.customer_type.id,
                'parent_node_id': l2_types[0]['node_id'],
            },
        )
        self.assertEqual([c['id'] for c in l3_customers], [self.customer_1.id])
        self.assertTrue(l3_customers[0]['is_customer'])
        self.assertTrue(l3_customers[0]['has_children'])

        l4_products = service.get_level_children(
            target_level=4,
            parent_filters={
                'l1_id': self.class_analgesic.id,
                'l2_id': self.customer_type.id,
                'l3_id': self.customer_1.id,
                'parent_node_id': l3_customers[0]['node_id'],
            },
        )
        l4_map = {p['id']: p for p in l4_products}
        self.assertEqual(set(l4_map.keys()), {self.prod_paracetamol.id, self.prod_ibuprofen.id})
        self.assertFalse(l4_map[self.prod_paracetamol.id]['has_children'])
        self.assertTrue(l4_map[self.prod_paracetamol.id]['is_product'])
        ibu_2025 = next(t for t in l4_map[self.prod_ibuprofen.id]['totals'] if t['year'] == 2025)
        self.assertAlmostEqual(ibu_2025['net'], 15000.0, places=2)

        self.client.force_login(self.user)
        main_resp = self.client.get(
            reverse('analytics:yearly_sale_breakdown_view'),
            {'dimension': dim_key, 'route': [self.route_a.id], 'expanded_years': '2025'},
        )
        self.assertEqual(main_resp.status_code, 200)
        main_html = main_resp.content.decode('utf-8')
        self.assertIn('Clase de producto → Tipo de cliente → Cliente → Producto', main_html)
        self.assertIn('Analgésicos', main_html)
        self.assertNotIn('PC_ANALG', main_html)

        children_url = reverse('analytics:yearly_sale_breakdown_children_view')
        l2_resp = self.client.get(children_url, {
            'dimension': dim_key,
            'level': '2',
            'l1_id': self.class_analgesic.id,
            'parent_node_id': f'n1_{self.class_analgesic.id}',
            'route': [self.route_a.id],
            'expanded_years': '2025',
        })
        self.assertEqual(l2_resp.status_code, 200)
        l2_html = l2_resp.content.decode('utf-8')
        self.assertIn('pl-8', l2_html)
        self.assertIn('Independiente', l2_html)
        self.assertNotIn('CT_IND', l2_html)
        self.assertIn(f'l2_id={self.customer_type.id}', l2_html)

        l3_resp = self.client.get(children_url, {
            'dimension': dim_key,
            'level': '3',
            'l1_id': self.class_analgesic.id,
            'l2_id': self.customer_type.id,
            'parent_node_id': l2_types[0]['node_id'],
            'route': [self.route_a.id],
            'expanded_years': '2025',
        })
        self.assertEqual(l3_resp.status_code, 200)
        l3_html = l3_resp.content.decode('utf-8')
        self.assertIn('pl-16', l3_html)
        self.assertIn(self.customer_1.id.upper(), l3_html)
        self.assertIn(f'l3_id={self.customer_1.id}', l3_html)

        l4_resp = self.client.get(children_url, {
            'dimension': dim_key,
            'level': '4',
            'l1_id': self.class_analgesic.id,
            'l2_id': self.customer_type.id,
            'l3_id': self.customer_1.id,
            'parent_node_id': l3_customers[0]['node_id'],
            'route': [self.route_a.id],
            'expanded_years': '2025',
        })
        self.assertEqual(l4_resp.status_code, 200)
        l4_html = l4_resp.content.decode('utf-8')
        self.assertIn('pl-24', l4_html)
        self.assertIn(self.prod_paracetamol.id.upper(), l4_html)
        self.assertIn(self.prod_ibuprofen.id.upper(), l4_html)

        exporter = YearlySaleBreakdownExports(breakdown_service=service)
        csv_rows = list(csv.reader(io.StringIO(exporter.export_yearly_sale_breakdown_csv(is_seller=False).getvalue().decode('utf-8-sig'))))
        expected_cols = [
            'ID Clase de Producto',
            'Clase de Producto',
            'ID Tipo de Cliente',
            'Tipo de Cliente',
            'ID Cliente',
            'Cliente',
            'ID Ruta Asignada',
            'Ruta Asignada',
            'Gerencia de Ruta',
            'ID Producto',
            'Producto',
        ]
        self.assertEqual(csv_rows[0][:len(expected_cols)], expected_cols)
        json_records = json.loads(exporter.export_yearly_sale_breakdown_json(is_seller=False).getvalue().decode('utf-8'))
        self.assertEqual(len(json_records), 3)
        self.assertEqual({r['ID Cliente'] for r in json_records}, {self.customer_1.id})
        parquet_table = pq.read_table(exporter.export_yearly_sale_breakdown_parquet(is_seller=False))
        self.assertEqual(parquet_table.num_rows, 3)
        self.assertIn('Utilidad 2025', parquet_table.column_names)


class CustomerKpisAgreementsTestCase(TestCase):
    """
    validates active customer agreements calculations across customer kpis services, templates, and exports.
    receives test fixtures created in setuptestdata and checks agreement counts independent of date filters.
    raises assertionerror if active agreement counts or rendered outputs fail expectations.
    """

    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_user(
            username='analytics_agreements_tester',
            email='tester@datall.local',
            is_superuser=True,
            is_staff=True,
        )
        cls.bu = BusinessUnit.objects.create(
            id='bu_kpis',
            name='Unidad KPIs',
            business_unit_type=BusinessUnit.BusinessUnitTypeChoices.UNIT,
        )
        cls.route_type = RouteType.objects.create(id='rt_kpi', name='Ruta KPI')
        cls.sale_channel = SaleChannel.objects.create(id='sc_kpi', name='Canal KPI')
        cls.route = Route.objects.create(
            id='R-KPI-1',
            name='Ruta KPI 1',
            business_unit=cls.bu,
            route_type=cls.route_type,
            sale_channel=cls.sale_channel,
            is_active=True,
        )
        cls.benefit = CommercialBenefit.objects.create(
            name='Descuento Especial',
            benefit_type='fixed_discount',
            cost=Decimal('500.00'),
            is_active=True,
        )
        cls.customer_type = CustomerType.objects.create(id='ct_kpi', name='Tipo KPI')
        today = timezone.localdate()
        cls.today = today

        cls.c_active = Customer.objects.create(
            id='C-ACT',
            name='Cliente Con Convenios Activos',
            registration_date=today - timedelta(days=365),
            customer_type=cls.customer_type,
        )
        cls.c_expired = Customer.objects.create(
            id='C-EXP',
            name='Cliente Solo Vencidos',
            registration_date=today - timedelta(days=365),
            customer_type=cls.customer_type,
        )
        cls.c_none = Customer.objects.create(
            id='C-NONE',
            name='Cliente Sin Convenios',
            registration_date=today - timedelta(days=365),
            customer_type=cls.customer_type,
        )

        
        CustomerAgreement.objects.create(
            customer=cls.c_active,
            route=cls.route,
            benefit=cls.benefit,
            start_date=today - timedelta(days=30),
            end_date=today + timedelta(days=30),
        )
        CustomerAgreement.objects.create(
            customer=cls.c_active,
            route=cls.route,
            benefit=cls.benefit,
            start_date=today - timedelta(days=10),
            end_date=None,
        )
        CustomerAgreement.objects.create(
            customer=cls.c_active,
            route=cls.route,
            benefit=cls.benefit,
            start_date=today - timedelta(days=90),
            end_date=today - timedelta(days=1),
        )
        CustomerAgreement.objects.create(
            customer=cls.c_active,
            route=cls.route,
            benefit=cls.benefit,
            start_date=today + timedelta(days=10),
            end_date=today + timedelta(days=60),
        )

        
        CustomerAgreement.objects.create(
            customer=cls.c_expired,
            route=cls.route,
            benefit=cls.benefit,
            start_date=today - timedelta(days=100),
            end_date=today - timedelta(days=10),
        )

    def _get_service(self, date_start=None, date_end=None):
        return CustomerKpisService(
            user=self.user,
            customers_qs=Customer.objects.filter(id__in=[self.c_active.id, self.c_expired.id, self.c_none.id]),
            transactions_qs=SaleTransaction.objects.none(),
            ars_qs=AccountsReceivable.objects.none(),
            date_start=date_start,
            date_end=date_end,
        )

    def test_get_active_agreements_map(self):
        service = self._get_service()
        agreements_map = service._get_active_agreements_map([
            self.c_active.id,
            self.c_expired.id,
            self.c_none.id,
        ])
        self.assertEqual(agreements_map.get(self.c_active.id), 2)
        self.assertIsNone(agreements_map.get(self.c_expired.id))
        self.assertIsNone(agreements_map.get(self.c_none.id))

    def test_read_customer_kpis_populates_active_agreements(self):
        service = self._get_service()
        results = service.read_customer_kpis()
        by_id = {c.id: c for c in results}

        self.assertEqual(by_id[self.c_active.id].active_agreements, 2)
        self.assertEqual(by_id[self.c_expired.id].active_agreements, 0)
        self.assertEqual(by_id[self.c_none.id].active_agreements, 0)

    def test_active_agreements_unaffected_by_date_filters(self):
        
        past_start = self.today - timedelta(days=60)
        past_end = self.today - timedelta(days=30)
        service = self._get_service(date_start=past_start, date_end=past_end)
        results = service.read_customer_kpis()
        by_id = {c.id: c for c in results}

        self.assertEqual(by_id[self.c_active.id].active_agreements, 2)
        self.assertEqual(by_id[self.c_expired.id].active_agreements, 0)
        self.assertEqual(by_id[self.c_none.id].active_agreements, 0)

    def test_customer_profile_service_sets_active_agreements(self):
        profile_service = CustomerProfileService(
            user=self.user,
            customer=self.c_active,
            customers_qs=Customer.objects.filter(id=self.c_active.id),
            transactions_qs=SaleTransaction.objects.none(),
            ars_qs=AccountsReceivable.objects.none(),
        )
        customer = profile_service.build_profile()
        self.assertEqual(customer.active_agreements, 2)

        expired_service = CustomerProfileService(
            user=self.user,
            customer=self.c_expired,
            customers_qs=Customer.objects.filter(id=self.c_expired.id),
            transactions_qs=SaleTransaction.objects.none(),
            ars_qs=AccountsReceivable.objects.none(),
        )
        expired_customer = expired_service.build_profile()
        self.assertEqual(expired_customer.active_agreements, 0)

    def test_customer_kpis_exports_excel_active_agreements(self):
        service = self._get_service()
        exporter = CustomerKpisExports(customer_kpis_service=service)
        excel_buffer = exporter.export_customer_kpis_report()
        wb = openpyxl.load_workbook(excel_buffer)
        ws = wb['Listado de Clientes']

        
        found = False
        for row in range(3, ws.max_row + 1):
            if ws.cell(row=row, column=1).value == self.c_active.id:
                
                self.assertEqual(ws.cell(row=row, column=19).value, 2)
                found = True
                break
        self.assertTrue(found, "Customer C-ACT was not found in exported Excel")

    def test_template_rows_renders_active_agreements_link(self):
        service = self._get_service()
        results = service.read_customer_kpis()

        rendered = render_to_string(
            'analytics/customer_kpis/partials/_customer_kpis_rows.html',
            {'customers': results}
        )

        detail_url = reverse('customers:customer_detail_view', kwargs={'pk': self.c_active.id})
        self.assertIn(detail_url, rendered)
        self.assertIn('Ver convenios de Cliente Con Convenios Activos', rendered)
        self.assertIn('<span class="text-muted">0</span>', rendered)


class StockBreakdownTestCase(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_user(username='test_stock_user', password='password')

        cls.cat1 = ProductCategory.objects.create(id='CAT1', name='Farmacia')
        cls.cat2 = ProductCategory.objects.create(id='CAT2', name='Alimentos')

        cls.class1 = ProductClass.objects.create(id='CLS1', name='Antibióticos', product_category=cls.cat1)
        cls.class2 = ProductClass.objects.create(id='CLS2', name='Croquetas', product_category=cls.cat2)

        cls.prod1 = Product.objects.create(id='P1', name='Amoxicilina', product_class=cls.class1)
        cls.prod2 = Product.objects.create(id='P2', name='Cefalexina', product_class=cls.class1)
        cls.prod3 = Product.objects.create(id='P3', name='Diamond Adult', product_class=cls.class2)

        cls.wh_main = Warehouse.objects.create(
            id='wh_main',
            name='Almacén Central',
            warehouse_type=Warehouse.WarehouseTypeChoices.WAREHOUSE
        )
        cls.wh_sec = Warehouse.objects.create(
            id='wh_sec',
            name='Almacén Secundario',
            warehouse_type=Warehouse.WarehouseTypeChoices.WAREHOUSE
        )
        cls.wh_retail = Warehouse.objects.create(
            id='wh_ret',
            name='Tienda Norte',
            warehouse_type=Warehouse.WarehouseTypeChoices.RETAIL
        )

        Stock.objects.create(product=cls.prod1, warehouse=cls.wh_main, quantity=Decimal('100.00'), lot_number='L1')
        Stock.objects.create(product=cls.prod1, warehouse=cls.wh_sec, quantity=Decimal('50.00'), lot_number='L2')
        Stock.objects.create(product=cls.prod2, warehouse=cls.wh_main, quantity=Decimal('20.00'), lot_number='L3')
        Stock.objects.create(product=cls.prod3, warehouse=cls.wh_retail, quantity=Decimal('80.00'), lot_number='L4')

    def test_default_warehouses_resolution(self):
        service = StockBreakdownService(queryset=Stock.objects.all())
        wh_ids = [w.id for w in service.active_warehouses]
        self.assertIn('wh_main', wh_ids)
        self.assertIn('wh_sec', wh_ids)
        self.assertNotIn('wh_ret', wh_ids)

    def test_level_1_items_and_totals(self):
        service = StockBreakdownService(queryset=Stock.objects.all())
        l1_qs = service.get_level_1_queryset()
        self.assertEqual(l1_qs.count(), 1)

        top_ids = [i[service.l1_id_field] for i in l1_qs]
        items = service.get_level_1_items(top_ids)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]['id'], 'CAT1')
        self.assertEqual(items[0]['total_overall'], 170.0)

    def test_level_children(self):
        service = StockBreakdownService(queryset=Stock.objects.all())
        l2_items = service.get_level_children(target_level=2, parent_filters={'l1_id': 'CAT1'})
        self.assertEqual(len(l2_items), 1)
        self.assertEqual(l2_items[0]['id'], 'CLS1')
        self.assertEqual(l2_items[0]['total_overall'], 170.0)

        l3_items = service.get_level_children(target_level=3, parent_filters={'l1_id': 'CAT1', 'l2_id': 'CLS1'})
        self.assertEqual(len(l3_items), 2)
        p1_item = next(i for i in l3_items if i['id'] == 'P1')
        self.assertEqual(p1_item['total_overall'], 150.0)
        self.assertTrue(p1_item['has_children'])
        self.assertTrue(p1_item['is_product'])

        l4_items = service.get_level_children(target_level=4, parent_filters={'l1_id': 'CAT1', 'l2_id': 'CLS1', 'l3_id': 'P1'})
        self.assertEqual(len(l4_items), 2)
        lot_numbers = [item['lot_number'] for item in l4_items]
        self.assertIn('L1', lot_numbers)
        self.assertIn('L2', lot_numbers)
        self.assertTrue(all(item['is_lot'] for item in l4_items))
        self.assertTrue(all(not item['has_children'] for item in l4_items))

    def test_filter_selection_with_retail_warehouse(self):
        form_data = {
            'warehouse': [self.wh_retail.pk],
        }
        filter_set = StockBreakdownFilter(form_data, queryset=Stock.objects.all())
        self.assertTrue(filter_set.is_valid())
        service = StockBreakdownService(
            queryset=filter_set.qs,
            cleaned_data=filter_set.form.cleaned_data
        )
        l1_qs = service.get_level_1_queryset()
        self.assertEqual(l1_qs.count(), 1)
        self.assertEqual(l1_qs.first()[service.l1_id_field], 'CAT2')

    def test_excel_export_generation(self):
        service = StockBreakdownService(queryset=Stock.objects.all())
        exporter = StockBreakdownExports(breakdown_service=service)
        buf = exporter.export_stock_breakdown_excel()
        self.assertGreater(len(buf.getvalue()), 0)
        wb = openpyxl.load_workbook(buf)
        self.assertIn("Existencias por Almacén", wb.sheetnames)
        ws = wb["Existencias por Almacén"]
        found_lot = any("Lote:" in str(cell.value) for row in ws.iter_rows() for cell in row)
        self.assertTrue(found_lot)

    def test_kpis_calculation_and_buckets(self):
        from dateutil.relativedelta import relativedelta
        today = timezone.localdate()
        m0_start = today.replace(day=1)

        prod_neg = Product.objects.create(id='P_NEG', name='Prod Negativo', product_class=self.class1)
        prod_zero = Product.objects.create(id='P_ZERO', name='Prod Cero', product_class=self.class1)
        prod_exp = Product.objects.create(id='P_EXP', name='Prod Expirando', product_class=self.class1)

        Stock.objects.create(product=prod_neg, warehouse=self.wh_main, quantity=Decimal('-5.00'), lot_number='L_NEG')
        Stock.objects.create(product=prod_zero, warehouse=self.wh_main, quantity=Decimal('0.00'), lot_number='L_ZERO')

        Stock.objects.create(
            product=prod_exp,
            warehouse=self.wh_main,
            quantity=Decimal('10.00'),
            lot_number='L_EXPIRED',
            expiration_date=m0_start - timedelta(days=5)
        )
        Stock.objects.create(
            product=prod_exp,
            warehouse=self.wh_sec,
            quantity=Decimal('15.00'),
            lot_number='L_M01',
            expiration_date=m0_start + relativedelta(days=12)
        )
        Stock.objects.create(
            product=prod_exp,
            warehouse=self.wh_main,
            quantity=Decimal('25.00'),
            lot_number='L_M23',
            expiration_date=m0_start + relativedelta(months=2, days=5)
        )
        Stock.objects.create(
            product=prod_exp,
            warehouse=self.wh_main,
            quantity=Decimal('35.00'),
            lot_number='L_M45',
            expiration_date=m0_start + relativedelta(months=4, days=5)
        )
        Stock.objects.create(
            product=prod_exp,
            warehouse=self.wh_main,
            quantity=Decimal('45.00'),
            lot_number='L_M6P',
            expiration_date=m0_start + relativedelta(months=7, days=5)
        )

        service = StockBreakdownService(queryset=Stock.objects.all())
        kpis = service.get_kpis()

        self.assertEqual(kpis['products_with_stock'], 4)
        self.assertEqual(kpis['total_stock'], 295.0)
        self.assertEqual(kpis['expired_units'], 10.0)
        self.assertEqual(kpis['expired_products'], 1)
        self.assertEqual(kpis['expires_0_2_months'], 15.0)
        self.assertEqual(kpis['expires_3_4_months'], 25.0)
        self.assertEqual(kpis['expires_5_6_months'], 35.0)
        self.assertEqual(kpis['expires_6_plus_months'], 45.0)

    def test_stock_breakdown_views_and_child_rendering(self):
        self.client.force_login(self.user)
        url = reverse('analytics:stock_breakdown_view')
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertIn('kpis', response.context)
        self.assertGreater(response.context['kpis']['total_stock'], 0)

        child_url = reverse('analytics:stock_breakdown_children_view')
        child_resp = self.client.get(child_url, {
            'level': 4,
            'l1_id': 'CAT1',
            'l2_id': 'CLS1',
            'l3_id': 'P1',
            'parent_node_id': 'n1_CAT1_CLS1_P1'
        })
        self.assertEqual(child_resp.status_code, 200)
        content = child_resp.content.decode('utf-8')
        self.assertIn('Lote: L1', content)
        self.assertIn('Lote: L2', content)

    def test_expiration_filters(self):
        from dateutil.relativedelta import relativedelta
        today = timezone.localdate()
        m0_start = today.replace(day=1)

        prod = Product.objects.create(id='P_FLT', name='Prod Filtro', product_class=self.class1)
        s_exp = Stock.objects.create(
            product=prod, warehouse=self.wh_main, quantity=Decimal('10.00'), lot_number='L_EXP',
            expiration_date=today - timedelta(days=5)
        )
        s_b1 = Stock.objects.create(
            product=prod, warehouse=self.wh_main, quantity=Decimal('20.00'), lot_number='L_B1',
            expiration_date=m0_start + relativedelta(days=15)
        )
        s_b2 = Stock.objects.create(
            product=prod, warehouse=self.wh_main, quantity=Decimal('30.00'), lot_number='L_B2',
            expiration_date=m0_start + relativedelta(months=2, days=15)
        )
        s_b3 = Stock.objects.create(
            product=prod, warehouse=self.wh_main, quantity=Decimal('40.00'), lot_number='L_B3',
            expiration_date=m0_start + relativedelta(months=4, days=15)
        )
        s_b4 = Stock.objects.create(
            product=prod, warehouse=self.wh_main, quantity=Decimal('50.00'), lot_number='L_B4',
            expiration_date=m0_start + relativedelta(months=7, days=15)
        )

        f_expired = StockBreakdownFilter({'expiration_status': 'expired'}, queryset=Stock.objects.all())
        self.assertTrue(f_expired.is_valid())
        expired_pks = set(f_expired.qs.values_list('pk', flat=True))
        self.assertIn(s_exp.pk, expired_pks)
        self.assertNotIn(s_b1.pk, expired_pks)
        self.assertNotIn(s_b4.pk, expired_pks)

        f_not_expired = StockBreakdownFilter({'expiration_status': 'not_expired'}, queryset=Stock.objects.all())
        self.assertTrue(f_not_expired.is_valid())
        not_expired_pks = set(f_not_expired.qs.values_list('pk', flat=True))
        self.assertNotIn(s_exp.pk, not_expired_pks)
        self.assertIn(s_b1.pk, not_expired_pks)
        self.assertIn(s_b4.pk, not_expired_pks)

        f_b1 = StockBreakdownFilter({'expiration_buckets': ['0_2']}, queryset=Stock.objects.all())
        self.assertTrue(f_b1.is_valid())
        b1_pks = set(f_b1.qs.values_list('pk', flat=True))
        self.assertIn(s_b1.pk, b1_pks)
        self.assertNotIn(s_b2.pk, b1_pks)

        f_multi = StockBreakdownFilter({'expiration_buckets': ['3_4', '5_6']}, queryset=Stock.objects.all())
        self.assertTrue(f_multi.is_valid())
        multi_pks = set(f_multi.qs.values_list('pk', flat=True))
        self.assertIn(s_b2.pk, multi_pks)
        self.assertIn(s_b3.pk, multi_pks)
        self.assertNotIn(s_b1.pk, multi_pks)
        self.assertNotIn(s_b4.pk, multi_pks)

        f_range = StockBreakdownFilter({
            'expiration_date_from': (m0_start + relativedelta(months=2)).strftime('%Y-%m-%d'),
            'expiration_date_to': (m0_start + relativedelta(months=3)).strftime('%Y-%m-%d'),
        }, queryset=Stock.objects.all())
        self.assertTrue(f_range.is_valid())
        range_pks = set(f_range.qs.values_list('pk', flat=True))
        self.assertIn(s_b2.pk, range_pks)
        self.assertNotIn(s_b1.pk, range_pks)
        self.assertNotIn(s_b3.pk, range_pks)

        self.client.force_login(self.user)
        resp = self.client.get(reverse('analytics:stock_breakdown_view'), {
            'expiration_status': 'expired'
        })
        self.assertEqual(resp.status_code, 200)
        self.assertIn('kpis', resp.context)


class CustomerKpisMonthlyGrowthFilterTestCase(TestCase):
    """
    validates monthly percentage growth filtering across customer kpis filters, services, exports, and views.
    receives test fixtures from setuptestdata and asserts expected filtered customer subsets and outputs.
    raises assertionerror if growth bounds or rendered views deviate from expected values.
    """

    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_user(
            username='analytics_growth_tester',
            email='growth@datall.local',
            is_superuser=True,
            is_staff=True,
        )
        cls.bu = BusinessUnit.objects.create(
            id='bu_growth',
            name='Unidad Crecimiento',
            business_unit_type=BusinessUnit.BusinessUnitTypeChoices.UNIT,
        )
        cls.route_type = RouteType.objects.create(id='rt_grw', name='Ruta Crecimiento')
        cls.sale_channel = SaleChannel.objects.create(id='sc_grw', name='Canal Crecimiento')
        cls.warehouse = Warehouse.objects.create(id='wh_grw', name='Almacén Crecimiento')
        cls.route = Route.objects.create(
            id='R-GRW-1',
            name='Ruta GRW 1',
            business_unit=cls.bu,
            route_type=cls.route_type,
            sale_channel=cls.sale_channel,
            is_active=True,
        )
        cls.category = ProductCategory.objects.create(id='cat_grw', name='Categoría GRW')
        cls.product_class = ProductClass.objects.create(
            id='pc_grw',
            name='Clase GRW',
            product_category=cls.category,
        )
        cls.product = Product.objects.create(
            id='P-GRW-1',
            name='Producto GRW 1',
            product_class=cls.product_class,
        )
        cls.customer_type = CustomerType.objects.create(id='ct_grw', name='Tipo GRW')

        today = timezone.localdate()
        cls.today = today
        cls.curr_month_start = today.replace(day=1)
        cls.prev_month_end = cls.curr_month_start - timedelta(days=1)
        cls.prev_month_start = cls.prev_month_end.replace(day=1)
        cls.hist_date = cls.prev_month_start - timedelta(days=20)

        cls.c_grew = Customer.objects.create(
            id='C-GRW-POS',
            name='Cliente Creció',
            registration_date=today - timedelta(days=365),
            customer_type=cls.customer_type,
        )
        cls.c_new_buyer = Customer.objects.create(
            id='C-GRW-NEW',
            name='Cliente Nuevo Mes Actual',
            registration_date=today - timedelta(days=365),
            customer_type=cls.customer_type,
        )
        cls.c_declined = Customer.objects.create(
            id='C-GRW-NEG',
            name='Cliente Decreció',
            registration_date=today - timedelta(days=365),
            customer_type=cls.customer_type,
        )
        cls.c_flat = Customer.objects.create(
            id='C-GRW-FLT',
            name='Cliente Igual',
            registration_date=today - timedelta(days=365),
            customer_type=cls.customer_type,
        )
        cls.c_zero = Customer.objects.create(
            id='C-GRW-ZRO',
            name='Cliente Cero',
            registration_date=today - timedelta(days=365),
            customer_type=cls.customer_type,
        )

        cls.test_customer_ids = [
            cls.c_grew.id,
            cls.c_new_buyer.id,
            cls.c_declined.id,
            cls.c_flat.id,
            cls.c_zero.id,
        ]

        for customer in [cls.c_grew, cls.c_new_buyer, cls.c_declined, cls.c_flat, cls.c_zero]:
            CustomerAssignment.objects.create(
                customer=customer,
                route=cls.route,
                start_date=today - timedelta(days=365),
                end_date=None,
            )

        tx_specs = [
            ('GRW-1', cls.prev_month_start, cls.c_grew, Decimal('1000.00'), Decimal('200.00')),
            ('GRW-2', today, cls.c_grew, Decimal('1500.00'), Decimal('300.00')),
            ('GRW-3', today, cls.c_new_buyer, Decimal('500.00'), Decimal('100.00')),
            ('GRW-4', cls.prev_month_start, cls.c_declined, Decimal('1000.00'), Decimal('200.00')),
            ('GRW-5', today, cls.c_declined, Decimal('700.00'), Decimal('140.00')),
            ('GRW-6', cls.prev_month_start, cls.c_flat, Decimal('1000.00'), Decimal('200.00')),
            ('GRW-7', today, cls.c_flat, Decimal('1000.00'), Decimal('200.00')),
            ('GRW-8', cls.hist_date, cls.c_zero, Decimal('2000.00'), Decimal('400.00')),
        ]
        for doc_id, sale_date, customer, net_amount, profit in tx_specs:
            SaleTransaction.objects.create(
                doc_id=doc_id,
                sale_date=sale_date,
                customer=customer,
                route=cls.route,
                warehouse=cls.warehouse,
                product_class=cls.product_class,
                product=cls.product,
                net_amount=net_amount,
                profit=profit,
                cost=net_amount - profit,
                gross_amount=net_amount,
                quantity=Decimal('10.00'),
            )

    def _get_service(self, filter_params=None, date_start=None, date_end=None, customer_ids=None):
        ids = customer_ids or self.test_customer_ids
        customers_qs = Customer.objects.filter(id__in=ids)
        filter_set = CustomerKpisFilter(filter_params or {}, queryset=customers_qs)
        self.assertTrue(filter_set.is_valid(), filter_set.errors)
        return CustomerKpisService(
            user=self.user,
            customers_qs=filter_set.qs,
            transactions_qs=SaleTransaction.objects.filter(customer_id__in=ids),
            ars_qs=AccountsReceivable.objects.none(),
            date_start=date_start,
            date_end=date_end,
            cleaned_data=filter_set.form.cleaned_data,
        )

    def test_growth_filter_grew_vs_not_grew(self):
        grew_service = self._get_service({'growth_min_op': 'gt', 'growth_min': '0'})
        ordered_grew_ids = {c.id for c in grew_service.get_ordered_customers()}
        read_grew_ids = {c.id for c in grew_service.read_customer_kpis()}
        expected_grew = {self.c_grew.id, self.c_new_buyer.id}
        self.assertEqual(ordered_grew_ids, expected_grew)
        self.assertEqual(read_grew_ids, expected_grew)

        not_grew_service = self._get_service({'growth_max_op': 'lte', 'growth_max': '0'})
        ordered_not_grew_ids = {c.id for c in not_grew_service.get_ordered_customers()}
        read_not_grew_ids = {c.id for c in not_grew_service.read_customer_kpis()}
        expected_not_grew = {self.c_declined.id, self.c_flat.id, self.c_zero.id}
        self.assertEqual(ordered_not_grew_ids, expected_not_grew)
        self.assertEqual(read_not_grew_ids, expected_not_grew)

        declined_service = self._get_service({'growth_max_op': 'lt', 'growth_max': '0'})
        self.assertEqual({c.id for c in declined_service.get_ordered_customers()}, {self.c_declined.id})
        self.assertEqual({c.id for c in declined_service.read_customer_kpis()}, {self.c_declined.id})

    def test_growth_filter_custom_bounds_and_exact_edges(self):
        bounded_service = self._get_service({
            'growth_min_op': 'gte',
            'growth_min': '-50',
            'growth_max_op': 'lte',
            'growth_max': '60',
        })
        expected_bounded = {self.c_grew.id, self.c_declined.id, self.c_flat.id, self.c_zero.id}
        self.assertEqual({c.id for c in bounded_service.get_ordered_customers()}, expected_bounded)
        self.assertEqual({c.id for c in bounded_service.read_customer_kpis()}, expected_bounded)

        strict_service = self._get_service({
            'growth_min_op': 'gt',
            'growth_min': '-30',
            'growth_max_op': 'lt',
            'growth_max': '50',
        })
        expected_strict = {self.c_flat.id, self.c_zero.id}
        self.assertEqual({c.id for c in strict_service.get_ordered_customers()}, expected_strict)
        self.assertEqual({c.id for c in strict_service.read_customer_kpis()}, expected_strict)

    def test_growth_filter_independent_of_analysis_date_range(self):
        hist_start = self.hist_date - timedelta(days=5)
        hist_end = self.hist_date + timedelta(days=5)
        service = self._get_service(
            {'growth_min_op': 'gt', 'growth_min': '0'},
            date_start=hist_start,
            date_end=hist_end,
        )
        expected_grew = {self.c_grew.id, self.c_new_buyer.id}
        self.assertEqual({c.id for c in service.get_ordered_customers()}, expected_grew)
        self.assertEqual({c.id for c in service.read_customer_kpis()}, expected_grew)

        combined = self._get_service(
            {
                'growth_min_op': 'gt',
                'growth_min': '0',
                'contrib_min_op': 'gte',
                'contrib_min_amount': '1200',
            },
            date_start=self.prev_month_start,
            date_end=self.today,
        )
        self.assertEqual({c.id for c in combined.get_ordered_customers()}, {self.c_grew.id})
        self.assertEqual({c.id for c in combined.read_customer_kpis()}, {self.c_grew.id})

    def test_growth_filter_january_previous_december_boundary(self):
        c_jan_up = Customer.objects.create(
            id='C-JAN-UP',
            name='Cliente Enero Sube',
            registration_date=date(2025, 1, 1),
            customer_type=self.customer_type,
        )
        c_jan_dn = Customer.objects.create(
            id='C-JAN-DN',
            name='Cliente Enero Baja',
            registration_date=date(2025, 1, 1),
            customer_type=self.customer_type,
        )
        jan_ids = [c_jan_up.id, c_jan_dn.id]
        for idx, (cust, dec_amt, jan_amt) in enumerate([
            (c_jan_up, Decimal('1000.00'), Decimal('1400.00')),
            (c_jan_dn, Decimal('1000.00'), Decimal('800.00')),
        ]):
            SaleTransaction.objects.create(
                doc_id=f'JAN-DEC-{idx}',
                sale_date=date(2025, 12, 10),
                customer=cust,
                route=self.route,
                warehouse=self.warehouse,
                product_class=self.product_class,
                product=self.product,
                net_amount=dec_amt,
                profit=Decimal('100.00'),
                cost=dec_amt - Decimal('100.00'),
                gross_amount=dec_amt,
                quantity=Decimal('5.00'),
            )
            SaleTransaction.objects.create(
                doc_id=f'JAN-CUR-{idx}',
                sale_date=date(2026, 1, 10),
                customer=cust,
                route=self.route,
                warehouse=self.warehouse,
                product_class=self.product_class,
                product=self.product,
                net_amount=jan_amt,
                profit=Decimal('100.00'),
                cost=jan_amt - Decimal('100.00'),
                gross_amount=jan_amt,
                quantity=Decimal('5.00'),
            )

        with patch('django.utils.timezone.localdate', return_value=date(2026, 1, 15)):
            grew_service = self._get_service(
                {'growth_min_op': 'gt', 'growth_min': '0'},
                customer_ids=jan_ids,
            )
            self.assertEqual({c.id for c in grew_service.get_ordered_customers()}, {c_jan_up.id})
            self.assertEqual({c.id for c in grew_service.read_customer_kpis()}, {c_jan_up.id})

            declined_service = self._get_service(
                {'growth_max_op': 'lte', 'growth_max': '0'},
                customer_ids=jan_ids,
            )
            self.assertEqual({c.id for c in declined_service.get_ordered_customers()}, {c_jan_dn.id})
            self.assertEqual({c.id for c in declined_service.read_customer_kpis()}, {c_jan_dn.id})

    def test_growth_filter_stats_and_excel_export(self):
        service = self._get_service({'growth_min_op': 'gt', 'growth_min': '0'})
        stats = service.get_stats()
        self.assertEqual(stats['total_customers'], 2)

        exporter = CustomerKpisExports(customer_kpis_service=service)
        excel_buffer = exporter.export_customer_kpis_report()
        wb = openpyxl.load_workbook(excel_buffer)
        ws_summary = wb['Resumen Ejecutivo']
        ws_list = wb['Listado de Clientes']

        subtitle = ws_summary.cell(row=2, column=1).value
        self.assertIn('Crecimiento mensual: > 0.00%', subtitle)

        exported_ids = {
            ws_list.cell(row=r, column=1).value
            for r in range(3, ws_list.max_row + 1)
            if ws_list.cell(row=r, column=1).value
        }
        self.assertEqual(exported_ids, {self.c_grew.id, self.c_new_buyer.id})

    def test_customer_kpis_view_filter_placement_and_filtering(self):
        self.client.force_login(self.user)
        url = reverse('analytics:customer_kpis_view')

        base_resp = self.client.get(url)
        self.assertEqual(base_resp.status_code, 200)
        base_html = base_resp.content.decode('utf-8')
        self.assertIn('id="id_growth_min_op"', base_html)
        self.assertIn('id="id_growth_min"', base_html)
        self.assertIn('id="id_growth_max_op"', base_html)
        self.assertIn('id="id_growth_max"', base_html)

        pos_period = base_html.index('Periodo de análisis')
        pos_growth = base_html.index('Crecimiento mensual (%)')
        pos_attrs = base_html.index('Atributos del cliente')
        self.assertLess(pos_period, pos_growth)
        self.assertLess(pos_growth, pos_attrs)

        filtered_resp = self.client.get(url, {
            'customer': 'C-GRW',
            'growth_min_op': 'gt',
            'growth_min': '0',
        })
        self.assertEqual(filtered_resp.status_code, 200)
        filtered_ids = {c.id for c in filtered_resp.context['customers']}
        self.assertEqual(filtered_ids, {self.c_grew.id, self.c_new_buyer.id})

        filtered_html = filtered_resp.content.decode('utf-8')
        self.assertIn('Crecimiento mensual:', filtered_html)
        self.assertIn('Cliente Creció', filtered_html)
        self.assertIn('Cliente Nuevo Mes Actual', filtered_html)
        self.assertNotIn('Cliente Decreció', filtered_html)
        self.assertNotIn('Cliente Igual', filtered_html)
        self.assertNotIn('Cliente Cero', filtered_html)
        self.assertIn('growth_min_op=gt', filtered_html)
        self.assertIn('growth_min=0', filtered_html)
