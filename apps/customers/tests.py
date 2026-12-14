from datetime import date
from decimal import Decimal
from django.core.exceptions import ValidationError
from django.test import TestCase, Client
from django.urls import reverse

from apps.core.models import User, PeriodicityChoices, Reference
from django.contrib.auth.models import Group
from apps.customers.models import (
    Customer,
    CustomerType,
    CustomerAssignment,
    CommercialBenefit,
    CommercialBenefitTypeChoices,
    CustomerAgreement,
    AgreementTypeChoices,
    AgreementClassTarget,
    AgreementEvaluationPeriod,
    PeriodStatusChoices,
    CustomerClassMargin,
    EvaluationModeChoices,
    CustomerVisitSchedule,
)
from apps.customers.services.customer_agreements import (
    CustomerAgreementsService,
    CustomerAgreementsStats,
    CustomerAgreementNotFound,
    PermissionsError,
    ServiceError,
    parse_month_input,
)
from apps.customers.forms import CustomerAgreementCreateForm
from apps.customers.filters import CustomerAgreementFilter
from apps.products.models import ProductClass, ProductCategory
from apps.sales.models import Route, RouteType, SaleChannel, Warehouse


class CustomerAgreementModelTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='admin_test', is_superuser=True)
        self.cust_type = CustomerType.objects.create(name='Veterinaria')
        self.customer = Customer.objects.create(
            id='CUST01',
            name='Clinica Veterinaria San Jose',
            customer_type=self.cust_type,
            registration_date=date(2026, 1, 1),
        )
        self.route_type = RouteType.objects.create(id='rt01', name='Tipo 1')
        self.sale_channel = SaleChannel.objects.create(id='sc01', name='Canal 1')
        self.route = Route.objects.create(id='R01', name='Ruta Norte', route_type=self.route_type, sale_channel=self.sale_channel)
        CustomerAssignment.objects.create(customer=self.customer, route=self.route, start_date=date(2026, 1, 1))

        self.benefit = CommercialBenefit.objects.create(
            benefit_type=CommercialBenefitTypeChoices.PHYSICAL_ITEM,
            name='Nevera 400L',
            cost=Decimal('15000.00'),
            is_active=True,
        )

    def test_agreement_doc_id_autogeneration(self):
        agreement = CustomerAgreement.objects.create(
            customer=self.customer,
            route=self.route,
            benefit=self.benefit,
            agreement_type=AgreementTypeChoices.SHORT_TERM,
            start_date=date(2026, 1, 1),
            end_date=date(2026, 6, 30),
            global_target_amount=Decimal('50000.00'),
            target_frequency=PeriodicityChoices.MONTHLY,
            created_by=self.user,
        )
        self.assertTrue(bool(agreement.doc_id))
        self.assertEqual(len(agreement.doc_id), 5)

    def test_agreement_immutability(self):
        agreement = CustomerAgreement.objects.create(
            customer=self.customer,
            route=self.route,
            benefit=self.benefit,
            agreement_type=AgreementTypeChoices.SHORT_TERM,
            start_date=date(2026, 1, 1),
            end_date=date(2026, 6, 30),
            global_target_amount=Decimal('50000.00'),
            target_frequency=PeriodicityChoices.MONTHLY,
            created_by=self.user,
        )
        #modify immutable fields raises ValidationError
        agreement.global_target_amount = Decimal('80000.00')
        with self.assertRaises(ValidationError):
            agreement.save()


class CustomerAgreementServiceTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='admin_service', is_superuser=True)
        self.cust_type = CustomerType.objects.create(name='Farmacia')
        self.customer = Customer.objects.create(
            id='CUST02',
            name='Farmacia El Trebol',
            customer_type=self.cust_type,
            registration_date=date(2026, 1, 1),
        )
        self.route_type = RouteType.objects.create(id='rt02', name='Tipo 2')
        self.sale_channel = SaleChannel.objects.create(id='sc02', name='Canal 2')
        self.route = Route.objects.create(id='R02', name='Ruta Sur', route_type=self.route_type, sale_channel=self.sale_channel)
        CustomerAssignment.objects.create(customer=self.customer, route=self.route, start_date=date(2026, 1, 1))

        self.benefit = CommercialBenefit.objects.create(
            benefit_type=CommercialBenefitTypeChoices.PHYSICAL_ITEM,
            name='Báscula Digital',
            cost=Decimal('6000.00'),
            is_active=True,
        )
        self.cat = ProductCategory.objects.create(name='Alimentos')
        self.pc_diamond = ProductClass.objects.create(id='dmd', name='Diamond', product_category=self.cat)
        self.pc_naturals = ProductClass.objects.create(id='nat', name='Naturals', product_category=self.cat)

        self.service = CustomerAgreementsService(user=self.user)

    def test_create_customer_agreement_with_periods(self):
        participating = [
            {'product_class_id': 'dmd', 'is_mandatory': True, 'required_target': Decimal('20000.00')},
            {'product_class_id': 'nat', 'is_mandatory': False, 'required_target': Decimal('0.00')},
        ]
        agreement = self.service.create_customer_agreement(
            customer_id='CUST02',
            benefit_id=self.benefit.id,
            agreement_type=AgreementTypeChoices.SHORT_TERM,
            start_date=date(2026, 1, 1),
            end_date=date(2026, 3, 31),
            global_target_amount=Decimal('50000.00'),
            target_frequency=PeriodicityChoices.MONTHLY,
            growth_value=Decimal('10.00'),
            growth_frequency=PeriodicityChoices.MONTHLY,
            penalty_amount=Decimal('2000.00'),
            participating_classes_data=participating,
            margin_warning_accepted=True,
        )

        self.assertIsNotNone(agreement.pk)
        self.assertEqual(agreement.evaluation_periods.count(), 3)
        self.assertEqual(agreement.class_targets.count(), 2)

        
        p1, p2, p3 = agreement.evaluation_periods.order_by('period_number')
        self.assertEqual(p1.expected_global_target, Decimal('50000.00'))
        self.assertEqual(p2.expected_global_target, Decimal('55000.00'))
        self.assertEqual(p3.expected_global_target, Decimal('60500.00'))

    def test_generate_agreement_preview(self):
        participating = [
            {'product_class_id': 'dmd', 'is_mandatory': True, 'required_target': Decimal('20000.00')},
            {'product_class_id': 'nat', 'is_mandatory': False, 'required_target': Decimal('0.00')},
        ]
        preview = self.service.generate_agreement_preview(
            customer_id='CUST02',
            benefit_id=self.benefit.id,
            agreement_type=AgreementTypeChoices.SHORT_TERM,
            start_date=date(2026, 1, 1),
            end_date=date(2026, 6, 30),
            global_target_amount=Decimal('60000.00'),
            target_frequency=PeriodicityChoices.MONTHLY,
            growth_value=Decimal('5.00'),
            growth_frequency=PeriodicityChoices.BIMONTHLY,
            penalty_amount=Decimal('3000.00'),
            participating_classes_data=participating,
        )

        self.assertEqual(preview['total_periods'], 6)
        self.assertEqual(len(preview['clauses']), 7)
        self.assertEqual(len(preview['projection_matrix']['periods']), 6)
        self.assertEqual(len(preview['projection_matrix']['mandatory_rows']), 1)
        self.assertIsNotNone(preview['projection_matrix']['complementary_row'])

    def test_stats_service(self):
        stats_service = CustomerAgreementsStats(service=self.service)
        kpis = stats_service.stats()
        self.assertIn('total_agreements', kpis)
        self.assertIn('active_agreements', kpis)
        self.assertIn('overall_compliance_pct', kpis)


class CustomerAgreementViewsTests(TestCase):
    def setUp(self):
        self.client = Client()
        self.user = User.objects.create_user(username='admin_views', is_superuser=True)
        self.client.force_login(self.user)

        self.cust_type = CustomerType.objects.create(name='Distribuidor')
        self.customer = Customer.objects.create(
            id='CUST03',
            name='Distribuidora Del Bajio',
            customer_type=self.cust_type,
            registration_date=date(2026, 1, 1),
        )
        self.route_type = RouteType.objects.create(id='rt03', name='Tipo 3')
        self.sale_channel = SaleChannel.objects.create(id='sc03', name='Canal 3')
        self.route = Route.objects.create(id='R03', name='Ruta Bajio', route_type=self.route_type, sale_channel=self.sale_channel)
        CustomerAssignment.objects.create(customer=self.customer, route=self.route, start_date=date(2026, 1, 1))

        self.benefit = CommercialBenefit.objects.create(
            benefit_type=CommercialBenefitTypeChoices.PHYSICAL_ITEM,
            name='Exhibidor Metalico',
            cost=Decimal('4500.00'),
            is_active=True,
        )

        self.category = ProductCategory.objects.create(id='CAT_VIEWS', name='Categoría Pruebas')
        self.product_class = ProductClass.objects.create(id='PC_VIEWS', name='Clase Pruebas', product_category=self.category)

        self.service = CustomerAgreementsService(user=self.user)
        self.agreement = self.service.create_customer_agreement(
            customer_id='CUST03',
            benefit_id=self.benefit.id,
            agreement_type=AgreementTypeChoices.SHORT_TERM,
            start_date=date(2026, 1, 1),
            end_date=date(2026, 6, 30),
            global_target_amount=Decimal('40000.00'),
            target_frequency=PeriodicityChoices.MONTHLY,
            margin_warning_accepted=True,
        )

    def test_agreement_list_view_get(self):
        url = reverse('customers:customer_agreement_list_view')
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, self.agreement.doc_id)

    def test_agreement_detail_view_get(self):
        url = reverse('customers:customer_agreement_detail_view', kwargs={'pk': self.agreement.pk})
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, self.agreement.doc_id)
        self.assertContains(response, 'Distribuidora Del Bajio')

    def test_agreement_create_view_get(self):
        url = reverse('customers:customer_agreement_create_view')
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Información general')

    def test_vendedor_masking_in_detail_view(self):
        from apps.sales.models import UserRouteAccess
        vendedor_group, _ = Group.objects.get_or_create(name='vendedor')
        vendedor_user = User.objects.create_user(username='vendedor_test')
        vendedor_user.groups.add(vendedor_group)
        UserRouteAccess.objects.create(user=vendedor_user, route=self.route, can_view=True)
        self.client.force_login(vendedor_user)

        url = reverse('customers:customer_agreement_detail_view', kwargs={'pk': self.agreement.pk})
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, 'Utilidad')
        self.assertNotContains(response, 'Margen')
        self.assertNotContains(response, 'Amort. beneficio')
        self.assertContains(response, 'Rentabilidad')


    def test_update_agreement_document_service(self):
        from django.core.files.uploadedfile import SimpleUploadedFile
        fake_file = SimpleUploadedFile("contrato_firmado.pdf", b"%PDF-1.4 dummy content", content_type="application/pdf")
        updated = self.service.update_agreement_document(pk=self.agreement.pk, file_obj=fake_file)
        self.assertTrue(bool(updated.related_doc))
        self.assertTrue(updated.related_doc.name.endswith('.pdf'))

    def test_validate_margin_view(self):
        url = reverse('customers:customer_agreement_validate_margin_view')
        #missing data returns warning partial
        r_empty = self.client.post(url, {})
        self.assertEqual(r_empty.status_code, 200)
        self.assertContains(r_empty, 'Atención en simulación financiera')

        #complete data returns simulation result
        post_data = {
            'customer': self.customer.id,
            'benefit': self.benefit.id,
            'start_date': '2026-01-01',
            'end_date': '2026-06-30',
            'global_target_amount': '50000.00',
            'target_frequency': '1M',
        }
        r_full = self.client.post(url, post_data)
        content_lower = r_full.content.decode().lower()
        self.assertTrue('margen viable' in content_lower or 'margen financiero' in content_lower)

    def test_customer_search_view(self):
        url = reverse('customers:customer_agreement_search_customers_view')
        response = self.client.get(url, {'q': 'Bajio'})
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Distribuidora Del Bajio')

    def test_customer_options_view(self):
        url = reverse('customers:customer_options_view')
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Distribuidora Del Bajio')
        response_q = self.client.get(url, {'q_customer': 'Bajio'})
        self.assertEqual(response_q.status_code, 200)
        self.assertContains(response_q, 'Distribuidora Del Bajio')
        response_none = self.client.get(url, {'q_customer': 'NonExistentXYZ'})
        self.assertEqual(response_none.status_code, 200)
        self.assertContains(response_none, 'No se encontraron clientes')

    def test_parse_month_input(self):
        #YYYY-MM format
        self.assertEqual(parse_month_input('2026-03', is_end=False), date(2026, 3, 1))
        self.assertEqual(parse_month_input('2026-03', is_end=True), date(2026, 3, 31))
        #leap year handling
        self.assertEqual(parse_month_input('2024-02', is_end=True), date(2024, 2, 29))
        self.assertEqual(parse_month_input('2025-02', is_end=True), date(2025, 2, 28))
        #snapping full date strings to month boundaries
        self.assertEqual(parse_month_input('2026-07-15', is_end=False), date(2026, 7, 1))
        self.assertEqual(parse_month_input('2026-07-15', is_end=True), date(2026, 7, 31))
        #invalid strings
        self.assertIsNone(parse_month_input('invalid-format'))
        self.assertIsNone(parse_month_input(''))

    def test_customer_agreement_create_form_months(self):
        form_data = {
            'customer': self.customer.id,
            'benefit': self.benefit.id,
            'agreement_type': AgreementTypeChoices.SHORT_TERM,
            'start_date': '2026-02',
            'end_date': '2026-08',
            'global_target_amount': '150000.00',
            'target_frequency': PeriodicityChoices.MONTHLY,
            'doc_id': 'TEST-FORM-01',
        }
        form = CustomerAgreementCreateForm(data=form_data)
        self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(form.cleaned_data['start_date'], date(2026, 2, 1))
        self.assertEqual(form.cleaned_data['end_date'], date(2026, 8, 31))

        #test inverted dates
        bad_data = form_data.copy()
        bad_data['start_date'] = '2026-08'
        bad_data['end_date'] = '2026-02'
        bad_form = CustomerAgreementCreateForm(data=bad_data)
        self.assertFalse(bad_form.is_valid())
        self.assertIn('end_date', bad_form.errors)

    def test_customer_agreement_filter_months(self):
        f_match = CustomerAgreementFilter(data={'start_date_gte': '2026-01', 'end_date_lte': '2026-06'}, queryset=CustomerAgreement.objects.all())
        self.assertIn(self.agreement, f_match.qs)
        f_no_match = CustomerAgreementFilter(data={'start_date_gte': '2026-03'}, queryset=CustomerAgreement.objects.all())
        self.assertNotIn(self.agreement, f_no_match.qs)

    def test_customer_agreement_filter_multicheck_and_status(self):
        f_benefit = CustomerAgreementFilter(data={'benefit': [self.benefit.pk]}, queryset=CustomerAgreement.objects.all())
        self.assertIn(self.agreement, f_benefit.qs)

        other_benefit = CommercialBenefit.objects.create(name='Other Benefit', cost=Decimal('100.00'))
        f_other_benefit = CustomerAgreementFilter(data={'benefit': [other_benefit.pk]}, queryset=CustomerAgreement.objects.all())
        self.assertNotIn(self.agreement, f_other_benefit.qs)

        f_signed = CustomerAgreementFilter(data={'signed': 'false'}, queryset=CustomerAgreement.objects.all())
        self.assertIn(self.agreement, f_signed.qs)

        f_signed_true = CustomerAgreementFilter(data={'signed': 'true'}, queryset=CustomerAgreement.objects.all())
        self.assertNotIn(self.agreement, f_signed_true.qs)

    def test_validate_margin_breakdown_mandatory_and_complementary(self):
        #setup classes and minimum margins
        cat = ProductCategory.objects.create(id='CAT_TEST', name='Test Category')
        class_mand = ProductClass.objects.create(id='CLASS_MAND', name='Alimento Premium', product_category=cat)
        class_comp1 = ProductClass.objects.create(id='CLASS_COMP1', name='Shampoo Canino', product_category=cat)
        class_comp2 = ProductClass.objects.create(id='CLASS_COMP2', name='Vacuna Triple', product_category=cat)

        CustomerClassMargin.objects.create(customer=self.customer, product_class=class_mand, min_margin_percentage=Decimal('35.00'))
        CustomerClassMargin.objects.create(customer=self.customer, product_class=class_comp1, min_margin_percentage=Decimal('20.00'))
        CustomerClassMargin.objects.create(customer=self.customer, product_class=class_comp2, min_margin_percentage=Decimal('42.00'))  

        
        participating_data = [
            {'product_class_id': 'CLASS_MAND', 'is_mandatory': True, 'required_target': Decimal('20000.00')},
            {'product_class_id': 'CLASS_COMP1', 'is_mandatory': False, 'required_target': Decimal('0.00')},
            {'product_class_id': 'CLASS_COMP2', 'is_mandatory': False, 'required_target': Decimal('0.00')},
        ]

        val_result = self.service.validate_agreement_margin(
            customer_id=self.customer.id,
            benefit_id=self.benefit.id,
            eval_start='2026-01',
            eval_end='2026-03',
            agreement_start_date='2026-04',
            agreement_end_date='2026-09',
            target_frequency='1M',
            global_target_amount=Decimal('50000.00'),
            participating_classes_data=participating_data,
        )

        is_valid, sim_margin, max_min_margin, vol_alert, res_dict = val_result
        self.assertTrue(res_dict['has_mandatory'])
        self.assertEqual(len(res_dict['mandatory_breakdown']), 1)
        self.assertEqual(res_dict['mandatory_breakdown'][0]['product_class_id'], 'CLASS_MAND')
        self.assertEqual(res_dict['mandatory_breakdown'][0]['min_margin'], Decimal('35.00'))

        self.assertTrue(res_dict['has_complementary'])
        self.assertEqual(res_dict['complementary_pool']['count'], 2)
        
        self.assertEqual(res_dict['most_restrictive_min_margin'], Decimal('42.00'))
        self.assertEqual(res_dict['most_restrictive_class_name'], 'Vacuna Triple')

        
        url = reverse('customers:customer_agreement_validate_margin_view')
        post_data = {
            'customer': self.customer.id,
            'benefit': self.benefit.id,
            'start_date': '2026-04',
            'end_date': '2026-09',
            'eval_start': '2026-01',
            'eval_end': '2026-03',
            'global_target_amount': '50000.00',
            'target_frequency': '1M',
            'participating_classes': ['CLASS_MAND', 'CLASS_COMP1', 'CLASS_COMP2'],
            'mandatory_classes': ['CLASS_MAND'],
            'mandatory_target_CLASS_MAND': '20000.00',
        }
        response = self.client.post(url, post_data)
        self.assertEqual(response.status_code, 200)
        content = response.content.decode()
        self.assertIn('Clases obligatorias (evaluación individual', content)
        self.assertIn('Alimento Premium', content)
        self.assertIn('Bolsa complementaria consolidada', content)
        self.assertIn('Vacuna Triple', content)
        self.assertIn('Más restrictiva', content)
        self.assertIn('Criterio de evaluación para clases complementarias', content)
        self.assertIn('42.00%', content)

    def test_agreement_preview_doc_id_autogeneration(self):
        preview = self.service.generate_agreement_preview(
            customer_id=self.customer.id,
            benefit_id=self.benefit.id,
            start_date='2026-01',
            end_date='2026-06',
            global_target_amount=Decimal('60000.00'),
            target_frequency=PeriodicityChoices.MONTHLY,
        )
        self.assertIsNotNone(preview['doc_id'])
        self.assertNotEqual(preview['doc_id'], 'PENDIENTE')
        self.assertEqual(len(preview['doc_id']), 5)
        self.assertTrue(preview['doc_id'].isalnum())
        self.assertEqual(preview['doc_id'], preview['doc_id'].upper())

    def test_customer_agreement_preview_view_generates_and_preserves_doc_id(self):
        url = reverse('customers:customer_agreement_preview_view')
        post_data = {
            'customer': self.customer.id,
            'benefit': self.benefit.id,
            'agreement_type': AgreementTypeChoices.SHORT_TERM,
            'start_date': '2026-01',
            'end_date': '2026-06',
            'global_target_amount': '60000.00',
            'target_frequency': '1M',
        }
        
        response = self.client.post(url, post_data)
        self.assertEqual(response.status_code, 200)
        content = response.content.decode()
        self.assertNotIn('PENDIENTE', content)
        self.assertIn('id_doc_id', content)
        self.assertIn('Vista previa de contrato comercial', content)

        
        post_data['doc_id'] = 'CUST5'
        response2 = self.client.post(url, post_data)
        self.assertEqual(response2.status_code, 200)
        self.assertContains(response2, 'CUST5')

    def test_agreement_preview_displays_assigned_collaborator_name(self):
        from apps.human_resources.models import Department, Position, Employee
        from apps.sales.models import RouteAssignment

        dept = Department.objects.create(id='VEN', name='Ventas')
        pos = Position.objects.create(id='ASESOR_V', name='Asesor de Ventas', department=dept)
        emp_user = User.objects.create_user(
            username='carlos_asesor',
            first_name='Carlos Alberto',
            last_name='Sánchez Mora',
        )
        emp = Employee.objects.create(
            id='EMP001',
            user=emp_user,
            position=pos,
            hire_date=date(2025, 1, 1),
        )
        RouteAssignment.objects.create(
            route=self.route,
            employee=emp,
            date_start=date(2025, 1, 1),
            date_end=None,
        )

        preview = self.service.generate_agreement_preview(
            customer_id=self.customer.id,
            benefit_id=self.benefit.id,
            start_date='2026-01',
            end_date='2026-06',
            global_target_amount=Decimal('40000.00'),
            target_frequency=PeriodicityChoices.MONTHLY,
        )
        self.assertEqual(preview['advisor_name'], 'Carlos Alberto Sánchez Mora')

        url = reverse('customers:customer_agreement_preview_view')
        post_data = {
            'customer': self.customer.id,
            'benefit': self.benefit.id,
            'agreement_type': AgreementTypeChoices.SHORT_TERM,
            'start_date': '2026-01',
            'end_date': '2026-06',
            'global_target_amount': '40000.00',
            'target_frequency': '1M',
        }
        response = self.client.post(url, post_data)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Carlos Alberto Sánchez Mora')
        self.assertContains(response, f'Ruta: {self.route.id}')

    def test_agreement_signed_and_benefit_fields_defaults(self):
        self.assertFalse(self.agreement.signed)
        self.assertFalse(self.agreement.benefit_already_provided)

    def test_agreement_clean_allows_updating_execution_fields(self):
        
        self.agreement.signed = True
        self.agreement.benefit_already_provided = True
        try:
            self.agreement.clean()
        except ValidationError:
            self.fail("clean() should not raise ValidationError when updating signed or benefit_already_provided.")

        
        self.agreement.doc_id = 'DIFF1'
        with self.assertRaises(ValidationError):
            self.agreement.clean()

    def test_can_edit_agreement_reference_and_full_access(self):
        
        self.assertTrue(self.service.can_edit_agreement)

        
        regular_user = User.objects.create_user(username='regular_test')
        regular_service = CustomerAgreementsService(user=regular_user)
        self.assertFalse(regular_service.can_edit_agreement)

        
        cedis_group, _ = Group.objects.get_or_create(name='gerente_cedis')
        cedis_user = User.objects.create_user(username='cedis_manager')
        cedis_user.groups.add(cedis_group)

        Reference.objects.get_or_create(
            key='can_edit_customer_agreement',
            value='gerente_cedis',
        )

        cedis_service = CustomerAgreementsService(user=cedis_user)
        self.assertTrue(cedis_service.can_edit_agreement)

    def test_update_agreement_execution_service_permissions(self):
        from django.core.files.uploadedfile import SimpleUploadedFile
        fake_file = SimpleUploadedFile("contrato_firmado.pdf", b"%PDF-1.4 dummy", content_type="application/pdf")

        
        regular_user = User.objects.create_user(username='unauth_test')
        regular_service = CustomerAgreementsService(user=regular_user)
        with self.assertRaises(PermissionsError):
            regular_service.update_agreement_execution(
                pk=self.agreement.pk,
                signed=True,
                benefit_already_provided=True,
                file_obj=fake_file,
            )

        
        updated = self.service.update_agreement_execution(
            pk=self.agreement.pk,
            signed=True,
            benefit_already_provided=True,
            file_obj=fake_file,
        )
        self.assertTrue(updated.signed)
        self.assertTrue(updated.benefit_already_provided)
        self.assertTrue(bool(updated.related_doc))

    def test_agreement_detail_view_permissions_and_template(self):
        from apps.sales.models import UserRouteAccess
        
        seller_group, _ = Group.objects.get_or_create(name='vendedor')
        seller_user = User.objects.create_user(username='seller_view_test')
        seller_user.groups.add(seller_group)
        UserRouteAccess.objects.create(user=seller_user, route=self.route, can_view=True)

        self.client.force_login(seller_user)
        url = reverse('customers:customer_agreement_detail_view', kwargs={'pk': self.agreement.pk})
        resp_seller = self.client.get(url)
        self.assertEqual(resp_seller.status_code, 200)
        self.assertFalse(resp_seller.context['can_edit'])
        
        self.assertNotContains(resp_seller, 'Gestión operativa del convenio')
        self.assertContains(resp_seller, 'Pendiente de firma')
        self.assertContains(resp_seller, 'Pendiente de entrega')

        
        cedis_group, _ = Group.objects.get_or_create(name='gerente_cedis')
        Reference.objects.get_or_create(
            key='can_edit_customer_agreement',
            value='gerente_cedis',
        )
        manager_user = User.objects.create_user(username='manager_view_test')
        manager_user.groups.add(cedis_group)
        UserRouteAccess.objects.create(user=manager_user, route=self.route, can_view=True)

        self.client.force_login(manager_user)
        resp_manager = self.client.get(url)
        self.assertEqual(resp_manager.status_code, 200)
        self.assertTrue(resp_manager.context['can_edit'])
        
        self.assertContains(resp_manager, 'Gestión operativa del convenio')
        self.assertContains(resp_manager, 'name="signed"')
        self.assertContains(resp_manager, 'name="benefit_already_provided"')

    def test_agreement_update_document_view_post_permissions(self):
        from unittest.mock import patch
        from apps.core.models import GeneratedReport
        from apps.customers.tasks import upload_agreement_document_task
        from apps.sales.models import UserRouteAccess
        from django.core.files.uploadedfile import SimpleUploadedFile

        post_url = reverse('customers:customer_agreement_update_document_view', kwargs={'pk': self.agreement.pk})

        seller_user = User.objects.create_user(username='unauth_post_user')
        UserRouteAccess.objects.create(user=seller_user, route=self.route, can_view=True)
        self.client.force_login(seller_user)

        r_unauth = self.client.post(post_url, {'signed': 'on', 'benefit_already_provided': 'on'})
        self.assertEqual(r_unauth.status_code, 302)
        self.agreement.refresh_from_db()
        self.assertFalse(self.agreement.signed)
        self.assertFalse(self.agreement.benefit_already_provided)

        cedis_group, _ = Group.objects.get_or_create(name='gerente_cedis')
        Reference.objects.get_or_create(
            key='can_edit_customer_agreement',
            value='gerente_cedis',
        )
        manager_user = User.objects.create_user(username='auth_post_user')
        manager_user.groups.add(cedis_group)
        UserRouteAccess.objects.create(user=manager_user, route=self.route, can_view=True)
        self.client.force_login(manager_user)

        fake_pdf = SimpleUploadedFile("convenio_firmado.pdf", b"%PDF-1.4 test", content_type="application/pdf")
        with patch('apps.customers.services.customer_agreements.async_task') as mock_async:
            r_auth = self.client.post(post_url, {
                'signed': 'on',
                'benefit_already_provided': 'on',
                'related_doc': fake_pdf,
            })
        self.assertEqual(r_auth.status_code, 302)
        self.agreement.refresh_from_db()
        self.assertTrue(self.agreement.signed)
        self.assertTrue(self.agreement.benefit_already_provided)
        self.assertFalse(bool(self.agreement.related_doc))
        mock_async.assert_called_once()
        task_name, agr_id, temp_path, orig_name, report_id = mock_async.call_args[0]
        self.assertEqual(task_name, 'apps.customers.tasks.upload_agreement_document_task')
        self.assertEqual(agr_id, self.agreement.pk)

        detail_pending = self.client.get(reverse('customers:customer_agreement_detail_view', kwargs={'pk': self.agreement.pk}))
        self.assertContains(detail_pending, 'Subiendo documento en segundo plano...')

        ok = upload_agreement_document_task(agr_id, temp_path, orig_name, report_id)
        self.assertTrue(ok)
        self.agreement.refresh_from_db()
        self.assertTrue(bool(self.agreement.related_doc))
        report = GeneratedReport.objects.get(pk=report_id)
        self.assertEqual(report.status, GeneratedReport.Status.COMPLETED)

    def test_at_end_periodicity_creates_single_period(self):
        from apps.customers.services.customer_agreements import get_periods_count

        
        start_d = date(2026, 1, 1)
        end_d = date(2028, 7, 31)  
        self.assertEqual(get_periods_count(start_d, end_d, PeriodicityChoices.AT_END), 1)

        
        preview = self.service.generate_agreement_preview(
            customer_id=self.customer.id,
            benefit_id=self.benefit.id,
            start_date=start_d,
            end_date=end_d,
            target_frequency=PeriodicityChoices.AT_END,
            global_target_amount=Decimal('310000.00'),
            participating_classes_data=[{
                'product_class_id': self.product_class.id,
                'is_mandatory': True,
                'required_target': Decimal('155000.00'),
            }],
        )
        self.assertEqual(preview['total_periods'], 1)
        self.assertEqual(preview['target_frequency_name'], 'al término')
        self.assertEqual(len(preview['period_columns']), 1)
        self.assertEqual(preview['period_columns'][0]['start_date'], start_d)
        self.assertEqual(preview['period_columns'][0]['end_date'], end_d)

        
        agr_end = self.service.create_customer_agreement(
            customer_id=self.customer.id,
            benefit_id=self.benefit.id,
            start_date=start_d,
            end_date=end_d,
            target_frequency=PeriodicityChoices.AT_END,
            global_target_amount=Decimal('310000.00'),
            participating_classes_data=[{
                'product_class_id': self.product_class.id,
                'is_mandatory': True,
                'required_target': Decimal('155000.00'),
            }],
        )
        self.assertEqual(agr_end.target_frequency, PeriodicityChoices.AT_END)
        eval_periods = agr_end.evaluation_periods.all()
        self.assertEqual(eval_periods.count(), 1)
        period1 = eval_periods.first()
        self.assertEqual(period1.period_number, 1)
        self.assertEqual(period1.start_date, start_d)
        self.assertEqual(period1.end_date, end_d)
        self.assertEqual(period1.expected_global_target, Decimal('310000.00'))
        self.assertEqual(period1.amortized_benefit_cost, self.benefit.cost)

    def test_evaluation_mode_at_end_creates_informative_and_closing_periods(self):
        
        start_d = date(2026, 1, 1)
        end_d = date(2026, 3, 31)

        agreement = self.service.create_customer_agreement(
            customer_id=self.customer.id,
            benefit_id=self.benefit.id,
            start_date=start_d,
            end_date=end_d,
            target_frequency=PeriodicityChoices.MONTHLY,
            evaluation_mode=EvaluationModeChoices.AT_END,
            global_target_amount=Decimal('50000.00'),
            penalty_amount=Decimal('5000.00'),
            participating_classes_data=[{
                'product_class_id': self.product_class.id,
                'is_mandatory': True,
                'required_target': Decimal('20000.00'),
            }],
        )
        self.assertEqual(agreement.evaluation_mode, EvaluationModeChoices.AT_END)
        
        periods = list(agreement.evaluation_periods.order_by('period_number'))
        self.assertEqual(len(periods), 4)

        
        for p in periods[:3]:
            self.assertTrue(p.is_informative)
            self.assertEqual(p.expected_global_target, Decimal('50000.00'))

        
        closing = periods[3]
        self.assertFalse(closing.is_informative)
        self.assertEqual(closing.period_number, 4)
        self.assertEqual(closing.start_date, start_d)
        self.assertEqual(closing.end_date, end_d)
        self.assertEqual(closing.expected_global_target, Decimal('150000.00'))  

        
        
        periods[0].end_date = date(2026, 1, 31)
        periods[0].save()
        self.service.evaluate_pending_periods(agreement_id=agreement.id)
        periods[0].refresh_from_db()
        self.assertEqual(periods[0].status, PeriodStatusChoices.FAILED)
        self.assertFalse(periods[0].penalty_applied)

    def test_agreement_preview_friendly_wording_periodic_and_at_end(self):
        url = reverse('customers:customer_agreement_preview_view')

        
        post_periodic = {
            'customer': self.customer.id,
            'benefit': self.benefit.id,
            'agreement_type': AgreementTypeChoices.SHORT_TERM,
            'evaluation_mode': EvaluationModeChoices.PERIODIC,
            'start_date': '2026-01',
            'end_date': '2026-06',
            'global_target_amount': '250000.00',
            'target_frequency': '1M',
            'penalty_amount': '15000.00',
        }
        res_periodic = self.client.post(url, post_periodic)
        self.assertEqual(res_periodic.status_code, 200)
        content_periodic = res_periodic.content.decode()
        self.assertIn('un consumo <strong>cada mes</strong> de compras netas de <strong>$250,000.00 MXN</strong>', content_periodic)
        self.assertIn('6 meses</strong> en total, divididos en <strong>6 periodos</strong>', content_periodic)
        self.assertIn('al corte de cada periodo de evaluación', content_periodic)
        self.assertIn('Penalización por periodo:', content_periodic)

        
        post_at_end = {
            'customer': self.customer.id,
            'benefit': self.benefit.id,
            'agreement_type': AgreementTypeChoices.SHORT_TERM,
            'evaluation_mode': EvaluationModeChoices.AT_END,
            'start_date': '2026-01',
            'end_date': '2026-12',
            'global_target_amount': '250000.00',
            'target_frequency': '1M',
            'penalty_amount': '50000.00',
        }
        res_at_end = self.client.post(url, post_at_end)
        self.assertEqual(res_at_end.status_code, 200)
        content_at_end = res_at_end.content.decode()
        self.assertIn('un consumo <strong>cada mes</strong> de compras netas de <strong>$250,000.00 MXN</strong>', content_at_end)
        self.assertIn('(como guía y referencia de comportamiento)', content_at_end)
        self.assertIn('12 meses</strong> en total, divididos en <strong>12 periodos</strong>', content_at_end)
        self.assertIn('al finalizar el convenio</strong> sobre el acumulado total comprometido', content_at_end)
        self.assertIn('Penalización al término del convenio:', content_at_end)

    def test_customer_detail_view_shows_agreement_history(self):
        from django.core.files.uploadedfile import SimpleUploadedFile
        fake_file = SimpleUploadedFile("contrato_anexo.pdf", b"%PDF-1.4 dummy", content_type="application/pdf")
        self.agreement.related_doc = fake_file
        self.agreement.save()

        url = reverse('customers:customer_detail_view', kwargs={'pk': self.customer.pk})
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        content = response.content.decode()

        self.assertIn("Historial de convenios comerciales", content)
        self.assertIn(self.agreement.doc_id, content)
        self.assertIn(self.benefit.name.title(), content)
        self.assertIn(reverse('customers:customer_agreement_detail_view', kwargs={'pk': self.agreement.pk}), content)
        self.assertIn("Descargar documento", content)
        self.assertIn("Ver contrato", content)
        self.assertIn("openAgreementContractModal", content)

    def test_customer_agreement_preview_view_by_agreement_id(self):
        url = reverse('customers:customer_agreement_preview_view')
        response = self.client.get(f"{url}?agreement_id={self.agreement.pk}")
        self.assertEqual(response.status_code, 200)
        content = response.content.decode()

        self.assertIn("Vista previa de contrato comercial", content)
        self.assertIn(self.agreement.doc_id, content)
        self.assertIn(self.customer.name.upper(), content)
        self.assertIn(self.benefit.name.title(), content)

        # Caso id inexistente
        res_error = self.client.get(f"{url}?agreement_id=999999")
        self.assertEqual(res_error.status_code, 200)
        self.assertIn("Convenio #999999 no encontrado.", res_error.content.decode())


class CustomerVisitScheduleTests(TestCase):
    def setUp(self):
        self.admin = User.objects.create_superuser(username='admin_vs', email='admin@test.com', password='password123')
        self.seller = User.objects.create_user(username='seller_vs', email='seller@test.com', password='password123')
        self.unauth_seller = User.objects.create_user(username='seller_other', email='other@test.com', password='password123')

        vendedor_group, _ = Group.objects.get_or_create(name='vendedor')
        self.seller.groups.add(vendedor_group)
        self.unauth_seller.groups.add(vendedor_group)

        self.cust_type = CustomerType.objects.create(id='CT01', name='Distribuidor')
        self.customer = Customer.objects.create(
            id='CUST_VS1',
            name='Abarrotes La Esperanza',
            customer_type=self.cust_type,
            registration_date=date(2025, 1, 1),
        )
        self.route_type = RouteType.objects.create(id='RT_VS', name='Ruta Local')
        self.sale_channel = SaleChannel.objects.create(id='SC_VS', name='Canal Local')
        self.route1 = Route.objects.create(id='R_VS1', name='Ruta 1', route_type=self.route_type, sale_channel=self.sale_channel)
        self.route2 = Route.objects.create(id='R_VS2', name='Ruta 2', route_type=self.route_type, sale_channel=self.sale_channel)

        # Asignar cliente a ruta 1
        CustomerAssignment.objects.create(customer=self.customer, route=self.route1, start_date=date(2025, 1, 1))

        # Asignar acceso de ruta a seller
        from apps.sales.models import UserRouteAccess
        UserRouteAccess.objects.create(user=self.seller, route=self.route1, can_view=True, can_edit=True)

        # Asignar acceso de ruta 2 a unauth_seller
        UserRouteAccess.objects.create(user=self.unauth_seller, route=self.route2, can_view=True, can_edit=True)

    def test_visit_schedule_summary_and_days_display(self):
        # Caso 1: Lunes cada 2 semanas
        s1 = CustomerVisitSchedule(
            customer=self.customer,
            visit_monday=True,
            periodicity='2w',
            start_date=date(2026, 1, 1),
        )
        self.assertEqual(s1.selected_days, ['Lunes'])
        self.assertEqual(s1.days_display, 'Lunes')
        self.assertEqual(s1.summary, 'Lunes cada 2 semanas')

        # Caso 2: Martes y Miércoles cada mes
        s2 = CustomerVisitSchedule(
            customer=self.customer,
            visit_tuesday=True,
            visit_wednesday=True,
            periodicity='1m',
            start_date=date(2026, 1, 1),
        )
        self.assertEqual(s2.selected_days, ['Martes', 'Miércoles'])
        self.assertEqual(s2.days_display, 'Martes y Miércoles')
        self.assertEqual(s2.summary, 'Martes y Miércoles cada mes')

        # Caso 3: Lunes, Miércoles y Viernes cada semana (periodicity en blanco)
        s3 = CustomerVisitSchedule(
            customer=self.customer,
            visit_monday=True,
            visit_wednesday=True,
            visit_friday=True,
            periodicity='',
            start_date=date(2026, 1, 1),
        )
        self.assertEqual(s3.selected_days, ['Lunes', 'Miércoles', 'Viernes'])
        self.assertEqual(s3.days_display, 'Lunes, Miércoles y Viernes')
        self.assertEqual(s3.summary, 'Lunes, Miércoles y Viernes cada semana')

    def test_visit_schedule_validation_no_days(self):
        s = CustomerVisitSchedule(
            customer=self.customer,
            start_date=date(2026, 1, 1),
        )
        with self.assertRaises(ValidationError) as ctx:
            s.clean()
        self.assertIn('Debes seleccionar al menos un día', str(ctx.exception))

    def test_visit_schedule_validation_end_before_start(self):
        s = CustomerVisitSchedule(
            customer=self.customer,
            visit_monday=True,
            start_date=date(2026, 5, 1),
            end_date=date(2026, 4, 1),
        )
        with self.assertRaises(ValidationError) as ctx:
            s.clean()
        self.assertIn('end_date', ctx.exception.message_dict)

    def test_customers_service_set_visit_schedule_and_auto_close_previous(self):
        from apps.customers.services.customers import CustomersService
        service = CustomersService(user=self.seller)

        # Primer esquema: hace 1 año
        s1 = service.set_customer_visit_schedule(
            customer=self.customer,
            visit_monday=True,
            periodicity='2w',
            start_date=date(2025, 1, 1),
        )
        self.assertEqual(s1.route, self.route1)
        self.assertEqual(s1.created_by, self.seller)
        self.assertIsNone(s1.end_date)
        self.assertEqual(self.customer.current_visit_schedule.id, s1.id)

        # Segundo esquema: actualización hoy
        today = date.today()
        s2 = service.set_customer_visit_schedule(
            customer=self.customer,
            visit_tuesday=True,
            visit_wednesday=True,
            periodicity='1m',
            start_date=today,
            close_previous=True,
        )
        s1.refresh_from_db()
        from datetime import timedelta
        self.assertEqual(s1.end_date, today - timedelta(days=1))
        self.assertEqual(s2.summary, 'Martes y Miércoles cada mes')
        self.assertEqual(self.customer.current_visit_schedule.id, s2.id)

        # Tercer esquema: re-actualización en el mismo día (mismo start_date=today) sin error de traslape
        s3 = service.set_customer_visit_schedule(
            customer=self.customer,
            visit_monday=True,
            visit_friday=True,
            periodicity='2w',
            start_date=today,
            close_previous=True,
        )
        self.assertEqual(s3.id, s2.id)
        self.assertEqual(s3.summary, 'Lunes y Viernes cada 2 semanas')
        history_after = list(service.get_customer_visit_schedules(self.customer))
        self.assertEqual(len(history_after), 2)

    def test_visit_schedule_friendly_overlap_error_message(self):
        # Crear un esquema con fechas fijas
        CustomerVisitSchedule.objects.create(
            customer=self.customer,
            visit_monday=True,
            periodicity='2w',
            start_date=date(2026, 1, 1),
            end_date=date(2026, 6, 30),
        )
        # Intentar crear otro que se empalme manualmente
        s_overlap = CustomerVisitSchedule(
            customer=self.customer,
            visit_tuesday=True,
            start_date=date(2026, 3, 1),
            end_date=date(2026, 9, 30),
        )
        with self.assertRaises(ValidationError) as ctx:
            s_overlap.clean()
        err_text = str(ctx.exception)
        self.assertIn('Este cliente ya cuenta con un esquema de visitas', err_text)
        self.assertIn('Lunes cada 2 semanas', err_text)
        self.assertIn('01/01/2026 al 30/06/2026', err_text)

    def test_seller_permissions_for_visit_schedule(self):
        from apps.customers.services.customers import CustomersService, PermissionsError
        # seller asignado a ruta del cliente tiene permiso
        service_seller = CustomersService(user=self.seller)
        self.assertTrue(service_seller.can_edit_partially(self.customer))

        # unauth_seller en otra ruta NO tiene permiso
        service_unauth = CustomersService(user=self.unauth_seller)
        self.assertFalse(service_unauth.can_edit_partially(self.customer))

        with self.assertRaises(PermissionsError):
            service_unauth.set_customer_visit_schedule(
                customer=self.customer,
                visit_monday=True,
                start_date=date.today(),
            )

    def test_customer_set_visit_schedule_view(self):
        client = Client()
        client.force_login(self.seller)

        url = reverse('customers:customer_set_visit_schedule_view', kwargs={'pk': self.customer.pk})
        post_data = {
            'visit_monday': 'on',
            'visit_friday': 'on',
            'periodicity': '2w',
            'start_date': date.today().strftime('%Y-%m-%d'),
            'notes': 'Entrega por la mañana',
        }
        response = client.post(url, post_data)
        self.assertEqual(response.status_code, 302)
        self.assertRedirects(response, reverse('customers:customer_detail_view', kwargs={'pk': self.customer.pk}))

        current = self.customer.current_visit_schedule
        self.assertIsNotNone(current)
        self.assertEqual(current.summary, 'Lunes y Viernes cada 2 semanas')
        self.assertEqual(current.notes, 'Entrega por la mañana')

    def test_customer_detail_and_form_rendering(self):
        from apps.customers.services.customers import CustomersService
        CustomersService(user=self.admin).set_customer_visit_schedule(
            customer=self.customer,
            visit_monday=True,
            periodicity='2w',
            start_date=date(2025, 6, 1),
        )

        client = Client()
        client.force_login(self.seller)

        # Detalle
        res_detail = client.get(reverse('customers:customer_detail_view', kwargs={'pk': self.customer.pk}))
        self.assertEqual(res_detail.status_code, 200)
        content_detail = res_detail.content.decode()
        self.assertIn('Esquema de visitas y atención comercial', content_detail)
        self.assertIn('Lunes cada 2 semanas', content_detail)
        self.assertIn('visitScheduleModal', content_detail)

        res_form = client.get(reverse('customers:customer_update_view', kwargs={'pk': self.customer.pk}))
        self.assertEqual(res_form.status_code, 200)
        content_form = res_form.content.decode()
        self.assertNotIn('Esquema de visitas comercial', content_form)
        self.assertNotIn('id_visit_schedule-visit_monday', content_form)


class CommercialBenefitAndDiscountAgreementsTests(TestCase):
    def setUp(self):
        from django.contrib.contenttypes.models import ContentType
        from apps.core.models import Module, Submodule
        from apps.sales.models import SaleTransaction, UserRouteAccess

        self.ContentType = ContentType
        self.SaleTransaction = SaleTransaction
        self.Module = Module
        self.Submodule = Submodule

        self.admin = User.objects.create_user(username='admin_disc', is_superuser=True)
        self.cust_type = CustomerType.objects.create(name='Veterinaria Disc')
        self.customer = Customer.objects.create(
            id='CUST_DISC',
            name='Veterinaria Descuentos',
            customer_type=self.cust_type,
            registration_date=date(2026, 1, 1),
        )
        self.route_type = RouteType.objects.create(id='rt_disc', name='Tipo Disc')
        self.sale_channel = SaleChannel.objects.create(id='sc_disc', name='Canal Disc')
        self.route = Route.objects.create(id='R_DISC', name='Ruta Disc', route_type=self.route_type, sale_channel=self.sale_channel)
        CustomerAssignment.objects.create(customer=self.customer, route=self.route, start_date=date(2026, 1, 1))

        self.cat = ProductCategory.objects.create(id='CAT_DISC', name='Categoria Disc')
        self.class_a = ProductClass.objects.create(id='CLS_A', name='Clase Alimentos', product_category=self.cat)
        self.class_b = ProductClass.objects.create(id='CLS_B', name='Clase Farmacia', product_category=self.cat)

        CustomerClassMargin.objects.create(customer=self.customer, product_class=self.class_a, min_margin_percentage=Decimal('25.00'))
        CustomerClassMargin.objects.create(customer=self.customer, product_class=self.class_b, min_margin_percentage=Decimal('25.00'))

        self.SaleTransaction.objects.create(
            doc_id='INV-A1',
            sale_date=date(2026, 1, 15),
            net_amount=Decimal('10000.00'),
            profit=Decimal('3000.00'),
            customer=self.customer,
            route=self.route,
            product_class=self.class_a,
        )
        self.SaleTransaction.objects.create(
            doc_id='INV-B1',
            sale_date=date(2026, 1, 20),
            net_amount=Decimal('10000.00'),
            profit=Decimal('3000.00'),
            customer=self.customer,
            route=self.route,
            product_class=self.class_b,
        )
        self.SaleTransaction.objects.create(
            doc_id='INV-A2',
            sale_date=date(2026, 2, 15),
            net_amount=Decimal('10000.00'),
            profit=Decimal('3000.00'),
            customer=self.customer,
            route=self.route,
            product_class=self.class_a,
        )
        self.SaleTransaction.objects.create(
            doc_id='INV-B2',
            sale_date=date(2026, 2, 20),
            net_amount=Decimal('10000.00'),
            profit=Decimal('3000.00'),
            customer=self.customer,
            route=self.route,
            product_class=self.class_b,
        )

        self.module = self.Module.objects.create(name='Clientes', order=9, is_active=True)
        self.benefit_submodule = self.Submodule.objects.create(
            name='beneficios comerciales',
            module=self.module,
            url_name='customers:commercial_benefit_list_view',
            is_active=True,
        )
        self.viewer_group = Group.objects.create(name='lector_beneficios')
        self.editor_group = Group.objects.create(name='editor_beneficios')
        self.benefit_submodule.allowed_groups.add(self.viewer_group, self.editor_group)

        Reference.objects.create(
            context='editar_beneficioscomerciales',
            key='editor_beneficios',
            value='1',
            content_type=self.ContentType.objects.get_for_model(Reference),
        )

        self.viewer_user = User.objects.create_user(username='viewer_user')
        self.viewer_user.groups.add(self.viewer_group)

        self.editor_user = User.objects.create_user(username='editor_user')
        self.editor_user.groups.add(self.editor_group)

        self.outsider_user = User.objects.create_user(username='outsider_user')
        UserRouteAccess.objects.create(user=self.outsider_user, route=self.route, can_view=True)

        self.admin_service = CustomerAgreementsService(user=self.admin)

    def test_commercial_benefit_percentage_validation_and_display(self):
        pct_min = CommercialBenefit(
            benefit_type=CommercialBenefitTypeChoices.PERCENTAGE_DISCOUNT,
            name='Rebate Minimo',
            cost=Decimal('0.01'),
        )
        pct_min.full_clean()
        self.assertEqual(pct_min.display_value, '0.01%')

        pct_max = CommercialBenefit(
            benefit_type=CommercialBenefitTypeChoices.PERCENTAGE_DISCOUNT,
            name='Rebate Total',
            cost=Decimal('100.00'),
        )
        pct_max.full_clean()
        self.assertEqual(pct_max.display_value, '100.00%')
        self.assertIn('100.00%', str(pct_max))

        fixed_zero = CommercialBenefit(
            benefit_type=CommercialBenefitTypeChoices.FIXED_DISCOUNT,
            name='Descuento Cero',
            cost=Decimal('0.00'),
        )
        fixed_zero.full_clean()
        self.assertEqual(fixed_zero.display_value, '$0.00')

        phys_big = CommercialBenefit(
            benefit_type=CommercialBenefitTypeChoices.PHYSICAL_ITEM,
            name='Enfriador Pro',
            cost=Decimal('15000.00'),
        )
        phys_big.full_clean()
        self.assertEqual(phys_big.display_value, '$15,000.00')
        self.assertIn('$15,000.00', str(phys_big))

        for bad_val in (Decimal('100.01'), Decimal('0.00'), Decimal('-0.01')):
            bad_pct = CommercialBenefit(
                benefit_type=CommercialBenefitTypeChoices.PERCENTAGE_DISCOUNT,
                name='Invalido',
                cost=bad_val,
            )
            with self.assertRaises(ValidationError):
                bad_pct.full_clean()

        neg_phys = CommercialBenefit(
            benefit_type=CommercialBenefitTypeChoices.PHYSICAL_ITEM,
            name='Negativo',
            cost=Decimal('-1.00'),
        )
        with self.assertRaises(ValidationError):
            neg_phys.full_clean()

        with self.assertRaises(ServiceError):
            self.admin_service.create_commercial_benefit(
                benefit_type=CommercialBenefitTypeChoices.PHYSICAL_ITEM,
                name='   ',
                cost=Decimal('100.00'),
            )
        with self.assertRaises(ServiceError):
            self.admin_service.create_commercial_benefit(
                benefit_type='invalid_type',
                name='Tipo Invalido',
                cost=Decimal('100.00'),
            )
        with self.assertRaises(ServiceError):
            self.admin_service.create_commercial_benefit(
                benefit_type=CommercialBenefitTypeChoices.FIXED_DISCOUNT,
                name='Costo Invalido',
                cost='no-es-numero',
            )

    def test_commercial_benefit_update_toggle_filters_and_type_switch(self):
        from apps.core.models import ActivityLog

        phys = self.admin_service.create_commercial_benefit(
            benefit_type=CommercialBenefitTypeChoices.PHYSICAL_ITEM,
            name='Refri 24" Industrial',
            cost=Decimal('5000.00'),
            is_active=True,
        )
        client = Client()
        client.force_login(self.editor_user)

        r_bad_switch = client.post(
            reverse('customers:commercial_benefit_update_view', kwargs={'pk': phys.pk}),
            {
                'benefit_type': CommercialBenefitTypeChoices.PERCENTAGE_DISCOUNT,
                'name': 'Refri Convertido',
                'cost': '5000.00',
                'is_active': 'on',
            },
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )
        self.assertEqual(r_bad_switch.status_code, 400)
        self.assertFalse(r_bad_switch.json()['success'])
        phys.refresh_from_db()
        self.assertEqual(phys.benefit_type, CommercialBenefitTypeChoices.PHYSICAL_ITEM)
        self.assertEqual(phys.cost, Decimal('5000.00'))

        r_ok_update = client.post(
            reverse('customers:commercial_benefit_update_view', kwargs={'pk': phys.pk}),
            {
                'benefit_type': CommercialBenefitTypeChoices.PERCENTAGE_DISCOUNT,
                'name': 'Rebate Especial',
                'cost': '7.50',
            },
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )
        self.assertEqual(r_ok_update.status_code, 200)
        self.assertTrue(r_ok_update.json()['success'])
        phys.refresh_from_db()
        self.assertEqual(phys.benefit_type, CommercialBenefitTypeChoices.PERCENTAGE_DISCOUNT)
        self.assertEqual(phys.cost, Decimal('7.50'))
        self.assertFalse(phys.is_active)

        r_toggle_on = client.post(reverse('customers:commercial_benefit_toggle_active_view', kwargs={'pk': phys.pk}))
        self.assertEqual(r_toggle_on.status_code, 302)
        phys.refresh_from_db()
        self.assertTrue(phys.is_active)

        r_toggle_off = client.post(reverse('customers:commercial_benefit_toggle_active_view', kwargs={'pk': phys.pk}))
        self.assertEqual(r_toggle_off.status_code, 302)
        phys.refresh_from_db()
        self.assertFalse(phys.is_active)

        r_htmx_inactive = client.get(
            reverse('customers:commercial_benefit_list_view'),
            {'search': 'Rebate', 'benefit_type': 'percentage_discount', 'is_active': 'false'},
            HTTP_HX_REQUEST='true',
        )
        self.assertEqual(r_htmx_inactive.status_code, 200)
        self.assertContains(r_htmx_inactive, 'Rebate Especial')
        self.assertContains(r_htmx_inactive, "'7.50'")

        r_htmx_active = client.get(
            reverse('customers:commercial_benefit_list_view'),
            {'is_active': 'true'},
            HTTP_HX_REQUEST='true',
        )
        self.assertEqual(r_htmx_active.status_code, 200)
        self.assertNotContains(r_htmx_active, 'Rebate Especial')

        benefit_ct = self.ContentType.objects.get_for_model(CommercialBenefit)
        self.assertTrue(
            ActivityLog.objects.filter(
                view_name='customers:commercial_benefit_list_view',
                content_type=benefit_ct,
            ).exists()
        )

    def test_commercial_benefit_permissions_submodule_and_reference(self):
        existing_benefit = self.admin_service.create_commercial_benefit(
            benefit_type=CommercialBenefitTypeChoices.FIXED_DISCOUNT,
            name='Descuento Base',
            cost=Decimal('1000.00'),
        )
        client = Client()

        client.force_login(self.outsider_user)
        r_out = client.get(reverse('customers:commercial_benefit_list_view'))
        self.assertEqual(r_out.status_code, 302)
        r_out_agreements = client.get(reverse('customers:customer_agreement_list_view'))
        self.assertNotContains(r_out_agreements, 'Beneficios comerciales')
        r_out_update = client.post(
            reverse('customers:commercial_benefit_update_view', kwargs={'pk': existing_benefit.pk}),
            {'benefit_type': 'fixed_discount', 'name': 'Hack', 'cost': '500.00'},
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )
        self.assertEqual(r_out_update.status_code, 403)

        client.force_login(self.viewer_user)
        r_view = client.get(reverse('customers:commercial_benefit_list_view'))
        self.assertEqual(r_view.status_code, 200)
        self.assertNotContains(r_view, 'Nuevo beneficio')
        self.assertNotContains(r_view, 'openBenefitModal(')

        r_viewer_create = client.post(
            reverse('customers:commercial_benefit_create_view'),
            {'benefit_type': 'percentage_discount', 'name': 'Test 5%', 'cost': '5.00'},
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )
        self.assertEqual(r_viewer_create.status_code, 403)
        r_viewer_update = client.post(
            reverse('customers:commercial_benefit_update_view', kwargs={'pk': existing_benefit.pk}),
            {'benefit_type': 'fixed_discount', 'name': 'No Edit', 'cost': '500.00'},
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )
        self.assertEqual(r_viewer_update.status_code, 403)

        client.force_login(self.editor_user)
        r_edit_list = client.get(reverse('customers:commercial_benefit_list_view'))
        self.assertEqual(r_edit_list.status_code, 200)
        self.assertContains(r_edit_list, 'Nuevo beneficio')

        r_agreements = client.get(reverse('customers:customer_agreement_list_view'))
        self.assertContains(r_agreements, 'Beneficios comerciales')

        r_create_ok = client.post(
            reverse('customers:commercial_benefit_create_view'),
            {'benefit_type': 'percentage_discount', 'name': 'Descuento UI 5%', 'cost': '5.00'},
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )
        self.assertEqual(r_create_ok.status_code, 200)
        self.assertEqual(r_create_ok.json()['benefit']['display_value'], '5.00%')
        self.assertTrue(r_create_ok.json()['benefit']['is_active'])

        r_missing_update = client.post(
            reverse('customers:commercial_benefit_update_view', kwargs={'pk': 999999}),
            {'benefit_type': 'fixed_discount', 'name': 'Inexistente', 'cost': '100.00'},
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )
        self.assertEqual(r_missing_update.status_code, 404)

    def test_commercial_benefit_reference_and_submodule_edge_cases(self):
        blank_group = Group.objects.create(name='EdItOr_BlAnK')
        false_group = Group.objects.create(name='editor_deshabilitado')
        full_access_group = Group.objects.create(name='acceso_total_sin_edicion')

        Reference.objects.create(
            context='editar_beneficioscomerciales',
            key='editor_blank',
            value='',
            content_type=None,
        )
        Reference.objects.create(
            context='editar_beneficioscomerciales',
            key='editor_deshabilitado',
            value='false',
            content_type=self.ContentType.objects.get_for_model(Reference),
        )
        Reference.objects.create(
            context='acceso_total',
            key='group',
            value='acceso_total_sin_edicion',
            content_type=self.ContentType.objects.get_for_model(Reference),
        )

        blank_user = User.objects.create_user(username='blank_ref_user')
        blank_user.groups.add(blank_group)
        self.assertTrue(CustomerAgreementsService(user=blank_user).can_edit_commercial_benefits)

        false_user = User.objects.create_user(username='false_ref_user')
        false_user.groups.add(false_group)
        self.assertFalse(CustomerAgreementsService(user=false_user).can_edit_commercial_benefits)

        direct_user = User.objects.create_user(username='direct_sub_user')
        self.benefit_submodule.allowed_users.add(direct_user)
        direct_service = CustomerAgreementsService(user=direct_user)
        self.assertTrue(direct_service.can_view_commercial_benefits)
        self.assertFalse(direct_service.can_edit_commercial_benefits)

        staff_user = User.objects.create_user(username='staff_ben_user', is_staff=True)
        self.benefit_submodule.is_active = False
        self.benefit_submodule.save()
        self.assertFalse(CustomerAgreementsService(user=direct_user).can_view_commercial_benefits)
        self.assertFalse(CustomerAgreementsService(user=self.viewer_user).can_view_commercial_benefits)
        self.assertTrue(CustomerAgreementsService(user=staff_user).can_view_commercial_benefits)
        self.assertTrue(CustomerAgreementsService(user=staff_user).can_edit_commercial_benefits)

        self.benefit_submodule.is_active = True
        self.benefit_submodule.save()
        self.module.is_active = False
        self.module.save()
        self.assertFalse(CustomerAgreementsService(user=self.viewer_user).can_view_commercial_benefits)
        self.module.is_active = True
        self.module.save()

        agreement_creator = User.objects.create_user(username='agr_creator_no_ben_edit')
        agreement_creator.groups.add(full_access_group)
        client = Client()
        client.force_login(agreement_creator)
        r_create_page = client.get(reverse('customers:customer_agreement_create_view'))
        self.assertEqual(r_create_page.status_code, 200)
        self.assertNotContains(r_create_page, 'openCreateBenefitModal()')

        client.force_login(self.admin)
        r_admin_page = client.get(reverse('customers:customer_agreement_create_view'))
        self.assertEqual(r_admin_page.status_code, 200)
        self.assertContains(r_admin_page, 'openCreateBenefitModal()')
        self.assertContains(r_admin_page, '<input type="hidden" name="is_active" value="on">')

    def test_percentage_discount_margin_calculation_all_vs_specific_classes(self):
        pct_benefit = self.admin_service.create_commercial_benefit(
            benefit_type=CommercialBenefitTypeChoices.PERCENTAGE_DISCOUNT,
            name='Bonificacion 5%',
            cost=Decimal('5.00'),
        )

        is_valid_all, sim_all, _, _, res_all = self.admin_service.validate_agreement_margin(
            customer_id=self.customer.id,
            benefit_id=pct_benefit.id,
            participating_classes_data=[],
            eval_start='2026-01',
            eval_end='2026-02',
            agreement_start_date='2026-03',
            agreement_end_date='2026-06',
            target_frequency=PeriodicityChoices.MONTHLY,
            global_target_amount=Decimal('20000.00'),
            apply_discount_to_all_classes=True,
        )
        self.assertTrue(is_valid_all)
        self.assertEqual(res_all['historic_margin'], Decimal('30.00'))
        self.assertEqual(sim_all, Decimal('25.00'))
        self.assertEqual(res_all['avg_monthly_discountable_sales'], Decimal('20000.00'))
        self.assertEqual(res_all['estimated_monthly_discount'], Decimal('1000.00'))
        self.assertEqual(res_all['estimated_total_discount'], Decimal('4000.00'))
        self.assertEqual(res_all['cme'], Decimal('1000.00'))

        is_valid_spec, sim_spec, _, _, res_spec = self.admin_service.validate_agreement_margin(
            customer_id=self.customer.id,
            benefit_id=pct_benefit.id,
            participating_classes_data=[
                {'product_class_id': 'CLS_A', 'is_mandatory': True, 'required_target': Decimal('10000.00')},
            ],
            eval_start='2026-01',
            eval_end='2026-02',
            agreement_start_date='2026-03',
            agreement_end_date='2026-06',
            target_frequency=PeriodicityChoices.MONTHLY,
            global_target_amount=Decimal('10000.00'),
            apply_discount_to_all_classes=False,
            discount_class_ids=['CLS_B'],
        )
        self.assertTrue(is_valid_spec)
        self.assertEqual(res_spec['discountable_net'], Decimal('20000.00'))
        self.assertEqual(res_spec['avg_monthly_discountable_sales'], Decimal('10000.00'))
        self.assertEqual(res_spec['estimated_monthly_discount'], Decimal('500.00'))
        self.assertEqual(res_spec['estimated_total_discount'], Decimal('2000.00'))
        self.assertEqual(sim_spec, Decimal('25.00'))
        self.assertTrue(res_spec['has_extra_discount_classes'])

    def test_percentage_discount_margin_weird_frequencies_and_durations(self):
        pct_benefit = self.admin_service.create_commercial_benefit(
            benefit_type=CommercialBenefitTypeChoices.PERCENTAGE_DISCOUNT,
            name='Rebate 5% Duraciones',
            cost=Decimal('5.00'),
        )

        _, _, _, _, res_end = self.admin_service.validate_agreement_margin(
            customer_id=self.customer.id,
            benefit_id=pct_benefit.id,
            participating_classes_data=[],
            eval_start='2026-01',
            eval_end='2026-02',
            agreement_start_date='2026-03',
            agreement_end_date='2026-08',
            target_frequency=PeriodicityChoices.AT_END,
            global_target_amount=Decimal('120000.00'),
            apply_discount_to_all_classes=False,
            discount_class_ids=['CLS_B'],
        )
        self.assertEqual(res_end['estimated_monthly_discount'], Decimal('500.00'))
        self.assertEqual(res_end['estimated_total_discount'], Decimal('3000.00'))
        self.assertEqual(res_end['cme'], Decimal('3000.00'))

        _, _, _, _, res_bim = self.admin_service.validate_agreement_margin(
            customer_id=self.customer.id,
            benefit_id=pct_benefit.id,
            participating_classes_data=[],
            eval_start='2026-01',
            eval_end='2026-02',
            agreement_start_date='2026-03',
            agreement_end_date='2026-07',
            target_frequency=PeriodicityChoices.BIMONTHLY,
            global_target_amount=Decimal('40000.00'),
            apply_discount_to_all_classes=False,
            discount_class_ids=['CLS_B'],
        )
        self.assertEqual(res_bim['simulated_total_periods'], 3)
        self.assertEqual(res_bim['estimated_total_discount'], Decimal('2500.00'))
        self.assertEqual(res_bim['cme'].quantize(Decimal('0.01')), Decimal('833.33'))

        _, _, _, _, res_biw = self.admin_service.validate_agreement_margin(
            customer_id=self.customer.id,
            benefit_id=pct_benefit.id,
            participating_classes_data=[],
            eval_start='2026-01',
            eval_end='2026-02',
            agreement_start_date='2026-03',
            agreement_end_date='2026-04',
            target_frequency=PeriodicityChoices.FORTNIGHTLY,
            global_target_amount=Decimal('10000.00'),
            apply_discount_to_all_classes=False,
            discount_class_ids=['CLS_B'],
        )
        self.assertEqual(res_biw['simulated_total_periods'], 5)
        self.assertEqual(res_biw['estimated_total_discount'], Decimal('1000.00'))
        self.assertEqual(res_biw['cme'], Decimal('200.00'))

    def test_percentage_discount_margin_zero_negative_and_extra_class_failures(self):
        pct_benefit = self.admin_service.create_commercial_benefit(
            benefit_type=CommercialBenefitTypeChoices.PERCENTAGE_DISCOUNT,
            name='Rebate 10% Bordes',
            cost=Decimal('10.00'),
        )

        is_valid_zero, sim_zero, _, _, res_zero = self.admin_service.validate_agreement_margin(
            customer_id=self.customer.id,
            benefit_id=pct_benefit.id,
            participating_classes_data=[],
            eval_start='2025-01',
            eval_end='2025-02',
            agreement_start_date='2026-03',
            agreement_end_date='2026-04',
            target_frequency=PeriodicityChoices.MONTHLY,
            global_target_amount=Decimal('10000.00'),
            apply_discount_to_all_classes=True,
        )
        self.assertTrue(is_valid_zero)
        self.assertEqual(sim_zero, Decimal('0.00'))
        self.assertEqual(res_zero['cme'], Decimal('0.00'))

        self.SaleTransaction.objects.create(
            doc_id='INV-POS-A',
            sale_date=date(2025, 6, 10),
            net_amount=Decimal('10000.00'),
            profit=Decimal('3000.00'),
            customer=self.customer,
            route=self.route,
            product_class=self.class_a,
        )
        self.SaleTransaction.objects.create(
            doc_id='NC-NEG-B',
            sale_date=date(2025, 6, 15),
            net_amount=Decimal('-2000.00'),
            profit=Decimal('-600.00'),
            customer=self.customer,
            route=self.route,
            product_class=self.class_b,
        )

        _, sim_neg_disc, _, _, res_neg_disc = self.admin_service.validate_agreement_margin(
            customer_id=self.customer.id,
            benefit_id=pct_benefit.id,
            participating_classes_data=[
                {'product_class_id': 'CLS_A', 'is_mandatory': True, 'required_target': Decimal('8000.00')},
            ],
            eval_start='2025-06',
            eval_end='2025-06',
            agreement_start_date='2026-03',
            agreement_end_date='2026-04',
            target_frequency=PeriodicityChoices.MONTHLY,
            global_target_amount=Decimal('8000.00'),
            apply_discount_to_all_classes=False,
            discount_class_ids=['CLS_B'],
        )
        self.assertEqual(res_neg_disc['past_cost'], Decimal('0.00'))
        self.assertEqual(res_neg_disc['cme'], Decimal('0.00'))
        self.assertEqual(sim_neg_disc, Decimal('30.00'))

        class_c = ProductClass.objects.create(id='CLS_C', name='Clase Accesorios', product_category=self.cat)
        is_valid_extra, _, _, _, res_extra = self.admin_service.validate_agreement_margin(
            customer_id=self.customer.id,
            benefit_id=pct_benefit.id,
            participating_classes_data=[
                {'product_class_id': class_c.id, 'is_mandatory': True, 'required_target': Decimal('5000.00')},
            ],
            eval_start='2026-01',
            eval_end='2026-02',
            agreement_start_date='2026-03',
            agreement_end_date='2026-04',
            target_frequency=PeriodicityChoices.MONTHLY,
            global_target_amount=Decimal('5000.00'),
            apply_discount_to_all_classes=False,
            discount_class_ids=['CLS_B'],
        )
        self.assertFalse(is_valid_extra)
        self.assertEqual(res_extra['total_net'], Decimal('0.00'))

        with self.assertRaises(ServiceError):
            self.admin_service.validate_agreement_margin(
                customer_id=self.customer.id,
                benefit_id=pct_benefit.id,
                participating_classes_data=[],
                eval_start='2026-05',
                eval_end='2026-02',
                agreement_start_date='2026-03',
                agreement_end_date='2026-04',
                target_frequency=PeriodicityChoices.MONTHLY,
            )

        with self.assertRaises(ServiceError):
            self.admin_service.validate_agreement_margin(
                customer_id=self.customer.id,
                benefit_id=pct_benefit.id,
                participating_classes_data=[],
                eval_start='2026-01',
                eval_end='2026-02',
                agreement_start_date='2026-06',
                agreement_end_date='2026-04',
                target_frequency=PeriodicityChoices.MONTHLY,
            )

    def test_percentage_discount_complementary_pool_and_margin_view_guards(self):
        class_c = ProductClass.objects.create(id='CLS_C2', name='Clase Premium', product_category=self.cat)
        CustomerClassMargin.objects.create(customer=self.customer, product_class=class_c, min_margin_percentage=Decimal('28.00'))
        self.SaleTransaction.objects.create(
            doc_id='INV-C1',
            sale_date=date(2026, 1, 18),
            net_amount=Decimal('10000.00'),
            profit=Decimal('3500.00'),
            customer=self.customer,
            route=self.route,
            product_class=class_c,
        )

        pct5 = self.admin_service.create_commercial_benefit(
            benefit_type=CommercialBenefitTypeChoices.PERCENTAGE_DISCOUNT,
            name='Pool 5%',
            cost=Decimal('5.00'),
        )
        pct10 = self.admin_service.create_commercial_benefit(
            benefit_type=CommercialBenefitTypeChoices.PERCENTAGE_DISCOUNT,
            name='Pool 10%',
            cost=Decimal('10.00'),
        )

        comp_data = [
            {'product_class_id': 'CLS_B', 'is_mandatory': False, 'required_target': Decimal('0.00')},
            {'product_class_id': class_c.id, 'is_mandatory': False, 'required_target': Decimal('0.00')},
        ]
        valid5, _, _, _, res5 = self.admin_service.validate_agreement_margin(
            customer_id=self.customer.id,
            benefit_id=pct5.id,
            participating_classes_data=comp_data,
            eval_start='2026-01',
            eval_end='2026-02',
            agreement_start_date='2026-03',
            agreement_end_date='2026-04',
            target_frequency=PeriodicityChoices.MONTHLY,
            apply_discount_to_all_classes=False,
            discount_class_ids=['CLS_B'],
        )
        self.assertTrue(valid5)
        self.assertTrue(res5['complementary_pool']['is_valid'])
        self.assertEqual(res5['complementary_pool']['period_margin'].quantize(Decimal('0.01')), Decimal('28.33'))

        valid10, _, _, _, res10 = self.admin_service.validate_agreement_margin(
            customer_id=self.customer.id,
            benefit_id=pct10.id,
            participating_classes_data=comp_data,
            eval_start='2026-01',
            eval_end='2026-02',
            agreement_start_date='2026-03',
            agreement_end_date='2026-04',
            target_frequency=PeriodicityChoices.MONTHLY,
            apply_discount_to_all_classes=False,
            discount_class_ids=['CLS_B'],
        )
        self.assertFalse(valid10)
        self.assertFalse(res10['complementary_pool']['is_valid'])
        self.assertEqual(res10['complementary_pool']['period_margin'].quantize(Decimal('0.01')), Decimal('25.00'))

        client = Client()
        client.force_login(self.admin)
        r_missing_cls = client.post(
            reverse('customers:customer_agreement_validate_margin_view'),
            {
                'customer': self.customer.id,
                'benefit': pct5.id,
                'eval_start': '2026-01',
                'eval_end': '2026-02',
                'start_date': '2026-03',
                'end_date': '2026-04',
                'target_frequency': PeriodicityChoices.MONTHLY,
                'apply_discount_to_all_classes': 'False',
            },
        )
        self.assertEqual(r_missing_cls.status_code, 200)
        self.assertContains(r_missing_cls, 'Al menos una clase de producto para aplicar el descuento específico')

        r_bad_benefit = client.post(
            reverse('customers:customer_agreement_validate_margin_view'),
            {
                'customer': self.customer.id,
                'benefit': 'abc',
                'eval_start': '2026-01',
                'eval_end': '2026-02',
                'start_date': '2026-03',
                'end_date': '2026-04',
                'target_frequency': PeriodicityChoices.MONTHLY,
            },
        )
        self.assertEqual(r_bad_benefit.status_code, 200)
        self.assertContains(r_bad_benefit, 'Atención en simulación financiera')

    def test_agreement_discount_creation_preview_immutability_and_evaluation(self):
        from apps.customers.models import DiscountApplicationModeChoices

        pct_benefit = self.admin_service.create_commercial_benefit(
            benefit_type=CommercialBenefitTypeChoices.PERCENTAGE_DISCOUNT,
            name='Descuento 5% Farmacia',
            cost=Decimal('5.00'),
        )
        phys_benefit = self.admin_service.create_commercial_benefit(
            benefit_type=CommercialBenefitTypeChoices.PHYSICAL_ITEM,
            name='Vitrina Comercial',
            cost=Decimal('8000.00'),
        )
        inactive_benefit = self.admin_service.create_commercial_benefit(
            benefit_type=CommercialBenefitTypeChoices.PERCENTAGE_DISCOUNT,
            name='Descuento Inactivo',
            cost=Decimal('3.00'),
            is_active=False,
        )

        with self.assertRaises(ServiceError):
            self.admin_service.create_customer_agreement(
                customer_id=self.customer.id,
                benefit_id=pct_benefit.id,
                agreement_type=AgreementTypeChoices.SHORT_TERM,
                discount_application_mode=DiscountApplicationModeChoices.AT_END,
                apply_discount_to_all_classes=False,
                discount_class_ids=[],
                start_date=date(2026, 1, 1),
                end_date=date(2026, 2, 28),
                global_target_amount=Decimal('15000.00'),
                target_frequency=PeriodicityChoices.MONTHLY,
                margin_warning_accepted=True,
            )

        with self.assertRaises(ServiceError):
            self.admin_service.create_customer_agreement(
                customer_id=self.customer.id,
                benefit_id=pct_benefit.id,
                discount_application_mode=DiscountApplicationModeChoices.PERIODIC,
                apply_discount_to_all_classes=False,
                discount_class_ids=['CLS_NO_EXISTE'],
                start_date=date(2026, 1, 1),
                end_date=date(2026, 2, 28),
                global_target_amount=Decimal('15000.00'),
                target_frequency=PeriodicityChoices.MONTHLY,
                margin_warning_accepted=True,
            )

        with self.assertRaises(ServiceError):
            self.admin_service.create_customer_agreement(
                customer_id=self.customer.id,
                benefit_id=inactive_benefit.id,
                start_date=date(2026, 1, 1),
                end_date=date(2026, 2, 28),
                global_target_amount=Decimal('15000.00'),
                target_frequency=PeriodicityChoices.MONTHLY,
            )

        with self.assertRaises(ServiceError):
            self.admin_service.create_customer_agreement(
                customer_id=self.customer.id,
                benefit_id=pct_benefit.id,
                start_date=date(2026, 5, 1),
                end_date=date(2026, 2, 28),
                global_target_amount=Decimal('15000.00'),
                target_frequency=PeriodicityChoices.MONTHLY,
            )

        phys_agr = self.admin_service.create_customer_agreement(
            customer_id=self.customer.id,
            benefit_id=phys_benefit.id,
            discount_application_mode=DiscountApplicationModeChoices.AT_END,
            apply_discount_to_all_classes=False,
            discount_class_ids=['CLS_B'],
            start_date=date(2026, 1, 1),
            end_date=date(2026, 2, 28),
            global_target_amount=Decimal('15000.00'),
            target_frequency=PeriodicityChoices.MONTHLY,
        )
        self.assertEqual(phys_agr.discount_application_mode, '')
        self.assertTrue(phys_agr.apply_discount_to_all_classes)
        self.assertEqual(phys_agr.discount_classes.count(), 0)

        agreement = self.admin_service.create_customer_agreement(
            customer_id=self.customer.id,
            benefit_id=pct_benefit.id,
            agreement_type=AgreementTypeChoices.SHORT_TERM,
            discount_application_mode=DiscountApplicationModeChoices.AT_END,
            apply_discount_to_all_classes=False,
            discount_class_ids=['CLS_B', 'CLS_B'],
            start_date=date(2026, 1, 1),
            end_date=date(2026, 2, 28),
            global_target_amount=Decimal('15000.00'),
            target_frequency=PeriodicityChoices.MONTHLY,
            participating_classes_data=[
                {'product_class_id': 'CLS_A', 'is_mandatory': True, 'required_target': Decimal('8000.00')},
            ],
            margin_warning_accepted=True,
        )

        self.assertEqual(agreement.discount_application_mode, DiscountApplicationModeChoices.AT_END)
        self.assertFalse(agreement.apply_discount_to_all_classes)
        self.assertEqual(list(agreement.discount_classes.values_list('id', flat=True)), ['CLS_B'])

        agreement.apply_discount_to_all_classes = True
        with self.assertRaises(ValidationError):
            agreement.save()

        agreement.refresh_from_db()
        agreement.discount_application_mode = DiscountApplicationModeChoices.PERIODIC
        with self.assertRaises(ValidationError):
            agreement.save()

        agreement.refresh_from_db()
        self.admin_service.toggle_commercial_benefit_status(pk=pct_benefit.pk)
        self.admin_service.evaluate_pending_periods(pk=agreement.pk)
        p1 = agreement.evaluation_periods.order_by('period_number').first()
        self.assertEqual(p1.achieved_global_sales, Decimal('20000.00'))
        self.assertEqual(p1.amortized_benefit_cost, Decimal('500.00'))
        self.assertEqual(p1.period_profit, Decimal('5500.00'))

        client = Client()
        client.force_login(self.admin)
        preview_resp = client.get(
            reverse('customers:customer_agreement_preview_view'),
            {'agreement_id': agreement.pk},
        )
        self.assertEqual(preview_resp.status_code, 200)
        self.assertContains(preview_resp, '5.00%')
        self.assertContains(preview_resp, 'al finalizar la vigencia del convenio')
        self.assertContains(preview_resp, 'Clase Farmacia')

        detail_resp = client.get(reverse('customers:customer_agreement_detail_view', kwargs={'pk': agreement.pk}))
        self.assertEqual(detail_resp.status_code, 200)
        self.assertContains(detail_resp, '5.00%')
        self.assertContains(detail_resp, 'Al finalizar el convenio')
        self.assertContains(detail_resp, 'Clase Farmacia')

    def test_evaluate_pending_periods_at_end_penalty_negative_sales_and_fixed(self):
        from apps.customers.models import DiscountApplicationModeChoices

        pct_benefit = self.admin_service.create_commercial_benefit(
            benefit_type=CommercialBenefitTypeChoices.PERCENTAGE_DISCOUNT,
            name='Rebate Eval 5%',
            cost=Decimal('5.00'),
        )
        agr_at_end = self.admin_service.create_customer_agreement(
            customer_id=self.customer.id,
            benefit_id=pct_benefit.id,
            evaluation_mode=EvaluationModeChoices.AT_END,
            discount_application_mode=DiscountApplicationModeChoices.AT_END,
            apply_discount_to_all_classes=False,
            discount_class_ids=['CLS_B'],
            start_date=date(2026, 1, 1),
            end_date=date(2026, 2, 28),
            global_target_amount=Decimal('15000.00'),
            target_frequency=PeriodicityChoices.MONTHLY,
            margin_warning_accepted=True,
        )
        self.admin_service.evaluate_pending_periods(pk=agr_at_end.pk)
        periods = list(agr_at_end.evaluation_periods.order_by('period_number'))
        self.assertEqual(len(periods), 3)
        self.assertEqual(periods[0].amortized_benefit_cost, Decimal('500.00'))
        self.assertEqual(periods[1].amortized_benefit_cost, Decimal('500.00'))
        self.assertEqual(periods[2].amortized_benefit_cost, Decimal('1000.00'))
        self.assertEqual(periods[2].period_profit, Decimal('11000.00'))

        agr_fail = self.admin_service.create_customer_agreement(
            customer_id=self.customer.id,
            benefit_id=pct_benefit.id,
            evaluation_mode=EvaluationModeChoices.PERIODIC,
            discount_application_mode=DiscountApplicationModeChoices.PERIODIC,
            apply_discount_to_all_classes=False,
            discount_class_ids=['CLS_B'],
            start_date=date(2026, 1, 1),
            end_date=date(2026, 1, 31),
            global_target_amount=Decimal('999999.00'),
            penalty_amount=Decimal('2500.00'),
            target_frequency=PeriodicityChoices.MONTHLY,
            margin_warning_accepted=True,
        )
        self.admin_service.evaluate_pending_periods(pk=agr_fail.pk)
        p_fail = agr_fail.evaluation_periods.first()
        self.assertTrue(p_fail.penalty_applied)
        self.assertEqual(p_fail.amortized_benefit_cost, Decimal('500.00'))
        self.assertEqual(p_fail.period_profit, Decimal('6000.00'))

        self.SaleTransaction.objects.create(
            doc_id='INV-NOV-A',
            sale_date=date(2025, 11, 10),
            net_amount=Decimal('10000.00'),
            profit=Decimal('3000.00'),
            customer=self.customer,
            route=self.route,
            product_class=self.class_a,
        )
        self.SaleTransaction.objects.create(
            doc_id='NC-NOV-B',
            sale_date=date(2025, 11, 15),
            net_amount=Decimal('-4000.00'),
            profit=Decimal('-1000.00'),
            customer=self.customer,
            route=self.route,
            product_class=self.class_b,
        )
        agr_neg = self.admin_service.create_customer_agreement(
            customer_id=self.customer.id,
            benefit_id=pct_benefit.id,
            evaluation_mode=EvaluationModeChoices.PERIODIC,
            discount_application_mode=DiscountApplicationModeChoices.PERIODIC,
            apply_discount_to_all_classes=False,
            discount_class_ids=['CLS_B'],
            start_date=date(2025, 11, 1),
            end_date=date(2025, 11, 30),
            global_target_amount=Decimal('5000.00'),
            target_frequency=PeriodicityChoices.MONTHLY,
            margin_warning_accepted=True,
        )
        self.admin_service.evaluate_pending_periods(pk=agr_neg.pk)
        p_neg = agr_neg.evaluation_periods.first()
        self.assertEqual(p_neg.amortized_benefit_cost, Decimal('0.00'))
        self.assertEqual(p_neg.period_profit, Decimal('2000.00'))

        fixed_benefit = self.admin_service.create_commercial_benefit(
            benefit_type=CommercialBenefitTypeChoices.FIXED_DISCOUNT,
            name='Fijo Eval $2,000',
            cost=Decimal('2000.00'),
        )
        agr_fixed = self.admin_service.create_customer_agreement(
            customer_id=self.customer.id,
            benefit_id=fixed_benefit.id,
            discount_application_mode=DiscountApplicationModeChoices.PERIODIC,
            apply_discount_to_all_classes=False,
            discount_class_ids=['CLS_B'],
            start_date=date(2026, 1, 1),
            end_date=date(2026, 2, 28),
            global_target_amount=Decimal('15000.00'),
            target_frequency=PeriodicityChoices.MONTHLY,
            margin_warning_accepted=True,
        )
        self.admin_service.evaluate_pending_periods(pk=agr_fixed.pk)
        p_fix = agr_fixed.evaluation_periods.order_by('period_number').first()
        self.assertEqual(p_fix.amortized_benefit_cost, Decimal('1000.00'))
        self.assertEqual(p_fix.period_profit, Decimal('5000.00'))

    def test_fixed_discount_specific_classes_and_http_create(self):
        from apps.customers.models import DiscountApplicationModeChoices

        fixed_benefit = self.admin_service.create_commercial_benefit(
            benefit_type=CommercialBenefitTypeChoices.FIXED_DISCOUNT,
            name='Descuento Fijo $2,000',
            cost=Decimal('2000.00'),
        )
        pct_benefit = self.admin_service.create_commercial_benefit(
            benefit_type=CommercialBenefitTypeChoices.PERCENTAGE_DISCOUNT,
            name='Descuento Listado 5%',
            cost=Decimal('5.00'),
        )
        phys_benefit = self.admin_service.create_commercial_benefit(
            benefit_type=CommercialBenefitTypeChoices.PHYSICAL_ITEM,
            name='Equipo Oculto',
            cost=Decimal('9876.54'),
        )

        is_valid, sim_margin, _, _, res_dict = self.admin_service.validate_agreement_margin(
            customer_id=self.customer.id,
            benefit_id=fixed_benefit.id,
            participating_classes_data=[
                {'product_class_id': 'CLS_A', 'is_mandatory': True, 'required_target': Decimal('10000.00')},
            ],
            eval_start='2026-01',
            eval_end='2026-02',
            agreement_start_date='2026-01',
            agreement_end_date='2026-02',
            target_frequency=PeriodicityChoices.MONTHLY,
            global_target_amount=Decimal('10000.00'),
            apply_discount_to_all_classes=False,
            discount_class_ids=['CLS_B'],
            discount_application_mode=DiscountApplicationModeChoices.PERIODIC,
        )
        self.assertFalse(is_valid)
        self.assertEqual(res_dict['cme'], Decimal('1000.00'))
        self.assertEqual(sim_margin, Decimal('20.00'))

        client = Client()
        client.force_login(self.admin)
        post_resp = client.post(
            reverse('customers:customer_agreement_create_view'),
            {
                'customer': self.customer.id,
                'benefit': fixed_benefit.id,
                'agreement_type': AgreementTypeChoices.SHORT_TERM,
                'evaluation_mode': EvaluationModeChoices.PERIODIC,
                'discount_application_mode': DiscountApplicationModeChoices.PERIODIC,
                'apply_discount_to_all_classes': 'False',
                'discount_classes': ['CLS_B'],
                'start_date': '2026-03',
                'end_date': '2026-04',
                'global_target_amount': '20000.00',
                'target_frequency': PeriodicityChoices.MONTHLY,
                'participating_classes': ['CLS_A'],
                'mandatory_target_CLS_A': '12000.00',
                'margin_warning_accepted': 'on',
            },
        )
        self.assertEqual(post_resp.status_code, 302)
        created = CustomerAgreement.objects.order_by('-id').first()
        self.assertEqual(created.discount_application_mode, DiscountApplicationModeChoices.PERIODIC)
        self.assertFalse(created.apply_discount_to_all_classes)
        self.assertEqual(list(created.discount_classes.values_list('id', flat=True)), ['CLS_B'])

        self.admin_service.create_customer_agreement(
            customer_id=self.customer.id,
            benefit_id=pct_benefit.id,
            discount_application_mode=DiscountApplicationModeChoices.PERIODIC,
            apply_discount_to_all_classes=True,
            start_date=date(2026, 3, 1),
            end_date=date(2026, 4, 30),
            global_target_amount=Decimal('20000.00'),
            target_frequency=PeriodicityChoices.MONTHLY,
        )
        self.admin_service.create_customer_agreement(
            customer_id=self.customer.id,
            benefit_id=phys_benefit.id,
            start_date=date(2026, 3, 1),
            end_date=date(2026, 4, 30),
            global_target_amount=Decimal('20000.00'),
            target_frequency=PeriodicityChoices.MONTHLY,
        )

        list_resp = client.get(
            reverse('customers:customer_agreement_list_view'),
            HTTP_HX_REQUEST='true',
        )
        self.assertEqual(list_resp.status_code, 200)
        self.assertContains(list_resp, '($2,000.00)')
        self.assertContains(list_resp, '(5.00%)')
        self.assertNotContains(list_resp, '$9,876.54')

        cust_detail_resp = client.get(reverse('customers:customer_detail_view', kwargs={'pk': self.customer.pk}))
        self.assertEqual(cust_detail_resp.status_code, 200)
        self.assertContains(cust_detail_resp, '(5.00%)')
        self.assertNotContains(cust_detail_resp, '(5.00% MXN)')
        self.assertContains(cust_detail_resp, '($2,000.00 MXN)')

        preview_resp = client.get(
            reverse('customers:customer_agreement_preview_view'),
            {'agreement_id': created.pk},
        )
        self.assertEqual(preview_resp.status_code, 200)
        self.assertContains(preview_resp, '$2,000.00 MXN')
        self.assertContains(preview_resp, 'por cada periodo de evaluación')
        self.assertContains(preview_resp, 'Clase Farmacia')

    def test_seller_visibility_and_preview_security_edge_cases(self):
        from apps.customers.models import DiscountApplicationModeChoices
        from apps.sales.models import UserRouteAccess

        vendedor_group, _ = Group.objects.get_or_create(name='vendedor')
        seller = User.objects.create_user(username='seller_disc_mask')
        seller.groups.add(vendedor_group)
        UserRouteAccess.objects.create(user=seller, route=self.route, can_view=True)

        other_route = Route.objects.create(
            id='R_OTHER_D',
            name='Ruta Ajena',
            route_type=self.route_type,
            sale_channel=self.sale_channel,
        )
        other_customer = Customer.objects.create(
            id='CUST_OTHER_D',
            name='Cliente Secreto',
            customer_type=self.cust_type,
            registration_date=date(2026, 1, 1),
        )
        CustomerAssignment.objects.create(customer=other_customer, route=other_route, start_date=date(2026, 1, 1))

        pct_benefit = self.admin_service.create_commercial_benefit(
            benefit_type=CommercialBenefitTypeChoices.PERCENTAGE_DISCOUNT,
            name='Rebate Vendedor 6%',
            cost=Decimal('6.00'),
        )
        phys_benefit = self.admin_service.create_commercial_benefit(
            benefit_type=CommercialBenefitTypeChoices.PHYSICAL_ITEM,
            name='Congelador Secreto',
            cost=Decimal('12345.67'),
        )

        agr_pct = self.admin_service.create_customer_agreement(
            customer_id=self.customer.id,
            benefit_id=pct_benefit.id,
            discount_application_mode=DiscountApplicationModeChoices.AT_END,
            apply_discount_to_all_classes=False,
            discount_class_ids=['CLS_B'],
            start_date=date(2026, 1, 1),
            end_date=date(2026, 2, 28),
            global_target_amount=Decimal('20000.00'),
            target_frequency=PeriodicityChoices.MONTHLY,
        )
        agr_phys = self.admin_service.create_customer_agreement(
            customer_id=self.customer.id,
            benefit_id=phys_benefit.id,
            start_date=date(2026, 1, 1),
            end_date=date(2026, 2, 28),
            global_target_amount=Decimal('20000.00'),
            target_frequency=PeriodicityChoices.MONTHLY,
        )
        agr_other = self.admin_service.create_customer_agreement(
            customer_id=other_customer.id,
            benefit_id=pct_benefit.id,
            discount_application_mode=DiscountApplicationModeChoices.PERIODIC,
            apply_discount_to_all_classes=True,
            start_date=date(2026, 1, 1),
            end_date=date(2026, 2, 28),
            global_target_amount=Decimal('20000.00'),
            target_frequency=PeriodicityChoices.MONTHLY,
        )

        client = Client()
        client.force_login(seller)

        r_pct_detail = client.get(reverse('customers:customer_agreement_detail_view', kwargs={'pk': agr_pct.pk}))
        self.assertEqual(r_pct_detail.status_code, 200)
        self.assertContains(r_pct_detail, '6.00%')
        self.assertContains(r_pct_detail, 'Al finalizar el convenio')
        self.assertContains(r_pct_detail, 'Clase Farmacia')
        self.assertContains(r_pct_detail, 'Rentabilidad')
        self.assertNotContains(r_pct_detail, 'Amort. beneficio')

        r_phys_detail = client.get(reverse('customers:customer_agreement_detail_view', kwargs={'pk': agr_phys.pk}))
        self.assertEqual(r_phys_detail.status_code, 200)
        self.assertNotContains(r_phys_detail, '12,345.67')

        r_unauth_prev = client.get(
            reverse('customers:customer_agreement_preview_view'),
            {'agreement_id': agr_other.pk},
        )
        self.assertEqual(r_unauth_prev.status_code, 200)
        self.assertContains(r_unauth_prev, 'No tienes permiso para acceder al convenio')
        self.assertNotContains(r_unauth_prev, 'CLIENTE SECRETO')

        r_bad_id_prev = client.get(
            reverse('customers:customer_agreement_preview_view'),
            {'agreement_id': 'no-numerico'},
        )
        self.assertEqual(r_bad_id_prev.status_code, 200)
        self.assertContains(r_bad_id_prev, 'Convenio #no-numerico no encontrado.')

        client.force_login(self.admin)
        r_phys_prev = client.get(
            reverse('customers:customer_agreement_preview_view'),
            {'agreement_id': agr_phys.pk},
        )
        self.assertEqual(r_phys_prev.status_code, 200)
        self.assertContains(r_phys_prev, 'restitución o embargo')
        self.assertNotContains(r_phys_prev, 'cargo compensatorio')

        r_all_prev = client.get(
            reverse('customers:customer_agreement_preview_view'),
            {'agreement_id': agr_other.pk},
        )
        self.assertEqual(r_all_prev.status_code, 200)
        self.assertContains(r_all_prev, 'todas las clases de producto')
        self.assertContains(r_all_prev, 'cargo compensatorio')

    def test_http_form_edge_cases_inactive_benefit_missing_classes_and_filter(self):
        from apps.customers.forms import CommercialBenefitForm
        from apps.customers.models import DiscountApplicationModeChoices

        self.assertFalse(CommercialBenefitForm({
            'benefit_type': CommercialBenefitTypeChoices.PERCENTAGE_DISCOUNT,
            'name': 'Cero Pct',
            'cost': '0.00',
            'is_active': True,
        }).is_valid())
        self.assertFalse(CommercialBenefitForm({
            'benefit_type': CommercialBenefitTypeChoices.PERCENTAGE_DISCOUNT,
            'name': 'Exceso Pct',
            'cost': '100.01',
            'is_active': True,
        }).is_valid())
        self.assertFalse(CommercialBenefitForm({
            'benefit_type': CommercialBenefitTypeChoices.FIXED_DISCOUNT,
            'name': '   ',
            'cost': '500.00',
            'is_active': True,
        }).is_valid())
        self.assertTrue(CommercialBenefitForm({
            'benefit_type': CommercialBenefitTypeChoices.PERCENTAGE_DISCOUNT,
            'name': 'Valido 50.25%',
            'cost': '50.25',
            'is_active': False,
        }).is_valid())

        client = Client()
        client.force_login(self.admin)

        r_html_inactive = client.post(
            reverse('customers:commercial_benefit_create_view'),
            {
                'benefit_type': CommercialBenefitTypeChoices.PERCENTAGE_DISCOUNT,
                'name': 'Borrador Inactivo 4%',
                'cost': '4.00',
            },
        )
        self.assertEqual(r_html_inactive.status_code, 302)
        created_inactive = CommercialBenefit.objects.get(name='Borrador Inactivo 4%')
        self.assertFalse(created_inactive.is_active)

        pct_active = self.admin_service.create_commercial_benefit(
            benefit_type=CommercialBenefitTypeChoices.PERCENTAGE_DISCOUNT,
            name='Filtro Rebate 5%',
            cost=Decimal('5.00'),
        )

        r_missing_disc_cls = client.post(
            reverse('customers:customer_agreement_create_view'),
            {
                'customer': self.customer.id,
                'benefit': pct_active.id,
                'agreement_type': AgreementTypeChoices.SHORT_TERM,
                'evaluation_mode': EvaluationModeChoices.PERIODIC,
                'discount_application_mode': DiscountApplicationModeChoices.PERIODIC,
                'apply_discount_to_all_classes': 'False',
                'start_date': '2026-03',
                'end_date': '2026-04',
                'global_target_amount': '20000.00',
                'target_frequency': PeriodicityChoices.MONTHLY,
            },
        )
        self.assertEqual(r_missing_disc_cls.status_code, 200)
        self.assertContains(r_missing_disc_cls, 'Debes seleccionar al menos una clase de producto para aplicar el descuento específico.')

        agr = self.admin_service.create_customer_agreement(
            customer_id=self.customer.id,
            benefit_id=pct_active.id,
            discount_application_mode=DiscountApplicationModeChoices.PERIODIC,
            apply_discount_to_all_classes=True,
            start_date=date(2026, 3, 1),
            end_date=date(2026, 4, 30),
            global_target_amount=Decimal('20000.00'),
            target_frequency=PeriodicityChoices.MONTHLY,
        )
        r_filtered = client.get(
            reverse('customers:customer_agreement_list_view'),
            {'benefit': [pct_active.pk]},
        )
        self.assertEqual(r_filtered.status_code, 200)
        self.assertContains(r_filtered, agr.doc_id)
        self.assertContains(r_filtered, '5.00%')

    def test_percentage_discount_volatility_alert_and_growth_at_end_flow(self):
        from apps.customers.models import DiscountApplicationModeChoices

        vol_class = ProductClass.objects.create(id='CLS_VOL', name='Clase Volatil', product_category=self.cat)
        CustomerClassMargin.objects.create(customer=self.customer, product_class=vol_class, min_margin_percentage=Decimal('25.00'))
        self.SaleTransaction.objects.create(
            doc_id='INV-VOL-1',
            sale_date=date(2025, 8, 10),
            net_amount=Decimal('1000.00'),
            profit=Decimal('400.00'),
            customer=self.customer,
            route=self.route,
            product_class=vol_class,
        )
        self.SaleTransaction.objects.create(
            doc_id='INV-VOL-2',
            sale_date=date(2025, 9, 10),
            net_amount=Decimal('10000.00'),
            profit=Decimal('2600.00'),
            customer=self.customer,
            route=self.route,
            product_class=vol_class,
        )

        pct5 = self.admin_service.create_commercial_benefit(
            benefit_type=CommercialBenefitTypeChoices.PERCENTAGE_DISCOUNT,
            name='Volatilidad 5%',
            cost=Decimal('5.00'),
        )
        is_valid, sim_margin, min_margin, vol_alert, res = self.admin_service.validate_agreement_margin(
            customer_id=self.customer.id,
            benefit_id=pct5.id,
            participating_classes_data=[
                {'product_class_id': vol_class.id, 'is_mandatory': True, 'required_target': Decimal('5000.00')},
            ],
            eval_start='2025-08',
            eval_end='2025-09',
            agreement_start_date='2026-03',
            agreement_end_date='2026-05',
            target_frequency=PeriodicityChoices.MONTHLY,
            global_target_amount=Decimal('5000.00'),
            apply_discount_to_all_classes=False,
            discount_class_ids=[vol_class.id],
        )
        self.assertFalse(is_valid)
        self.assertTrue(vol_alert)
        self.assertLess(sim_margin, min_margin)
        self.assertGreaterEqual(res['avg_period_margin'], min_margin)
        self.assertTrue(res['mandatory_breakdown'][0]['volatility_alert'])

        client = Client()
        client.force_login(self.admin)
        r_post = client.post(
            reverse('customers:customer_agreement_create_view'),
            {
                'customer': self.customer.id,
                'benefit': pct5.id,
                'agreement_type': AgreementTypeChoices.MEDIUM_TERM,
                'evaluation_mode': EvaluationModeChoices.AT_END,
                'discount_application_mode': DiscountApplicationModeChoices.AT_END,
                'apply_discount_to_all_classes': 'False',
                'discount_classes': ['CLS_B'],
                'start_date': '2026-01',
                'end_date': '2026-02',
                'global_target_amount': '10000.00',
                'target_frequency': PeriodicityChoices.MONTHLY,
                'growth_value': '10.00',
                'growth_frequency': PeriodicityChoices.MONTHLY,
                'margin_warning_accepted': 'on',
            },
        )
        self.assertEqual(r_post.status_code, 302)
        agr_growth = CustomerAgreement.objects.order_by('-id').first()
        self.assertEqual(agr_growth.class_targets.count(), 0)
        self.assertEqual(list(agr_growth.discount_classes.values_list('id', flat=True)), ['CLS_B'])
        self.admin_service.evaluate_pending_periods(pk=agr_growth.pk)
        closing = agr_growth.evaluation_periods.order_by('period_number').last()
        self.assertEqual(closing.expected_global_target, Decimal('21000.00'))
        self.assertEqual(closing.amortized_benefit_cost, Decimal('1000.00'))

    def test_stats_excludes_informative_periods_from_at_end_agreements(self):
        benefit = self.admin_service.create_commercial_benefit(
            benefit_type=CommercialBenefitTypeChoices.PHYSICAL_ITEM,
            name='Equipo Stats',
            cost=Decimal('3000.00'),
        )
        agr_at_end = self.admin_service.create_customer_agreement(
            customer_id=self.customer.id,
            benefit_id=benefit.id,
            evaluation_mode=EvaluationModeChoices.AT_END,
            start_date=date(2026, 1, 1),
            end_date=date(2026, 3, 31),
            global_target_amount=Decimal('100000.00'),
            target_frequency=PeriodicityChoices.MONTHLY,
        )
        self.assertEqual(agr_at_end.evaluation_periods.count(), 4)
        self.assertEqual(agr_at_end.evaluation_periods.filter(is_informative=True).count(), 3)
        self.assertEqual(agr_at_end.evaluation_periods.filter(is_informative=False).count(), 1)

        self.admin_service.evaluate_pending_periods(pk=agr_at_end.pk)
        stats_service = CustomerAgreementsStats(agreements_service=self.admin_service)
        kpis_at_end = stats_service.stats(qs=CustomerAgreement.objects.filter(pk=agr_at_end.pk))
        self.assertEqual(kpis_at_end['total_expected_target'], Decimal('300000.00'))
        self.assertEqual(kpis_at_end['total_achieved_sales'], Decimal('40000.00'))

        client = Client()
        client.force_login(self.admin)
        list_resp = client.get(reverse('customers:customer_agreement_list_view'))
        self.assertEqual(list_resp.status_code, 200)
        self.assertContains(list_resp, '$ 300,000.00')
        self.assertNotContains(list_resp, '$ 600,000.00')

        agr_periodic = self.admin_service.create_customer_agreement(
            customer_id=self.customer.id,
            benefit_id=benefit.id,
            evaluation_mode=EvaluationModeChoices.PERIODIC,
            start_date=date(2026, 4, 1),
            end_date=date(2026, 6, 30),
            global_target_amount=Decimal('100000.00'),
            target_frequency=PeriodicityChoices.MONTHLY,
        )
        agr_periodic.evaluation_periods.update(achieved_global_sales=Decimal('100000.00'))
        agr_at_end.evaluation_periods.update(achieved_global_sales=Decimal('0.00'))

        kpis_mixed = stats_service.stats(
            qs=CustomerAgreement.objects.filter(pk__in=[agr_at_end.pk, agr_periodic.pk])
        )
        self.assertEqual(kpis_mixed['total_expected_target'], Decimal('600000.00'))
        self.assertEqual(kpis_mixed['total_achieved_sales'], Decimal('300000.00'))
        self.assertEqual(kpis_mixed['overall_compliance_pct'], Decimal('50.00'))

        agr_single_end = self.admin_service.create_customer_agreement(
            customer_id=self.customer.id,
            benefit_id=benefit.id,
            evaluation_mode=EvaluationModeChoices.AT_END,
            start_date=date(2026, 7, 1),
            end_date=date(2026, 9, 30),
            global_target_amount=Decimal('150000.00'),
            target_frequency=PeriodicityChoices.AT_END,
        )
        kpis_single = stats_service.stats(qs=CustomerAgreement.objects.filter(pk=agr_single_end.pk))
        self.assertEqual(kpis_single['total_expected_target'], Decimal('150000.00'))

    def test_background_agreement_document_upload_on_create_and_failure_edges(self):
        import os
        from unittest.mock import patch
        from django.core.files.uploadedfile import SimpleUploadedFile
        from apps.core.models import GeneratedReport
        from apps.customers.tasks import upload_agreement_document_task

        benefit = self.admin_service.create_commercial_benefit(
            benefit_type=CommercialBenefitTypeChoices.PHYSICAL_ITEM,
            name='Equipo Async Doc',
            cost=Decimal('2500.00'),
        )
        client = Client()
        client.force_login(self.admin)

        pdf_file = SimpleUploadedFile("contrato_cliente.pdf", b"%PDF-1.4 async agreement", content_type="application/pdf")
        with patch('apps.customers.services.customer_agreements.async_task') as mock_async:
            resp = client.post(
                reverse('customers:customer_agreement_create_view'),
                {
                    'customer': self.customer.id,
                    'benefit': benefit.id,
                    'agreement_type': AgreementTypeChoices.SHORT_TERM,
                    'evaluation_mode': EvaluationModeChoices.PERIODIC,
                    'start_date': '2026-03',
                    'end_date': '2026-04',
                    'global_target_amount': '15000.00',
                    'target_frequency': PeriodicityChoices.MONTHLY,
                    'related_doc': pdf_file,
                },
            )
        self.assertEqual(resp.status_code, 302)
        created = CustomerAgreement.objects.order_by('-id').first()
        self.assertFalse(bool(created.related_doc))
        mock_async.assert_called_once()
        task_name, agr_id, temp_path, orig_name, report_id = mock_async.call_args[0]
        self.assertEqual(task_name, 'apps.customers.tasks.upload_agreement_document_task')
        self.assertEqual(agr_id, created.pk)
        self.assertTrue(os.path.exists(temp_path))

        report = GeneratedReport.objects.get(pk=report_id)
        self.assertEqual(report.status, GeneratedReport.Status.PENDING)
        self.assertEqual(report.module_name, 'customer_agreements')

        detail_pending = client.get(reverse('customers:customer_agreement_detail_view', kwargs={'pk': created.pk}))
        self.assertContains(detail_pending, 'Subiendo documento en segundo plano...')

        self.assertTrue(upload_agreement_document_task(agr_id, temp_path, orig_name, report_id))
        self.assertFalse(os.path.exists(temp_path))
        created.refresh_from_db()
        self.assertTrue(bool(created.related_doc))
        report.refresh_from_db()
        self.assertEqual(report.status, GeneratedReport.Status.COMPLETED)
        self.assertFalse(report.is_seen)

        detail_ready = client.get(reverse('customers:customer_agreement_detail_view', kwargs={'pk': created.pk}))
        self.assertNotContains(detail_ready, 'Subiendo documento en segundo plano...')
        self.assertContains(detail_ready, 'Descargar archivo')

        pdf_fail_q = SimpleUploadedFile("fallo_cola.pdf", b"%PDF-1.4 queue down", content_type="application/pdf")
        with patch('apps.customers.services.customer_agreements.async_task', side_effect=RuntimeError('redis down')):
            resp_q_fail = client.post(
                reverse('customers:customer_agreement_create_view'),
                {
                    'customer': self.customer.id,
                    'benefit': benefit.id,
                    'agreement_type': AgreementTypeChoices.SHORT_TERM,
                    'evaluation_mode': EvaluationModeChoices.PERIODIC,
                    'start_date': '2026-05',
                    'end_date': '2026-06',
                    'global_target_amount': '15000.00',
                    'target_frequency': PeriodicityChoices.MONTHLY,
                    'related_doc': pdf_fail_q,
                },
            )
        self.assertEqual(resp_q_fail.status_code, 302)
        agr_q_fail = CustomerAgreement.objects.order_by('-id').first()
        self.assertNotEqual(agr_q_fail.pk, created.pk)
        failed_rep = GeneratedReport.objects.filter(filters__agreement_id=agr_q_fail.pk).first()
        self.assertIsNotNone(failed_rep)
        self.assertEqual(failed_rep.status, GeneratedReport.Status.FAILED)
        self.assertFalse(os.path.exists(failed_rep.filters['temp_file_path']))

        missing_rep = GeneratedReport.objects.create(
            user=self.admin,
            title='Missing Agr Test',
            module_name='customer_agreements',
            status=GeneratedReport.Status.PENDING,
        )
        self.assertFalse(upload_agreement_document_task(999999, '/tmp/nonexistent_doc_999.pdf', 'x.pdf', missing_rep.id))
        missing_rep.refresh_from_db()
        self.assertEqual(missing_rep.status, GeneratedReport.Status.FAILED)

        missing_file_rep = GeneratedReport.objects.create(
            user=self.admin,
            title='Missing File Test',
            module_name='customer_agreements',
            status=GeneratedReport.Status.PENDING,
        )
        self.assertFalse(upload_agreement_document_task(created.pk, '/tmp/does_not_exist_doc.pdf', 'x.pdf', missing_file_rep.id))
        missing_file_rep.refresh_from_db()
        self.assertEqual(missing_file_rep.status, GeneratedReport.Status.FAILED)

        empty_file = SimpleUploadedFile("vacio.pdf", b"", content_type="application/pdf")
        with self.assertRaises(ValidationError):
            self.admin_service.queue_agreement_document_upload(agreement=created, file_obj=empty_file)

        outsider_service = CustomerAgreementsService(user=self.outsider_user)
        valid_file = SimpleUploadedFile("no_perm.pdf", b"%PDF-1.4 data", content_type="application/pdf")
        with self.assertRaises(PermissionsError):
            outsider_service.queue_agreement_document_upload(agreement=created, file_obj=valid_file)

    def test_background_bulk_agreements_evaluation_action_task_and_notifications(self):
        """
        receives no parameters and verifies background bulk agreement evaluation across view, service, task, and notifications.
        returns none after asserting queuing, duplicate guard, db period updates, report notifications, and permission checks.
        raises assertionerror if task execution, database updates, or rendered notification labels diverge from expectations.
        """
        from unittest.mock import patch
        from apps.core.models import GeneratedReport
        from apps.customers.tasks import evaluate_customer_agreements_task

        benefit = self.admin_service.create_commercial_benefit(
            benefit_type=CommercialBenefitTypeChoices.PHYSICAL_ITEM,
            name='Equipo Eval Masiva',
            cost=Decimal('2000.00'),
        )
        agr_one = self.admin_service.create_customer_agreement(
            customer_id=self.customer.id,
            benefit_id=benefit.id,
            agreement_type=AgreementTypeChoices.SHORT_TERM,
            evaluation_mode=EvaluationModeChoices.PERIODIC,
            start_date=date(2026, 1, 1),
            end_date=date(2026, 2, 28),
            global_target_amount=Decimal('15000.00'),
            target_frequency=PeriodicityChoices.MONTHLY,
            participating_classes_data=[
                {'product_class_id': 'CLS_A', 'is_mandatory': True, 'required_target': Decimal('8000.00')},
            ],
            margin_warning_accepted=True,
        )
        agr_two = self.admin_service.create_customer_agreement(
            customer_id=self.customer.id,
            benefit_id=benefit.id,
            agreement_type=AgreementTypeChoices.SHORT_TERM,
            evaluation_mode=EvaluationModeChoices.PERIODIC,
            start_date=date(2026, 1, 1),
            end_date=date(2026, 1, 31),
            global_target_amount=Decimal('10000.00'),
            target_frequency=PeriodicityChoices.MONTHLY,
            margin_warning_accepted=True,
        )

        agr_one.evaluation_periods.update(
            achieved_global_sales=Decimal('0.00'),
            status=PeriodStatusChoices.FAILED,
        )
        agr_two.evaluation_periods.update(
            achieved_global_sales=Decimal('0.00'),
            status=PeriodStatusChoices.FAILED,
        )

        outsider_client = Client()
        outsider_client.force_login(self.outsider_user)
        outsider_list = outsider_client.get(reverse('customers:customer_agreement_list_view'))
        self.assertEqual(outsider_list.status_code, 200)
        self.assertNotContains(outsider_list, 'Evaluar convenios')

        with patch('apps.customers.services.customer_agreements.async_task') as mock_outsider_async:
            outsider_post = outsider_client.post(reverse('customers:customer_agreement_evaluate_all_action_view'))
        self.assertEqual(outsider_post.status_code, 302)
        mock_outsider_async.assert_not_called()
        self.assertEqual(
            GeneratedReport.objects.filter(module_name='customer_agreements_evaluation').count(),
            0,
        )

        client = Client()
        client.force_login(self.admin)
        list_idle = client.get(reverse('customers:customer_agreement_list_view'))
        self.assertEqual(list_idle.status_code, 200)
        self.assertContains(list_idle, 'Evaluar convenios')

        with patch('apps.customers.services.customer_agreements.async_task') as mock_async:
            post_resp = client.post(reverse('customers:customer_agreement_evaluate_all_action_view'))
            second_post_resp = client.post(reverse('customers:customer_agreement_evaluate_all_action_view'))

        self.assertEqual(post_resp.status_code, 302)
        self.assertEqual(second_post_resp.status_code, 302)
        mock_async.assert_called_once()
        task_name, queued_user_id, report_id, queued_agr_id, queued_include_all = mock_async.call_args[0]
        self.assertEqual(task_name, 'apps.customers.tasks.evaluate_customer_agreements_task')
        self.assertEqual(queued_user_id, self.admin.pk)
        self.assertIsNone(queued_agr_id)
        self.assertTrue(queued_include_all)

        report = GeneratedReport.objects.get(pk=report_id)
        self.assertEqual(report.status, GeneratedReport.Status.PENDING)
        self.assertEqual(report.module_name, 'customer_agreements_evaluation')

        list_pending = client.get(reverse('customers:customer_agreement_list_view'))
        self.assertContains(list_pending, 'Evaluar convenios')
        self.assertNotContains(list_pending, 'Evaluando convenios...')

        reports_pending = client.get(reverse('core:user_reports_partial_view'))
        self.assertEqual(reports_pending.status_code, 200)
        self.assertContains(reports_pending, 'Evaluando convenios...')

        self.assertTrue(
            evaluate_customer_agreements_task(
                queued_user_id,
                report_id,
                queued_agr_id,
                queued_include_all,
            )
        )

        p1_one = agr_one.evaluation_periods.order_by('period_number').first()
        p1_two = agr_two.evaluation_periods.order_by('period_number').first()
        self.assertEqual(p1_one.achieved_global_sales, Decimal('20000.00'))
        self.assertEqual(p1_one.status, PeriodStatusChoices.ACHIEVED)
        self.assertEqual(p1_two.achieved_global_sales, Decimal('20000.00'))
        self.assertEqual(p1_two.status, PeriodStatusChoices.ACHIEVED)

        report.refresh_from_db()
        self.assertEqual(report.status, GeneratedReport.Status.COMPLETED)
        self.assertFalse(report.is_seen)
        self.assertEqual(report.filters.get('agreements_count'), 2)
        self.assertEqual(report.filters.get('periods_count'), 3)
        self.assertIn('3 periodos actualizados en 2 convenios', report.error_message)

        reports_done = client.get(reverse('core:user_reports_partial_view'))
        self.assertEqual(reports_done.status_code, 200)
        self.assertContains(reports_done, 'Evaluado')
        self.assertContains(reports_done, '2 convenios · 3 periodos')
        self.assertContains(reports_done, '3 periodos actualizados en 2 convenios')
        self.assertContains(reports_done, 'Recarga la página para ver los datos actualizados.')

        list_done = client.get(reverse('customers:customer_agreement_list_view'))
        self.assertContains(list_done, 'Evaluar convenios')
        self.assertNotContains(list_done, 'Evaluando convenios...')

        missing_user_rep = GeneratedReport.objects.create(
            user=self.admin,
            title='Missing User Eval',
            module_name='customer_agreements_evaluation',
            status=GeneratedReport.Status.PENDING,
        )
        self.assertFalse(evaluate_customer_agreements_task(999999, missing_user_rep.id, None, True))
        missing_user_rep.refresh_from_db()
        self.assertEqual(missing_user_rep.status, GeneratedReport.Status.FAILED)

        unauth_rep = GeneratedReport.objects.create(
            user=self.outsider_user,
            title='Unauth Eval',
            module_name='customer_agreements_evaluation',
            status=GeneratedReport.Status.PENDING,
        )
        self.assertFalse(evaluate_customer_agreements_task(self.outsider_user.pk, unauth_rep.id, None, True))
        unauth_rep.refresh_from_db()
        self.assertEqual(unauth_rep.status, GeneratedReport.Status.FAILED)

        with patch('apps.customers.services.customer_agreements.async_task', side_effect=RuntimeError('redis down')):
            with self.assertRaises(ServiceError):
                self.admin_service.queue_agreements_evaluation(include_all=True)
        failed_q = GeneratedReport.objects.filter(
            module_name='customer_agreements_evaluation',
            status=GeneratedReport.Status.FAILED,
        ).order_by('-id').first()
        self.assertIsNotNone(failed_q)
        self.assertIn('redis down', failed_q.error_message)

    def test_customer_agreement_export_excel_rules_filters_and_permissions(self):
        """
        receives no parameters and verifies excel agreement export rules, filters, and role permissions.
        returns none after asserting periodic versus at_end targets, class restricted sales, compliance, and masking.
        raises assertionerror if exported headers, calculations, filter scoping, or seller permissions fail.
        """
        import io
        import os
        import openpyxl
        from unittest.mock import patch
        from django.contrib.auth.models import Group
        from apps.core.models import GeneratedReport
        from apps.customers.models import DiscountApplicationModeChoices
        from apps.sales.models import UserRouteAccess

        fixed_benefit = self.admin_service.create_commercial_benefit(
            benefit_type=CommercialBenefitTypeChoices.PHYSICAL_ITEM,
            name='Congelador Export',
            cost=Decimal('3500.00'),
        )
        pct_benefit = self.admin_service.create_commercial_benefit(
            benefit_type=CommercialBenefitTypeChoices.PERCENTAGE_DISCOUNT,
            name='Descuento Export',
            cost=Decimal('5.00'),
        )

        agr_periodic_cls_a = self.admin_service.create_customer_agreement(
            customer_id=self.customer.id,
            benefit_id=fixed_benefit.id,
            doc_id='EXP-PER-A',
            agreement_type=AgreementTypeChoices.SHORT_TERM,
            evaluation_mode=EvaluationModeChoices.PERIODIC,
            start_date=date(2026, 1, 1),
            end_date=date(2026, 2, 28),
            global_target_amount=Decimal('10000.00'),
            target_frequency=PeriodicityChoices.MONTHLY,
            growth_value=Decimal('10.00'),
            growth_frequency=PeriodicityChoices.MONTHLY,
            participating_classes_data=[
                {'product_class_id': 'CLS_A', 'is_mandatory': True, 'required_target': Decimal('6000.00')},
            ],
            margin_warning_accepted=True,
        )

        agr_at_end_mixed = self.admin_service.create_customer_agreement(
            customer_id=self.customer.id,
            benefit_id=pct_benefit.id,
            doc_id='EXP-END-MIX',
            agreement_type=AgreementTypeChoices.SHORT_TERM,
            evaluation_mode=EvaluationModeChoices.AT_END,
            discount_application_mode=DiscountApplicationModeChoices.AT_END,
            start_date=date(2026, 1, 1),
            end_date=date(2026, 3, 31),
            global_target_amount=Decimal('15000.00'),
            target_frequency=PeriodicityChoices.MONTHLY,
            participating_classes_data=[
                {'product_class_id': 'CLS_A', 'is_mandatory': True, 'required_target': Decimal('8000.00')},
                {'product_class_id': 'CLS_B', 'is_mandatory': False, 'required_target': Decimal('0.00')},
            ],
            margin_warning_accepted=True,
        )

        agr_unrestricted = self.admin_service.create_customer_agreement(
            customer_id=self.customer.id,
            benefit_id=fixed_benefit.id,
            doc_id='EXP-ALL-CLS',
            agreement_type=AgreementTypeChoices.SHORT_TERM,
            evaluation_mode=EvaluationModeChoices.PERIODIC,
            start_date=date(2026, 1, 1),
            end_date=date(2026, 1, 31),
            global_target_amount=Decimal('25000.00'),
            target_frequency=PeriodicityChoices.MONTHLY,
            participating_classes_data=[],
            margin_warning_accepted=True,
        )

        agr_future = self.admin_service.create_customer_agreement(
            customer_id=self.customer.id,
            benefit_id=fixed_benefit.id,
            doc_id='EXP-FUT-01',
            agreement_type=AgreementTypeChoices.SHORT_TERM,
            evaluation_mode=EvaluationModeChoices.PERIODIC,
            start_date=date(2028, 1, 1),
            end_date=date(2028, 2, 29),
            global_target_amount=Decimal('0.00'),
            target_frequency=PeriodicityChoices.MONTHLY,
            participating_classes_data=[],
            margin_warning_accepted=True,
        )

        client = Client()
        client.force_login(self.admin)

        list_resp = client.get(reverse('customers:customer_agreement_list_view'), {'search': 'EXP-'})
        self.assertEqual(list_resp.status_code, 200)
        self.assertContains(list_resp, 'id="agreement-export-link"')
        self.assertContains(list_resp, 'id="agreement-filters-form"')
        self.assertContains(list_resp, 'htmx:pushedIntoHistory')
        self.assertContains(list_resp, 'search=EXP-')

        with patch('apps.customers.exports.async_task') as mock_async:
            export_resp = client.get(reverse('customers:customer_agreement_export_view'))

        self.assertEqual(export_resp.status_code, 200)
        self.assertEqual(
            export_resp['Content-Type'],
            'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        )
        self.assertIn('reporte_convenios_comerciales_', export_resp['Content-Disposition'])
        mock_async.assert_called_once()
        task_name, rep_id, temp_path, _ = mock_async.call_args[0]
        self.assertEqual(task_name, 'apps.core.tasks.save_generated_report_file_task')
        if os.path.exists(temp_path):
            os.remove(temp_path)
        self.assertEqual(
            GeneratedReport.objects.get(pk=rep_id).module_name,
            'customer_agreements_export',
        )

        wb = openpyxl.load_workbook(io.BytesIO(export_resp.content))
        ws = wb.active
        headers = [ws.cell(row=1, column=c).value for c in range(1, 13)]
        self.assertEqual(
            headers,
            [
                'ID Convenio',
                'ID Cliente',
                'Nombre Cliente',
                'Beneficio Otorgado',
                'Mes Inicio',
                'Mes Fin',
                'Objetivo Global',
                'Clases Participantes',
                'Clases Complementarias',
                'Clases Obligatorias',
                'Venta Neta a la Fecha',
                'Alcance Global',
            ],
        )

        rows_by_doc = {}
        for r in range(2, ws.max_row + 1):
            doc_val = ws.cell(row=r, column=1).value
            rows_by_doc[doc_val] = [ws.cell(row=r, column=c).value for c in range(1, 13)]

        row_per = rows_by_doc[agr_periodic_cls_a.doc_id]
        self.assertEqual(row_per[1], self.customer.id)
        self.assertEqual(row_per[2], self.customer.name.title())
        self.assertIn('$3,500.00', row_per[3])
        self.assertEqual(row_per[4], '2026-01')
        self.assertEqual(row_per[5], '2026-02')
        self.assertAlmostEqual(row_per[6], 21000.00, places=2)
        self.assertEqual(row_per[7], 'Clase Alimentos')
        self.assertEqual(row_per[8], 'Ninguna')
        self.assertEqual(row_per[9], 'Clase Alimentos')
        self.assertAlmostEqual(row_per[10], 20000.00, places=2)
        self.assertAlmostEqual(row_per[11], 20000.00 / 21000.00, places=4)

        row_end = rows_by_doc[agr_at_end_mixed.doc_id]
        self.assertIn('5.00%', row_end[3])
        self.assertAlmostEqual(row_end[6], 45000.00, places=2)
        self.assertEqual(row_end[7], 'Clase Alimentos, Clase Farmacia')
        self.assertEqual(row_end[8], 'Clase Farmacia')
        self.assertEqual(row_end[9], 'Clase Alimentos')
        self.assertAlmostEqual(row_end[10], 40000.00, places=2)
        self.assertAlmostEqual(row_end[11], 40000.00 / 45000.00, places=4)

        row_all = rows_by_doc[agr_unrestricted.doc_id]
        self.assertAlmostEqual(row_all[6], 25000.00, places=2)
        self.assertEqual(row_all[7], 'Todas')
        self.assertEqual(row_all[8], 'Ninguna')
        self.assertEqual(row_all[9], 'Ninguna')
        self.assertAlmostEqual(row_all[10], 20000.00, places=2)
        self.assertAlmostEqual(row_all[11], 0.80, places=4)

        row_fut = rows_by_doc[agr_future.doc_id]
        self.assertAlmostEqual(row_fut[6], 0.00, places=2)
        self.assertAlmostEqual(row_fut[10], 0.00, places=2)
        self.assertAlmostEqual(row_fut[11], 0.00, places=4)

        with patch('apps.customers.exports.async_task') as mock_filt_async:
            filtered_resp = client.get(
                reverse('customers:customer_agreement_export_view'),
                {'search': 'EXP-END-MIX'},
            )
        _, _, filt_temp, _ = mock_filt_async.call_args[0]
        if os.path.exists(filt_temp):
            os.remove(filt_temp)
        wb_filt = openpyxl.load_workbook(io.BytesIO(filtered_resp.content))
        ws_filt = wb_filt.active
        self.assertEqual(ws_filt.max_row, 2)
        self.assertEqual(ws_filt.cell(row=2, column=1).value, 'EXP-END-MIX')

        from apps.human_resources.models import BusinessUnit
        bu_gdl = BusinessUnit.objects.create(
            id='bu_exp_gdl',
            name='Guadalajara',
            business_unit_type=BusinessUnit.BusinessUnitTypeChoices.UNIT,
        )
        bu_cdmx = BusinessUnit.objects.create(
            id='bu_exp_cdmx',
            name='CDMX',
            business_unit_type=BusinessUnit.BusinessUnitTypeChoices.UNIT,
        )
        self.route.business_unit = bu_gdl
        self.route.save(update_fields=['business_unit'])
        route_cdmx = Route.objects.create(
            id='R_EXP_CDMX',
            name='Ruta CDMX',
            route_type=self.route_type,
            sale_channel=self.sale_channel,
            business_unit=bu_cdmx,
        )
        cust_cdmx = Customer.objects.create(
            id='CUST_CDMX',
            name='Veterinaria CDMX',
            customer_type=self.cust_type,
            registration_date=date(2026, 1, 1),
        )
        CustomerAssignment.objects.create(customer=cust_cdmx, route=route_cdmx, start_date=date(2026, 1, 1))
        self.admin_service.create_customer_agreement(
            customer_id=cust_cdmx.id,
            benefit_id=fixed_benefit.id,
            doc_id='EXP-CDMX-01',
            agreement_type=AgreementTypeChoices.SHORT_TERM,
            evaluation_mode=EvaluationModeChoices.PERIODIC,
            start_date=date(2026, 1, 1),
            end_date=date(2026, 1, 31),
            global_target_amount=Decimal('5000.00'),
            target_frequency=PeriodicityChoices.MONTHLY,
            margin_warning_accepted=True,
        )

        with patch('apps.customers.exports.async_task') as mock_bu_async:
            bu_resp = client.get(
                reverse('customers:customer_agreement_export_view'),
                {'business_unit': [bu_gdl.id]},
            )
        _, _, bu_temp, _ = mock_bu_async.call_args[0]
        if os.path.exists(bu_temp):
            os.remove(bu_temp)
        wb_bu = openpyxl.load_workbook(io.BytesIO(bu_resp.content))
        ws_bu = wb_bu.active
        bu_docs = {ws_bu.cell(row=r, column=1).value for r in range(2, ws_bu.max_row + 1)}
        self.assertIn('EXP-PER-A', bu_docs)
        self.assertNotIn('EXP-CDMX-01', bu_docs)

        no_access_user = User.objects.create_user(
            username='agr_no_access_user',
            email='no_access@datall.local',
            is_staff=False,
            is_superuser=False,
        )
        no_access_client = Client()
        no_access_client.force_login(no_access_user)
        with patch('apps.customers.exports.async_task') as mock_out_async:
            out_resp = no_access_client.get(reverse('customers:customer_agreement_export_view'))
        _, _, out_temp, _ = mock_out_async.call_args[0]
        if os.path.exists(out_temp):
            os.remove(out_temp)
        wb_out = openpyxl.load_workbook(io.BytesIO(out_resp.content))
        self.assertEqual(wb_out.active.max_row, 1)

        seller_group, _ = Group.objects.get_or_create(name='vendedor')
        seller_user = User.objects.create_user(
            username='agr_export_seller',
            email='agr_seller@datall.local',
            is_staff=False,
            is_superuser=False,
        )
        seller_user.groups.add(seller_group)
        UserRouteAccess.objects.create(user=seller_user, route=self.route, can_view=True)

        seller_client = Client()
        seller_client.force_login(seller_user)
        with patch('apps.customers.exports.async_task') as mock_seller_async:
            seller_resp = seller_client.get(reverse('customers:customer_agreement_export_view'))
        _, _, seller_temp, _ = mock_seller_async.call_args[0]
        if os.path.exists(seller_temp):
            os.remove(seller_temp)
        wb_seller = openpyxl.load_workbook(io.BytesIO(seller_resp.content))
        ws_seller = wb_seller.active
        seller_rows = {
            ws_seller.cell(row=r, column=1).value: ws_seller.cell(row=r, column=4).value
            for r in range(2, ws_seller.max_row + 1)
        }
        self.assertEqual(seller_rows['EXP-PER-A'], 'Congelador Export')
        self.assertNotIn('3,500', seller_rows['EXP-PER-A'])
        self.assertIn('5.00%', seller_rows['EXP-END-MIX'])

        import tempfile
        from django.core.files.storage import FileSystemStorage
        from apps.customers.tasks import generate_customer_agreements_report_task

        with tempfile.TemporaryDirectory() as tmp_dir:
            local_storage = FileSystemStorage(location=tmp_dir)
            with patch.object(GeneratedReport._meta.get_field('file'), 'storage', local_storage):
                bg_report = GeneratedReport.objects.create(
                    user=self.admin,
                    title='Reporte BG Convenios',
                    module_name='customer_agreements_export',
                    status=GeneratedReport.Status.PENDING,
                )
                ok = generate_customer_agreements_report_task(
                    user_id=self.admin.pk,
                    req_data='search=EXP-END-MIX',
                    cleaned_data={},
                    report_id=bg_report.id,
                )
                self.assertTrue(ok)
                bg_report.refresh_from_db()
                self.assertEqual(bg_report.status, GeneratedReport.Status.COMPLETED)
                self.assertFalse(bg_report.is_seen)
                self.assertGreater(bg_report.file_size, 0)
                with bg_report.file.open('rb') as saved_xlsx:
                    wb_bg = openpyxl.load_workbook(io.BytesIO(saved_xlsx.read()))
                self.assertEqual(wb_bg.active.max_row, 2)
                self.assertEqual(wb_bg.active.cell(row=2, column=1).value, 'EXP-END-MIX')

                fail_report = GeneratedReport.objects.create(
                    user=self.admin,
                    title='Reporte BG Fallo',
                    module_name='customer_agreements_export',
                    status=GeneratedReport.Status.PENDING,
                )
                with self.assertRaises(User.DoesNotExist):
                    generate_customer_agreements_report_task(
                        user_id=999999,
                        req_data={},
                        cleaned_data={},
                        report_id=fail_report.id,
                    )
                fail_report.refresh_from_db()
                self.assertEqual(fail_report.status, GeneratedReport.Status.FAILED)
