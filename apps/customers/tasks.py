import os
import traceback

from django.core.files import File
from django.utils import timezone

from apps.core.models import GeneratedReport
from apps.customers.models import CustomerAgreement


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
