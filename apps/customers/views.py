from datetime import date, timedelta
from django.core.exceptions import ValidationError
from django.core.paginator import Paginator
from django.shortcuts import render, redirect
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.views.decorators.http import require_POST
from django.urls import reverse
from django.http import QueryDict, JsonResponse
from django.utils import timezone
from .exports import *

import json
from decimal import Decimal
from django.db.models import Q
from dateutil.relativedelta import relativedelta
from apps.core.models import GeneratedReport, PeriodicityChoices
from apps.products.models import ProductClass
from .models import (
    Customer,
    CommercialBenefit,
    CommercialBenefitTypeChoices,
    CustomerAgreement,
    AgreementTypeChoices,
    EvaluationModeChoices,
    DiscountApplicationModeChoices,
)
from .services.customer_agreements import parse_month_input

from .services import (
    CustomersService,
    CustomersStats,
    CustomerNotFound,
    PermissionsError,
    ServiceError,
    CustomerContactNotFound,
    AccountsReceivablesService,
    AccountsReceivablesStats,
    AccountsReceivableNotFound,
    CustomerAgreementsService,
    CustomerAgreementsStats,
    CustomerAgreementNotFound,
    CommercialBenefitNotFound,
    MarginValidationException,
)
from apps.mapser.models import CustomerGeoProfile
from .filters import CustomerFilter, AccountsReceivableFilter, CustomerProfileFilter, CustomerAgreementFilter
from .forms import (
    CustomerForm,
    CustomerAssignmentFormSet,
    CustomerClassMarginFormSet,
    CustomerGeoProfileForm,
    CustomerNoteForm,
    CustomerContactForm,
    CustomerAgreementCreateForm,
    CustomerAgreementDocumentForm,
    CommercialBenefitForm,
    CustomerVisitScheduleForm,
)
from apps.sales.services.sale_transactions import SaleTransactionsService
from apps.analytics.services.customer_kpis import CustomerProfileService

def _format_validation_error(e: ValidationError) -> str:
    if hasattr(e, 'message_dict'):
        msg_list = []
        for field, errs in e.message_dict.items():
            for err in errs:
                msg_list.append(str(err))
        return " ".join(msg_list)
    elif hasattr(e, 'messages'):
        return " ".join([str(m) for m in e.messages])
    return str(e)


@login_required
def customer_list_view(request):
    template = 'customers/customer_list.html'
    service = CustomersService(user=request.user)
    stats_service = CustomersStats(customers_service=service)

    available_actions = None
    if service.has_full_access:
        available_actions = 'customers/partials/customer_list__actions.html'

    customers_qs = service.read_customers()
    customer_filter = CustomerFilter(request.GET, queryset=customers_qs, request=request)
    customers_qs = customer_filter.qs

    paginator = Paginator(customers_qs, 100)
    page_number = request.GET.get('page', 1)
    page_obj = paginator.get_page(page_number)

    query_dict = request.GET.copy()
    if 'page' in query_dict:
        del query_dict['page']

    customers = page_obj.object_list
    kpis = stats_service.stats(qs=customers_qs)

    context = {
        'customers': customers,
        'kpis': kpis,
        'query_string': query_dict.urlencode(),
        'page_obj': page_obj,
        'available_actions': available_actions,
        'filter': customer_filter,
    }

    if request.htmx:
        target = request.headers.get('HX-Target')
        if target == 'customer-list-content':
            return render(request, 'customers/partials/customer_list_content.html', context)
        return render(request, 'customers/partials/customer_list_rows.html', context)

    return render(request, template, context)

@login_required
def customer_detail_view(request, pk: str):
    template = 'customers/customer_detail.html'
    service = CustomersService(user=request.user)

    try:
        customer = service.read_customer(pk=pk)
    except (CustomerNotFound, PermissionsError) as e:
        messages.error(request, str(e))
        return redirect('customers:customer_list_view')
    except Exception as e:
        messages.error(request, f"Ocurrió un error al cargar el cliente: {str(e)}")
        return redirect('customers:customer_list_view')

    tx_service = SaleTransactionsService(user=request.user)
    base_txs = tx_service.read_transactions_by_allowed_customers().filter(customer=customer)

    today = timezone.localdate()
    get_data = request.GET.copy()
    if 'date_start' not in get_data:
        get_data['date_start'] = date(today.year, 1, 1).strftime('%Y-%m-%d')
    if 'date_end' not in get_data:
        last_day_prev_month = date(today.year, today.month, 1) - timedelta(days=1)
        default_end = last_day_prev_month if today.month > 1 else today
        get_data['date_end'] = default_end.strftime('%Y-%m-%d')

    profile_filter = CustomerProfileFilter(get_data, queryset=base_txs, request=request)
    filtered_txs = profile_filter.qs

    ar_service = AccountsReceivablesService(user=request.user)
    base_ars = ar_service.read_ars_by_allowed_customers().filter(customer=customer)

    cleaned_data = profile_filter.form.cleaned_data if profile_filter.is_valid() else {}

    date_start_val = cleaned_data.get('date_start')
    date_end_val = cleaned_data.get('date_end')

    profile_service = CustomerProfileService(
        user=request.user,
        customer=customer,
        transactions_qs=filtered_txs,
        ars_qs=base_ars,
        cleaned_data=cleaned_data,
        date_start=date_start_val,
        date_end=date_end_val,
    )
    customer = profile_service.build_profile()

    available_actions = None
    can_edit_partially = service.can_edit_partially(customer=customer)
    if service.has_full_access or can_edit_partially:
        available_actions = 'customers/partials/customer_detail__actions.html'

    customer_notes = service.get_customer_notes(customer=customer)
    note_form = CustomerNoteForm()

    customer_contacts = service.get_customer_contacts(customer=customer)
    contact_form = CustomerContactForm()

    tx_query_dict = QueryDict(mutable=True)
    tx_query_dict['customer'] = customer.pk

    date_start_str = get_data.get('date_start')
    if date_start_str:
        tx_query_dict['date_from'] = date_start_str
    date_end_str = get_data.get('date_end')
    if date_end_str:
        tx_query_dict['date_to'] = date_end_str

    for key in ['product_class', 'product_category', 'route', 'business_unit', 'region', 'warehouse', 'product']:
        vals = get_data.getlist(key)
        if vals:
            tx_query_dict.setlist(key, vals)

    transactions_url = f"{reverse('sales:sale_transaction_list_view')}?{tx_query_dict.urlencode()}"

    agr_service = CustomerAgreementsService(user=request.user)
    customer_agreements = (
        agr_service.get_allowed_agreements()
        .filter(customer=customer)
        .select_related('benefit', 'route')
        .order_by('-start_date', '-id')
    )

    customer_visit_schedules = service.get_customer_visit_schedules(customer=customer)
    current_visit_schedule = service.get_current_visit_schedule(customer=customer)

    initial_visit_schedule = {'start_date': today}
    if current_visit_schedule:
        initial_visit_schedule.update({
            'periodicity': current_visit_schedule.periodicity,
            'visit_monday': current_visit_schedule.visit_monday,
            'visit_tuesday': current_visit_schedule.visit_tuesday,
            'visit_wednesday': current_visit_schedule.visit_wednesday,
            'visit_thursday': current_visit_schedule.visit_thursday,
            'visit_friday': current_visit_schedule.visit_friday,
            'visit_saturday': current_visit_schedule.visit_saturday,
            'visit_sunday': current_visit_schedule.visit_sunday,
            'notes': current_visit_schedule.notes,
        })
    visit_schedule_form = CustomerVisitScheduleForm(initial=initial_visit_schedule)

    context = {
        'customer': customer,
        'filter': profile_filter,
        'available_actions': available_actions,
        'transactions_url': transactions_url,
        'can_edit_customer': service.has_full_access,
        'can_edit_partially': can_edit_partially,
        'can_edit_geo_profile': can_edit_partially,
        'can_create_agreement': agr_service.has_full_access,
        'customer_notes': customer_notes,
        'note_form': note_form,
        'customer_contacts': customer_contacts,
        'contact_form': contact_form,
        'customer_agreements': customer_agreements,
        'customer_visit_schedules': customer_visit_schedules,
        'current_visit_schedule': current_visit_schedule,
        'visit_schedule_form': visit_schedule_form,
    }
    return render(request, template, context)

@login_required
def customer_create_view(request):
    template = 'customers/customer_form.html'
    service = CustomersService(user=request.user)

    if not service.has_full_access:
        messages.error(request, 'No tienes permisos para registrar clientes.')
        return redirect('customers:customer_list_view')

    if request.method == 'POST':
        form = CustomerForm(request.POST)
        assignments_formset = CustomerAssignmentFormSet(request.POST, prefix='assignments')
        class_margins_formset = CustomerClassMarginFormSet(request.POST, prefix='class_margins')
        geo_form = CustomerGeoProfileForm(request.POST)

        if (
            form.is_valid()
            and assignments_formset.is_valid()
            and class_margins_formset.is_valid()
            and geo_form.is_valid()
        ):
            try:
                assignments_data = [f.cleaned_data for f in assignments_formset if f.cleaned_data]
                class_margins_data = [f.cleaned_data for f in class_margins_formset if f.cleaned_data]
                geo_data = geo_form.cleaned_data if any(geo_form.cleaned_data.values()) else None

                new_customer = service.create_customer(
                    customer_data=form.cleaned_data,
                    assignments_data=assignments_data,
                    class_margins_data=class_margins_data,
                    geo_profile_data=geo_data,
                )
                messages.success(request, f'Cliente {new_customer.id} registrado correctamente.')
                next_url = request.GET.get('next') or request.POST.get('next')
                if next_url:
                    return redirect(next_url)
                return redirect('customers:customer_detail_view', new_customer.pk)

            except ValidationError as e:
                messages.error(request, _format_validation_error(e))
            except PermissionsError as e:
                messages.error(request, str(e))
                return redirect('customers:customer_list_view')

            except ServiceError as e:
                messages.error(request, str(e))

            except Exception as e:
                messages.error(request, f"Ocurrió un error inesperado al registrar: {str(e)}")
        else:
            messages.error(request, 'Por favor revisa los errores en el formulario.')
    else:
        form = CustomerForm()
        assignments_formset = CustomerAssignmentFormSet(prefix='assignments')
        class_margins_formset = CustomerClassMarginFormSet(prefix='class_margins')
        geo_form = CustomerGeoProfileForm()

    context = {
        'form': form,
        'assignments_formset': assignments_formset,
        'class_margins_formset': class_margins_formset,
        'geo_form': geo_form,
        'can_update_access': service.has_full_access,
        'can_edit_customer': True,
        'can_edit_partially': True,
        'can_edit_geo_profile': True,
        'updating': None,
    }
    return render(request, template, context)

@login_required
def customer_update_view(request, pk: str):
    template = 'customers/customer_form.html'
    service = CustomersService(user=request.user)

    try:
        customer_instance = service.read_customer(pk=pk)
    except CustomerNotFound:
        messages.error(request, "El cliente solicitado no existe.")
        return redirect('customers:customer_list_view')
    except PermissionsError:
        messages.error(request, "No tienes permisos para acceder a este cliente.")
        return redirect('customers:customer_list_view')
    except Exception as e:
        messages.error(request, str(e))
        return redirect('customers:customer_list_view')

    can_edit_full = service.has_full_access
    can_edit_partially = service.can_edit_partially(customer=customer_instance)

    if not can_edit_full and not can_edit_partially:
        messages.error(request, "No tienes permisos para actualizar este cliente ni su información.")
        return redirect('customers:customer_detail_view', pk=pk)

    geo_profile_instance = getattr(customer_instance, 'geo_profile', None)
    if not geo_profile_instance:
        geo_profile_instance = CustomerGeoProfile.objects.filter(customer=customer_instance).first()

    if request.method == 'POST':
        if not can_edit_full and can_edit_partially:
            # user with partial access: can edit customer geo profile
            geo_form = CustomerGeoProfileForm(request.POST, instance=geo_profile_instance)
            if geo_form.is_valid():
                try:
                    if geo_form.has_changed():
                        service.update_or_create_geo_profile(
                            customer=customer_instance,
                            geo_data=geo_form.cleaned_data,
                        )

                    messages.success(request, f"Datos del cliente {customer_instance.id} actualizados correctamente.")
                    return redirect('customers:customer_detail_view', pk=customer_instance.pk)
                except ValidationError as e:
                    messages.error(request, _format_validation_error(e))
                except ServiceError as e:
                    messages.error(request, str(e))
                except Exception as e:
                    messages.error(request, f"Ocurrió un error al actualizar: {str(e)}")
            else:
                messages.error(request, 'Por favor revisa los errores en el formulario.')

            form = CustomerForm(instance=customer_instance)
            assignments_formset = CustomerAssignmentFormSet(instance=customer_instance, prefix='assignments')
            class_margins_formset = CustomerClassMarginFormSet(instance=customer_instance, prefix='class_margins')

        else:
            # full access can edit customer, assignments, margins, geo profile
            form = CustomerForm(request.POST, instance=customer_instance)
            assignments_formset = CustomerAssignmentFormSet(
                request.POST, instance=customer_instance, prefix='assignments'
            )
            class_margins_formset = CustomerClassMarginFormSet(
                request.POST, instance=customer_instance, prefix='class_margins'
            )
            geo_form = CustomerGeoProfileForm(request.POST, instance=geo_profile_instance)

            if (
                form.is_valid()
                and assignments_formset.is_valid()
                and class_margins_formset.is_valid()
                and geo_form.is_valid()
            ):
                try:
                    assignments_data = [f.cleaned_data for f in assignments_formset if f.cleaned_data]
                    class_margins_data = [f.cleaned_data for f in class_margins_formset if f.cleaned_data]
                    geo_data = geo_form.cleaned_data

                    updated_customer = service.update_customer(
                        pk=pk,
                        customer_data=form.cleaned_data,
                        assignments_data=assignments_data,
                        class_margins_data=class_margins_data,
                        geo_profile_data=geo_data,
                    )
                    messages.success(request, f"Cliente {updated_customer.id} actualizado correctamente.")
                    return redirect('customers:customer_detail_view', updated_customer.pk)

                except ValidationError as e:
                    messages.error(request, _format_validation_error(e))
                except PermissionsError as e:
                    messages.error(request, str(e))
                    return redirect('customers:customer_list_view')
                except ServiceError as e:
                    messages.error(request, str(e))
                except Exception as e:
                    messages.error(request, f"Ocurrió un error inesperado al actualizar: {str(e)}")
            else:
                messages.error(request, 'Por favor revisa los errores en el formulario.')

    else:
        form = CustomerForm(instance=customer_instance)
        assignments_formset = CustomerAssignmentFormSet(
            instance=customer_instance, prefix='assignments'
        )
        class_margins_formset = CustomerClassMarginFormSet(
            instance=customer_instance, prefix='class_margins'
        )
        geo_form = CustomerGeoProfileForm(instance=geo_profile_instance)

    context = {
        'form': form,
        'assignments_formset': assignments_formset,
        'class_margins_formset': class_margins_formset,
        'geo_form': geo_form,
        'updating': customer_instance,
        'can_update_access': can_edit_full,
        'can_edit_customer': can_edit_full,
        'can_edit_partially': can_edit_partially,
        'can_edit_geo_profile': can_edit_partially,
    }
    return render(request, template, context)

@login_required
@require_POST
def customer_add_note_view(request, pk: str):
    """
    view for creating a new note on the customer logbook
    """
    service = CustomersService(user=request.user)
    try:
        customer = service.read_customer(pk=pk)
    except (CustomerNotFound, PermissionsError) as e:
        messages.error(request, str(e))
        return redirect('customers:customer_list_view')
    except Exception as e:
        messages.error(request, f"Ocurrió un error al cargar el cliente: {str(e)}")
        return redirect('customers:customer_list_view')

    if not service.can_edit_partially(customer):
        messages.error(request, "No tienes permisos para agregar notas a este cliente.")
        return redirect('customers:customer_detail_view', pk=pk)

    form = CustomerNoteForm(request.POST)
    if form.is_valid():
        try:
            service.add_customer_note(
                customer=customer,
                category=form.cleaned_data['category'],
                content=form.cleaned_data['content'],
                is_pinned=form.cleaned_data.get('is_pinned', False),
            )
            messages.success(request, "Nota registrada exitosamente en la bitácora del cliente.")
        except PermissionsError as e:
            messages.error(request, str(e))
        except Exception as e:
            messages.error(request, f"Error al guardar la nota: {str(e)}")
    else:
        messages.error(request, "Por favor completa el contenido de la nota.")

    return redirect('customers:customer_detail_view', pk=pk)

@login_required
@require_POST
def customer_set_visit_schedule_view(request, pk: str):
    """
    view for creating or updating a customer visit schedule from modal or detail
    """
    service = CustomersService(user=request.user)
    try:
        customer = service.read_customer(pk=pk)
    except (CustomerNotFound, PermissionsError) as e:
        messages.error(request, str(e))
        return redirect('customers:customer_list_view')
    except Exception as e:
        messages.error(request, f"Ocurrió un error al cargar el cliente: {str(e)}")
        return redirect('customers:customer_list_view')

    if not service.can_edit_partially(customer):
        messages.error(request, "No tienes permisos para modificar el esquema de visitas de este cliente.")
        return redirect('customers:customer_detail_view', pk=pk)

    form = CustomerVisitScheduleForm(request.POST)
    if form.is_valid():
        try:
            schedule = service.set_customer_visit_schedule(
                customer=customer,
                periodicity=form.cleaned_data.get('periodicity'),
                visit_monday=form.cleaned_data.get('visit_monday', False),
                visit_tuesday=form.cleaned_data.get('visit_tuesday', False),
                visit_wednesday=form.cleaned_data.get('visit_wednesday', False),
                visit_thursday=form.cleaned_data.get('visit_thursday', False),
                visit_friday=form.cleaned_data.get('visit_friday', False),
                visit_saturday=form.cleaned_data.get('visit_saturday', False),
                visit_sunday=form.cleaned_data.get('visit_sunday', False),
                start_date=form.cleaned_data.get('start_date'),
                end_date=form.cleaned_data.get('end_date'),
                notes=form.cleaned_data.get('notes', ''),
                close_previous=True,
            )
            messages.success(request, f"Esquema de visitas registrado: {schedule.summary}.")
        except PermissionsError as e:
            messages.error(request, str(e))
        except ValidationError as e:
            messages.error(request, _format_validation_error(e))
        except ServiceError as e:
            messages.error(request, str(e))
        except Exception as e:
            messages.error(request, f"Error al guardar el esquema de visitas: {str(e)}")
    else:
        err_msg = form.non_field_errors().as_text() or "; ".join([f"{f}: {e.as_text()}" for f, e in form.errors.items()])
        messages.error(request, f"Por favor revisa el formulario de visitas: {err_msg}")

    return redirect('customers:customer_detail_view', pk=pk)

@login_required
@require_POST
def customer_add_contact_view(request, pk: str):
    """
    view for creating a new contact for the customer
    """
    service = CustomersService(user=request.user)
    try:
        customer = service.read_customer(pk=pk)
    except (CustomerNotFound, PermissionsError) as e:
        messages.error(request, str(e))
        return redirect('customers:customer_list_view')
    except Exception as e:
        messages.error(request, f"Ocurrió un error al cargar el cliente: {str(e)}")
        return redirect('customers:customer_list_view')

    if not service.can_edit_partially(customer):
        messages.error(request, "No tienes permisos para agregar contactos a este cliente.")
        return redirect('customers:customer_detail_view', pk=pk)

    form = CustomerContactForm(request.POST)
    if form.is_valid():
        try:
            service.add_customer_contact(
                customer=customer,
                name=form.cleaned_data['name'],
                role=form.cleaned_data['role'],
                phone=form.cleaned_data.get('phone'),
                mobile=form.cleaned_data.get('mobile'),
                email=form.cleaned_data.get('email'),
                is_primary=form.cleaned_data.get('is_primary', False),
                notes=form.cleaned_data.get('notes'),
            )
            messages.success(request, f'Contacto "{form.cleaned_data["name"].title()}" agregado exitosamente.')
        except (PermissionsError, ValidationError) as e:
            messages.error(request, str(e))
        except Exception as e:
            messages.error(request, f"Error al guardar el contacto: {str(e)}")
    else:
        error_msgs = [f"{errs[0]}" for field, errs in form.errors.items()]
        messages.error(request, f"Error en los datos del contacto: {', '.join(error_msgs)}")

    return redirect('customers:customer_detail_view', pk=pk)

@login_required
@require_POST
def customer_update_contact_view(request, pk: str, contact_id: int):
    """
    view for updating an existing contact of the customer
    """
    service = CustomersService(user=request.user)
    try:
        customer = service.read_customer(pk=pk)
    except (CustomerNotFound, PermissionsError) as e:
        messages.error(request, str(e))
        return redirect('customers:customer_list_view')
    except Exception as e:
        messages.error(request, f"Ocurrió un error al cargar el cliente: {str(e)}")
        return redirect('customers:customer_list_view')

    if not service.can_edit_partially(customer):
        messages.error(request, "No tienes permisos para editar contactos de este cliente.")
        return redirect('customers:customer_detail_view', pk=pk)

    form = CustomerContactForm(request.POST)
    if form.is_valid():
        try:
            service.update_customer_contact(
                contact=contact_id,
                name=form.cleaned_data['name'],
                role=form.cleaned_data['role'],
                phone=form.cleaned_data.get('phone'),
                mobile=form.cleaned_data.get('mobile'),
                email=form.cleaned_data.get('email'),
                is_primary=form.cleaned_data.get('is_primary', False),
                notes=form.cleaned_data.get('notes'),
            )
            messages.success(request, f'Contacto "{form.cleaned_data["name"]}" actualizado exitosamente.')
        except (CustomerContactNotFound, PermissionsError, ValidationError) as e:
            messages.error(request, str(e))
        except Exception as e:
            messages.error(request, f"Error al actualizar el contacto: {str(e)}")
    else:
        error_msgs = [f"{errs[0]}" for field, errs in form.errors.items()]
        messages.error(request, f"Error en los datos del contacto: {', '.join(error_msgs)}")

    return redirect('customers:customer_detail_view', pk=pk)

@login_required
@require_POST
def customer_delete_contact_view(request, pk: str, contact_id: int):
    """
    view for deleting an existing contact of the customer
    """
    service = CustomersService(user=request.user)
    try:
        customer = service.read_customer(pk=pk)
    except (CustomerNotFound, PermissionsError) as e:
        messages.error(request, str(e))
        return redirect('customers:customer_list_view')
    except Exception as e:
        messages.error(request, f"Ocurrió un error al cargar el cliente: {str(e)}")
        return redirect('customers:customer_list_view')

    if not service.can_edit_partially(customer):
        messages.error(request, "No tienes permisos para eliminar contactos de este cliente.")
        return redirect('customers:customer_detail_view', pk=pk)

    try:
        service.delete_customer_contact(contact=contact_id)
        messages.success(request, "Contacto eliminado correctamente.")
    except (CustomerContactNotFound, PermissionsError) as e:
        messages.error(request, str(e))
    except Exception as e:
        messages.error(request, f"Error al eliminar el contacto: {str(e)}")

    return redirect('customers:customer_detail_view', pk=pk)

@login_required
def customer_filter_options_view(request):
    q = request.GET.get('q_customer', '').strip()
    selected_ids = request.GET.getlist('customer')

    service = CustomersService(user=request.user)
    base_qs = service.read_customers()

    selected_qs = base_qs.filter(pk__in=selected_ids) if selected_ids else base_qs.none()

    search_qs = base_qs
    if q:
        from django.db.models import Q
        search_qs = search_qs.filter(
            Q(id__icontains=q) |
            Q(name__icontains=q)
        )
    if selected_ids:
        search_qs = search_qs.exclude(pk__in=selected_ids)

    customers = list(selected_qs) + list(search_qs.order_by('name', 'id')[:30])

    return render(
        request,
        'customers/partials/customer_filter_options.html',
        {
            'customers': customers,
            'selected_ids': selected_ids,
        }
    )

@login_required
def ar_list_view(request):
    template = 'customers/accounts_receivable/ar_list.html'
    service = AccountsReceivablesService(user=request.user)
    stats_service = AccountsReceivablesStats(accounts_receivables_service=service)

    available_actions = None

    perspective = request.GET.get('perspective', 'current_customers')
    if perspective == 'emitting_routes':
        ars_qs = service.read_ars_by_allowed_routes()
    else:
        ars_qs = service.read_ars_by_allowed_customers()

    ar_filter = AccountsReceivableFilter(request.GET, queryset=ars_qs, request=request)
    ars_qs = ar_filter.qs

    paginator = Paginator(ars_qs, 100)
    page_number = request.GET.get('page', 1)
    page_obj = paginator.get_page(page_number)

    query_dict = request.GET.copy()
    if 'page' in query_dict:
        del query_dict['page']

    accounts_receivable = page_obj.object_list
    kpis = stats_service.stats(qs=ars_qs)

    selected_customer_ids = request.GET.getlist('customer')
    customers_service = CustomersService(user=request.user)
    cust_base = customers_service.read_customers()
    cust_selected = cust_base.filter(pk__in=selected_customer_ids) if selected_customer_ids else cust_base.none()
    cust_remaining = cust_base.exclude(pk__in=selected_customer_ids).order_by('name', 'id')[:20]
    initial_customers = list(cust_selected) + list(cust_remaining)

    context = {
        'accounts_receivable': accounts_receivable,
        'kpis': kpis,
        'query_string': query_dict.urlencode(),
        'page_obj': page_obj,
        'available_actions': available_actions,
        'filter': ar_filter,
        'initial_customers': initial_customers,
        'selected_customer_ids': selected_customer_ids,
        'current_perspective': perspective,
    }

    if request.htmx:
        target = request.headers.get('HX-Target')
        if target == 'ar-list-content':
            return render(request, 'customers/accounts_receivable/partials/ar_list_content.html', context)
        return render(request, 'customers/accounts_receivable/partials/ar_list_rows.html', context)

    return render(request, template, context)


@login_required
def ar_detail_view(request, pk: str | int):
    template = 'customers/accounts_receivable/ar_detail.html'
    service = AccountsReceivablesService(user=request.user)

    try:
        ar_obj = service.read_ar(pk=pk)
    except (AccountsReceivableNotFound, PermissionsError) as e:
        messages.error(request, str(e))
        return redirect('customers:ar_list_view')
    except Exception as e:
        messages.error(request, f"Ocurrió un error al cargar la cuenta por cobrar: {str(e)}")
        return redirect('customers:ar_list_view')

    available_actions = None

    context = {
        'ar': ar_obj,
        'available_actions': available_actions,
    }
    return render(request, template, context)

@login_required
def customer_agreement_list_view(request):
    """
    lista los convenios comerciales filtrados por permisos y criterios de busqueda.
    requiere sesion iniciada y retorna la tabla completa o parciales htmx de convenios y metricas.
    """
    template = 'customers/customer_agreements/agreement_list.html'
    service = CustomerAgreementsService(user=request.user)
    stats_service = CustomerAgreementsStats(agreements_service=service)

    can_create_agreement = service.has_full_access
    can_evaluate_agreements = service.has_full_access
    can_view_benefits = service.can_view_commercial_benefits
    available_actions = None
    if can_create_agreement or can_view_benefits or can_evaluate_agreements:
        available_actions = 'customers/customer_agreements/partials/agreement_list__actions.html'

    agreements_qs = service.read_agreements()
    agreement_filter = CustomerAgreementFilter(request.GET, queryset=agreements_qs, request=request)
    agreements_qs = agreement_filter.qs

    paginator = Paginator(agreements_qs, 50)
    page_number = request.GET.get('page', 1)
    page_obj = paginator.get_page(page_number)

    query_dict = request.GET.copy()
    if 'page' in query_dict:
        del query_dict['page']

    agreements = page_obj.object_list
    kpis = stats_service.stats(qs=agreements_qs)

    context = {
        'agreements': agreements,
        'kpis': kpis,
        'query_string': query_dict.urlencode(),
        'page_obj': page_obj,
        'available_actions': available_actions,
        'can_create_agreement': can_create_agreement,
        'can_evaluate_agreements': can_evaluate_agreements,
        'can_view_benefits': can_view_benefits,
        'filter': agreement_filter,
    }

    if request.htmx:
        target = request.headers.get('HX-Target')
        if target == 'agreement-list-content':
            return render(request, 'customers/customer_agreements/partials/agreement_list_content.html', context)
        return render(request, 'customers/customer_agreements/partials/agreement_list_rows.html', context)

    return render(request, template, context)


@login_required
def customer_agreement_detail_view(request, pk: int):
    """
    presenta el detalle integral del convenio comercial, sus clases participantes, descuentos y periodos.
    requiere el id del convenio y retorna la vista html o redirige al listado ante falta de permisos o existencia.
    """
    template = 'customers/customer_agreements/agreement_detail.html'
    service = CustomerAgreementsService(user=request.user)

    try:
        agreement = service.read_agreement(pk=pk)
    except (CustomerAgreementNotFound, PermissionsError) as e:
        messages.error(request, str(e))
        return redirect('customers:customer_agreement_list_view')
    except Exception as e:
        messages.error(request, f"Ocurrió un error al cargar el convenio: {str(e)}")
        return redirect('customers:customer_agreement_list_view')

    is_seller = request.user.groups.filter(name='vendedor').exists()
    periods = agreement.evaluation_periods.all().prefetch_related('class_results__product_class')
    class_targets = agreement.class_targets.all().select_related('product_class')
    discount_classes = agreement.discount_classes.all().select_related('product_category')
    doc_form = CustomerAgreementDocumentForm(instance=agreement)

    available_actions = None
    if service.has_full_access:
        available_actions = 'customers/customer_agreements/partials/agreement_detail__actions.html'

    advisor_name = service.get_assigned_advisor_name(agreement.route, target_date=agreement.start_date)
    doc_upload_pending = GeneratedReport.objects.filter(
        module_name='customer_agreements',
        status=GeneratedReport.Status.PENDING,
        filters__agreement_id=agreement.pk,
    ).exists()

    context = {
        'agreement': agreement,
        'advisor_name': advisor_name,
        'periods': periods,
        'class_targets': class_targets,
        'discount_classes': discount_classes,
        'doc_form': doc_form,
        'doc_upload_pending': doc_upload_pending,
        'is_seller': is_seller,
        'can_edit': service.can_edit_agreement,
        'available_actions': available_actions,
    }
    return render(request, template, context)


@login_required
def customer_agreement_create_view(request):
    """
    gestiona la creacion de un convenio comercial incluyendo metas por clase y configuracion de descuentos.
    requiere acceso completo al modulo y retorna el formulario html o redirige al detalle del convenio creado.
    """
    template = 'customers/customer_agreements/agreement_create.html'
    service = CustomerAgreementsService(user=request.user)
    cust_service = CustomersService(user=request.user)

    if not service.has_full_access:
        messages.error(request, "No tienes permisos para crear convenios comerciales.")
        return redirect('customers:customer_agreement_list_view')

    allowed_customers = cust_service.read_customers().order_by('name', 'id')
    initial_customers = allowed_customers[:30]
    product_classes = ProductClass.objects.all().order_by('name', 'id')
    benefits = CommercialBenefit.objects.filter(is_active=True).order_by('name')
    benefits_metadata = {str(b.pk): _serialize_commercial_benefit(b) for b in benefits}
    can_edit_benefits = service.can_edit_commercial_benefits
    benefit_form = CommercialBenefitForm()
    selected_discount_classes = []
    selected_apply_all_classes = True

    if request.method == 'POST':
        selected_discount_classes = [str(x) for x in request.POST.getlist('discount_classes')]
        selected_apply_all_classes = _parse_bool_flag(
            request.POST.get('apply_discount_to_all_classes'),
            default=True,
        )
        form = CustomerAgreementCreateForm(request.POST, request.FILES, allowed_customers=allowed_customers)
        if form.is_valid():
            try:
                participating_class_ids = request.POST.getlist('participating_classes')
                if not participating_class_ids and request.POST.get('participating_classes_json'):
                    try:
                        participating_class_ids = json.loads(request.POST.get('participating_classes_json'))
                    except Exception:
                        participating_class_ids = []

                mandatory_targets = {}
                for key, val in request.POST.items():
                    if key.startswith('mandatory_target_') and val:
                        try:
                            cid = key.replace('mandatory_target_', '')
                            amt = Decimal(str(val))
                            if amt > 0:
                                mandatory_targets[cid] = amt
                        except Exception:
                            pass

                if not mandatory_targets and request.POST.get('mandatory_targets_json'):
                    try:
                        raw_mt = json.loads(request.POST.get('mandatory_targets_json'))
                        mandatory_targets = {k: Decimal(str(v)) for k, v in raw_mt.items() if Decimal(str(v)) > 0}
                    except Exception:
                        pass

                participating_classes_data = []
                for p_id in participating_class_ids:
                    p_id_str = str(p_id)
                    is_mand = p_id_str in mandatory_targets
                    req_target = mandatory_targets.get(p_id_str, Decimal('0.00'))
                    participating_classes_data.append({
                        'product_class_id': p_id_str,
                        'is_mandatory': is_mand,
                        'required_target': req_target,
                    })

                uploaded_doc = request.FILES.get('related_doc')
                agreement = service.create_customer_agreement(
                    customer_id=form.cleaned_data['customer'].pk,
                    benefit_id=form.cleaned_data['benefit'].pk,
                    agreement_type=form.cleaned_data['agreement_type'],
                    evaluation_mode=form.cleaned_data.get('evaluation_mode', EvaluationModeChoices.PERIODIC),
                    discount_application_mode=form.cleaned_data.get('discount_application_mode', ''),
                    apply_discount_to_all_classes=bool(form.cleaned_data.get('apply_discount_to_all_classes', True)),
                    discount_class_ids=selected_discount_classes,
                    start_date=form.cleaned_data['start_date'],
                    end_date=form.cleaned_data['end_date'],
                    global_target_amount=form.cleaned_data['global_target_amount'],
                    target_frequency=form.cleaned_data['target_frequency'],
                    growth_value=form.cleaned_data.get('growth_value') or Decimal('0.00'),
                    growth_frequency=form.cleaned_data.get('growth_frequency'),
                    penalty_amount=form.cleaned_data.get('penalty_amount') or Decimal('0.00'),
                    related_doc=None,
                    doc_id=form.cleaned_data.get('doc_id') or None,
                    participating_classes_data=participating_classes_data,
                    margin_warning_accepted=form.cleaned_data.get('margin_warning_accepted', False),
                )
                if uploaded_doc:
                    try:
                        service.queue_agreement_document_upload(agreement=agreement, file_obj=uploaded_doc)
                        messages.success(
                            request,
                            f"Convenio {agreement.doc_id} creado exitosamente con {agreement.evaluation_periods.count()} periodos generados. El documento adjunto se está subiendo en segundo plano y se notificará en 'Mis Archivos'."
                        )
                    except Exception as upload_err:
                        messages.warning(
                            request,
                            f"Convenio {agreement.doc_id} creado exitosamente, pero no se pudo subir el documento adjunto: {str(upload_err)}"
                        )
                else:
                    messages.success(request, f"Convenio {agreement.doc_id} creado exitosamente con {agreement.evaluation_periods.count()} periodos generados.")
                return redirect('customers:customer_agreement_detail_view', pk=agreement.pk)

            except MarginValidationException as e:
                form.add_error(None, f"Alerta de Margen: {e.message}")
                context = {
                    'form': form,
                    'benefit_form': benefit_form,
                    'benefits': benefits,
                    'benefits_metadata': benefits_metadata,
                    'can_edit_benefits': can_edit_benefits,
                    'product_classes': product_classes,
                    'initial_customers': initial_customers,
                    'selected_discount_classes': selected_discount_classes,
                    'selected_apply_all_classes': selected_apply_all_classes,
                    'margin_error': str(e),
                    'simulated_margin': e.simulated_margin,
                    'min_margin': e.min_margin,
                }
                return render(request, template, context)
            except ServiceError as e:
                form.add_error(None, str(e))
            except Exception as e:
                form.add_error(None, f"Ocurrió un error inesperado: {str(e)}")
    else:
        form = CustomerAgreementCreateForm(allowed_customers=allowed_customers)

    context = {
        'form': form,
        'benefit_form': benefit_form,
        'benefits': benefits,
        'benefits_metadata': benefits_metadata,
        'can_edit_benefits': can_edit_benefits,
        'product_classes': product_classes,
        'initial_customers': initial_customers,
        'selected_discount_classes': selected_discount_classes,
        'selected_apply_all_classes': selected_apply_all_classes,
    }
    return render(request, template, context)

@login_required
def customer_agreement_validate_margin_view(request):
    """
    simula dinamicamente el margen financiero del convenio considerando beneficio, vigencia y alcance de descuento.
    requiere datos del formulario via get o post y devuelve el parcial html con la alerta o desglose de margen.
    """
    service = CustomerAgreementsService(user=request.user)
    data = request.POST if request.method == 'POST' else request.GET

    customer_id = data.get('customer') or data.get('q')
    if customer_id:
        customer_id = str(customer_id).strip()
        cust_match = Customer.objects.filter(Q(id=customer_id) | Q(name__iexact=customer_id)).first()
        if not cust_match and len(customer_id) > 2:
            cust_match = Customer.objects.filter(Q(id__icontains=customer_id) | Q(name__icontains=customer_id)).first()
        if cust_match:
            customer_id = cust_match.id

    benefit_id = data.get('benefit')
    eval_start = data.get('eval_start')
    eval_end = data.get('eval_end')
    agreement_start_date = data.get('start_date')
    agreement_end_date = data.get('end_date')
    target_frequency = data.get('target_frequency')
    global_target = data.get('global_target_amount')
    growth_value = data.get('growth_value') or '0'
    growth_frequency = data.get('growth_frequency')
    discount_application_mode = data.get('discount_application_mode', '')
    apply_discount_to_all_classes = _parse_bool_flag(data.get('apply_discount_to_all_classes'), default=True)
    discount_class_ids = [str(cid).strip() for cid in data.getlist('discount_classes') if str(cid).strip()]

    if not eval_end:
        today = timezone.localdate()
        prev_month = today.replace(day=1) - timedelta(days=1)
        eval_end = prev_month.strftime('%Y-%m')
    if not eval_start:
        end_d = parse_month_input(eval_end, is_end=True) or timezone.localdate()
        start_d = end_d - relativedelta(months=3)
        eval_start = start_d.strftime('%Y-%m')

    missing_fields = []
    if not customer_id:
        missing_fields.append("Cliente (búscalo y selecciónalo en el paso 1)")
    if not benefit_id:
        missing_fields.append("Beneficio comercial")
    if not agreement_start_date:
        missing_fields.append("Mes de inicio de vigencia")
    if not agreement_end_date:
        missing_fields.append("Mes de fin de vigencia")
    if not target_frequency:
        missing_fields.append("Frecuencia de evaluación")

    if benefit_id and str(benefit_id).strip().isdigit():
        benefit_obj = CommercialBenefit.objects.filter(pk=int(str(benefit_id).strip())).first()
        if benefit_obj and benefit_obj.is_discount and not apply_discount_to_all_classes and not discount_class_ids:
            missing_fields.append("Al menos una clase de producto para aplicar el descuento específico")

    if missing_fields:
        return render(request, 'customers/customer_agreements/partials/margin_alert.html', {
            'error': f"Para simular el margen financiero, completa los siguientes campos: {', '.join(missing_fields)}.",
        })

    participating_class_ids = data.getlist('participating_classes')
    if not participating_class_ids and data.get('participating_classes_json'):
        try:
            participating_class_ids = json.loads(data.get('participating_classes_json'))
        except Exception:
            participating_class_ids = []

    mandatory_class_ids = set(data.getlist('mandatory_classes'))
    mandatory_targets = {}
    for key, val in data.items():
        if key.startswith('mandatory_target_') and val:
            try:
                cid = key.replace('mandatory_target_', '')
                amt = Decimal(str(val))
                if amt > 0:
                    mandatory_targets[cid] = amt
            except Exception:
                pass

    try:
        participating_classes_data = []
        for p_id in participating_class_ids:
            p_id_str = str(p_id)
            is_mand = (p_id_str in mandatory_class_ids) or (p_id_str in mandatory_targets)
            req_target = mandatory_targets.get(p_id_str, Decimal('0.00'))
            participating_classes_data.append({
                'product_class_id': p_id_str,
                'is_mandatory': is_mand,
                'required_target': req_target,
            })

        val_result = service.validate_agreement_margin(
            customer_id=customer_id,
            benefit_id=int(benefit_id),
            eval_start=eval_start,
            eval_end=eval_end,
            agreement_start_date=agreement_start_date,
            agreement_end_date=agreement_end_date,
            target_frequency=target_frequency,
            global_target_amount=Decimal(str(global_target)) if global_target else Decimal('0.00'),
            growth_value=Decimal(str(growth_value)) if growth_value else Decimal('0.00'),
            growth_frequency=growth_frequency,
            participating_classes_data=participating_classes_data,
            apply_discount_to_all_classes=apply_discount_to_all_classes,
            discount_class_ids=discount_class_ids,
            discount_application_mode=discount_application_mode,
        )

        if isinstance(val_result, tuple):
            is_valid, sim_margin, min_margin, vol_alert, res_dict = val_result
            res_dict['is_valid'] = is_valid
            res_dict['simulated_margin'] = sim_margin
            res_dict['min_margin'] = min_margin
            res_dict['volatility_alert'] = vol_alert
            result_context = res_dict
        else:
            result_context = val_result

        return render(request, 'customers/customer_agreements/partials/margin_alert.html', {
            'result': result_context,
        })
    except Exception as e:
        return render(request, 'customers/customer_agreements/partials/margin_alert.html', {
            'error': str(e),
        })


@login_required
def customer_agreement_preview_view(request):
    """
    genera el previo imprimible del contrato comercial y la matriz de consumos proyectados.
    requiere datos de un convenio existente o formulario y retorna el parcial html o un error descriptivo.
    """
    service = CustomerAgreementsService(user=request.user)
    data = request.POST if request.method == 'POST' else request.GET

    agreement_id = data.get('agreement_id') or data.get('agreement')
    participating_classes_data = None
    discount_class_ids = []
    if agreement_id:
        agreement_id_str = str(agreement_id).strip()
        if not agreement_id_str.isdigit():
            return render(request, 'customers/customer_agreements/partials/agreement_preview.html', {
                'error': f"Convenio #{agreement_id} no encontrado.",
            })
        agr = (
            service.read_agreements()
            .filter(pk=int(agreement_id_str))
            .first()
        )
        if agr:
            customer_id = agr.customer_id
            benefit_id = agr.benefit_id
            agreement_type = agr.agreement_type
            evaluation_mode = agr.evaluation_mode
            discount_application_mode = agr.discount_application_mode
            apply_discount_to_all_classes = agr.apply_discount_to_all_classes
            discount_class_ids = [str(dc.pk) for dc in agr.discount_classes.all()]
            start_date = agr.start_date.strftime('%Y-%m') if agr.start_date else None
            end_date = agr.end_date.strftime('%Y-%m') if agr.end_date else None
            target_frequency = agr.target_frequency
            global_target = agr.global_target_amount
            growth_value = agr.growth_value
            growth_frequency = agr.growth_frequency
            penalty_amount = agr.penalty_amount
            route_id = agr.route_id
            doc_id = agr.doc_id
            participating_classes_data = [
                {
                    'product_class_id': ct.product_class_id,
                    'is_mandatory': ct.is_mandatory,
                    'required_target': ct.required_target,
                }
                for ct in agr.class_targets.all()
            ]
        else:
            if CustomerAgreement.objects.filter(pk=int(agreement_id_str)).exists():
                err_msg = f'No tienes permiso para acceder al convenio con ID "{agreement_id_str}".'
            else:
                err_msg = f"Convenio #{agreement_id} no encontrado."
            return render(request, 'customers/customer_agreements/partials/agreement_preview.html', {
                'error': err_msg,
            })
    else:
        customer_id = data.get('customer') or data.get('q')
        if customer_id:
            customer_id = str(customer_id).strip()
            cust_match = Customer.objects.filter(Q(id=customer_id) | Q(name__iexact=customer_id)).first()
            if not cust_match and len(customer_id) > 2:
                cust_match = Customer.objects.filter(Q(id__icontains=customer_id) | Q(name__icontains=customer_id)).first()
            if cust_match:
                customer_id = cust_match.id

        benefit_id = data.get('benefit')
        agreement_type = data.get('agreement_type', AgreementTypeChoices.SHORT_TERM)
        evaluation_mode = data.get('evaluation_mode', EvaluationModeChoices.PERIODIC)
        discount_application_mode = data.get('discount_application_mode', '')
        apply_discount_to_all_classes = _parse_bool_flag(data.get('apply_discount_to_all_classes'), default=True)
        discount_class_ids = [str(cid).strip() for cid in data.getlist('discount_classes') if str(cid).strip()]
        start_date = data.get('start_date')
        end_date = data.get('end_date')
        target_frequency = data.get('target_frequency', PeriodicityChoices.MONTHLY)
        global_target = data.get('global_target_amount')
        growth_value = data.get('growth_value') or '0'
        growth_frequency = data.get('growth_frequency')
        penalty_amount = data.get('penalty_amount') or '0'
        route_id = data.get('route') or data.get('route_id')
        doc_id = data.get('doc_id')
        if doc_id and str(doc_id).strip():
            doc_id = str(doc_id).strip().upper()
        else:
            doc_id = service.generate_random_doc_id()

    missing_fields = []
    if not customer_id:
        missing_fields.append("Cliente (búscalo y selecciónalo en el paso 1)")
    if not benefit_id:
        missing_fields.append("Beneficio comercial")
    if not start_date:
        missing_fields.append("Mes de inicio")
    if not end_date:
        missing_fields.append("Mes de fin")
    if not global_target:
        missing_fields.append("Cuota global")

    if missing_fields:
        return render(request, 'customers/customer_agreements/partials/agreement_preview.html', {
            'error': f"Para generar el previo, completa los siguientes campos: {', '.join(missing_fields)}.",
        })

    if participating_classes_data is None:
        participating_class_ids = data.getlist('participating_classes')
        if not participating_class_ids and data.get('participating_classes_json'):
            try:
                participating_class_ids = json.loads(data.get('participating_classes_json'))
            except Exception:
                participating_class_ids = []

        mandatory_class_ids = set(data.getlist('mandatory_classes'))
        mandatory_targets = {}
        for key, val in data.items():
            if key.startswith('mandatory_target_') and val:
                try:
                    cid = key.replace('mandatory_target_', '')
                    amt = Decimal(str(val))
                    if amt > 0:
                        mandatory_targets[cid] = amt
                except Exception:
                    pass

        participating_classes_data = []
        for p_id in participating_class_ids:
            p_id_str = str(p_id)
            is_mand = (p_id_str in mandatory_class_ids) or (p_id_str in mandatory_targets)
            req_target = mandatory_targets.get(p_id_str, Decimal('0.00'))
            participating_classes_data.append({
                'product_class_id': p_id_str,
                'is_mandatory': is_mand,
                'required_target': req_target,
            })

    try:
        preview_data = service.generate_agreement_preview(
            customer_id=customer_id,
            benefit_id=int(benefit_id),
            agreement_type=agreement_type,
            evaluation_mode=evaluation_mode,
            discount_application_mode=discount_application_mode,
            apply_discount_to_all_classes=apply_discount_to_all_classes,
            discount_class_ids=discount_class_ids,
            start_date=start_date,
            end_date=end_date,
            global_target_amount=Decimal(str(global_target)),
            target_frequency=target_frequency,
            growth_value=Decimal(str(growth_value)) if growth_value else Decimal('0.00'),
            growth_frequency=growth_frequency,
            penalty_amount=Decimal(str(penalty_amount)) if penalty_amount else Decimal('0.00'),
            doc_id=doc_id,
            route_id=route_id,
            participating_classes_data=participating_classes_data,
        )

        return render(request, 'customers/customer_agreements/partials/agreement_preview.html', {
            'preview': preview_data,
        })
    except Exception as e:
        return render(request, 'customers/customer_agreements/partials/agreement_preview.html', {
            'error': str(e),
        })

@login_required
@require_POST
def customer_agreement_update_document_view(request, pk: int):
    """
    actualiza el documento adjunto y banderas operativas de firma o entrega de beneficio en un convenio.
    requiere permiso de edicion de convenio y retorna redireccion al detalle del convenio.
    """
    service = CustomerAgreementsService(user=request.user)
    if not service.can_edit_agreement:
        messages.error(request, "No tienes permiso para modificar este convenio.")
        return redirect('customers:customer_agreement_detail_view', pk=pk)

    try:
        agreement = service.read_agreement(pk)
    except Exception as e:
        messages.error(request, str(e))
        return redirect('customers:customer_agreement_list_view')

    form = CustomerAgreementDocumentForm(request.POST, request.FILES, instance=agreement)
    if form.is_valid():
        try:
            uploaded_doc = request.FILES.get('related_doc')
            updated_agreement = service.update_agreement_execution(
                pk=pk,
                signed=form.cleaned_data.get('signed'),
                benefit_already_provided=form.cleaned_data.get('benefit_already_provided'),
                file_obj=None,
            )
            if uploaded_doc:
                try:
                    service.queue_agreement_document_upload(agreement=updated_agreement, file_obj=uploaded_doc)
                    messages.success(
                        request,
                        "Convenio actualizado correctamente. El documento adjunto se está subiendo en segundo plano y se notificará en 'Mis Archivos'."
                    )
                except Exception as upload_err:
                    messages.warning(
                        request,
                        f"Estatus actualizado correctamente, pero no se pudo subir el documento adjunto: {str(upload_err)}"
                    )
            else:
                messages.success(request, "Convenio actualizado correctamente.")
        except PermissionsError as pe:
            messages.error(request, str(pe))
        except Exception as e:
            messages.error(request, f"Error al actualizar el convenio: {str(e)}")
    else:
        messages.error(request, "Datos de formulario inválidos.")
    return redirect('customers:customer_agreement_detail_view', pk=pk)


@login_required
@require_POST
def customer_agreement_evaluate_action_view(request, pk: int):
    """
    ejecuta manualmente la evaluacion de periodos pendientes o recientes de un convenio comercial.
    requiere el id del convenio y redirige al detalle mostrando resultado o mensaje de error.
    """
    service = CustomerAgreementsService(user=request.user)
    try:
        periods_count, _ = service.evaluate_pending_periods(pk=pk)
        messages.success(request, f"Evaluación completada: {periods_count} periodos analizados con ventas reales.")
    except Exception as e:
        messages.error(request, f"Error durante la evaluación: {str(e)}")
    return redirect('customers:customer_agreement_detail_view', pk=pk)


@login_required
@require_POST
def customer_agreement_evaluate_all_action_view(request):
    """
    receives an authenticated post request to enqueue background evaluation for all commercial agreements.
    returns a redirect to the agreements list view with a django notification message for the user.
    raises no unhandled exceptions and reports permission or queueing errors via django messages.
    """
    service = CustomerAgreementsService(user=request.user)
    try:
        _, created = service.queue_agreements_evaluation(include_all=True)
        if created:
            messages.success(
                request,
                "Evaluación masiva de convenios iniciada en segundo plano. Te notificaremos en 'Mis Archivos' al finalizar."
            )
        else:
            messages.info(
                request,
                "Ya existe una evaluación masiva de convenios en proceso. Te notificaremos en 'Mis Archivos' al finalizar."
            )
    except PermissionsError as pe:
        messages.error(request, str(pe))
    except Exception as e:
        messages.error(request, f"Error al iniciar la evaluación de convenios: {str(e)}")
    return redirect('customers:customer_agreement_list_view')


def _parse_bool_flag(raw_value, default: bool = True) -> bool:
    """
    convierte un valor booleano recibido por peticion http a tipo bool de python.
    requiere el valor crudo y un valor por defecto y devuelve verdadero o falso.
    """
    if raw_value is None:
        return default
    if isinstance(raw_value, bool):
        return raw_value
    return str(raw_value).strip().lower() not in ('false', '0', 'no', '')


def _serialize_commercial_benefit(benefit: CommercialBenefit) -> dict:
    """
    serializa un beneficio comercial a diccionario para respuestas json y metadatos de interfaz.
    requiere una instancia de beneficio comercial y retorna sus campos y banderas de descuento.
    """
    return {
        'id': benefit.pk,
        'name': benefit.name,
        'benefit_type': benefit.benefit_type,
        'benefit_type_display': benefit.get_benefit_type_display(),
        'cost': str(benefit.cost),
        'display_value': benefit.display_value,
        'label': str(benefit),
        'is_discount': benefit.is_discount,
        'is_percentage_discount': benefit.is_percentage_discount,
        'is_active': benefit.is_active,
    }


@login_required
def commercial_benefit_list_view(request):
    """
    muestra el catalogo de beneficios comerciales filtrando segun permisos del submodulo.
    requiere acceso al submodulo y retorna la vista html o parcial htmx o redirige sin permiso.
    """
    template = 'customers/customer_agreements/benefit_list.html'
    service = CustomerAgreementsService(user=request.user)

    try:
        benefits_qs = service.read_benefits(include_inactive=True)
    except PermissionsError as e:
        messages.error(request, str(e))
        return redirect('customers:customer_agreement_list_view')

    search = request.GET.get('search', '').strip()
    benefit_type = request.GET.get('benefit_type', '').strip()
    is_active_param = request.GET.get('is_active', '').strip()

    if search:
        benefits_qs = benefits_qs.filter(name__icontains=search)
    if benefit_type in CommercialBenefitTypeChoices.values:
        benefits_qs = benefits_qs.filter(benefit_type=benefit_type)
    if is_active_param in ('true', 'false'):
        benefits_qs = benefits_qs.filter(is_active=(is_active_param == 'true'))

    can_edit_benefits = service.can_edit_commercial_benefits
    available_actions = (
        'customers/customer_agreements/partials/benefit_list__actions.html'
        if can_edit_benefits else None
    )

    context = {
        'benefits': benefits_qs,
        'benefit_form': CommercialBenefitForm(),
        'benefit_type_choices': CommercialBenefitTypeChoices.choices,
        'search': search,
        'selected_type': benefit_type,
        'selected_active': is_active_param,
        'can_edit_benefits': can_edit_benefits,
        'available_actions': available_actions,
    }

    if request.htmx:
        return render(request, 'customers/customer_agreements/partials/benefit_list_content.html', context)

    return render(request, template, context)


@login_required
@require_POST
def commercial_benefit_create_view(request):
    """
    registra un nuevo beneficio comercial validando permisos dinamicos en reference y datos del formulario.
    requiere peticion post autenticada y retorna respuesta json en ajax o redirige al catalogo.
    """
    service = CustomerAgreementsService(user=request.user)
    is_ajax = request.headers.get('X-Requested-With') == 'XMLHttpRequest'

    if not service.can_edit_commercial_benefits:
        err_msg = "No tienes permiso para agregar o editar beneficios comerciales."
        if is_ajax:
            return JsonResponse({'success': False, 'error': err_msg}, status=403)
        messages.error(request, err_msg)
        return redirect('customers:commercial_benefit_list_view')

    post_data = request.POST.copy()
    if 'is_active' not in post_data and is_ajax:
        post_data['is_active'] = 'on'

    form = CommercialBenefitForm(post_data)
    if not form.is_valid():
        error_text = " ".join(str(err) for errs in form.errors.values() for err in errs)
        if is_ajax:
            return JsonResponse({'success': False, 'error': error_text}, status=400)
        messages.error(request, error_text or "Datos inválidos para el beneficio comercial.")
        return redirect('customers:commercial_benefit_list_view')

    try:
        benefit = service.create_commercial_benefit(
            benefit_type=form.cleaned_data['benefit_type'],
            name=form.cleaned_data['name'],
            cost=form.cleaned_data['cost'],
            is_active=bool(form.cleaned_data.get('is_active', True)),
        )
    except (PermissionsError, ServiceError) as e:
        if is_ajax:
            return JsonResponse({'success': False, 'error': str(e)}, status=400)
        messages.error(request, str(e))
        return redirect('customers:commercial_benefit_list_view')

    if is_ajax:
        return JsonResponse({
            'success': True,
            'benefit': _serialize_commercial_benefit(benefit),
        })

    messages.success(request, f"Beneficio comercial '{benefit.name}' registrado correctamente.")
    return redirect('customers:commercial_benefit_list_view')


@login_required
@require_POST
def commercial_benefit_update_view(request, pk: int):
    """
    actualiza un beneficio comercial existente si el rol del usuario esta autorizado en reference.
    requiere el identificador del beneficio y retorna json en ajax o redirige al listado.
    """
    service = CustomerAgreementsService(user=request.user)
    is_ajax = request.headers.get('X-Requested-With') == 'XMLHttpRequest'

    if not service.can_edit_commercial_benefits:
        err_msg = "No tienes permiso para agregar o editar beneficios comerciales."
        if is_ajax:
            return JsonResponse({'success': False, 'error': err_msg}, status=403)
        messages.error(request, err_msg)
        return redirect('customers:commercial_benefit_list_view')

    try:
        benefit_instance = service.read_benefit(pk)
    except CommercialBenefitNotFound as e:
        if is_ajax:
            return JsonResponse({'success': False, 'error': str(e)}, status=404)
        messages.error(request, str(e))
        return redirect('customers:commercial_benefit_list_view')
    except PermissionsError as e:
        if is_ajax:
            return JsonResponse({'success': False, 'error': str(e)}, status=403)
        messages.error(request, str(e))
        return redirect('customers:commercial_benefit_list_view')

    form = CommercialBenefitForm(request.POST, instance=benefit_instance)
    if not form.is_valid():
        error_text = " ".join(str(err) for errs in form.errors.values() for err in errs)
        if is_ajax:
            return JsonResponse({'success': False, 'error': error_text}, status=400)
        messages.error(request, error_text or "Datos inválidos para actualizar el beneficio.")
        return redirect('customers:commercial_benefit_list_view')

    try:
        updated = service.update_commercial_benefit(
            pk=pk,
            benefit_type=form.cleaned_data['benefit_type'],
            name=form.cleaned_data['name'],
            cost=form.cleaned_data['cost'],
            is_active=bool(form.cleaned_data.get('is_active', False)),
        )
    except (PermissionsError, ServiceError, CommercialBenefitNotFound) as e:
        if is_ajax:
            return JsonResponse({'success': False, 'error': str(e)}, status=400)
        messages.error(request, str(e))
        return redirect('customers:commercial_benefit_list_view')

    if is_ajax:
        return JsonResponse({
            'success': True,
            'benefit': _serialize_commercial_benefit(updated),
        })

    messages.success(request, f"Beneficio comercial '{updated.name}' actualizado correctamente.")
    return redirect('customers:commercial_benefit_list_view')


@login_required
@require_POST
def commercial_benefit_toggle_active_view(request, pk: int):
    """
    cambia el estado activo o inactivo de un beneficio comercial desde el catalogo.
    requiere permiso de edicion en reference y redirige al catalogo con mensaje de resultado.
    """
    service = CustomerAgreementsService(user=request.user)
    try:
        benefit = service.toggle_commercial_benefit_status(pk=pk)
        estado = "activado" if benefit.is_active else "desactivado"
        messages.success(request, f"Beneficio '{benefit.name}' {estado} correctamente.")
    except (PermissionsError, CommercialBenefitNotFound, ServiceError) as e:
        messages.error(request, str(e))
    return redirect('customers:commercial_benefit_list_view')


@login_required
def customer_agreement_search_customers_view(request):
    """
    busca clientes autorizados por clave o nombre para el selector de convenios comerciales.
    requiere el parametro de consulta q y devuelve un parcial html con hasta veinticinco coincidencias.
    """
    query = request.GET.get('q', '').strip()
    cust_service = CustomersService(user=request.user)
    customers_qs = cust_service.read_customers()
    if query:
        customers_qs = customers_qs.filter(Q(id__icontains=query) | Q(name__icontains=query))
    customers = customers_qs.order_by('name', 'id')[:25]
    return render(request, 'customers/customer_agreements/partials/customer_search_results.html', {
        'customers': customers,
    })


@login_required
def customer_options_view(request):
    """
    genera opciones html de clientes filtrados para selectores desplegables mediante htmx.
    requiere parametro de busqueda opcional y nombre de campo y retorna el parcial de opciones.
    """
    q = request.GET.get('q_customer', request.GET.get('q', '')).strip()
    field_name = request.GET.get('field_name', 'customer')
    selected_id = request.GET.get('selected_id', '')

    cust_service = CustomersService(user=request.user)
    base_qs = cust_service.read_customers()

    if q:
        base_qs = base_qs.filter(
            Q(id__icontains=q) |
            Q(name__icontains=q)
        )

    customers = base_qs.order_by('name', 'id')[:30]

    return render(
        request,
        'customers/partials/customer_options.html',
        {
            'customers': customers,
            'field_name': field_name,
            'selected_id': str(selected_id),
        }
    )