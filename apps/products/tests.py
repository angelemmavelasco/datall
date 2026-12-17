import io
from datetime import date
from decimal import Decimal
import openpyxl
from django.test import TestCase, Client
from django.contrib.auth import get_user_model
from django.urls import reverse
from apps.customers.models import Customer, CustomerType
from apps.products.models import (
    Product,
    ProductCategory,
    ProductClass,
    Stock,
    PurchaseOrder,
    PurchaseOrderItem,
)
from apps.sales.models import Warehouse, SaleTransaction
from apps.products.services.products import ProductsService, ProductsStats
from apps.products.services.purchase_orders import PurchaseOrdersService, PurchaseOrderExports

User = get_user_model()

class ProductsStatsTest(TestCase):
    def test_products_stats(self):
        user = User.objects.create_user(username='u', password='p')
        cat = ProductCategory.objects.create(id='C1', name='Cat1')
        pclass = ProductClass.objects.create(id='CL1', name='Class1', product_category=cat)
        p1 = Product.objects.create(id='P1', name='Prod1', product_class=pclass, price=Decimal('10.00'), is_active=True)
        p2 = Product.objects.create(id='P2', name='Prod2', product_class=pclass, price=Decimal('20.00'), is_active=True)
        w1 = Warehouse.objects.create(id='w1', name='Wh1', warehouse_type=Warehouse.WarehouseTypeChoices.WAREHOUSE)
        w2 = Warehouse.objects.create(id='w2', name='Wh2', warehouse_type=Warehouse.WarehouseTypeChoices.WAREHOUSE)

        Stock.objects.create(product=p1, warehouse=w1, quantity=Decimal('10.00'), lot_number='L1')
        Stock.objects.create(product=p1, warehouse=w2, quantity=Decimal('20.00'), lot_number='L2')
        Stock.objects.create(product=p2, warehouse=w1, quantity=Decimal('30.00'), lot_number='L3')

        ps = ProductsService(user=user)
        qs = ps.read_products()
        stats_svc = ProductsStats(products_service=ps)
        kpis = stats_svc.stats(qs=qs)

        self.assertEqual(kpis['total_stock'], Decimal('60.00'))
        self.assertEqual(kpis['avg_price'], Decimal('15.00'))
        self.assertEqual(kpis['products_count'], 2)

    def test_products_stats_with_distinct_filtered_and_identical_lots(self):
        user = User.objects.create_user(username='u2', password='p')
        cat = ProductCategory.objects.create(id='C2', name='Cat2')
        pclass = ProductClass.objects.create(id='CL2', name='Class2', product_category=cat)
        p = Product.objects.create(id='P3', name='Prod3', product_class=pclass, price=Decimal('50.00'), is_active=True)
        w = Warehouse.objects.create(id='w3', name='Wh3', warehouse_type=Warehouse.WarehouseTypeChoices.WAREHOUSE)

        # Two different lots with identical quantity (10.00 each)
        Stock.objects.create(product=p, warehouse=w, quantity=Decimal('10.00'), lot_number='LOTA')
        Stock.objects.create(product=p, warehouse=w, quantity=Decimal('10.00'), lot_number='LOTB')

        ps = ProductsService(user=user)
        # Apply distinct to simulate filtering through relationships
        qs = ps.read_products().filter(product_class__product_category=cat).distinct()
        stats_svc = ProductsStats(products_service=ps)
        kpis = stats_svc.stats(qs=qs)

        # Should be 20.00, not collapsed to 10.00
        self.assertEqual(kpis['total_stock'], Decimal('20.00'))


class PurchaseOrderTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_superuser(username='po_admin', password='password123', email='po@test.com')
        self.client = Client()
        self.client.force_login(self.user)

        self.cat = ProductCategory.objects.create(id='CAT1', name='Consumibles')
        self.pclass = ProductClass.objects.create(id='dmd', name='Diamond', product_category=self.cat)
        self.product = Product.objects.create(
            id='SKU100',
            name='Guante Nitrilo',
            product_class=self.pclass,
            weight=Decimal('2.5000'),
            pieces_per_box=10,
            boxes_per_pallet=5,
            is_active=True,
        )

        self.wh_gdl = Warehouse.objects.create(
            id='gdl',
            name='Guadalajara',
            warehouse_type=Warehouse.WarehouseTypeChoices.WAREHOUSE,
        )
        self.wh_mty = Warehouse.objects.create(
            id='mty',
            name='Monterrey',
            warehouse_type=Warehouse.WarehouseTypeChoices.WAREHOUSE,
        )
        self.wh_t_mty = Warehouse.objects.create(
            id='t_mty',
            name='Tránsito MTY',
            warehouse_type=Warehouse.WarehouseTypeChoices.TRANSFER,
        )

        self.cust_type = CustomerType.objects.create(id='CT1', name='Distribuidor')
        self.customer = Customer.objects.create(
            id='CUST1',
            name='Cliente Test',
            customer_type=self.cust_type,
            registration_date=date(2026, 1, 1),
        )

        # 2 months evaluation window (2026-08 to 2026-09):
        # GDL sold 20 (avg 10/mo), physical stock 100 (90 surplus vs 1 mo target)
        # MTY sold 100 (avg 50/mo), physical stock 10 + transit 10 = 20 (30 deficit vs 1 mo target)
        # Separated suggestion: GDL=0, MTY=30 -> 30
        # Accumulated suggestion: total_avg=60, total_stock=110, total_transit=10 -> max(60-120, 0)=0 (or for 3 mos: 180-120=60)
        SaleTransaction.objects.create(
            doc_id='D1',
            sale_date=date(2026, 8, 15),
            quantity=Decimal('20.00'),
            customer=self.customer,
            warehouse=self.wh_gdl,
            product_class=self.pclass,
            product=self.product,
        )
        SaleTransaction.objects.create(
            doc_id='D2',
            sale_date=date(2026, 9, 15),
            quantity=Decimal('100.00'),
            customer=self.customer,
            warehouse=self.wh_mty,
            product_class=self.pclass,
            product=self.product,
        )
        Stock.objects.create(product=self.product, warehouse=self.wh_gdl, quantity=Decimal('100.00'), lot_number='L1')
        Stock.objects.create(product=self.product, warehouse=self.wh_mty, quantity=Decimal('10.00'), lot_number='L2')
        Stock.objects.create(product=self.product, warehouse=self.wh_t_mty, quantity=Decimal('10.00'), lot_number='L3')

        self.service = PurchaseOrdersService(user=self.user)

    def test_accumulated_order_saves_empty_breakdown_and_recalculates_product_coverage(self):
        order = self.service.create_purchase_order(
            origin_type=PurchaseOrder.OriginChoices.IMPORTACION,
            grouping_mode=PurchaseOrder.GroupingModeChoices.ACCUMULATED,
            warehouse_ids=['gdl', 'mty'],
            start_date_str='2026-08',
            end_date_str='2026-09',
            coverage_months=Decimal('3.0'),
            requested_quantities={'SKU100': Decimal('75')},
            product_coverages={'SKU100': Decimal('4.0')},
            custom_folio='PO-ACC-01',
        )

        item = order.items.get(product=self.product)
        self.assertEqual(item.warehouse_breakdown, {})
        self.assertEqual(item.requested_units, Decimal('75.00'))
        # 60 avg/mo * 4.0 mos - 110 stock - 10 transit = 120
        self.assertEqual(item.suggested_units, Decimal('120.00'))
        # 75 requested / 50 units_per_pallet = 2 pallets = 100 ordered units
        self.assertEqual(item.pallets_ordered, 2)
        self.assertEqual(item.ordered_units, 100)

    def test_accumulated_excel_export_omits_cedis_columns_and_preserves_requested_units(self):
        order = self.service.create_purchase_order(
            origin_type=PurchaseOrder.OriginChoices.IMPORTACION,
            grouping_mode=PurchaseOrder.GroupingModeChoices.ACCUMULATED,
            warehouse_ids=['gdl', 'mty'],
            start_date_str='2026-08',
            end_date_str='2026-09',
            coverage_months=Decimal('3.0'),
            requested_quantities={'SKU100': Decimal('75')},
            custom_folio='PO-ACC-EXP',
        )
        # Simulate legacy DB row that still had stale per-CEDIS breakdown stored
        item = order.items.get(product=self.product)
        item.warehouse_breakdown = {'gdl': 20, 'mty': 130}
        item.save(update_fields=['warehouse_breakdown'])

        xlsx_bytes = PurchaseOrderExports.export_order_excel(
            order=order,
            logistics_params=self.service.get_logistics_parameters(),
        )
        wb = openpyxl.load_workbook(io.BytesIO(xlsx_bytes), data_only=False)
        self.assertEqual(
            wb.sheetnames,
            [PurchaseOrderExports.ORDER_SHEET_TITLE, PurchaseOrderExports.FORECAST_SHEET_TITLE],
        )

        ws_order = wb[PurchaseOrderExports.ORDER_SHEET_TITLE]
        ws_forecast = wb[PurchaseOrderExports.FORECAST_SHEET_TITLE]

        # Find SKU100 row in sheet 1
        s1_sku_row = None
        for r in range(1, ws_order.max_row + 1):
            if ws_order.cell(row=r, column=1).value == 'SKU100':
                s1_sku_row = r
                break
        self.assertIsNotNone(s1_sku_row)

        # Super-header uses Product Attributes (not Static Specs) and no CEDIS Breakdown in accumulated mode
        super_header_row = s1_sku_row - 3
        self.assertEqual(
            ws_order.cell(row=super_header_row, column=1).value,
            'Atributos del Producto / Product Attributes',
        )
        self.assertEqual(
            ws_order.cell(row=super_header_row, column=8).value,
            'Consolidado de la Orden / Order Consolidation',
        )

        es_header_row = s1_sku_row - 2
        es_headers = [ws_order.cell(row=es_header_row, column=c).value for c in range(1, 13)]
        self.assertFalse(any(h and str(h).startswith('Pedido ') for h in es_headers))

        # Col 8 (H) must be exact requested_units (75.0), NOT =SUM(...)
        self.assertEqual(ws_order.cell(row=s1_sku_row, column=8).value, 75.0)
        self.assertEqual(ws_order.cell(row=s1_sku_row, column=9).value, f'=IF(H{s1_sku_row}>0, CEILING(H{s1_sku_row}/G{s1_sku_row}, 1), 0)')
        self.assertEqual(ws_order.cell(row=s1_sku_row, column=11).value, f'=I{s1_sku_row}*G{s1_sku_row}')

        sub_row = s1_sku_row + 1
        self.assertEqual(ws_order.cell(row=sub_row, column=8).value, f'=SUM(H{s1_sku_row}:H{s1_sku_row})')
        self.assertEqual(ws_order.cell(row=sub_row, column=12).value, f'=SUM(L{s1_sku_row}:L{s1_sku_row})')

        sum_head_row = sub_row + 2
        self.assertEqual(ws_order.cell(row=sum_head_row, column=1).value, 'RESUMEN DE ORDEN / ORDER SUMMARY')
        self.assertEqual(ws_order.cell(row=sum_head_row + 1, column=3).value, f'=L{sub_row}')
        self.assertEqual(ws_order.cell(row=sum_head_row + 2, column=3).value, f'=I{sub_row}')
        self.assertEqual(ws_order.cell(row=sum_head_row + 3, column=3).value, f'=C{sum_head_row + 2}*75.0')
        self.assertEqual(ws_order.cell(row=sum_head_row + 4, column=3).value, f'=L{sub_row}+C{sum_head_row + 3}')
        self.assertEqual(ws_order.cell(row=sum_head_row + 5, column=3).value, f'=C{sum_head_row + 4}/44000.0')

        # Sheet 2 links live to Sheet 1 Col H (requested) and Col K (ordered)
        s2_sku_row = None
        for r in range(1, ws_forecast.max_row + 1):
            if ws_forecast.cell(row=r, column=1).value == 'SKU100':
                s2_sku_row = r
                break
        self.assertIsNotNone(s2_sku_row)
        self.assertEqual(ws_forecast.cell(row=s2_sku_row, column=4).value, 110.0)
        self.assertEqual(ws_forecast.cell(row=s2_sku_row, column=5).value, 10.0)
        self.assertEqual(ws_forecast.cell(row=s2_sku_row, column=6).value, 120.0)
        self.assertEqual(ws_forecast.cell(row=s2_sku_row, column=7).value, 60.0)
        self.assertEqual(ws_forecast.cell(row=s2_sku_row, column=8).value, 3.0)
        self.assertEqual(ws_forecast.cell(row=s2_sku_row, column=9).value, 60.0)
        self.assertEqual(
            ws_forecast.cell(row=s2_sku_row, column=10).value,
            f"='{PurchaseOrderExports.ORDER_SHEET_TITLE}'!H{s1_sku_row}",
        )
        self.assertEqual(ws_forecast.cell(row=s2_sku_row, column=11).value, f'=J{s2_sku_row}-I{s2_sku_row}')
        self.assertEqual(
            ws_forecast.cell(row=s2_sku_row, column=12).value,
            f"='{PurchaseOrderExports.ORDER_SHEET_TITLE}'!K{s1_sku_row}",
        )

    def test_separated_excel_export_keeps_cedis_breakdown_and_sum_formula(self):
        order = self.service.create_purchase_order(
            origin_type=PurchaseOrder.OriginChoices.LOCAL,
            grouping_mode=PurchaseOrder.GroupingModeChoices.SEPARATED,
            warehouse_ids=['gdl', 'mty'],
            start_date_str='2026-08',
            end_date_str='2026-09',
            coverage_months=Decimal('2.0'),
            warehouse_quantities={'SKU100': {'gdl': Decimal('5'), 'mty': Decimal('80')}},
            custom_folio='PO-SEP-EXP',
        )
        xlsx_bytes = PurchaseOrderExports.export_order_excel(
            order=order,
            logistics_params=self.service.get_logistics_parameters(),
        )
        wb = openpyxl.load_workbook(io.BytesIO(xlsx_bytes), data_only=False)
        ws_order = wb[PurchaseOrderExports.ORDER_SHEET_TITLE]

        s1_sku_row = None
        for r in range(1, ws_order.max_row + 1):
            if ws_order.cell(row=r, column=1).value == 'SKU100':
                s1_sku_row = r
                break
        self.assertIsNotNone(s1_sku_row)

        super_header_row = s1_sku_row - 3
        self.assertEqual(
            ws_order.cell(row=super_header_row, column=8).value,
            'Desglose por CEDIS / CEDIS Breakdown',
        )
        self.assertEqual(
            ws_order.cell(row=super_header_row, column=10).value,
            'Consolidado de la Orden / Order Consolidation',
        )
        self.assertEqual(ws_order.cell(row=s1_sku_row, column=8).value, 5.0)
        self.assertEqual(ws_order.cell(row=s1_sku_row, column=9).value, 80.0)
        self.assertEqual(ws_order.cell(row=s1_sku_row, column=10).value, f'=SUM(H{s1_sku_row}:I{s1_sku_row})')

    def test_detail_view_hides_cedis_breakdown_for_accumulated_orders(self):
        acc_order = self.service.create_purchase_order(
            origin_type=PurchaseOrder.OriginChoices.IMPORTACION,
            grouping_mode=PurchaseOrder.GroupingModeChoices.ACCUMULATED,
            warehouse_ids=['gdl', 'mty'],
            start_date_str='2026-08',
            end_date_str='2026-09',
            coverage_months=Decimal('3.0'),
            requested_quantities={'SKU100': Decimal('75')},
            custom_folio='PO-ACC-VIEW',
        )
        sep_order = self.service.create_purchase_order(
            origin_type=PurchaseOrder.OriginChoices.LOCAL,
            grouping_mode=PurchaseOrder.GroupingModeChoices.SEPARATED,
            warehouse_ids=['gdl', 'mty'],
            start_date_str='2026-08',
            end_date_str='2026-09',
            coverage_months=Decimal('2.0'),
            warehouse_quantities={'SKU100': {'gdl': Decimal('5'), 'mty': Decimal('80')}},
            custom_folio='PO-SEP-VIEW',
        )

        acc_resp = self.client.get(reverse('products:purchase_order_detail_view', kwargs={'pk': acc_order.pk}))
        self.assertEqual(acc_resp.status_code, 200)
        self.assertNotContains(acc_resp, 'Requerimiento por CEDIS')

        sep_resp = self.client.get(reverse('products:purchase_order_detail_view', kwargs={'pk': sep_order.pk}))
        self.assertEqual(sep_resp.status_code, 200)
        self.assertContains(sep_resp, 'Requerimiento por CEDIS')

    def test_manual_edits_via_http_are_respected_in_exported_excel_accumulated_and_separated(self):
        # Segundo producto con demanda alta para probar exclusión manual (poner 0)
        # y override manual en un producto que originalmente sugería 0 o diferente cantidad.
        product_b = Product.objects.create(
            id='SKU200',
            name='Alimento Premium 40lb',
            product_class=self.pclass,
            weight=Decimal('40.0000'),
            pieces_per_box=1,
            boxes_per_pallet=52,
            is_active=True,
        )
        # 2 meses (2026-08 a 2026-09): GDL vendió 200 (prom 100/m), stock 0 -> sugiere 100 a 1 mes
        SaleTransaction.objects.create(
            doc_id='D3',
            sale_date=date(2026, 8, 20),
            quantity=Decimal('200.00'),
            customer=self.customer,
            warehouse=self.wh_gdl,
            product_class=self.pclass,
            product=product_b,
        )

        create_url = reverse('products:purchase_order_create_view')

        # --- Caso 1: Modo ACUMULADO ---
        # Cobertura 1.0 mes:
        # - SKU100 sugerido acumulado = max(60*1 - 110 - 10, 0) = 0; usuario lo edita manualmente a 125 uds (3 tarimas = 150 uds)
        # - SKU200 sugerido acumulado = max(100*1 - 0 - 0, 0) = 100; usuario lo baja manualmente a 0 uds (debe excluirse)
        resp_acc = self.client.post(
            create_url,
            data={
                'action': 'save-order',
                'origin_type': PurchaseOrder.OriginChoices.IMPORTACION,
                'grouping_mode': PurchaseOrder.GroupingModeChoices.ACCUMULATED,
                'warehouses': ['gdl', 'mty'],
                'start_date': '2026-08',
                'end_date': '2026-09',
                'coverage_months': '1.0',
                'product_classes': ['dmd'],
                'custom_folio': 'PO-MANUAL-ACC',
                'notes': 'Ajuste manual en acumulado',
                'req_qty_SKU100': '125',
                'coverage_SKU100': '1.0',
                'req_qty_SKU200': '0',
                'coverage_SKU200': '1.0',
            },
        )
        self.assertEqual(resp_acc.status_code, 302)
        acc_order = PurchaseOrder.objects.get(folio='PO-MANUAL-ACC')
        self.assertEqual(acc_order.items.count(), 1)
        acc_item = acc_order.items.get(product=self.product)
        self.assertEqual(acc_item.suggested_units, Decimal('0.00'))
        self.assertEqual(acc_item.requested_units, Decimal('125.00'))
        self.assertEqual(acc_item.pallets_ordered, 3)   # ceil(125 / 50) = 3
        self.assertEqual(acc_item.boxes_ordered, 15)    # 3 * 5
        self.assertEqual(acc_item.ordered_units, 150)   # 3 * 50
        self.assertEqual(acc_item.total_weight, Decimal('375.00'))  # 150 * 2.5

        exp_acc = self.client.get(reverse('products:export_purchase_order_view', kwargs={'pk': acc_order.pk}))
        self.assertEqual(exp_acc.status_code, 200)
        wb_acc = openpyxl.load_workbook(io.BytesIO(exp_acc.content), data_only=False)
        ws1_acc = wb_acc[PurchaseOrderExports.ORDER_SHEET_TITLE]
        ws2_acc = wb_acc[PurchaseOrderExports.FORECAST_SHEET_TITLE]

        sku_rows_acc = {
            ws1_acc.cell(row=r, column=1).value: r
            for r in range(1, ws1_acc.max_row + 1)
            if ws1_acc.cell(row=r, column=1).value in ('SKU100', 'SKU200')
        }
        self.assertIn('SKU100', sku_rows_acc)
        self.assertNotIn('SKU200', sku_rows_acc)  # Excluido por edición manual a 0

        r1 = sku_rows_acc['SKU100']
        # Hoja 1 respeta exactamente las 125 uds requeridas manualmente y recalcula tarimas/cajas/ordenadas/peso con fórmulas
        self.assertEqual(ws1_acc.cell(row=r1, column=8).value, 125.0)
        self.assertEqual(ws1_acc.cell(row=r1, column=9).value, f'=IF(H{r1}>0, CEILING(H{r1}/G{r1}, 1), 0)')
        self.assertEqual(ws1_acc.cell(row=r1, column=10).value, f'=I{r1}*F{r1}')
        self.assertEqual(ws1_acc.cell(row=r1, column=11).value, f'=I{r1}*G{r1}')
        self.assertEqual(ws1_acc.cell(row=r1, column=12).value, f'=K{r1}*D{r1}')

        # Hoja 2 conserva sugerido original (0.0) y vincula en vivo el valor manual (125.0) y diferencia (=J-I -> +125)
        r2 = next(r for r in range(1, ws2_acc.max_row + 1) if ws2_acc.cell(row=r, column=1).value == 'SKU100')
        self.assertEqual(ws2_acc.cell(row=r2, column=9).value, 0.0)
        self.assertEqual(ws2_acc.cell(row=r2, column=10).value, f"='{PurchaseOrderExports.ORDER_SHEET_TITLE}'!H{r1}")
        self.assertEqual(ws2_acc.cell(row=r2, column=11).value, f'=J{r2}-I{r2}')
        self.assertEqual(ws2_acc.cell(row=r2, column=12).value, f"='{PurchaseOrderExports.ORDER_SHEET_TITLE}'!K{r1}")

        # --- Caso 2: Modo SEPARADO por CEDIS ---
        # Usuario modifica manualmente cantidades por almacén:
        # - SKU100 (sugerido GDL=0, MTY=30): usuario cambia a GDL=12, MTY=43 -> total manual 55 uds (2 tarimas = 100 uds)
        # - SKU200 (sugerido GDL=100, MTY=0): usuario cambia a GDL=40, MTY=10 -> total manual 50 uds (1 tarima = 52 uds)
        resp_sep = self.client.post(
            create_url,
            data={
                'action': 'save-order',
                'origin_type': PurchaseOrder.OriginChoices.LOCAL,
                'grouping_mode': PurchaseOrder.GroupingModeChoices.SEPARATED,
                'warehouses': ['gdl', 'mty'],
                'start_date': '2026-08',
                'end_date': '2026-09',
                'coverage_months': '1.0',
                'product_classes': ['dmd'],
                'custom_folio': 'PO-MANUAL-SEP',
                'wh_qty__SKU100__gdl': '12',
                'wh_qty__SKU100__mty': '43',
                'req_qty_SKU100': '55',
                'coverage_SKU100': '1.0',
                'wh_qty__SKU200__gdl': '40',
                'wh_qty__SKU200__mty': '10',
                'req_qty_SKU200': '50',
                'coverage_SKU200': '1.0',
            },
        )
        self.assertEqual(resp_sep.status_code, 302)
        sep_order = PurchaseOrder.objects.get(folio='PO-MANUAL-SEP')
        self.assertEqual(sep_order.items.count(), 2)
        self.assertEqual(sep_order.total_requested_units, Decimal('105.00'))
        self.assertEqual(sep_order.total_pallets, 3)       # 2 + 1
        self.assertEqual(sep_order.total_ordered_units, 152)  # 100 + 52

        exp_sep = self.client.get(reverse('products:export_purchase_order_view', kwargs={'pk': sep_order.pk}))
        self.assertEqual(exp_sep.status_code, 200)
        wb_sep = openpyxl.load_workbook(io.BytesIO(exp_sep.content), data_only=False)
        ws1_sep = wb_sep[PurchaseOrderExports.ORDER_SHEET_TITLE]
        ws2_sep = wb_sep[PurchaseOrderExports.FORECAST_SHEET_TITLE]

        sku_rows_sep = {
            ws1_sep.cell(row=r, column=1).value: r
            for r in range(1, ws1_sep.max_row + 1)
            if ws1_sep.cell(row=r, column=1).value in ('SKU100', 'SKU200')
        }
        r_100 = sku_rows_sep['SKU100']
        r_200 = sku_rows_sep['SKU200']

        # Orden de almacenes es por nombre: Guadalajara (col 8 = H), Monterrey (col 9 = I), Requeridas (col 10 = J)
        self.assertEqual(ws1_sep.cell(row=r_100, column=8).value, 12.0)
        self.assertEqual(ws1_sep.cell(row=r_100, column=9).value, 43.0)
        self.assertEqual(ws1_sep.cell(row=r_100, column=10).value, f'=SUM(H{r_100}:I{r_100})')

        self.assertEqual(ws1_sep.cell(row=r_200, column=8).value, 40.0)
        self.assertEqual(ws1_sep.cell(row=r_200, column=9).value, 10.0)
        self.assertEqual(ws1_sep.cell(row=r_200, column=10).value, f'=SUM(H{r_200}:I{r_200})')

        # Hoja 2 conserva sugerido original (SKU100=30, SKU200=100) y vincula en vivo el total manual (col J de Hoja 1)
        r2_100 = next(r for r in range(1, ws2_sep.max_row + 1) if ws2_sep.cell(row=r, column=1).value == 'SKU100')
        r2_200 = next(r for r in range(1, ws2_sep.max_row + 1) if ws2_sep.cell(row=r, column=1).value == 'SKU200')
        self.assertEqual(ws2_sep.cell(row=r2_100, column=9).value, 30.0)
        self.assertEqual(ws2_sep.cell(row=r2_100, column=10).value, f"='{PurchaseOrderExports.ORDER_SHEET_TITLE}'!J{r_100}")
        self.assertEqual(ws2_sep.cell(row=r2_200, column=9).value, 100.0)
        self.assertEqual(ws2_sep.cell(row=r2_200, column=10).value, f"='{PurchaseOrderExports.ORDER_SHEET_TITLE}'!J{r_200}")

    def _create_multi_class_catalog(self):
        pclass_tow = ProductClass.objects.create(id='tow', name='Taste Of The Wild', product_category=self.cat)
        product_b = Product.objects.create(
            id='SKU200',
            name='Alimento Premium 40lb',
            product_class=self.pclass,
            weight=Decimal('40.0000'),
            pieces_per_box=1,
            boxes_per_pallet=52,
            is_active=True,
        )
        product_c = Product.objects.create(
            id='SKU300',
            name='Croqueta Salmón 30lb',
            product_class=pclass_tow,
            weight=Decimal('30.0000'),
            pieces_per_box=1,
            boxes_per_pallet=30,
            is_active=True,
        )
        product_d = Product.objects.create(
            id='SKU400',
            name='Snack Sin Venta',
            product_class=pclass_tow,
            weight=Decimal('5.0000'),
            pieces_per_box=5,
            boxes_per_pallet=4,
            is_active=True,
        )
        # SKU200 (dmd): GDL sold 200 in 2 mos (avg 100/mo), stock 0 -> sug 100 -> 2 pallets = 104 uds
        SaleTransaction.objects.create(
            doc_id='D30',
            sale_date=date(2026, 8, 20),
            quantity=Decimal('200.00'),
            customer=self.customer,
            warehouse=self.wh_gdl,
            product_class=self.pclass,
            product=product_b,
        )
        # SKU300 (tow): GDL sold 60 (avg 30), MTY sold 20 (avg 10), GDL stock 10 -> total avg 40, stock 10
        SaleTransaction.objects.create(
            doc_id='D31',
            sale_date=date(2026, 8, 12),
            quantity=Decimal('60.00'),
            customer=self.customer,
            warehouse=self.wh_gdl,
            product_class=pclass_tow,
            product=product_c,
        )
        SaleTransaction.objects.create(
            doc_id='D32',
            sale_date=date(2026, 9, 10),
            quantity=Decimal('20.00'),
            customer=self.customer,
            warehouse=self.wh_mty,
            product_class=pclass_tow,
            product=product_c,
        )
        Stock.objects.create(product=product_c, warehouse=self.wh_gdl, quantity=Decimal('10.00'), lot_number='LC1')
        # SKU400 (tow): no sales (avg 0), stock 25 -> coverage fallback 100.0% (1.00 m)
        Stock.objects.create(product=product_d, warehouse=self.wh_gdl, quantity=Decimal('25.00'), lot_number='LD1')
        return pclass_tow, product_b, product_c, product_d

    def test_calculator_preview_visualization_accumulated_and_separated(self):
        self._create_multi_class_catalog()
        create_url = reverse('products:purchase_order_create_view')

        # --- Modo ACUMULADO ---
        resp_acc = self.client.post(
            create_url,
            data={
                'action': 'calculate-order',
                'grouping_mode': PurchaseOrder.GroupingModeChoices.ACCUMULATED,
                'warehouses': ['gdl', 'mty'],
                'start_date': '2026-08',
                'end_date': '2026-09',
                'coverage_months': '1.0',
                'product_classes': ['dmd', 'tow'],
            },
            HTTP_HX_REQUEST='true',
        )
        self.assertEqual(resp_acc.status_code, 200)
        # Buscador JS y controles multiselect
        self.assertContains(resp_acc, 'id="order-product-search"')
        self.assertContains(resp_acc, 'id="order-class-filter"')
        self.assertContains(resp_acc, 'id="order-only-selected-toggle"')
        self.assertContains(resp_acc, 'id="order-select-all-checkbox"')
        self.assertContains(resp_acc, 'id="btn-select-visible"')
        self.assertContains(resp_acc, 'id="btn-deselect-visible"')
        self.assertContains(resp_acc, 'data-class-id="dmd"')
        self.assertContains(resp_acc, 'data-class-id="tow"')
        for sku in ('SKU100', 'SKU200', 'SKU300', 'SKU400'):
            self.assertContains(resp_acc, f'value="{sku}"')
        # Columna Cobertura proyectada y cálculos iniciales exactos:
        # SKU100: (110+10+0)/60*100 = 200.0% (2.00 m)
        # SKU200: (0+0+104)/100*100 = 104.0% (1.04 m)
        # SKU300: (10+0+30)/40*100 = 100.0% (1.00 m)
        # SKU400: avg=0, stock=25 -> 100.0% (1.00 m)
        self.assertContains(resp_acc, 'Cobertura proyectada')
        self.assertContains(resp_acc, '200.0%')
        self.assertContains(resp_acc, '2.00 m')
        self.assertContains(resp_acc, '104.0%')
        self.assertContains(resp_acc, '1.04 m')
        self.assertContains(resp_acc, '100.0%')
        self.assertContains(resp_acc, '1.00 m')
        self.assertNotContains(resp_acc, 'row-boxes-cell')
        # Columnas informativas de empaque: SKU100 (5 bultos/tarima, 10 uds/bulto) y SKU200 (52 bultos/tarima, 1 ud/bulto)
        self.assertContains(resp_acc, 'title="Bultos o cajas que integran una tarima cerrada (50 uds/tarima)"')
        self.assertContains(resp_acc, 'title="Piezas o unidades individuales que caben en cada bulto o caja"')
        self.assertNotContains(resp_acc, 'name="wh_qty__')
        self.assertNotContains(resp_acc, 'Cob: 1000.0%')

        # --- Modo SEPARADO por CEDIS ---
        resp_sep = self.client.post(
            create_url,
            data={
                'action': 'calculate-order',
                'grouping_mode': PurchaseOrder.GroupingModeChoices.SEPARATED,
                'warehouses': ['gdl', 'mty'],
                'start_date': '2026-08',
                'end_date': '2026-09',
                'coverage_months': '1.0',
                'product_classes': ['dmd', 'tow'],
            },
            HTTP_HX_REQUEST='true',
        )
        self.assertEqual(resp_sep.status_code, 200)
        self.assertContains(resp_sep, 'id="order-product-search"')
        self.assertContains(resp_sep, 'name="wh_qty__SKU100__gdl"')
        self.assertContains(resp_sep, 'Cobertura proyectada')
        # SKU100 en separado: GDL sug=0, MTY sug=30 -> 1 tarima = 50 uds -> (110+10+50)/60*100 = 283.3% (2.83 m)
        self.assertContains(resp_sep, '283.3%')
        self.assertContains(resp_sep, '2.83 m')
        # Cobertura proyectada por CEDIS de SKU100: GDL=(100+0+0)/10=1000.0%, MTY=(10+10+30)/50=100.0%
        self.assertContains(resp_sep, 'Cob: 1000.0%')
        self.assertContains(resp_sep, 'Cob: 100.0%')

    def test_multiselect_and_projected_coverage_detail_and_export_accumulated(self):
        _, product_b, product_c, _ = self._create_multi_class_catalog()
        create_url = reverse('products:purchase_order_create_view')

        # Usuario seleccionó clases dmd y tow, pero en multiselect solo marca SKU100 y SKU300
        # (excluye SKU200 aunque tenga sugerencia > 0 y excluye SKU400).
        # Además edita manualmente SKU100=125 (3 tarimas=150 uds -> (110+10+150)/60=450.0% / 4.50 m)
        # y SKU300=55 (2 tarimas=60 uds -> (10+0+60)/40=175.0% / 1.75 m).
        resp = self.client.post(
            create_url,
            data={
                'action': 'save-order',
                'origin_type': PurchaseOrder.OriginChoices.IMPORTACION,
                'grouping_mode': PurchaseOrder.GroupingModeChoices.ACCUMULATED,
                'warehouses': ['gdl', 'mty'],
                'start_date': '2026-08',
                'end_date': '2026-09',
                'coverage_months': '1.0',
                'product_classes': ['dmd', 'tow'],
                'custom_folio': 'PO-MULTI-ACC',
                'has_product_selection': '1',
                'selected_products': ['SKU100', 'SKU300'],
                'req_qty_SKU100': '125',
                'coverage_SKU100': '1.0',
                # Incluso si llega un valor para SKU200, al no estar en selected_products debe excluirse
                'req_qty_SKU200': '100',
                'coverage_SKU200': '1.0',
                'req_qty_SKU300': '55',
                'coverage_SKU300': '1.0',
            },
        )
        self.assertEqual(resp.status_code, 302)

        order = PurchaseOrder.objects.get(folio='PO-MULTI-ACC')
        self.assertEqual(order.items.count(), 2)
        self.assertFalse(order.items.filter(product=product_b).exists())
        self.assertEqual(order.total_requested_units, Decimal('180.00'))
        self.assertEqual(order.total_pallets, 5)        # 3 + 2
        self.assertEqual(order.total_ordered_units, 210)  # 150 + 60

        item_100 = order.items.get(product=self.product)
        item_300 = order.items.get(product=product_c)
        self.assertEqual(item_100.projected_coverage_pct, Decimal('450.0'))
        self.assertEqual(item_100.projected_coverage_months, Decimal('4.50'))
        self.assertEqual(item_300.projected_coverage_pct, Decimal('175.0'))
        self.assertEqual(item_300.projected_coverage_months, Decimal('1.75'))

        # Visualización de detalle
        detail_resp = self.client.get(reverse('products:purchase_order_detail_view', kwargs={'pk': order.pk}))
        self.assertEqual(detail_resp.status_code, 200)
        self.assertContains(detail_resp, 'Cobertura proyectada')
        self.assertContains(detail_resp, 'SKU100')
        self.assertContains(detail_resp, 'SKU300')
        self.assertNotContains(detail_resp, 'SKU200')
        self.assertContains(detail_resp, '450.0%')
        self.assertContains(detail_resp, '4.50 m')
        self.assertContains(detail_resp, '175.0%')
        self.assertContains(detail_resp, '1.75 m')

        # Exportación Excel
        exp_resp = self.client.get(reverse('products:export_purchase_order_view', kwargs={'pk': order.pk}))
        self.assertEqual(exp_resp.status_code, 200)
        self.assertEqual(exp_resp['X-Content-Type-Options'], 'nosniff')

        wb = openpyxl.load_workbook(io.BytesIO(exp_resp.content), data_only=False)
        ws1 = wb[PurchaseOrderExports.ORDER_SHEET_TITLE]
        ws2 = wb[PurchaseOrderExports.FORECAST_SHEET_TITLE]

        s1_skus = {
            ws1.cell(row=r, column=1).value: r
            for r in range(1, ws1.max_row + 1)
            if ws1.cell(row=r, column=1).value in ('SKU100', 'SKU200', 'SKU300', 'SKU400')
        }
        self.assertEqual(set(s1_skus.keys()), {'SKU100', 'SKU300'})
        self.assertEqual(ws1.cell(row=s1_skus['SKU100'], column=8).value, 125.0)
        self.assertEqual(ws1.cell(row=s1_skus['SKU300'], column=8).value, 55.0)

        s2_skus = {
            ws2.cell(row=r, column=1).value: r
            for r in range(1, ws2.max_row + 1)
            if ws2.cell(row=r, column=1).value in ('SKU100', 'SKU200', 'SKU300', 'SKU400')
        }
        self.assertEqual(set(s2_skus.keys()), {'SKU100', 'SKU300'})
        for sku, row_idx in s2_skus.items():
            # Encabezados de la columna 13 (M)
            self.assertEqual(ws2.cell(row=row_idx - 2, column=13).value, 'Cobertura Proyectada (%)')
            self.assertEqual(ws2.cell(row=row_idx - 1, column=13).value, 'Projected Coverage (%)')
            # Fórmula viva de cobertura proyectada en la partida y en su subtotal de clase
            cell_item = ws2.cell(row=row_idx, column=13)
            self.assertEqual(
                cell_item.value,
                f'=IF(G{row_idx}>0,(D{row_idx}+E{row_idx}+L{row_idx})/G{row_idx},IF((D{row_idx}+E{row_idx}+L{row_idx})>0,1,0))',
            )
            self.assertEqual(cell_item.number_format, '0.0%')
            sub_idx = row_idx + 1
            cell_sub = ws2.cell(row=sub_idx, column=13)
            self.assertEqual(
                cell_sub.value,
                f'=IF(G{sub_idx}>0,(D{sub_idx}+E{sub_idx}+L{sub_idx})/G{sub_idx},IF((D{sub_idx}+E{sub_idx}+L{sub_idx})>0,1,0))',
            )
            self.assertEqual(cell_sub.number_format, '0.0%')

        grand_row = next(
            r for r in range(1, ws2.max_row + 1)
            if ws2.cell(row=r, column=2).value == 'TOTAL GENERAL / GRAND TOTAL'
        )
        self.assertEqual(
            ws2.cell(row=grand_row, column=13).value,
            f'=IF(G{grand_row}>0,(D{grand_row}+E{grand_row}+L{grand_row})/G{grand_row},IF((D{grand_row}+E{grand_row}+L{grand_row})>0,1,0))',
        )
        self.assertEqual(ws2.cell(row=grand_row, column=13).number_format, '0.0%')

    def test_multiselect_and_projected_coverage_detail_and_export_separated(self):
        _, product_b, product_c, _ = self._create_multi_class_catalog()
        create_url = reverse('products:purchase_order_create_view')

        # Modo SEPARADO: solo SKU100 (GDL=12, MTY=43 -> 55 req -> 2 tarimas = 100 uds -> 366.7% / 3.67 m)
        # y SKU300 (GDL=25, MTY=15 -> 40 req -> 2 tarimas = 60 uds -> 175.0% / 1.75 m), excluyendo SKU200.
        resp = self.client.post(
            create_url,
            data={
                'action': 'save-order',
                'origin_type': PurchaseOrder.OriginChoices.LOCAL,
                'grouping_mode': PurchaseOrder.GroupingModeChoices.SEPARATED,
                'warehouses': ['gdl', 'mty'],
                'start_date': '2026-08',
                'end_date': '2026-09',
                'coverage_months': '1.0',
                'product_classes': ['dmd', 'tow'],
                'custom_folio': 'PO-MULTI-SEP',
                'has_product_selection': '1',
                'selected_products': ['SKU100', 'SKU300'],
                'wh_qty__SKU100__gdl': '12',
                'wh_qty__SKU100__mty': '43',
                'req_qty_SKU100': '55',
                'coverage_SKU100': '1.0',
                'wh_qty__SKU200__gdl': '100',
                'wh_qty__SKU200__mty': '0',
                'req_qty_SKU200': '100',
                'wh_qty__SKU300__gdl': '25',
                'wh_qty__SKU300__mty': '15',
                'req_qty_SKU300': '40',
                'coverage_SKU300': '1.0',
            },
        )
        self.assertEqual(resp.status_code, 302)

        order = PurchaseOrder.objects.get(folio='PO-MULTI-SEP')
        self.assertEqual(order.items.count(), 2)
        self.assertFalse(order.items.filter(product=product_b).exists())
        self.assertEqual(order.total_requested_units, Decimal('95.00'))
        self.assertEqual(order.total_pallets, 4)        # 2 + 2
        self.assertEqual(order.total_ordered_units, 160)  # 100 + 60

        item_100 = order.items.get(product=self.product)
        item_300 = order.items.get(product=product_c)
        self.assertEqual(item_100.projected_coverage_pct, Decimal('366.7'))
        self.assertEqual(item_100.projected_coverage_months, Decimal('3.67'))
        self.assertEqual(item_300.projected_coverage_pct, Decimal('175.0'))
        self.assertEqual(item_300.projected_coverage_months, Decimal('1.75'))

        # Visualización de detalle en modo Separado
        detail_resp = self.client.get(reverse('products:purchase_order_detail_view', kwargs={'pk': order.pk}))
        self.assertEqual(detail_resp.status_code, 200)
        self.assertContains(detail_resp, 'Requerimiento por CEDIS')
        self.assertContains(detail_resp, 'Cobertura proyectada')
        self.assertContains(detail_resp, '366.7%')
        self.assertContains(detail_resp, '3.67 m')
        self.assertContains(detail_resp, '175.0%')
        self.assertContains(detail_resp, '1.75 m')
        self.assertNotContains(detail_resp, 'SKU200')

        # Exportación Excel en modo Separado
        exp_resp = self.client.get(reverse('products:export_purchase_order_view', kwargs={'pk': order.pk}))
        self.assertEqual(exp_resp.status_code, 200)
        wb = openpyxl.load_workbook(io.BytesIO(exp_resp.content), data_only=False)
        ws1 = wb[PurchaseOrderExports.ORDER_SHEET_TITLE]
        ws2 = wb[PurchaseOrderExports.FORECAST_SHEET_TITLE]

        s1_skus = {
            ws1.cell(row=r, column=1).value: r
            for r in range(1, ws1.max_row + 1)
            if ws1.cell(row=r, column=1).value in ('SKU100', 'SKU200', 'SKU300')
        }
        self.assertEqual(set(s1_skus.keys()), {'SKU100', 'SKU300'})
        self.assertEqual(ws1.cell(row=s1_skus['SKU100'], column=8).value, 12.0)
        self.assertEqual(ws1.cell(row=s1_skus['SKU100'], column=9).value, 43.0)
        self.assertEqual(ws1.cell(row=s1_skus['SKU100'], column=10).value, f"=SUM(H{s1_skus['SKU100']}:I{s1_skus['SKU100']})")
        self.assertEqual(ws1.cell(row=s1_skus['SKU300'], column=8).value, 25.0)
        self.assertEqual(ws1.cell(row=s1_skus['SKU300'], column=9).value, 15.0)
        self.assertEqual(ws1.cell(row=s1_skus['SKU300'], column=10).value, f"=SUM(H{s1_skus['SKU300']}:I{s1_skus['SKU300']})")

        s2_skus = {
            ws2.cell(row=r, column=1).value: r
            for r in range(1, ws2.max_row + 1)
            if ws2.cell(row=r, column=1).value in ('SKU100', 'SKU200', 'SKU300')
        }
        self.assertEqual(set(s2_skus.keys()), {'SKU100', 'SKU300'})
        for sku, r2 in s2_skus.items():
            self.assertEqual(
                ws2.cell(row=r2, column=12).value,
                f"='{PurchaseOrderExports.ORDER_SHEET_TITLE}'!M{s1_skus[sku]}",
            )
            self.assertEqual(
                ws2.cell(row=r2, column=13).value,
                f'=IF(G{r2}>0,(D{r2}+E{r2}+L{r2})/G{r2},IF((D{r2}+E{r2}+L{r2})>0,1,0))',
            )
            self.assertEqual(ws2.cell(row=r2, column=13).number_format, '0.0%')

    def test_empty_product_selection_is_rejected_without_creating_order(self):
        self._create_multi_class_catalog()
        create_url = reverse('products:purchase_order_create_view')

        resp = self.client.post(
            create_url,
            data={
                'action': 'save-order',
                'origin_type': PurchaseOrder.OriginChoices.IMPORTACION,
                'grouping_mode': PurchaseOrder.GroupingModeChoices.ACCUMULATED,
                'warehouses': ['gdl', 'mty'],
                'start_date': '2026-08',
                'end_date': '2026-09',
                'coverage_months': '1.0',
                'product_classes': ['dmd', 'tow'],
                'custom_folio': 'PO-EMPTY-SEL',
                'has_product_selection': '1',
            },
        )
        self.assertEqual(resp.status_code, 200)
        self.assertFalse(PurchaseOrder.objects.filter(folio='PO-EMPTY-SEL').exists())
        self.assertContains(resp, 'al menos un producto seleccionado')



