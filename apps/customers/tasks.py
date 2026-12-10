import os
import time
import traceback

from django.core.files import File
from django.db import OperationalError
from django.utils import timezone

from apps.core.models import GeneratedReport, User
from apps.customers.models import CustomerAgreement
from apps.customers.services.customer_agreements import CustomerAgreementsService


def upload_agreement_document_task(
    agreement_id: int,
    temp_file_path: str,
    filename: str,
    report_id: int | None = None,
) -> bool:
    """
    uploads a staged agreement document to default storage in background and updates report status.
    receives agreement id, temporary local path, filename, and optional report id, returning a boolean.
    marks the tracking report as failed and cleans up the temporary file if any error occurs.
    """
    print(f"[TASK-AGREEMENT-DOC START] Agreement ID: {agreement_id} | Report ID: {report_id} | File: {filename}", flush=True)
    report = GeneratedReport.objects.filter(pk=report_id).first() if report_id else None

    try:
        agreement = CustomerAgreement.objects.filter(pk=agreement_id).first()
        if not agreement:
            err_msg = f"No se encontró el convenio comercial #{agreement_id}."
            print(f"[TASK-AGREEMENT-DOC ERROR] {err_msg}", flush=True)
            if report:
                report.status = GeneratedReport.Status.FAILED
                report.error_message = err_msg
                report.completed_at = timezone.now()
                report.is_seen = False
                report.save()
            return False

        if not temp_file_path or not os.path.exists(temp_file_path):
            err_msg = f"No se encontró el archivo temporal para el convenio {agreement.doc_id}."
            print(f"[TASK-AGREEMENT-DOC ERROR] {err_msg} ({temp_file_path})", flush=True)
            if report:
                report.status = GeneratedReport.Status.FAILED
                report.error_message = err_msg
                report.completed_at = timezone.now()
                report.is_seen = False
                report.save()
            return False

        file_size = os.path.getsize(temp_file_path)
        if file_size <= 0:
            raise ValueError("El archivo adjunto se encuentra vacío.")

        safe_name = os.path.basename(filename or '') or f"convenio_{agreement.doc_id}.pdf"
        with open(temp_file_path, 'rb') as f:
            agreement.related_doc.save(safe_name, File(f), save=False)
        agreement.save(update_fields=['related_doc', 'updated_at'])

        if report:
            report.file_size = file_size
            report.status = GeneratedReport.Status.COMPLETED
            report.error_message = f"Documento '{safe_name}' adjuntado al convenio {agreement.doc_id}."
            report.completed_at = timezone.now()
            report.is_seen = False
            report.save()

        print(f"[TASK-AGREEMENT-DOC SUCCESS] Agreement {agreement.doc_id} updated with '{safe_name}' ({file_size} bytes)", flush=True)
        return True
    except Exception as e:
        print(f"[TASK-AGREEMENT-DOC EXCEPTION] Agreement #{agreement_id}: {str(e)}", flush=True)
        traceback.print_exc()
        if report:
            try:
                report.status = GeneratedReport.Status.FAILED
                report.error_message = f"Error al subir documento del convenio: {str(e)}"
                report.completed_at = timezone.now()
                report.is_seen = False
                report.save()
            except Exception:
                pass
        return False
    finally:
        if temp_file_path and os.path.exists(temp_file_path):
            try:
                os.remove(temp_file_path)
                print(f"[TASK-AGREEMENT-DOC] Archivo temporal eliminado: {temp_file_path}", flush=True)
            except Exception as rem_err:
                print(f"[TASK-AGREEMENT-DOC WARNING] No se pudo eliminar {temp_file_path}: {rem_err}", flush=True)


def evaluate_customer_agreements_task(
    user_id: int,
    report_id: int | None = None,
    agreement_id: int | str | None = None,
    include_all: bool = True,
) -> bool:
    """
    receives a user id, optional tracking report id, optional agreement id, and include_all flag.
    returns true after evaluating agreement periods from real sales and updating the tracking report.
    handles missing users, permission errors, and runtime failures by marking the report failed.
    """
    print(f"[TASK-AGREEMENT-EVAL START] User ID: {user_id} | Report ID: {report_id} | Agreement ID: {agreement_id} | All: {include_all}", flush=True)
    report = GeneratedReport.objects.filter(pk=report_id).first() if report_id else None

    try:
        user = User.objects.filter(pk=user_id).first()
        if not user:
            err_msg = f"No se encontró el usuario #{user_id} para ejecutar la evaluación de convenios."
            print(f"[TASK-AGREEMENT-EVAL ERROR] {err_msg}", flush=True)
            if report:
                report.status = GeneratedReport.Status.FAILED
                report.error_message = err_msg
                report.completed_at = timezone.now()
                report.is_seen = False
                report.save()
            return False

        service = CustomerAgreementsService(user=user)
        if not service.has_full_access:
            err_msg = "No tienes permiso para evaluar los convenios comerciales."
            print(f"[TASK-AGREEMENT-EVAL ERROR] {err_msg}", flush=True)
            if report:
                report.status = GeneratedReport.Status.FAILED
                report.error_message = err_msg
                report.completed_at = timezone.now()
                report.is_seen = False
                report.save()
            return False

        periods_count = 0
        agreements_count = 0
        for attempt in range(4):
            try:
                periods_count, agreements_count = service.evaluate_pending_periods(
                    agreement_id=agreement_id,
                    include_all=include_all,
                )
                break
            except OperationalError as db_err:
                if 'locked' not in str(db_err).lower() or attempt == 3:
                    raise
                time.sleep(0.4 * (attempt + 1))

        if periods_count > 0:
            summary_msg = (
                f"Evaluación completada: {periods_count} periodos actualizados en "
                f"{agreements_count} convenios con ventas reales. Recarga la página para ver los datos actualizados."
            )
        else:
            summary_msg = (
                "Evaluación completada: no se encontraron periodos de convenios para actualizar. "
                "Recarga la página para ver los datos actualizados."
            )

        if report:
            updated_filters = dict(report.filters or {})
            updated_filters['periods_count'] = periods_count
            updated_filters['agreements_count'] = agreements_count
            report.filters = updated_filters
            report.status = GeneratedReport.Status.COMPLETED
            report.error_message = summary_msg
            report.completed_at = timezone.now()
            report.is_seen = False
            report.save()

        print(f"[TASK-AGREEMENT-EVAL SUCCESS] {summary_msg}", flush=True)
        return True
    except Exception as e:
        print(f"[TASK-AGREEMENT-EVAL EXCEPTION] Report #{report_id}: {str(e)}", flush=True)
        traceback.print_exc()
        if report:
            try:
                report.status = GeneratedReport.Status.FAILED
                report.error_message = f"Error durante la evaluación de convenios: {str(e)}"
                report.completed_at = timezone.now()
                report.is_seen = False
                report.save()
            except Exception:
                pass
        return False
