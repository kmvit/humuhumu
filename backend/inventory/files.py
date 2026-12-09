"""Выдача оригинала после проверки доступа к ReceiptScan вызывающей стороной."""
from django.http import FileResponse, Http404


def download_scan_image(scan):
    if not scan.image:
        raise Http404
    try:
        source = scan.image.open("rb")
    except FileNotFoundError as exc:
        raise Http404 from exc
    response = FileResponse(source, as_attachment=True, content_type="application/octet-stream")
    response["Cache-Control"] = "private, no-store"
    response["X-Content-Type-Options"] = "nosniff"
    return response
