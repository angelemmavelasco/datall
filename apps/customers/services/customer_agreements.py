import calendar
import io
import os
import random
import string
import uuid
from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import Decimal
from typing import ClassVar, Optional, Any
from dateutil.relativedelta import relativedelta

import openpyxl
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

from django.conf import settings
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import ValidationError
from django.db import transaction, IntegrityError
from django.db.models import (
    Q,
    F,
    QuerySet,
    Sum,
    Count,
    Avg,
    Case,
    When,
    Value,
    BooleanField,
    Prefetch,
)
from django.utils import timezone
from django_q.tasks import async_task

from apps.core.models import GeneratedReport, PeriodicityChoices, Reference, Submodule
from apps.core.services.users import UsersService
from apps.customers.models import (
    Customer,
    CustomerAssignment,
    CustomerClassMargin,
    CommercialBenefit,
    CommercialBenefitTypeChoices,
    CustomerAgreement,
    AgreementClassTarget,
    AgreementEvaluationPeriod,
    AgreementPeriodClassResult,
    PeriodStatusChoices,
    AgreementTypeChoices,
    EvaluationModeChoices,
    DiscountApplicationModeChoices,
)
from apps.customers.services.customers import CustomersService, ServiceError, PermissionsError
from apps.products.models import ProductClass
from apps.sales.models import Route, SaleTransaction, RouteAssignment
from apps.sales.services.routes import RoutesService


class CustomerAgreementNotFound(ServiceError):
    pass


class CommercialBenefitNotFound(ServiceError):
    pass


class MarginValidationException(ServiceError):
    def __init__(self, message, simulated_margin, min_margin):
        self.message = message
        self.simulated_margin = simulated_margin
        self.min_margin = min_margin
        super().__init__(self.message)


def parse_month_input(date_str: str | date | None, is_end: bool = False) -> Optional[date]:
    """
    parses a date or month string into the first or last day of the month.
    receives a date string or date object and an end flag, returning a date or none on invalid input.
    """
    if not date_str:
        return None
    if isinstance(date_str, date):
        if is_end:
            last_day = calendar.monthrange(date_str.year, date_str.month)[1]
            return date(date_str.year, date_str.month, last_day)
        return date(date_str.year, date_str.month, 1)

    clean_str = str(date_str).strip()
    if len(clean_str) == 7 and '-' in clean_str:
        try:
            y, m = map(int, clean_str.split('-'))
            if is_end:
                last_day = calendar.monthrange(y, m)[1]
                return date(y, m, last_day)
            return date(y, m, 1)
        except Exception:
            return None
    try:
        parsed = date.fromisoformat(clean_str)
        if is_end:
            last_day = calendar.monthrange(parsed.year, parsed.month)[1]
            return date(parsed.year, parsed.month, last_day)
        return date(parsed.year, parsed.month, 1)
    except ValueError:
        return None


def get_periods_count(start_date: date, end_date: Optional[date], freq_val: str) -> int:
    """
    counts evaluation periods between start and end dates for a given frequency.
    receives start date, optional end date, and frequency key, returning an integer of at least one.
    """
    if not end_date or start_date > end_date:
        return 1
    if freq_val in (PeriodicityChoices.AT_END, 'end'):
        return 1
    try:
        delta = PeriodicityChoices(freq_val).get_relativedelta()
    except (ValueError, KeyError):
        delta = relativedelta(months=1)

    count = 0
    current = start_date
    while current <= end_date:
        count += 1
        current += delta
    return count if count > 0 else 1


def get_traffic_light_status(margin: Decimal | float | None) -> dict:
    """
    maps a numeric margin value to a profitability label and css color class.
    receives a margin value or none and returns a dictionary with label and color_class.
    """
    if margin is None:
        return {'label': 'Sin datos', 'color_class': 'text-secondary'}
    val = float(margin)
    if val >= 43.0:
        return {'label': 'Excelente', 'color_class': 'text-emerald-600 dark:text-emerald-400'}
    elif val >= 40.0:
        return {'label': 'Óptimo', 'color_class': 'text-emerald-500 dark:text-emerald-300'}
    elif val >= 37.0:
        return {'label': 'Regular', 'color_class': 'text-yellow-500 dark:text-yellow-400'}
    elif val >= 35.0:
        return {'label': 'Malo', 'color_class': 'text-red-500 dark:text-red-400'}
    else:
        return {'label': 'Muy malo', 'color_class': 'text-red-600 dark:text-red-500'}


@dataclass
class CustomerAgreementsService(UsersService):
    agreement_model: type = CustomerAgreement
    benefit_model: type = CommercialBenefit
    class_target_model: type = AgreementClassTarget
    evaluation_period_model: type = AgreementEvaluationPeriod
    period_class_result_model: type = AgreementPeriodClassResult
    customer_margin_model: type = CustomerClassMargin
    sale_transaction_model: type = SaleTransaction
    product_class_model: type = ProductClass
    ACCESS_CONTEXTS: ClassVar[tuple[str, ...]] = (
        'acceso_total_clientes',
        'clientes',
        'acceso_total_ventas',
        'acceso_total',
    )

    @property
    def is_seller(self) -> bool:
        return self.user.groups.filter(name='vendedor').exists()

    @property
    def can_edit_agreement(self) -> bool:
        """
        checks whether the user can update execution status and attached files on an agreement.
        uses the authenticated user and reference role mapping, returning a boolean.
        """
        if self.has_full_access:
            return True
        allowed_groups = list(Reference.objects.filter(key='can_edit_customer_agreement').values_list('value', flat=True))
        if not allowed_groups:
            return False
        return self.user.groups.filter(name__in=allowed_groups).exists()

    @property
    def can_view_commercial_benefits(self) -> bool:
        """
        checks whether the user can access the commercial benefits module.
        inspects submodule user and group permissions and returns an authorization boolean.
        """
        if getattr(self.user, 'is_superuser', False) or getattr(self.user, 'is_staff', False):
            return True
        submodule = Submodule.objects.filter(
            url_name='customers:commercial_benefit_list_view',
            is_active=True,
            module__is_active=True,
        ).first()
        if not submodule:
            return False
        user_group_ids = self.user.groups.values_list('pk', flat=True)
        return (
            submodule.allowed_users.filter(pk=self.user.pk).exists()
            or submodule.allowed_groups.filter(pk__in=user_group_ids).exists()
        )

    @property
    def can_edit_commercial_benefits(self) -> bool:
        """
        checks whether the user can create or edit commercial benefits via dynamic reference roles.
        evaluates superuser, staff, and active user groups, returning an authorization boolean.
        """
        if getattr(self.user, 'is_superuser', False) or getattr(self.user, 'is_staff', False):
            return True
        user_group_names = {
            g.strip().lower()
            for g in self.user.groups.values_list('name', flat=True)
            if g and g.strip()
        }
        if not user_group_names:
            return False
        ref_ct = ContentType.objects.get_for_model(Reference)
        refs = Reference.objects.filter(
            context='editar_beneficioscomerciales'
        ).filter(
            Q(content_type=ref_ct) | Q(content_type__isnull=True)
        ).values_list('key', 'value')
        for key, val in refs:
            clean_key = (key or '').strip().lower()
            clean_val = (val or '').strip().lower()
            if clean_key in user_group_names and clean_val not in ('false', '0', 'no'):
                return True
        return False

    def read_benefits(self, *, include_inactive: bool = False) -> QuerySet:
        """
        retrieves the commercial benefits catalog ordered by active status and name.
        receives include_inactive flag, returns a queryset, and raises permissionserror if unauthorized.
        """
        if not self.can_view_commercial_benefits:
            raise PermissionsError("No tienes permiso para visualizar el catálogo de beneficios comerciales.")
        qs = self.benefit_model.objects.all().order_by('-is_active', 'name', 'id')
        if not include_inactive:
            qs = qs.filter(is_active=True)
        return qs

    def read_benefit(self, pk: int | str) -> CommercialBenefit:
        """
        retrieves a single commercial benefit after verifying module access.
        receives benefit primary key, returns the instance, and raises permissionserror or commercialbenefitnotfound.
        """
        if not self.can_view_commercial_benefits and not self.can_edit_commercial_benefits:
            raise PermissionsError("No tienes permiso para consultar este beneficio comercial.")
        benefit = self.benefit_model.objects.filter(pk=pk).first()
        if not benefit:
            raise CommercialBenefitNotFound(f'No se encontró el beneficio comercial con ID "{pk}".')
        return benefit

    @transaction.atomic
    def create_commercial_benefit(
        self,
        *,
        benefit_type: str,
        name: str,
        cost: Decimal | float | str,
        is_active: bool = True,
    ) -> CommercialBenefit:
        """
        creates and validates a commercial benefit checking edit permissions and numeric ranges.
        receives benefit type, name, cost or percentage, and active flag, returning the saved instance.
        raises permissionserror or serviceerror when permissions or field validations fail.
        """
        if not self.can_edit_commercial_benefits:
            raise PermissionsError("No tienes permiso para agregar o editar beneficios comerciales.")
        clean_name = (name or '').strip()
        if not clean_name:
            raise ServiceError("El nombre del beneficio comercial es obligatorio.")
        if benefit_type not in CommercialBenefitTypeChoices.values:
            raise ServiceError("El tipo de beneficio comercial seleccionado no es válido.")
        try:
            clean_cost = Decimal(str(cost))
        except Exception:
            raise ServiceError("El costo o porcentaje proporcionado no es un número válido.")
        benefit = self.benefit_model(
            benefit_type=benefit_type,
            name=clean_name,
            cost=clean_cost,
            is_active=bool(is_active),
        )
        try:
            benefit.full_clean()
        except ValidationError as exc:
            err_msg = " ".join(
                str(msg)
                for msgs in exc.message_dict.values()
                for msg in msgs
            ) if hasattr(exc, 'message_dict') else str(exc)
            raise ServiceError(err_msg)
        benefit.save()
        return benefit

    @transaction.atomic
    def update_commercial_benefit(
        self,
        *,
        pk: int | str,
        benefit_type: str,
        name: str,
        cost: Decimal | float | str,
        is_active: Optional[bool] = None,
    ) -> CommercialBenefit:
        """
        updates an existing commercial benefit after verifying edit permissions and valid values.
        receives benefit id, type, name, cost or percentage, and optional active flag, returning the updated instance.
        raises permissionserror, commercialbenefitnotfound, or serviceerror on invalid input.
        """
        if not self.can_edit_commercial_benefits:
            raise PermissionsError("No tienes permiso para agregar o editar beneficios comerciales.")
        benefit = self.read_benefit(pk)
        clean_name = (name or '').strip()
        if not clean_name:
            raise ServiceError("El nombre del beneficio comercial es obligatorio.")
        if benefit_type not in CommercialBenefitTypeChoices.values:
            raise ServiceError("El tipo de beneficio comercial seleccionado no es válido.")
        try:
            clean_cost = Decimal(str(cost))
        except Exception:
            raise ServiceError("El costo o porcentaje proporcionado no es un número válido.")
        benefit.benefit_type = benefit_type
        benefit.name = clean_name
        benefit.cost = clean_cost
        if is_active is not None:
            benefit.is_active = bool(is_active)
        try:
            benefit.full_clean()
        except ValidationError as exc:
            err_msg = " ".join(
                str(msg)
                for msgs in exc.message_dict.values()
                for msg in msgs
            ) if hasattr(exc, 'message_dict') else str(exc)
            raise ServiceError(err_msg)
        benefit.save()
        return benefit

    @transaction.atomic
    def toggle_commercial_benefit_status(self, *, pk: int | str) -> CommercialBenefit:
        """
        toggles the active status of an existing commercial benefit.
        receives the benefit primary key, returns the updated instance, and raises permissionserror or commercialbenefitnotfound.
        """
        if not self.can_edit_commercial_benefits:
            raise PermissionsError("No tienes permiso para agregar o editar beneficios comerciales.")
        benefit = self.read_benefit(pk)
        benefit.is_active = not benefit.is_active
        benefit.save(update_fields=['is_active'])
        return benefit

    def get_allowed_agreements(self) -> QuerySet:
        """
        filters commercial agreements belonging to routes authorized for the current user.
        takes no extra arguments and returns a queryset of visible agreements.
        """
        if self.has_full_access:
            return self.agreement_model.objects.all()

        customers_service = CustomersService(user=self.user)
        allowed_customers_qs = customers_service.get_allowed_customers(can_view=True)
        return self.agreement_model.objects.filter(customer__in=allowed_customers_qs)

    def read_agreements(self) -> QuerySet:
        """
        returns visible agreements with related records prefetched and active status annotated.
        uses the current user permissions and returns a queryset ordered from newest to oldest.
        """
        today = timezone.localdate()
        base_qs = self.get_allowed_agreements().select_related(
            'customer',
            'customer__customer_type',
            'route',
            'route__business_unit',
            'benefit',
            'created_by'
        ).prefetch_related(
            'class_targets',
            'class_targets__product_class',
            'discount_classes',
            'discount_classes__product_category',
            'evaluation_periods'
        ).annotate(
            is_active_now=Case(
                When(
                    Q(start_date__lte=today) & (Q(end_date__isnull=True) | Q(end_date__gte=today)),
                    then=Value(True)
                ),
                default=Value(False),
                output_field=BooleanField()
            )
        ).order_by('-start_date', '-created_at')

        return base_qs

    def read_agreement(self, pk: int | str) -> CustomerAgreement:
        """
        retrieves a single commercial agreement verifying read permissions for the user.
        receives agreement primary key, returns the instance, and raises permissionserror or customeragreementnotfound.
        """
        agreement = self.read_agreements().filter(pk=pk).first()
        if agreement:
            return agreement

        if self.agreement_model.objects.filter(pk=pk).exists():
            raise PermissionsError(f'No tienes permiso para acceder al convenio con ID "{pk}".')

        raise CustomerAgreementNotFound(f'No se encontró ningún convenio con el ID "{pk}".')

    def read_agreement_details(self, pk: int | str) -> dict[str, Any]:
        """
        gathers agreement details, customer class margins, and evaluation periods for display.
        receives agreement primary key, returns a context dictionary, and raises permissionserror or customeragreementnotfound.
        """
        agreement = self.read_agreement(pk)
        customer = agreement.customer
        is_seller_user = self.is_seller

        class_margins = self.customer_margin_model.objects.filter(
            customer=customer
        ).select_related('product_class')

        eval_periods = list(
            self.evaluation_period_model.objects.filter(
                agreement=agreement
            ).prefetch_related('class_results__product_class').order_by('period_number')
        )

        for period in eval_periods:
            period.penalty_amount_applied = agreement.penalty_amount if period.penalty_applied else Decimal('0.00')
            if period.penalty_applied:
                period.gross_profit = period.period_profit
            else:
                period.gross_profit = period.period_profit + period.amortized_benefit_cost

            
            period.traffic_light = get_traffic_light_status(period.period_margin)

        return {
            'agreement': agreement,
            'customer': customer,
            'class_margins': class_margins,
            'eval_periods': eval_periods,
            'is_seller': is_seller_user,
            'can_edit': self.can_edit_agreement,
        }

    def calculate_fixed_benefit_margin_impact(
        self,
        *,
        benefit_cost: Decimal,
        total_agreement_periods: int,
        hist_periods_count: int,
        total_net: Decimal,
        total_profit: Decimal,
        sub_period_metrics: list[dict[str, Decimal]],
    ) -> dict[str, Decimal]:
        """
        calculates net margin impact by amortizing fixed benefit cost across agreement periods.
        receives benefit cost, period counts, historical totals, and subperiod metrics, returning simulated margins and cme.
        """
        cme = benefit_cost / Decimal(str(total_agreement_periods)) if total_agreement_periods > 0 else benefit_cost
        past_cost = cme * Decimal(str(hist_periods_count))

        if total_net > 0:
            simulated_net_margin = ((total_profit - past_cost) / total_net) * Decimal('100.0')
            historic_margin = (total_profit / total_net) * Decimal('100.0')
        else:
            simulated_net_margin = Decimal('0.00')
            historic_margin = Decimal('0.00')

        period_margins = []
        hist_period_margins = []
        for metric in sub_period_metrics:
            p_net = metric['net']
            p_profit = metric['profit']
            if p_net > 0:
                period_margins.append(((p_profit - cme) / p_net) * Decimal('100.0'))
                hist_period_margins.append((p_profit / p_net) * Decimal('100.0'))

        avg_period_margin = sum(period_margins) / len(period_margins) if period_margins else Decimal('0.00')
        avg_hist_period_margin = sum(hist_period_margins) / len(hist_period_margins) if hist_period_margins else Decimal('0.00')

        return {
            'cme': cme,
            'past_cost': past_cost,
            'simulated_net_margin': simulated_net_margin,
            'historic_margin': historic_margin,
            'avg_period_margin': avg_period_margin,
            'avg_hist_period_margin': avg_hist_period_margin,
            'avg_monthly_discountable_sales': Decimal('0.00'),
            'estimated_monthly_discount': Decimal('0.00'),
            'estimated_total_discount': benefit_cost,
        }

    def calculate_percentage_benefit_margin_impact(
        self,
        *,
        discount_pct: Decimal,
        hist_months: int,
        agr_duration_months: int,
        total_agreement_periods: int,
        total_net: Decimal,
        total_profit: Decimal,
        discountable_net: Decimal,
        sub_period_metrics: list[dict[str, Decimal]],
    ) -> dict[str, Decimal]:
        """
        calculates net margin impact by applying a percentage discount to average monthly discountable sales.
        receives discount percentage, duration counts, sales totals, and subperiod metrics, returning simulated margins and estimates.
        """
        pct_ratio = discount_pct / Decimal('100.0')
        months_dec = Decimal(str(hist_months if hist_months > 0 else 1))
        agr_months_dec = Decimal(str(agr_duration_months if agr_duration_months > 0 else 1))
        agreement_periods_dec = Decimal(str(total_agreement_periods if total_agreement_periods > 0 else 1))
        effective_discountable_net = max(Decimal('0.00'), discountable_net)

        avg_monthly_discountable_sales = effective_discountable_net / months_dec
        estimated_monthly_discount = avg_monthly_discountable_sales * pct_ratio
        estimated_total_discount = estimated_monthly_discount * agr_months_dec
        cme = estimated_total_discount / agreement_periods_dec
        past_cost = effective_discountable_net * pct_ratio

        if total_net > 0:
            simulated_net_margin = ((total_profit - past_cost) / total_net) * Decimal('100.0')
            historic_margin = (total_profit / total_net) * Decimal('100.0')
        else:
            simulated_net_margin = Decimal('0.00')
            historic_margin = Decimal('0.00')

        period_margins = []
        hist_period_margins = []
        for metric in sub_period_metrics:
            p_net = metric['net']
            p_profit = metric['profit']
            p_disc_net = max(Decimal('0.00'), metric.get('discountable_net', Decimal('0.00')))
            if p_net > 0:
                p_disc_cost = p_disc_net * pct_ratio
                period_margins.append(((p_profit - p_disc_cost) / p_net) * Decimal('100.0'))
                hist_period_margins.append((p_profit / p_net) * Decimal('100.0'))

        avg_period_margin = sum(period_margins) / len(period_margins) if period_margins else Decimal('0.00')
        avg_hist_period_margin = sum(hist_period_margins) / len(hist_period_margins) if hist_period_margins else Decimal('0.00')

        return {
            'cme': cme,
            'past_cost': past_cost,
            'simulated_net_margin': simulated_net_margin,
            'historic_margin': historic_margin,
            'avg_period_margin': avg_period_margin,
            'avg_hist_period_margin': avg_hist_period_margin,
            'avg_monthly_discountable_sales': avg_monthly_discountable_sales,
            'estimated_monthly_discount': estimated_monthly_discount,
            'estimated_total_discount': estimated_total_discount,
        }

    def validate_agreement_margin(
        self,
        *,
        customer_id: str,
        benefit_id: int | str,
        participating_classes_data: list[dict],
        eval_start: str | date,
        eval_end: str | date,
        agreement_start: str | date | None = None,
        agreement_end: str | date | None = None,
        agreement_start_date: str | date | None = None,
        agreement_end_date: str | date | None = None,
        target_frequency: str,
        global_target: Decimal | float | str | None = None,
        global_target_amount: Decimal | float | str | None = None,
        growth_value: Decimal | float | str = Decimal('0.00'),
        growth_frequency: str = '',
        apply_discount_to_all_classes: bool = True,
        discount_class_ids: list[str] | None = None,
        discount_application_mode: str = '',
    ) -> tuple[bool, Decimal, Decimal, bool, dict[str, Any]]:
        """
        evaluates financial viability of an agreement against historical sales and minimum class margins.
        receives customer, benefit, dates, frequency, and class scopes, returning validity, margins, volatility, and breakdown.
        raises serviceerror on invalid date ranges or commercialbenefitnotfound if the benefit does not exist.
        """
        agr_start_val = agreement_start or agreement_start_date
        agr_end_val = agreement_end or agreement_end_date
        global_tgt_val = global_target if global_target is not None else (global_target_amount or Decimal('0.00'))

        start_date = parse_month_input(eval_start)
        end_date = parse_month_input(eval_end, is_end=True)
        agr_start = parse_month_input(agr_start_val)
        agr_end = parse_month_input(agr_end_val, is_end=True)

        if not start_date or not end_date or not agr_start or not agr_end:
            raise ServiceError("Fechas de evaluación o vigencia inválidas.")
        if end_date < start_date:
            raise ServiceError("La fecha final de evaluación no puede ser anterior a la fecha inicial.")
        if agr_end < agr_start:
            raise ServiceError("La fecha de fin del convenio no puede ser anterior a la fecha de inicio.")

        benefit = self.benefit_model.objects.filter(pk=benefit_id).first()
        if not benefit:
            raise CommercialBenefitNotFound("El beneficio comercial seleccionado no existe.")

        try:
            global_target_dec = Decimal(str(global_tgt_val or '0'))
            growth_val_dec = Decimal(str(growth_value or '0'))
        except Exception:
            global_target_dec = Decimal('0.00')
            growth_val_dec = Decimal('0.00')

        participating_class_ids = [
            str(c.get('product_class_id')) for c in participating_classes_data if c.get('product_class_id')
        ]
        clean_discount_class_ids = [
            str(cid).strip() for cid in (discount_class_ids or []) if str(cid).strip()
        ]
        is_discount = benefit.is_discount
        is_pct_discount = benefit.is_percentage_discount
        discount_pct = benefit.cost if is_pct_discount else Decimal('0.00')
        pct_ratio = discount_pct / Decimal('100.0')
        effective_discount_mode = (
            discount_application_mode or DiscountApplicationModeChoices.PERIODIC
            if is_discount else ''
        )

        delta_hist = relativedelta(end_date + timedelta(days=1), start_date)
        hist_months = delta_hist.years * 12 + delta_hist.months
        if hist_months <= 0:
            hist_months = 1

        all_customer_sales = self.sale_transaction_model.objects.filter(
            customer_id=customer_id,
            sale_date__gte=start_date,
            sale_date__lte=end_date
        )
        sales = (
            all_customer_sales.filter(product_class_id__in=participating_class_ids)
            if participating_class_ids else all_customer_sales
        )

        totals = sales.aggregate(
            total_net=Sum('net_amount'),
            total_profit=Sum('profit')
        )
        total_net = totals['total_net'] or Decimal('0.00')
        total_profit = totals['total_profit'] or Decimal('0.00')

        if is_discount:
            if apply_discount_to_all_classes:
                discount_sales = all_customer_sales
            elif clean_discount_class_ids:
                discount_sales = all_customer_sales.filter(product_class_id__in=clean_discount_class_ids)
            else:
                discount_sales = all_customer_sales.none()
            disc_totals = discount_sales.aggregate(d_net=Sum('net_amount'))
            discountable_net = disc_totals['d_net'] or Decimal('0.00')
        else:
            discount_sales = all_customer_sales.none()
            discountable_net = Decimal('0.00')

        total_agreement_periods = get_periods_count(agr_start, agr_end, target_frequency)
        delta_agr = relativedelta(agr_end + timedelta(days=1), agr_start)
        agr_duration_months = max(1, delta_agr.years * 12 + delta_agr.months)

        if target_frequency in (PeriodicityChoices.AT_END, 'end'):
            freq_delta = relativedelta(end_date + timedelta(days=1), start_date)
            periodicity_months = hist_months
        else:
            try:
                freq_delta = PeriodicityChoices(target_frequency).get_relativedelta()
                periodicity_months = freq_delta.months + (freq_delta.years * 12) if (freq_delta.months or freq_delta.years) else 1
            except Exception:
                freq_delta = relativedelta(months=1)
                periodicity_months = 1

        has_partial_periods = (hist_months % periodicity_months != 0)
        hist_periods_count = get_periods_count(start_date, end_date, target_frequency)

        sub_periods = []
        sub_period_metrics = []
        current_start = start_date
        while current_start <= end_date:
            current_end = current_start + freq_delta - relativedelta(days=1)
            if current_end > end_date:
                current_end = end_date
            sub_periods.append((current_start, current_end))
            p_sales = sales.filter(sale_date__gte=current_start, sale_date__lte=current_end)
            p_agg = p_sales.aggregate(p_net=Sum('net_amount'), p_profit=Sum('profit'))
            p_net = p_agg['p_net'] or Decimal('0.00')
            p_profit = p_agg['p_profit'] or Decimal('0.00')
            if is_discount:
                if apply_discount_to_all_classes and not participating_class_ids:
                    p_disc_net = p_net
                else:
                    p_disc_agg = discount_sales.filter(
                        sale_date__gte=current_start,
                        sale_date__lte=current_end
                    ).aggregate(d_net=Sum('net_amount'))
                    p_disc_net = p_disc_agg['d_net'] or Decimal('0.00')
            else:
                p_disc_net = Decimal('0.00')
            sub_period_metrics.append({
                'start': current_start,
                'end': current_end,
                'net': p_net,
                'profit': p_profit,
                'discountable_net': p_disc_net,
            })
            current_start = current_start + freq_delta

        if is_pct_discount:
            impact = self.calculate_percentage_benefit_margin_impact(
                discount_pct=discount_pct,
                hist_months=hist_months,
                agr_duration_months=agr_duration_months,
                total_agreement_periods=total_agreement_periods,
                total_net=total_net,
                total_profit=total_profit,
                discountable_net=discountable_net,
                sub_period_metrics=sub_period_metrics,
            )
        else:
            impact = self.calculate_fixed_benefit_margin_impact(
                benefit_cost=benefit.cost,
                total_agreement_periods=total_agreement_periods,
                hist_periods_count=hist_periods_count,
                total_net=total_net,
                total_profit=total_profit,
                sub_period_metrics=sub_period_metrics,
            )

        cme = impact['cme']
        past_cost = impact['past_cost']
        simulated_net_margin = impact['simulated_net_margin']
        historic_margin = impact['historic_margin']
        avg_period_margin = impact['avg_period_margin']
        avg_hist_period_margin = impact['avg_hist_period_margin']

        relevant_class_ids = set(participating_class_ids)
        if is_discount and not apply_discount_to_all_classes:
            relevant_class_ids.update(clean_discount_class_ids)

        all_customer_margins = self.customer_margin_model.objects.filter(customer_id=customer_id)
        min_margins = (
            all_customer_margins.filter(product_class_id__in=participating_class_ids)
            if participating_class_ids else all_customer_margins
        )
        max_required_margin = Decimal('0.00')
        if min_margins.exists():
            max_required_margin = max(m.min_margin_percentage for m in min_margins)

        classes_qs = self.product_class_model.objects.filter(id__in=relevant_class_ids)
        classes_map = {c.id: c for c in classes_qs}
        customer_margins_map = {
            m.product_class_id: m.min_margin_percentage
            for m in all_customer_margins
        }

        discounted_class_set = set(clean_discount_class_ids)

        def class_receives_discount(cid: str) -> bool:
            return bool(is_discount and (apply_discount_to_all_classes or cid in discounted_class_set))

        def evaluate_single_class(cid: str, sales_qs: QuerySet) -> dict[str, Any]:
            c_sales = sales_qs.filter(product_class_id=cid)
            c_totals = c_sales.aggregate(net=Sum('net_amount'), profit=Sum('profit'))
            c_net = c_totals['net'] or Decimal('0.00')
            c_profit = c_totals['profit'] or Decimal('0.00')
            has_disc = class_receives_discount(cid)
            eff_profit = c_profit - (c_net * pct_ratio) if (is_pct_discount and has_disc) else c_profit
            c_period_margin = (eff_profit / c_net * Decimal('100.0')) if c_net > 0 else Decimal('0.00')

            c_sub_margins = []
            for p_start, p_end in sub_periods:
                p_c_sales = c_sales.filter(sale_date__gte=p_start, sale_date__lte=p_end)
                p_c_totals = p_c_sales.aggregate(net=Sum('net_amount'), profit=Sum('profit'))
                p_c_net = p_c_totals['net'] or Decimal('0.00')
                p_c_profit = p_c_totals['profit'] or Decimal('0.00')
                if p_c_net > 0:
                    p_eff = p_c_profit - (p_c_net * pct_ratio) if (is_pct_discount and has_disc) else p_c_profit
                    c_sub_margins.append((p_eff / p_c_net) * Decimal('100.0'))

            c_avg_period_margin = (sum(c_sub_margins) / len(c_sub_margins)) if c_sub_margins else Decimal('0.00')
            min_m = customer_margins_map.get(cid, Decimal('0.00'))

            c_is_valid = True
            c_volatility = False
            if c_net > 0 and min_m > 0:
                if c_period_margin >= min_m:
                    c_is_valid = True
                elif c_avg_period_margin >= min_m:
                    c_is_valid = False
                    c_volatility = True
                else:
                    c_is_valid = False

            return {
                'min_margin': min_m,
                'total_net': c_net,
                'total_profit': c_profit,
                'period_margin': c_period_margin,
                'avg_period_margin': c_avg_period_margin,
                'has_sales': (c_net > 0),
                'is_valid': c_is_valid,
                'volatility_alert': c_volatility,
                'has_discount': has_disc,
            }

        mandatory_items = [c for c in participating_classes_data if c.get('is_mandatory')]
        complementary_items = [c for c in participating_classes_data if not c.get('is_mandatory')]

        mandatory_breakdown = []
        for item in mandatory_items:
            cid = str(item.get('product_class_id'))
            pc = classes_map.get(cid)
            pc_name = (pc.name if pc and pc.name else cid).title()
            req_tgt = Decimal(str(item.get('required_target') or '0'))
            metrics = evaluate_single_class(cid, sales)
            mandatory_breakdown.append({
                'product_class_id': cid,
                'product_class_name': pc_name,
                'is_mandatory': True,
                'required_target': req_tgt,
                **metrics,
            })

        complementary_breakdown = []
        comp_class_ids = [str(item.get('product_class_id')) for item in complementary_items if item.get('product_class_id')]

        for item in complementary_items:
            cid = str(item.get('product_class_id'))
            pc = classes_map.get(cid)
            pc_name = (pc.name if pc and pc.name else cid).title()
            metrics = evaluate_single_class(cid, sales)
            complementary_breakdown.append({
                'product_class_id': cid,
                'product_class_name': pc_name,
                'is_mandatory': False,
                **metrics,
                'is_most_restrictive': False,
            })

        most_restrictive_class = None
        most_restrictive_min_margin = Decimal('0.00')
        if complementary_breakdown:
            highest_min = max(c['min_margin'] for c in complementary_breakdown)
            most_restrictive_min_margin = highest_min
            for c in complementary_breakdown:
                if c['min_margin'] == highest_min and highest_min > Decimal('0.00') and not most_restrictive_class:
                    c['is_most_restrictive'] = True
                    most_restrictive_class = c
            if not most_restrictive_class and complementary_breakdown:
                most_restrictive_class = complementary_breakdown[0]

        comp_sales = sales.filter(product_class_id__in=comp_class_ids) if comp_class_ids else sales.none()
        comp_totals = comp_sales.aggregate(net=Sum('net_amount'), profit=Sum('profit'))
        comp_net = comp_totals['net'] or Decimal('0.00')
        comp_profit = comp_totals['profit'] or Decimal('0.00')
        comp_disc_ids = comp_class_ids if apply_discount_to_all_classes else [cid for cid in comp_class_ids if cid in discounted_class_set]
        if is_pct_discount and comp_disc_ids:
            comp_disc_sales = comp_sales.filter(product_class_id__in=comp_disc_ids)
            comp_disc_net = max(Decimal('0.00'), comp_disc_sales.aggregate(d_net=Sum('net_amount'))['d_net'] or Decimal('0.00'))
            comp_eff_profit = comp_profit - (comp_disc_net * pct_ratio)
        else:
            comp_disc_sales = comp_sales.none()
            comp_eff_profit = comp_profit
        comp_period_margin = (comp_eff_profit / comp_net * Decimal('100.0')) if comp_net > 0 else Decimal('0.00')

        comp_sub_margins = []
        for p_start, p_end in sub_periods:
            p_comp_sales = comp_sales.filter(sale_date__gte=p_start, sale_date__lte=p_end)
            p_comp_totals = p_comp_sales.aggregate(net=Sum('net_amount'), profit=Sum('profit'))
            p_comp_net = p_comp_totals['net'] or Decimal('0.00')
            p_comp_profit = p_comp_totals['profit'] or Decimal('0.00')
            if p_comp_net > 0:
                if is_pct_discount and comp_disc_ids:
                    p_cd_net = max(
                        Decimal('0.00'),
                        comp_disc_sales.filter(sale_date__gte=p_start, sale_date__lte=p_end).aggregate(d_net=Sum('net_amount'))['d_net'] or Decimal('0.00')
                    )
                    p_comp_eff = p_comp_profit - (p_cd_net * pct_ratio)
                else:
                    p_comp_eff = p_comp_profit
                comp_sub_margins.append((p_comp_eff / p_comp_net) * Decimal('100.0'))

        comp_avg_period_margin = (sum(comp_sub_margins) / len(comp_sub_margins)) if comp_sub_margins else Decimal('0.00')

        comp_is_valid = True
        comp_volatility = False
        if comp_net > 0 and most_restrictive_min_margin > 0:
            if comp_period_margin >= most_restrictive_min_margin:
                comp_is_valid = True
            elif comp_avg_period_margin >= most_restrictive_min_margin:
                comp_is_valid = False
                comp_volatility = True
            else:
                comp_is_valid = False

        complementary_pool = {
            'count': len(complementary_breakdown),
            'classes': complementary_breakdown,
            'most_restrictive_class': most_restrictive_class,
            'most_restrictive_min_margin': most_restrictive_min_margin,
            'total_net': comp_net,
            'total_profit': comp_profit,
            'period_margin': comp_period_margin,
            'avg_period_margin': comp_avg_period_margin,
            'has_sales': (comp_net > 0),
            'is_valid': comp_is_valid,
            'volatility_alert': comp_volatility,
        }

        discount_classes_breakdown = []
        discount_class_names = []
        if is_discount and not apply_discount_to_all_classes and clean_discount_class_ids:
            participating_set = set(participating_class_ids)
            for cid in clean_discount_class_ids:
                pc = classes_map.get(cid)
                pc_name = (pc.name if pc and pc.name else cid).title()
                discount_class_names.append(pc_name)
                metrics = evaluate_single_class(cid, all_customer_sales)
                discount_classes_breakdown.append({
                    'product_class_id': cid,
                    'product_class_name': pc_name,
                    'in_participating': (cid in participating_set) or (not participating_class_ids),
                    'estimated_discount': (max(Decimal('0.00'), metrics['total_net']) * pct_ratio) if is_pct_discount else Decimal('0.00'),
                    **metrics,
                })

        growth_projected_totals = []
        if growth_val_dec > 0 and growth_frequency:
            try:
                g_delta = PeriodicityChoices(growth_frequency).get_relativedelta()
            except Exception:
                g_delta = relativedelta(months=1)
            curr_target = global_target_dec
            for _ in range(total_agreement_periods):
                growth_projected_totals.append(curr_target)
                curr_target = curr_target * (Decimal('1.00') + (growth_val_dec / Decimal('100.00')))

        failed_mandatory = [c for c in mandatory_breakdown if c['has_sales'] and not c['is_valid'] and not c['volatility_alert']]
        volatile_mandatory = [c for c in mandatory_breakdown if c['volatility_alert']]
        failed_comp = bool(comp_class_ids and comp_net > 0 and most_restrictive_min_margin > 0 and not comp_is_valid and not comp_volatility)
        volatile_comp = comp_volatility
        failed_discount_extra = [
            c for c in discount_classes_breakdown
            if not c['in_participating'] and c['has_sales'] and c['min_margin'] > 0 and not c['is_valid'] and not c['volatility_alert']
        ]
        volatile_discount_extra = [
            c for c in discount_classes_breakdown
            if not c['in_participating'] and c['volatility_alert']
        ]

        overall_is_valid = True
        overall_volatility = False

        if total_net > 0 and max_required_margin > 0 and simulated_net_margin < max_required_margin:
            if avg_period_margin >= max_required_margin:
                overall_is_valid = False
                overall_volatility = True
            else:
                overall_is_valid = False
        elif failed_mandatory or failed_comp or failed_discount_extra:
            overall_is_valid = False
        elif volatile_mandatory or volatile_comp or volatile_discount_extra:
            overall_is_valid = False
            overall_volatility = True

        result_data = {
            'avg_period_margin': avg_period_margin,
            'total_profit': total_profit,
            'total_net': total_net,
            'past_cost': past_cost,
            'cme': cme,
            'has_partial_periods': has_partial_periods,
            'duration_months': hist_months,
            'periodicity_months': periodicity_months,
            'historic_margin': historic_margin,
            'avg_hist_period_margin': avg_hist_period_margin,
            'benefit_cost': benefit.cost,
            'benefit_name': benefit.name,
            'benefit_type': benefit.benefit_type,
            'benefit_display_value': benefit.display_value,
            'is_discount': is_discount,
            'is_percentage_discount': is_pct_discount,
            'discount_pct': discount_pct,
            'discount_application_mode': effective_discount_mode,
            'discount_application_mode_display': dict(DiscountApplicationModeChoices.choices).get(effective_discount_mode, ''),
            'apply_discount_to_all_classes': apply_discount_to_all_classes,
            'discount_class_names': discount_class_names,
            'discount_classes_breakdown': discount_classes_breakdown,
            'has_extra_discount_classes': any(not c['in_participating'] for c in discount_classes_breakdown),
            'discountable_net': discountable_net,
            'avg_monthly_discountable_sales': impact['avg_monthly_discountable_sales'],
            'estimated_monthly_discount': impact['estimated_monthly_discount'],
            'estimated_total_discount': impact['estimated_total_discount'],
            'simulated_total_periods': total_agreement_periods,
            'participating_classes_count': len(participating_class_ids),
            'traffic_light': get_traffic_light_status(simulated_net_margin),
            'hist_traffic_light': get_traffic_light_status(historic_margin),
            'is_seller': self.is_seller,
            'simulated_margin': simulated_net_margin,
            'min_margin': max_required_margin,
            'amortized_benefit_cost': cme,
            'mandatory_breakdown': mandatory_breakdown,
            'has_mandatory': len(mandatory_breakdown) > 0,
            'complementary_pool': complementary_pool,
            'has_complementary': len(complementary_breakdown) > 0,
            'most_restrictive_class_name': most_restrictive_class['product_class_name'] if most_restrictive_class else None,
            'most_restrictive_min_margin': most_restrictive_min_margin,
            'failed_mandatory_count': len(failed_mandatory),
            'failed_complementary': failed_comp,
            'is_valid': overall_is_valid,
            'volatility_alert': overall_volatility,
        }

        return overall_is_valid, simulated_net_margin, max_required_margin, overall_volatility, result_data


    def get_assigned_advisor_name(self, route: Route | None, target_date: date | None = None) -> str:
        """
        retrieves the full name of the sales advisor assigned to a route on a target date.
        receives a route instance or none and an optional date, returning a formatted name or empty string.
        """
        if not route:
            return ""

        check_date = target_date or timezone.localdate()

        active_assign = (
            RouteAssignment.objects.filter(route=route, date_start__lte=check_date)
            .filter(Q(date_end__isnull=True) | Q(date_end__gte=check_date))
            .order_by('-date_start')
            .select_related('employee__user')
            .first()
        )

        if not active_assign:
            active_assign = (
                RouteAssignment.objects.filter(route=route)
                .order_by('-date_start')
                .select_related('employee__user')
                .first()
            )

        if active_assign and active_assign.employee and active_assign.employee.user:
            u = active_assign.employee.user
            full_name = f"{u.first_name} {u.last_name}".strip()
            if not full_name:
                full_name = u.get_full_name() or u.username
            return full_name.title()

        return ""

    def generate_random_doc_id(self) -> str:
        """
        generates a unique five-character uppercase alphanumeric folio for an agreement.
        takes no arguments and returns a string verified not to exist in the database.
        """
        while True:
            candidate = ''.join(random.choices(string.ascii_uppercase + string.digits, k=5))
            if not self.agreement_model.objects.filter(doc_id=candidate).exists():
                return candidate

    def generate_agreement_preview(
        self,
        form_data: dict | None = None,
        classes_data: list[dict] | None = None,
        **kwargs,
    ) -> dict[str, Any]:
        """
        builds the seven-clause contract preview and projected consumption matrix for an agreement.
        receives customer, benefit, dates, targets, and discount scope, returning the preview context dictionary.
        raises serviceerror or commercialbenefitnotfound when customer, benefit, or dates are invalid.
        """
        data = dict(form_data or {})
        data.update(kwargs)
        if classes_data is None:
            classes_data = data.get('participating_classes_data') or []

        customer_id = data.get('customer_id')
        benefit_id = data.get('benefit_id')
        agreement_type = data.get('agreement_type', AgreementTypeChoices.SHORT_TERM)
        evaluation_mode = data.get('evaluation_mode', EvaluationModeChoices.PERIODIC)
        start_date_str = data.get('start_date')
        end_date_str = data.get('end_date')
        target_frequency = data.get('target_frequency', PeriodicityChoices.MONTHLY)
        growth_frequency = data.get('growth_frequency', '')
        discount_application_mode = data.get('discount_application_mode') or ''
        raw_apply_all = data.get('apply_discount_to_all_classes', True)
        if isinstance(raw_apply_all, str):
            apply_discount_to_all_classes = raw_apply_all.strip().lower() not in ('false', '0', 'no', '')
        else:
            apply_discount_to_all_classes = bool(raw_apply_all)
        discount_class_ids = [
            str(cid).strip() for cid in (data.get('discount_class_ids') or []) if str(cid).strip()
        ]
        
        doc_id = data.get('doc_id')
        if doc_id and str(doc_id).strip():
            doc_id = str(doc_id).strip().upper()
        else:
            doc_id = self.generate_random_doc_id()

        try:
            global_target_amount = Decimal(str(data.get('global_target_amount') or '0'))
            penalty_amount = Decimal(str(data.get('penalty_amount') or '0'))
            growth_value = Decimal(str(data.get('growth_value') or '0'))
        except Exception:
            global_target_amount = Decimal('0.00')
            penalty_amount = Decimal('0.00')
            growth_value = Decimal('0.00')

        customer = Customer.objects.filter(pk=customer_id).first()
        if not customer:
            raise ServiceError("El cliente seleccionado no existe.")
        benefit = self.benefit_model.objects.filter(pk=benefit_id).first()
        if not benefit:
            raise CommercialBenefitNotFound("El beneficio comercial seleccionado no existe.")

        start_date = parse_month_input(start_date_str)
        end_date = parse_month_input(end_date_str, is_end=True)

        if not start_date or not end_date:
            raise ServiceError("Las fechas de inicio y fin son obligatorias.")
        if end_date < start_date:
            raise ServiceError("La fecha de fin del convenio no puede ser anterior a la fecha de inicio.")

        delta_agr = relativedelta(end_date + timedelta(days=1), start_date)
        duration_months = delta_agr.years * 12 + delta_agr.months
        total_periods = get_periods_count(start_date, end_date, target_frequency)

        if target_frequency in (PeriodicityChoices.AT_END, 'end'):
            freq_delta = relativedelta(end_date + timedelta(days=1), start_date)
            target_freq_display = 'al término'
        else:
            try:
                freq_delta = PeriodicityChoices(target_frequency).get_relativedelta()
                target_freq_display = PeriodicityChoices(target_frequency).label
            except Exception:
                freq_delta = relativedelta(months=1)
                target_freq_display = '1 mes'

        tf_clean = str(target_frequency or '').lower().strip()
        if tf_clean in ('end', 'at_end') or target_frequency == PeriodicityChoices.AT_END:
            frequency_phrase = 'al término del convenio'
            is_end_frequency = True
        elif tf_clean in ('1m', 'monthly'):
            frequency_phrase = 'cada mes'
            is_end_frequency = False
        elif tf_clean.endswith('m') and tf_clean[:-1].isdigit():
            frequency_phrase = f"cada {tf_clean[:-1]} meses"
            is_end_frequency = False
        elif tf_clean in ('1y', '12m', 'annual'):
            frequency_phrase = 'cada año (12 meses)'
            is_end_frequency = False
        elif tf_clean == '1w':
            frequency_phrase = 'cada semana'
            is_end_frequency = False
        elif tf_clean.endswith('w') and tf_clean[:-1].isdigit():
            frequency_phrase = f"cada {tf_clean[:-1]} semanas"
            is_end_frequency = False
        elif tf_clean == '1d':
            frequency_phrase = 'cada día'
            is_end_frequency = False
        elif tf_clean.endswith('d') and tf_clean[:-1].isdigit():
            frequency_phrase = f"cada {tf_clean[:-1]} días"
            is_end_frequency = False
        else:
            frequency_phrase = f"cada {target_freq_display.lower()}"
            is_end_frequency = False

        growth_freq_display = ''
        g_delta = None
        if growth_value > 0 and growth_frequency:
            try:
                g_delta = PeriodicityChoices(growth_frequency).get_relativedelta()
                growth_freq_display = PeriodicityChoices(growth_frequency).label
            except Exception:
                g_delta = None

        
        route = None
        route_id = data.get('route_id')
        if route_id:
            route = Route.objects.filter(pk=route_id).first()
        if not route and customer:
            today = timezone.localdate()
            assignment = CustomerAssignment.objects.filter(
                customer=customer,
                start_date__lte=today
            ).filter(
                Q(end_date__isnull=True) | Q(end_date__gte=today)
            ).select_related('route').first()
            if not assignment:
                assignment = CustomerAssignment.objects.filter(
                    customer=customer,
                    end_date__isnull=True
                ).select_related('route').first()
            if not assignment:
                assignment = CustomerAssignment.objects.filter(
                    customer=customer
                ).order_by('-start_date').select_related('route').first()
            if assignment:
                route = assignment.route

        
        advisor_name = self.get_assigned_advisor_name(route, target_date=start_date)

        
        mandatory_classes = []
        complementary_classes = []
        mandatory_sum_base = Decimal('0.00')

        for item in classes_data:
            pc_id = item.get('product_class_id')
            pc = ProductClass.objects.filter(pk=pc_id).first()
            if not pc:
                continue

            is_mandatory = bool(item.get('is_mandatory'))
            try:
                req_t = Decimal(str(item.get('required_target') or '0'))
            except Exception:
                req_t = Decimal('0.00')

            row_info = {
                'product_class': pc,
                'is_mandatory': is_mandatory,
                'required_target': req_t,
            }

            if is_mandatory and req_t > 0:
                mandatory_classes.append(row_info)
                mandatory_sum_base += req_t
            else:
                complementary_classes.append(row_info)

        complementary_base = max(Decimal('0.00'), global_target_amount - mandatory_sum_base)

        
        period_columns = []
        current_start = start_date
        growth_multiplier = Decimal('1.00')
        next_growth_date = start_date + g_delta if (g_delta and growth_value > 0) else None

        for p_num in range(1, total_periods + 1):
            while next_growth_date and current_start >= next_growth_date:
                growth_multiplier *= (Decimal('1.00') + (growth_value / Decimal('100.00')))
                next_growth_date += g_delta

            current_end = current_start + freq_delta - relativedelta(days=1)
            if current_end > end_date:
                current_end = end_date

            p_global_target = (global_target_amount * growth_multiplier).quantize(Decimal('0.01'))
            p_mandatory_classes = []
            p_mandatory_sum = Decimal('0.00')

            for mc in mandatory_classes:
                p_mc_target = (mc['required_target'] * growth_multiplier).quantize(Decimal('0.01'))
                p_mandatory_classes.append({
                    'class_name': mc['product_class'].name.title(),
                    'target': p_mc_target,
                })
                p_mandatory_sum += p_mc_target

            p_comp_target = max(Decimal('0.00'), p_global_target - p_mandatory_sum)

            pct_growth_str = f"+{growth_value}%" if (growth_multiplier > 1) else ""

            period_columns.append({
                'number': p_num,
                'start_date': current_start,
                'end_date': current_end,
                'global_target': p_global_target,
                'mandatory_classes': p_mandatory_classes,
                'complementary_target': p_comp_target,
                'growth_pct_str': pct_growth_str,
            })

            current_start = current_start + freq_delta

        total_accumulated_target = sum(p['global_target'] for p in period_columns)

        is_discount = bool(benefit and benefit.is_discount)
        is_percentage_discount = bool(benefit and benefit.is_percentage_discount)
        is_fixed_discount = bool(benefit and benefit.is_fixed_discount)

        if is_discount:
            if not discount_application_mode:
                discount_application_mode = DiscountApplicationModeChoices.PERIODIC
            discount_classes = (
                [] if apply_discount_to_all_classes
                else list(self.product_class_model.objects.filter(id__in=discount_class_ids).order_by('name', 'id'))
            )
            if discount_application_mode == DiscountApplicationModeChoices.AT_END:
                discount_mode_phrase = 'al finalizar la vigencia del convenio'
            else:
                discount_mode_phrase = f"por cada periodo de evaluación ({frequency_phrase})"
            if apply_discount_to_all_classes:
                discount_scope_phrase = 'todas las clases de producto'
            elif discount_classes:
                discount_scope_phrase = 'las clases específicas: ' + ', '.join(pc.name.title() for pc in discount_classes)
            else:
                discount_scope_phrase = 'las clases de producto específicas seleccionadas'
        else:
            discount_application_mode = ''
            apply_discount_to_all_classes = True
            discount_classes = []
            discount_mode_phrase = ''
            discount_scope_phrase = ''

        if is_percentage_discount:
            clause_2_text = (
                f"La empresa se compromete a otorgar a favor del cliente {customer.name if customer else ''} "
                f"un descuento comercial del {benefit.cost:,.2f}% ('{benefit.name}'), aplicable {discount_mode_phrase} "
                f"sobre {discount_scope_phrase}, sujeto al cabal y estricto cumplimiento de los consumos y cuotas pactadas en el presente instrumento."
            )
            clause_7_text = (
                "En caso de no cubrirse las cuotas pactadas o de negativa de pago de penalizaciones, la empresa podrá suspender o revocar de pleno derecho "
                "el descuento porcentual otorgado y exigir el cargo compensatorio por los descuentos ya aplicados. "
                "Las partes ratifican el presente instrumento sin mediar vicio en el consentimiento, sometiéndose expresamente a los tribunales de Guadalajara, Jalisco."
            )
        elif is_fixed_discount:
            clause_2_text = (
                f"La empresa se compromete a otorgar a favor del cliente {customer.name if customer else ''} "
                f"un descuento comercial fijo de ${benefit.cost:,.2f} MXN ('{benefit.name}'), aplicable {discount_mode_phrase} "
                f"sobre {discount_scope_phrase}, sujeto al cabal y estricto cumplimiento de los consumos y cuotas pactadas en el presente instrumento."
            )
            clause_7_text = (
                "En caso de no cubrirse las cuotas pactadas o de negativa de pago de penalizaciones, la empresa podrá suspender o revocar de pleno derecho "
                "el descuento fijo otorgado y exigir el cargo compensatorio por los importes ya aplicados. "
                "Las partes ratifican el presente instrumento sin mediar vicio en el consentimiento, sometiéndose expresamente a los tribunales de Guadalajara, Jalisco."
            )
        else:
            clause_2_text = (
                f"La empresa se compromete a otorgar a favor del cliente {customer.name if customer else ''} "
                f"el beneficio comercial consistente en '{benefit.name if benefit else ''}' "
                f"({benefit.get_benefit_type_display() if benefit else ''}), "
                f"con valor de referencia de ${benefit.cost:,.2f} MXN, sujeto al cabal y estricto cumplimiento de los consumos y cuotas pactadas en el presente instrumento."
            )
            clause_7_text = (
                "En caso de no cubrirse las cuotas pactadas o de negativa de pago de penalizaciones, el cliente se compromete a cubrir el valor comercial íntegro del bien otorgado, "
                "o autoriza expresamente la restitución o embargo del beneficio otorgado. "
                "Las partes ratifican el presente instrumento sin mediar vicio en el consentimiento, sometiéndose expresamente a los tribunales de Guadalajara, Jalisco."
            )

        clauses = [
            {
                'number': 1,
                'citation': '[1]',
                'title': 'CLÁUSULA PRIMERA [1] — VIGENCIA Y PERIODOS DE EVALUACIÓN',
                'text': (
                    f"El presente convenio tendrá una vigencia improrrogable del {start_date.strftime('%m/%Y')} al {end_date.strftime('%m/%Y')}. "
                    + (
                        f"El periodo total comprende {duration_months} meses con desglose de metas periódicas ({frequency_phrase}) como guía y seguimiento de comportamiento, realizándose la evaluación definitiva y eventual penalización al término del convenio sobre el monto acumulado."
                        if evaluation_mode == EvaluationModeChoices.AT_END else
                        f"El periodo total comprende {duration_months} meses divididos en {total_periods} periodo(s) de evaluación con frecuencia {frequency_phrase}."
                    )
                ),
            },
            {
                'number': 2,
                'citation': '[2]',
                'title': 'CLÁUSULA SEGUNDA [2] — OBJETO Y ENTREGA DEL BENEFICIO COMERCIAL',
                'text': clause_2_text,
            },
            {
                'number': 3,
                'citation': '[3]',
                'title': 'CLÁUSULA TERCERA [3] — CUOTA PERIÓDICA, META GLOBAL Y CONSUMO COMPROMETIDO',
                'text': (
                    (
                        f"El cliente se obliga a mantener una cuota de compras netas de ${global_target_amount:,.2f} MXN {frequency_phrase} como guía de comportamiento, "
                        f"alcanzando un acumulado total comprometido de ${total_accumulated_target:,.2f} MXN durante los {duration_months} meses de vigencia del contrato ({total_periods} periodos en total), evaluable al término del convenio. "
                        if evaluation_mode == EvaluationModeChoices.AT_END else
                        f"El cliente se obliga a mantener una cuota de compras netas base de ${global_target_amount:,.2f} MXN por cada periodo de evaluación ({frequency_phrase}), "
                        f"alcanzando un acumulado total comprometido de ${total_accumulated_target:,.2f} MXN durante los {duration_months} meses de vigencia del contrato ({total_periods} periodo(s) en total). "
                    )
                    + (
                        f"Asimismo, se estipula una tasa de crecimiento proyectada del {growth_value}% con periodicidad {growth_freq_display.lower()} sobre las cuotas subsecuentes."
                        if growth_value > 0 and growth_freq_display else
                        "No se establece incremento porcentual a las cuotas durante la vigencia del convenio."
                    )
                ),
            },
            {
                'number': 4,
                'citation': '[4]',
                'title': 'CLÁUSULA CUARTA [4] — CONDICIONES DE CRÉDITO Y PLAZOS DE PAGO',
                'text': (
                    f"El otorgamiento del beneficio está condicionado a que el cliente mantenga su cuenta corriente sin adeudos vencidos, "
                    f"respetando el plazo de pago concedido de {customer.credit_days if customer and customer.credit_days else 0} días de crédito. "
                    f"Cualquier morosidad facultará a la empresa para suspender o rescindir de pleno derecho el beneficio comercial."
                ),
            },
            {
                'number': 5,
                'citation': '[5]',
                'title': 'CLÁUSULA QUINTA [5] — LÍNEAS DE PRODUCTO, CLASES OBLIGATORIAS Y COMPLEMENTARIAS',
                'text': (
                    (
                        f"De la cuota establecida, las siguientes clases de producto se fijan como OBLIGATORIAS: "
                        + ", ".join([f"{mc['product_class'].name.title()} (${mc['required_target']:,.2f} MXN)" for mc in mandatory_classes])
                        + f"; el remanente de ${complementary_base:,.2f} MXN podrá ser cubierto indistintamente con las clases participantes complementarias: "
                        + ", ".join([cc['product_class'].name.title() for cc in complementary_classes])
                        if mandatory_classes else
                        f"La totalidad de la cuota podrá ser cubierta indistintamente con cualquiera de las líneas y clases comerciales participantes seleccionadas: "
                        + ", ".join([cc['product_class'].name.title() for cc in complementary_classes])
                    )
                    + ". Todas las compras se computan en compras netas antes de IVA."
                ),
            },
            {
                'number': 6,
                'citation': '[6]',
                'title': 'CLÁUSULA SEXTA [6] — FACTURACIÓN POR PENALIZACIÓN DE INCUMPLIMIENTO',
                'text': (
                    (
                        f"En caso de que el cliente no alcance el 100% de la cuota global acumulada comprometida de ${total_accumulated_target:,.2f} MXN al término de la vigencia del convenio, "
                        f"se generará y emitirá una factura por concepto de penalización por la cantidad de ${penalty_amount:,.2f} MXN "
                        f"que el cliente se obliga incondicionalmente a liquidar dentro de los plazos comerciales acordados."
                        if (evaluation_mode == EvaluationModeChoices.AT_END or is_end_frequency or total_periods == 1) else
                        f"En caso de que el cliente no alcance el 100% de la cuota pactada en cualquiera de los periodos de evaluación ({frequency_phrase}), "
                        f"se generará y emitirá una factura por concepto de penalización por la cantidad de ${penalty_amount:,.2f} MXN por cada periodo no cubierto, "
                        f"que el cliente se obliga incondicionalmente a liquidar dentro de los plazos comerciales acordados."
                    )
                    if penalty_amount > 0 else
                    "El incumplimiento de la meta pactada facultará a la empresa para revocar el beneficio comercial sin responsabilidad adicional."
                ),
            },
            {
                'number': 7,
                'citation': '[7]',
                'title': 'CLÁUSULA SÉPTIMA [7] — RESTITUCIÓN, EMBARGO, VALIDEZ Y JURISDICCIÓN',
                'text': clause_7_text,
            },
        ]

        matrix_periods = []
        for p in period_columns:
            growth_pct = Decimal('0.0')
            if p['growth_pct_str']:
                try:
                    growth_pct = Decimal(p['growth_pct_str'].replace('+', '').replace('%', ''))
                except Exception:
                    growth_pct = Decimal('0.0')
            matrix_periods.append({
                'period_number': p['number'],
                'start_date': p['start_date'],
                'end_date': p['end_date'],
                'target_amount': p['global_target'],
                'growth_pct': growth_pct,
            })

        mandatory_rows = []
        for mc in mandatory_classes:
            pc = mc['product_class']
            targets = []
            for p in period_columns:
                matching = next((item['target'] for item in p['mandatory_classes'] if item['class_name'] == pc.name.title()), Decimal('0.00'))
                targets.append(matching)
            mandatory_rows.append({
                'product_class': pc,
                'targets': targets,
                'total_class_target': sum(targets),
            })

        complementary_row = None
        if complementary_classes or not mandatory_classes:
            comp_targets = [p['complementary_target'] for p in period_columns]
            complementary_row = {
                'targets': comp_targets,
                'total_complementary_target': sum(comp_targets),
            }

        projection_matrix = {
            'periods': matrix_periods,
            'mandatory_rows': mandatory_rows,
            'complementary_row': complementary_row,
            'complementary_classes_names': [cc['product_class'].name.title() for cc in complementary_classes],
            'grand_total_target': total_accumulated_target,
        }

        return {
            'customer': customer,
            'benefit': benefit,
            'route': route,
            'advisor_name': advisor_name,
            'doc_id': doc_id,
            'agreement_type_display': dict(AgreementTypeChoices.choices).get(agreement_type, agreement_type),
            'start_date': start_date,
            'end_date': end_date,
            'duration_months': duration_months,
            'total_periods': total_periods,
            'target_frequency': target_frequency,
            'target_freq_display': target_freq_display,
            'target_frequency_name': target_freq_display,
            'frequency_phrase': frequency_phrase,
            'is_end_frequency': is_end_frequency,
            'global_target_amount': global_target_amount,
            'total_accumulated_target': total_accumulated_target,
            'penalty_amount': penalty_amount,
            'growth_value': growth_value,
            'growth_freq_display': growth_freq_display,
            'mandatory_classes': mandatory_classes,
            'complementary_classes': complementary_classes,
            'mandatory_sum_base': mandatory_sum_base,
            'complementary_base': complementary_base,
            'period_columns': period_columns,
            'clauses': clauses,
            'projection_matrix': projection_matrix,
            'today': timezone.localdate(),
            'evaluation_mode': evaluation_mode,
            'evaluation_mode_display': dict(EvaluationModeChoices.choices).get(evaluation_mode, evaluation_mode),
            'is_discount': is_discount,
            'is_percentage_discount': is_percentage_discount,
            'is_fixed_discount': is_fixed_discount,
            'discount_application_mode': discount_application_mode,
            'discount_application_mode_display': dict(DiscountApplicationModeChoices.choices).get(discount_application_mode, ''),
            'discount_mode_phrase': discount_mode_phrase,
            'apply_discount_to_all_classes': apply_discount_to_all_classes,
            'discount_classes': discount_classes,
            'discount_classes_names': [pc.name.title() for pc in discount_classes],
            'discount_scope_phrase': discount_scope_phrase,
        }

    @transaction.atomic
    def create_customer_agreement(
        self,
        customer_id: str | None = None,
        benefit_id: int | None = None,
        agreement_type: str = AgreementTypeChoices.SHORT_TERM,
        evaluation_mode: str = EvaluationModeChoices.PERIODIC,
        discount_application_mode: str | None = None,
        apply_discount_to_all_classes: bool | None = None,
        discount_class_ids: list[str] | None = None,
        start_date: Any = None,
        end_date: Any = None,
        global_target_amount: Decimal | None = None,
        target_frequency: str = PeriodicityChoices.MONTHLY,
        growth_value: Decimal = Decimal('0.00'),
        growth_frequency: str | None = None,
        penalty_amount: Decimal = Decimal('0.00'),
        related_doc: Any = None,
        signed: bool = False,
        benefit_already_provided: bool = False,
        doc_id: str | None = None,
        participating_classes_data: list[dict[str, Any]] | None = None,
        margin_warning_accepted: bool = False,
        user: Any = None,
        data: dict[str, Any] | None = None,
        targets_data: list[dict[str, Any]] | None = None,
        **kwargs,
    ) -> CustomerAgreement:
        """
        creates a commercial agreement along with class targets, discount classes, and evaluation periods.
        receives customer, benefit, dates, targets, and discount settings, returning the saved agreement instance.
        raises permissionserror, commercialbenefitnotfound, or serviceerror on unauthorized or invalid data.
        """
        user = user or self.user
        payload = dict(data or {})
        payload.update(kwargs)
        if customer_id is not None:
            payload['customer_id'] = customer_id
        if benefit_id is not None:
            payload['benefit_id'] = benefit_id
        if agreement_type is not None:
            payload['agreement_type'] = agreement_type
        if evaluation_mode is not None:
            payload['evaluation_mode'] = evaluation_mode
        if discount_application_mode is not None:
            payload['discount_application_mode'] = discount_application_mode
        if apply_discount_to_all_classes is not None:
            payload['apply_discount_to_all_classes'] = apply_discount_to_all_classes
        if discount_class_ids is not None:
            payload['discount_class_ids'] = discount_class_ids
        if start_date is not None:
            payload['start_date'] = start_date
        if end_date is not None:
            payload['end_date'] = end_date
        if global_target_amount is not None:
            payload['global_target_amount'] = global_target_amount
        if target_frequency is not None:
            payload['target_frequency'] = target_frequency
        if growth_value is not None:
            payload['growth_value'] = growth_value
        if growth_frequency is not None:
            payload['growth_frequency'] = growth_frequency
        if penalty_amount is not None:
            payload['penalty_amount'] = penalty_amount
        if related_doc is not None:
            payload['related_doc'] = related_doc
        if signed is not None:
            payload['signed'] = signed
        if benefit_already_provided is not None:
            payload['benefit_already_provided'] = benefit_already_provided
        if doc_id is not None:
            payload['doc_id'] = doc_id

        actual_targets = targets_data or participating_classes_data or payload.get('participating_classes_data') or []
        targets_data = actual_targets
        data = payload

        customer_id = data['customer_id']
        customers_service = CustomersService(user=user)
        if not customers_service.get_allowed_customers(can_view=True).filter(pk=customer_id).exists():
            raise PermissionsError(f"No tienes permiso para generar convenios para el cliente {customer_id}.")

        customer = Customer.objects.filter(pk=customer_id).first()
        if not customer:
            raise ServiceError("El cliente seleccionado no existe.")
        benefit = self.benefit_model.objects.filter(pk=data.get('benefit_id')).first()
        if not benefit:
            raise CommercialBenefitNotFound("El beneficio comercial seleccionado no existe.")
        if not benefit.is_active:
            raise ServiceError("El beneficio comercial seleccionado no está activo.")

        if benefit.is_discount:
            effective_discount_mode = data.get('discount_application_mode') or DiscountApplicationModeChoices.PERIODIC
            if effective_discount_mode not in DiscountApplicationModeChoices.values:
                effective_discount_mode = DiscountApplicationModeChoices.PERIODIC
            raw_apply_all = data.get('apply_discount_to_all_classes', True)
            if isinstance(raw_apply_all, str):
                effective_apply_all = raw_apply_all.strip().lower() not in ('false', '0', 'no', '')
            else:
                effective_apply_all = bool(raw_apply_all)
            clean_discount_class_ids = list(dict.fromkeys(
                str(cid).strip() for cid in (data.get('discount_class_ids') or []) if str(cid).strip()
            ))
            if not effective_apply_all and not clean_discount_class_ids:
                raise ServiceError("Debes seleccionar al menos una clase de producto para aplicar el descuento específico.")
            if not effective_apply_all and clean_discount_class_ids:
                existing_discount_ids = set(
                    self.product_class_model.objects.filter(pk__in=clean_discount_class_ids).values_list('pk', flat=True)
                )
                missing_discount_ids = [cid for cid in clean_discount_class_ids if cid not in existing_discount_ids]
                if missing_discount_ids:
                    raise ServiceError(f"Las siguientes clases de producto para descuento no existen: {', '.join(missing_discount_ids)}.")
        else:
            effective_discount_mode = ''
            effective_apply_all = True
            clean_discount_class_ids = []

        route_id = data.get('route_id')
        route = Route.objects.filter(pk=route_id).first() if route_id else None
        if not route:
            today = timezone.localdate()
            assignment = CustomerAssignment.objects.filter(
                customer=customer,
                start_date__lte=today
            ).filter(
                Q(end_date__isnull=True) | Q(end_date__gte=today)
            ).select_related('route').first()
            if not assignment:
                assignment = CustomerAssignment.objects.filter(
                    customer=customer,
                    end_date__isnull=True
                ).select_related('route').first()
            if not assignment:
                assignment = CustomerAssignment.objects.filter(
                    customer=customer
                ).order_by('-start_date').select_related('route').first()
            if assignment:
                route = assignment.route

        if not route:
            raise ServiceError("No se pudo determinar una ruta activa para asociar al convenio.")

        start_date = parse_month_input(data['start_date'])
        end_date = parse_month_input(data.get('end_date'), is_end=True)

        if not start_date or not end_date:
            raise ServiceError("Fechas de inicio y fin requeridas.")
        if end_date < start_date:
            raise ServiceError("La fecha de fin del convenio no puede ser anterior a la fecha de inicio.")

        doc_id = data.get('doc_id')
        if doc_id and str(doc_id).strip():
            doc_id = str(doc_id).strip().upper()
            if self.agreement_model.objects.filter(doc_id=doc_id).exists():
                raise ServiceError(f"El folio de convenio '{doc_id}' ya existe en el sistema. Ingrese un folio diferente.")
        else:
            doc_id = self.generate_random_doc_id()

        agreement = self.agreement_model.objects.create(
            customer=customer,
            route=route,
            benefit=benefit,
            doc_id=doc_id,
            agreement_type=data.get('agreement_type', AgreementTypeChoices.SHORT_TERM),
            evaluation_mode=data.get('evaluation_mode', EvaluationModeChoices.PERIODIC),
            discount_application_mode=effective_discount_mode,
            apply_discount_to_all_classes=effective_apply_all,
            start_date=start_date,
            end_date=end_date,
            global_target_amount=Decimal(str(data.get('global_target_amount') or '0')),
            target_frequency=data.get('target_frequency', PeriodicityChoices.MONTHLY),
            penalty_amount=Decimal(str(data.get('penalty_amount') or '0')),
            growth_value=Decimal(str(data.get('growth_value') or '0')),
            growth_frequency=data.get('growth_frequency') or '',
            related_doc=data.get('related_doc'),
            signed=bool(data.get('signed', False)),
            benefit_already_provided=bool(data.get('benefit_already_provided', False)),
            margin_warning_accepted=margin_warning_accepted,
            created_by=user,
        )

        if not effective_apply_all and clean_discount_class_ids:
            agreement.discount_classes.set(clean_discount_class_ids)

        created_targets = []
        for td in targets_data:
            pc_id = td.get('product_class_id')
            if not pc_id:
                continue
            is_mand = bool(td.get('is_mandatory'))
            req_t = Decimal(str(td.get('required_target') or '0'))
            created_targets.append(
                self.class_target_model.objects.create(
                    agreement=agreement,
                    product_class_id=pc_id,
                    required_target=req_t,
                    is_mandatory=is_mand,
                )
            )

        total_periods = get_periods_count(start_date, end_date, agreement.target_frequency)
        if benefit.is_percentage_discount:
            amortized_cost = Decimal('0.00')
        else:
            amortized_cost = (benefit.cost / Decimal(str(total_periods))).quantize(Decimal('0.01')) if total_periods > 0 else Decimal('0.00')

        if agreement.target_frequency in (PeriodicityChoices.AT_END, 'end'):
            freq_delta = relativedelta(end_date + timedelta(days=1), start_date)
        else:
            try:
                freq_delta = PeriodicityChoices(agreement.target_frequency).get_relativedelta()
            except Exception:
                freq_delta = relativedelta(months=1)

        g_delta = None
        if agreement.growth_value > 0 and agreement.growth_frequency:
            try:
                g_delta = PeriodicityChoices(agreement.growth_frequency).get_relativedelta()
            except Exception:
                g_delta = None

        current_start = start_date
        growth_multiplier = Decimal('1.00')
        next_growth_date = start_date + g_delta if g_delta else None

        is_at_end = (agreement.evaluation_mode == EvaluationModeChoices.AT_END) and (total_periods > 1)
        total_accumulated_target = Decimal('0.00')
        accumulated_class_targets = {ct.product_class_id: Decimal('0.00') for ct in created_targets}

        for p_num in range(1, total_periods + 1):
            while next_growth_date and current_start >= next_growth_date:
                growth_multiplier *= (Decimal('1.00') + (agreement.growth_value / Decimal('100.00')))
                next_growth_date += g_delta

            current_end = current_start + freq_delta - relativedelta(days=1)
            if current_end > end_date:
                current_end = end_date

            p_global_target = (agreement.global_target_amount * growth_multiplier).quantize(Decimal('0.01'))
            total_accumulated_target += p_global_target

            period = self.evaluation_period_model.objects.create(
                agreement=agreement,
                period_number=p_num,
                start_date=current_start,
                end_date=current_end,
                expected_global_target=p_global_target,
                status=PeriodStatusChoices.PENDING,
                amortized_benefit_cost=amortized_cost,
                is_informative=is_at_end,
            )

            for ct in created_targets:
                class_target_amt = (ct.required_target * growth_multiplier).quantize(Decimal('0.01'))
                accumulated_class_targets[ct.product_class_id] += class_target_amt
                self.period_class_result_model.objects.create(
                    evaluation_period=period,
                    product_class=ct.product_class,
                    expected_class_target=class_target_amt,
                )

            current_start = current_start + freq_delta

        if is_at_end:
            closing_period = self.evaluation_period_model.objects.create(
                agreement=agreement,
                period_number=total_periods + 1,
                start_date=start_date,
                end_date=end_date,
                expected_global_target=total_accumulated_target,
                status=PeriodStatusChoices.PENDING,
                amortized_benefit_cost=Decimal('0.00'),
                is_informative=False,
                observations="Corte final acumulado del convenio.",
            )
            for ct in created_targets:
                self.period_class_result_model.objects.create(
                    evaluation_period=closing_period,
                    product_class=ct.product_class,
                    expected_class_target=accumulated_class_targets.get(ct.product_class_id, Decimal('0.00')),
                )

        return agreement

    @transaction.atomic
    def update_agreement_execution(
        self,
        *,
        pk: int | str,
        signed: Optional[bool] = None,
        benefit_already_provided: Optional[bool] = None,
        file_obj: Any = None,
        related_doc: Any = None,
    ) -> CustomerAgreement:
        """
        updates the signed flag, benefit delivery flag, and attached document of an agreement.
        receives agreement id and optional execution fields, returning the updated agreement instance.
        raises permissionserror or customeragreementnotfound if unauthorized or missing.
        """
        if not self.can_edit_agreement:
            raise PermissionsError("No tienes permiso para modificar el convenio ni su documentación.")

        agreement = self.read_agreement(pk)
        update_fields = ['updated_at']

        if signed is not None:
            agreement.signed = bool(signed)
            update_fields.append('signed')

        if benefit_already_provided is not None:
            agreement.benefit_already_provided = bool(benefit_already_provided)
            update_fields.append('benefit_already_provided')

        doc = file_obj if file_obj is not None else related_doc
        if doc is not None:
            agreement.related_doc = doc
            update_fields.append('related_doc')

        agreement.save(update_fields=list(set(update_fields)))
        return agreement

    def update_agreement_document(self, *, pk: int | str, file_obj: Any = None, related_doc: Any = None) -> CustomerAgreement:
        """
        replaces only the scanned document attached to an existing commercial agreement.
        receives agreement id and file object, returning the updated agreement instance.
        raises validationerror if no file is provided or permissionserror if unauthorized.
        """
        doc = file_obj if file_obj is not None else related_doc
        if not doc:
            raise ValidationError("No se proporcionó ningún archivo para actualizar.")

        return self.update_agreement_execution(pk=pk, file_obj=doc)

    def queue_agreement_document_upload(
        self,
        *,
        agreement: Optional[CustomerAgreement] = None,
        pk: int | str | None = None,
        file_obj: Any = None,
    ) -> GeneratedReport:
        """
        stages an uploaded agreement file on shared disk and enqueues background storage persistence.
        receives an agreement or its id and a file object, returning the pending tracking report.
        raises permissionserror, validationerror, or serviceerror if unauthorized, empty, or queueing fails.
        """
        if not self.can_edit_agreement:
            raise PermissionsError("No tienes permiso para adjuntar documentos a este convenio.")

        target_agreement = agreement if agreement is not None else self.read_agreement(pk)
        if not file_obj:
            raise ValidationError("No se proporcionó ningún archivo para subir.")

        temp_dir = os.path.join(settings.MEDIA_ROOT, 'temp_agreement_docs')
        os.makedirs(temp_dir, exist_ok=True)

        orig_filename = os.path.basename(getattr(file_obj, 'name', '') or '') or f"convenio_{target_agreement.doc_id}.pdf"
        ext = os.path.splitext(orig_filename)[1].lower() or '.pdf'
        temp_filename = f"{uuid.uuid4().hex}{ext}"
        temp_file_path = os.path.join(temp_dir, temp_filename)

        total_bytes = 0
        try:
            if hasattr(file_obj, 'seek'):
                try:
                    file_obj.seek(0)
                except Exception:
                    pass
            with open(temp_file_path, 'wb+') as dest:
                if hasattr(file_obj, 'chunks'):
                    for chunk in file_obj.chunks():
                        dest.write(chunk)
                        total_bytes += len(chunk)
                else:
                    raw = file_obj.read()
                    if isinstance(raw, str):
                        raw = raw.encode('utf-8')
                    dest.write(raw)
                    total_bytes += len(raw)
        except Exception as exc:
            if os.path.exists(temp_file_path):
                try:
                    os.remove(temp_file_path)
                except Exception:
                    pass
            raise ServiceError(f"Error al almacenar temporalmente el documento: {str(exc)}")

        if total_bytes <= 0:
            if os.path.exists(temp_file_path):
                try:
                    os.remove(temp_file_path)
                except Exception:
                    pass
            raise ValidationError("El archivo proporcionado se encuentra vacío.")

        report = GeneratedReport.objects.create(
            user=self.user,
            title=f"Documento de convenio: {target_agreement.doc_id}",
            module_name="customer_agreements",
            file=None,
            file_size=total_bytes,
            status=GeneratedReport.Status.PENDING,
            filters={
                'agreement_id': target_agreement.pk,
                'doc_id': target_agreement.doc_id,
                'filename': orig_filename,
                'temp_file_path': temp_file_path,
            },
        )

        try:
            async_task(
                'apps.customers.tasks.upload_agreement_document_task',
                target_agreement.pk,
                temp_file_path,
                orig_filename,
                report.id,
            )
        except Exception as exc:
            if os.path.exists(temp_file_path):
                try:
                    os.remove(temp_file_path)
                except Exception:
                    pass
            report.status = GeneratedReport.Status.FAILED
            report.error_message = f"No se pudo encolar la subida del documento: {str(exc)}"
            report.completed_at = timezone.now()
            report.is_seen = False
            report.save()
            raise ServiceError(f"No se pudo encolar la subida del documento: {str(exc)}")

        return report

    def queue_agreements_evaluation(
        self,
        *,
        agreement_id: int | str | None = None,
        include_all: bool = True,
    ) -> tuple[GeneratedReport, bool]:
        """
        receives an optional agreement identifier and an include_all flag to enqueue background period evaluation.
        returns a tuple with the tracking generated report and a boolean indicating whether a new task was queued.
        raises permissionserror or serviceerror if the user lacks full access or task queueing fails.
        """
        if not self.has_full_access:
            raise PermissionsError("No tienes permiso para evaluar los convenios comerciales.")

        scope_key = f"agreement_{agreement_id}" if agreement_id else "all"
        existing_pending = GeneratedReport.objects.filter(
            module_name="customer_agreements_evaluation",
            status=GeneratedReport.Status.PENDING,
            filters__scope=scope_key,
        ).first()
        if existing_pending:
            return existing_pending, False

        title = (
            f"Evaluación de convenio #{agreement_id}"
            if agreement_id
            else "Evaluación masiva de convenios comerciales"
        )
        report = GeneratedReport.objects.create(
            user=self.user,
            title=title,
            module_name="customer_agreements_evaluation",
            file=None,
            file_size=0,
            status=GeneratedReport.Status.PENDING,
            filters={
                'scope': scope_key,
                'agreement_id': agreement_id,
                'include_all': bool(include_all),
            },
        )

        try:
            async_task(
                'apps.customers.tasks.evaluate_customer_agreements_task',
                self.user.pk,
                report.id,
                agreement_id,
                bool(include_all),
            )
        except Exception as exc:
            report.status = GeneratedReport.Status.FAILED
            report.error_message = f"No se pudo encolar la evaluación de convenios: {str(exc)}"
            report.completed_at = timezone.now()
            report.is_seen = False
            report.save()
            raise ServiceError(f"No se pudo encolar la evaluación de convenios: {str(exc)}")

        return report, True

    def evaluate_pending_periods(
        self,
        agreement_id: int | str | None = None,
        pk: int | str | None = None,
        include_all: bool = False,
    ) -> tuple[int, int]:
        """
        receives an optional agreement identifier and an include_all flag to evaluate periods against real sales.
        returns a tuple with the number of updated evaluation periods and distinct affected agreements.
        raises databaseerror if querying sales transactions or bulk updating evaluation records fails.
        """
        target_agreement_id = agreement_id or pk
        today = timezone.localdate()
        limit_date = today - timedelta(days=45)

        periods_qs = self.evaluation_period_model.objects.select_related(
            'agreement',
            'agreement__benefit',
        ).prefetch_related(
            'agreement__class_targets',
            'agreement__discount_classes',
            'class_results',
        )

        if target_agreement_id:
            periods_qs = periods_qs.filter(agreement_id=target_agreement_id)
        elif include_all:
            periods_qs = periods_qs.filter(
                agreement_id__in=self.get_allowed_agreements().values('pk')
            )
        else:
            periods_qs = periods_qs.filter(
                agreement__start_date__lte=today
            ).filter(
                Q(agreement__end_date__isnull=True) | Q(agreement__end_date__gte=limit_date)
            ).filter(
                Q(status=PeriodStatusChoices.PENDING) | Q(end_date__gte=limit_date)
            )

        periods = list(periods_qs)
        if not periods:
            return 0, 0

        customer_ids = set()
        min_date = None
        max_date = None

        for p in periods:
            customer_ids.add(p.agreement.customer_id)
            if min_date is None or p.start_date < min_date:
                min_date = p.start_date
            if max_date is None or p.end_date > max_date:
                max_date = p.end_date

        sales_data = (
            self.sale_transaction_model.objects.filter(
                customer_id__in=customer_ids,
                sale_date__gte=min_date,
                sale_date__lte=max_date,
            )
            .values('customer_id', 'sale_date', 'product_class_id')
            .annotate(
                net_amount=Sum('net_amount'),
                profit=Sum('profit'),
            )
            .order_by()
        )

        sales_by_customer = {}
        for row in sales_data:
            cid = row['customer_id']
            if cid not in sales_by_customer:
                sales_by_customer[cid] = []
            sales_by_customer[cid].append(row)

        agreements_affected = set()
        periods_to_update = []
        class_results_to_update = []

        for period in periods:
            agreement = period.agreement
            agreements_affected.add(agreement.id)

            c_sales = sales_by_customer.get(agreement.customer_id, [])
            p_sales = [
                s for s in c_sales
                if period.start_date <= s['sale_date'] <= period.end_date
            ]

            total_net = sum((s['net_amount'] or Decimal('0.00')) for s in p_sales)
            total_profit = sum((s['profit'] or Decimal('0.00')) for s in p_sales)
            period.achieved_global_sales = total_net

            sales_by_class = {}
            for s in p_sales:
                cls_id = s['product_class_id']
                sales_by_class[cls_id] = sales_by_class.get(cls_id, Decimal('0.00')) + (s['net_amount'] or Decimal('0.00'))

            targets_by_class = {
                t.product_class_id: t for t in agreement.class_targets.all()
            }

            achieved_mandatory = True
            for cr in period.class_results.all():
                cls_id = cr.product_class_id
                c_net = sales_by_class.get(cls_id, Decimal('0.00'))
                cr.achieved_class_sales = c_net
                class_results_to_update.append(cr)

                tgt = targets_by_class.get(cls_id)
                if tgt and tgt.is_mandatory:
                    if c_net < cr.expected_class_target:
                        achieved_mandatory = False

            achieved_global = (period.achieved_global_sales >= period.expected_global_target)

            if period.is_informative:
                if achieved_global and achieved_mandatory:
                    period.status = PeriodStatusChoices.ACHIEVED
                    period.observations = "Seguimiento de comportamiento: meta mensual alcanzada."
                else:
                    if today <= period.end_date:
                        period.status = PeriodStatusChoices.PENDING
                        period.observations = "Seguimiento en curso."
                    else:
                        period.status = PeriodStatusChoices.FAILED
                        period.observations = "Seguimiento de comportamiento concluido sin alcanzar meta sugerida. Sin penalización (corte al término)."
                period.penalty_applied = False
            else:
                if achieved_global and achieved_mandatory:
                    period.status = PeriodStatusChoices.ACHIEVED
                    period.penalty_applied = False
                    period.observations = "Objetivo global y metas obligatorias alcanzadas."
                else:
                    if today <= period.end_date:
                        period.status = PeriodStatusChoices.PENDING
                        period.penalty_applied = False
                        period.observations = "En progreso. Aún no se alcanza la meta."
                    else:
                        period.status = PeriodStatusChoices.FAILED
                        period.penalty_applied = True
                        period.observations = "Periodo vencido sin alcanzar objetivo global o metas obligatorias."

            if agreement.benefit.is_percentage_discount:
                pct_ratio = agreement.benefit.cost / Decimal('100.0')
                if agreement.apply_discount_to_all_classes:
                    discountable_sales = total_net
                else:
                    discount_class_ids = {dc.pk for dc in agreement.discount_classes.all()}
                    discountable_sales = sum(
                        (s['net_amount'] or Decimal('0.00'))
                        for s in p_sales
                        if s['product_class_id'] in discount_class_ids
                    )
                effective_discountable_sales = max(Decimal('0.00'), discountable_sales)
                period.amortized_benefit_cost = (effective_discountable_sales * pct_ratio).quantize(Decimal('0.01'))

            if period.penalty_applied:
                period.period_profit = total_profit
            else:
                period.period_profit = total_profit - period.amortized_benefit_cost

            if total_net > 0:
                calc_margin = (period.period_profit / total_net) * Decimal('100.00')
                if calc_margin > Decimal('999.99'):
                    period.period_margin = Decimal('999.99')
                elif calc_margin < Decimal('-999.99'):
                    period.period_margin = Decimal('-999.99')
                else:
                    period.period_margin = calc_margin.quantize(Decimal('0.01'))
            else:
                period.period_margin = Decimal('0.00')

            periods_to_update.append(period)

        with transaction.atomic():
            if class_results_to_update:
                self.period_class_result_model.objects.bulk_update(
                    class_results_to_update,
                    ['achieved_class_sales'],
                    batch_size=500,
                )

            if periods_to_update:
                self.evaluation_period_model.objects.bulk_update(
                    periods_to_update,
                    [
                        'achieved_global_sales',
                        'amortized_benefit_cost',
                        'status',
                        'penalty_applied',
                        'observations',
                        'period_profit',
                        'period_margin',
                    ],
                    batch_size=500,
                )

        return len(periods_to_update), len(agreements_affected)


class CustomerAgreementsStats:
    def __init__(self, service: Optional[CustomerAgreementsService] = None, agreements_service: Optional[CustomerAgreementsService] = None):
        self.service = service or agreements_service

    def stats(self, qs: Optional[QuerySet] = None) -> dict[str, Any]:
        """
        computes aggregate agreement metrics excluding informative tracking periods from target and sales totals.
        receives an optional agreements queryset and returns counts, committed target, and overall compliance.
        """
        base_qs = qs if qs is not None else (self.service.read_agreements() if self.service else CustomerAgreement.objects.none())

        today = timezone.localdate()
        agg = base_qs.aggregate(
            total_agreements=Count('pk', distinct=True),
            unique_customers=Count('customer_id', distinct=True),
            active_agreements=Count('pk', filter=Q(start_date__lte=today, end_date__gte=today), distinct=True),
            expired_agreements=Count('pk', filter=Q(end_date__lt=today), distinct=True),
            upcoming_agreements=Count('pk', filter=Q(start_date__gt=today), distinct=True),
            total_target=Sum('global_target_amount'),
            total_penalties=Sum('penalty_amount'),
        )

        total_agreements = agg['total_agreements'] or 0
        unique_customers = agg['unique_customers'] or 0
        active_agreements = agg['active_agreements'] or 0
        expired_agreements = agg['expired_agreements'] or 0
        upcoming_agreements = agg['upcoming_agreements'] or 0
        total_target = agg['total_target'] or Decimal('0.00')
        total_penalties = agg['total_penalties'] or Decimal('0.00')

        period_agg = AgreementEvaluationPeriod.objects.filter(
            agreement_id__in=base_qs.values('pk'),
            is_informative=False,
        ).aggregate(
            total_expected=Sum('expected_global_target'),
            total_achieved=Sum('achieved_global_sales'),
        )
        total_expected_target = period_agg['total_expected'] or Decimal('0.00')
        total_achieved_sales = period_agg['total_achieved'] or Decimal('0.00')

        overall_compliance_pct = Decimal('0.00')
        if total_expected_target > 0:
            overall_compliance_pct = (total_achieved_sales / total_expected_target) * Decimal('100.00')

        return {
            'total_agreements': total_agreements,
            'unique_customers': unique_customers,
            'active_agreements': active_agreements,
            'expired_agreements': expired_agreements,
            'upcoming_agreements': upcoming_agreements,
            'total_expected_target': total_expected_target,
            'total_achieved_sales': total_achieved_sales,
            'overall_compliance_pct': overall_compliance_pct,
            'total_count': total_agreements,
            'active_count': active_agreements,
            'inactive_count': expired_agreements,
            'total_target': total_target,
            'total_penalties': total_penalties,
        }


@dataclass
class CustomerAgreementsExports:
    agreements_service: CustomerAgreementsService

    def _resolve_global_target(
        self,
        agreement: CustomerAgreement,
        periods: list[AgreementEvaluationPeriod],
    ) -> Decimal:
        """
        receives a customer agreement and its ordered evaluation periods list.
        returns the global committed target using the closing period for at_end agreements or the period sum otherwise.
        raises no errors and falls back to global_target_amount when no periods exist.
        """
        non_informative = [p for p in periods if not p.is_informative]
        if agreement.evaluation_mode == EvaluationModeChoices.AT_END:
            closing_period = non_informative[-1] if non_informative else (periods[-1] if periods else None)
            if closing_period is not None:
                return closing_period.expected_global_target or Decimal('0.00')
            return agreement.global_target_amount or Decimal('0.00')

        target_periods = non_informative or periods
        if not target_periods:
            return agreement.global_target_amount or Decimal('0.00')
        return sum((p.expected_global_target or Decimal('0.00')) for p in target_periods)

    def _build_export_rows(self, qs: Optional[QuerySet] = None) -> list[dict[str, Any]]:
        """
        receives an optional filtered customer agreements queryset.
        returns a list of dictionaries containing global agreement metrics and class restricted sales to date.
        raises databaseerror if querying agreements, class targets, or sales transactions fails.
        """
        base_qs = qs if qs is not None else self.agreements_service.read_agreements()
        agreements = list(
            base_qs.select_related('customer', 'benefit', 'route')
            .prefetch_related(None)
            .prefetch_related(
                Prefetch(
                    'class_targets',
                    queryset=AgreementClassTarget.objects.select_related('product_class').order_by(
                        'product_class__name', 'product_class_id'
                    ),
                ),
                Prefetch(
                    'evaluation_periods',
                    queryset=AgreementEvaluationPeriod.objects.order_by('period_number'),
                ),
            )
        )
        if not agreements:
            return []

        today = timezone.localdate()
        is_seller = self.agreements_service.is_seller

        customer_ids = set()
        min_date = None
        max_date = None
        effective_windows: dict[int, tuple[date | None, date | None]] = {}

        for agreement in agreements:
            start_d = agreement.start_date
            end_d = min(agreement.end_date, today) if agreement.end_date else today
            effective_windows[agreement.pk] = (start_d, end_d)
            if start_d and end_d and start_d <= end_d:
                customer_ids.add(agreement.customer_id)
                if min_date is None or start_d < min_date:
                    min_date = start_d
                if max_date is None or end_d > max_date:
                    max_date = end_d

        sales_by_customer: dict[str, list[dict[str, Any]]] = {}
        if customer_ids and min_date and max_date:
            sales_data = (
                self.agreements_service.sale_transaction_model.objects.filter(
                    customer_id__in=customer_ids,
                    sale_date__gte=min_date,
                    sale_date__lte=max_date,
                )
                .values('customer_id', 'sale_date', 'product_class_id')
                .annotate(net_amount=Sum('net_amount'))
                .order_by()
            )
            for row in sales_data:
                cid = row['customer_id']
                sales_by_customer.setdefault(cid, []).append(row)

        rows: list[dict[str, Any]] = []
        for agreement in agreements:
            class_targets = list(agreement.class_targets.all())
            periods = list(agreement.evaluation_periods.all())

            participating_ids = {ct.product_class_id for ct in class_targets}
            participating_names = sorted(
                {(ct.product_class.name or ct.product_class_id).title() for ct in class_targets}
            )
            complementary_names = sorted(
                {
                    (ct.product_class.name or ct.product_class_id).title()
                    for ct in class_targets
                    if not ct.is_mandatory
                }
            )
            mandatory_names = sorted(
                {
                    (ct.product_class.name or ct.product_class_id).title()
                    for ct in class_targets
                    if ct.is_mandatory
                }
            )

            start_d, eff_end = effective_windows[agreement.pk]
            net_sales_to_date = Decimal('0.00')
            if start_d and eff_end and start_d <= eff_end:
                for sale in sales_by_customer.get(agreement.customer_id, []):
                    if start_d <= sale['sale_date'] <= eff_end:
                        if not participating_ids or sale['product_class_id'] in participating_ids:
                            net_sales_to_date += sale['net_amount'] or Decimal('0.00')

            global_target = self._resolve_global_target(agreement, periods)
            compliance_ratio = (
                float(net_sales_to_date / global_target)
                if global_target > 0
                else 0.0
            )

            benefit_name = (agreement.benefit.name or '').title()
            if agreement.benefit.is_discount or not is_seller:
                benefit_label = f"{benefit_name} ({agreement.benefit.display_value})"
            else:
                benefit_label = benefit_name

            rows.append({
                'doc_id': agreement.doc_id or '',
                'customer_id': agreement.customer_id or '',
                'customer_name': (agreement.customer.name or '').title(),
                'benefit_label': benefit_label,
                'start_month': agreement.start_date.strftime('%Y-%m') if agreement.start_date else '',
                'end_month': agreement.end_date.strftime('%Y-%m') if agreement.end_date else '',
                'global_target': float(global_target.quantize(Decimal('0.01'))),
                'participating_classes': ', '.join(participating_names) if participating_names else 'Todas',
                'complementary_classes': ', '.join(complementary_names) if complementary_names else 'Ninguna',
                'mandatory_classes': ', '.join(mandatory_names) if mandatory_names else 'Ninguna',
                'net_sales_to_date': float(net_sales_to_date.quantize(Decimal('0.01'))),
                'compliance_ratio': compliance_ratio,
            })

        return rows

    def export_agreements_excel(self, *, qs: Optional[QuerySet] = None) -> io.BytesIO:
        """
        receives an optional filtered customer agreements queryset.
        returns a rewound bytesio buffer containing an openpyxl workbook with the global agreements summary.
        raises databaseerror or ioerror if queryset evaluation or workbook serialization fails.
        """
        export_rows = self._build_export_rows(qs=qs)

        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = "Convenios Comerciales"
        ws.views.sheetView[0].showGridLines = True

        header_fill = PatternFill(start_color="1E293B", end_color="1E293B", fill_type="solid")
        header_font = Font(name="Calibri", size=10, bold=True, color="FFFFFF")
        data_font = Font(name="Calibri", size=10)
        bold_data_font = Font(name="Calibri", size=10, bold=True)
        thin_side = Side(style='thin', color='CBD5E1')
        cell_border = Border(left=thin_side, right=thin_side, top=thin_side, bottom=thin_side)

        currency_format = '"$"#,##0.00'
        pct_format = '0.00%'

        headers = [
            "ID Convenio",
            "ID Cliente",
            "Nombre Cliente",
            "Beneficio Otorgado",
            "Mes Inicio",
            "Mes Fin",
            "Objetivo Global",
            "Clases Participantes",
            "Clases Complementarias",
            "Clases Obligatorias",
            "Venta Neta a la Fecha",
            "Alcance Global",
        ]

        for col_idx, header_text in enumerate(headers, start=1):
            cell = ws.cell(row=1, column=col_idx, value=header_text)
            cell.fill = header_fill
            cell.font = header_font
            cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
            cell.border = cell_border

        ws.row_dimensions[1].height = 26
        ws.freeze_panes = "A2"

        for row_idx, item in enumerate(export_rows, start=2):
            values = [
                (item['doc_id'], '@', "center", False, data_font),
                (item['customer_id'], '@', "center", False, data_font),
                (item['customer_name'], None, "left", False, data_font),
                (item['benefit_label'], None, "left", False, data_font),
                (item['start_month'], '@', "center", False, data_font),
                (item['end_month'], '@', "center", False, data_font),
                (item['global_target'], currency_format, "right", False, bold_data_font),
                (item['participating_classes'], None, "left", True, data_font),
                (item['complementary_classes'], None, "left", True, data_font),
                (item['mandatory_classes'], None, "left", True, data_font),
                (item['net_sales_to_date'], currency_format, "right", False, bold_data_font),
                (item['compliance_ratio'], pct_format, "right", False, bold_data_font),
            ]
            for col_idx, (val, num_fmt, align_h, wrap, font_obj) in enumerate(values, start=1):
                cell = ws.cell(row=row_idx, column=col_idx, value=val)
                cell.font = font_obj
                cell.border = cell_border
                cell.alignment = Alignment(horizontal=align_h, vertical="center", wrap_text=wrap)
                if num_fmt:
                    cell.number_format = num_fmt

        if export_rows:
            ws.auto_filter.ref = f"A1:{get_column_letter(len(headers))}{len(export_rows) + 1}"

        fixed_widths = {
            1: 15,
            2: 14,
            3: 32,
            4: 30,
            5: 13,
            6: 13,
            7: 18,
            8: 36,
            9: 34,
            10: 30,
            11: 22,
            12: 16,
        }
        for col_idx, width in fixed_widths.items():
            ws.column_dimensions[get_column_letter(col_idx)].width = width

        buffer = io.BytesIO()
        wb.save(buffer)
        buffer.seek(0)
        return buffer
